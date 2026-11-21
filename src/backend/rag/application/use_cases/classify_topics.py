"""Tag current revisions with a CPU topic classifier, then sync labels.

ingest/import -> ``ClassifyTopics.execute`` (score + decide + store one
immutable classification per revision and classifier identity) ->
``sync_labels`` (only for an explicitly trusted ``model_version``: the
revision's classifier labels become exactly its decided tags; an abstention
leaves it unclassified) -> catalog API / filters read ``rag_current_labels``.

Repeat runs score nothing new (a stored classification is never redone), and
a changed article is a new revision, so it is classified on its own.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from backend.rag.domain.topic_classification import (
    ClassifierIdentity,
    DecisionPolicy,
    InputStrategy,
    TopicClassification,
    TopicDecision,
    clean,
    decide,
    make_input,
)


@dataclass(frozen=True, slots=True)
class RevisionText:
    """Title and NFC content of one current revision awaiting a result."""

    article_id: UUID
    content_hash: str
    title: str
    content: str


@dataclass(frozen=True, slots=True)
class LabelSyncReceipt:
    """What one label sync changed."""

    removed: int
    inserted: int


class TopicScorer(Protocol):
    """Per-tag scores in ``[0, 1]`` for every taxonomy tag."""

    def score_many(self, texts: Sequence[str]) -> list[dict[str, float]]:
        """Scores of each text, in order."""
        ...


class TopicClassificationStore(Protocol):
    """Durable classifications and their label projection."""

    def pending(
        self, identity: ClassifierIdentity, limit: int
    ) -> tuple[RevisionText, ...]:
        """Current revisions without a result for ``identity``."""
        ...

    def record(
        self,
        identity: ClassifierIdentity,
        results: Sequence[tuple[RevisionText, TopicClassification]],
    ) -> int:
        """Insert results (idempotent); return how many rows were new."""
        ...

    def sync_labels(self, identity: ClassifierIdentity) -> LabelSyncReceipt:
        """Make classifier labels of current revisions equal this identity's tags."""
        ...


@dataclass(frozen=True, slots=True)
class TaggingReport:
    """Outcome of one tagging pass (counts only)."""

    model_version: str
    scored: int
    recorded: int
    labeled: int
    abstained: int
    trusted: bool
    labels: LabelSyncReceipt | None


@dataclass(frozen=True, slots=True)
class ClassifyTopics:
    """One classifier identity over the current corpus."""

    store: TopicClassificationStore
    scorer: TopicScorer
    identity: ClassifierIdentity
    strategy: InputStrategy
    policy: DecisionPolicy
    trusted: frozenset[str]

    def classify(self, revisions: Sequence[RevisionText]) -> list[TopicClassification]:
        """Scores and decisions; empty text abstains without being scored."""
        texts = [make_input(r.title, r.content, self.strategy) for r in revisions]
        scorable = [i for i, r in enumerate(revisions) if clean(r.title + r.content)]
        scores = self.scorer.score_many([texts[i] for i in scorable])
        by_index = dict(zip(scorable, scores, strict=True))
        out: list[TopicClassification] = []
        for index in range(len(revisions)):
            found = by_index.get(index)
            if found is None:
                zero = dict.fromkeys(self.policy.thresholds, 0.0)
                out.append(TopicClassification(zero, TopicDecision((), "empty_input")))
            else:
                out.append(TopicClassification(found, decide(found, self.policy)))
        return out

    def execute(self, limit: int, batch: int = 64) -> TaggingReport:
        """Classify up to ``limit`` pending revisions, then sync if trusted."""
        if self.policy.decision_version != self.identity.decision_version:
            msg = "decision policy and classifier identity disagree"
            raise ValueError(msg)
        scored = recorded = labeled = abstained = 0
        while scored < limit:
            revisions = self.store.pending(self.identity, min(batch, limit - scored))
            if not revisions:
                break
            results = self.classify(revisions)
            recorded += self.store.record(
                self.identity, list(zip(revisions, results, strict=True))
            )
            scored += len(revisions)
            labeled += sum(r.decision.status == "labeled" for r in results)
            abstained += sum(r.decision.status == "abstained" for r in results)
        trusted = self.identity.model_version in self.trusted
        return TaggingReport(
            model_version=self.identity.model_version,
            scored=scored,
            recorded=recorded,
            labeled=labeled,
            abstained=abstained,
            trusted=trusted,
            labels=self.store.sync_labels(self.identity) if trusted else None,
        )
