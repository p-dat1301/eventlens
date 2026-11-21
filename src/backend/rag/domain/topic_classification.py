"""Topic classifier contract: input rule, per-tag scores, multi-label decision.

A classifier scores every ``topic-taxonomy.v2`` tag in ``[0, 1]``. The decision
policy (``decision_version``) turns scores into tags:

1. specific tags (all but ``other``) whose score reaches their threshold, best
   first, at most ``max_tags``;
2. if none, ``other`` when its own score reaches its threshold and is the
   highest score (``other`` never accompanies a specific tag);
3. otherwise **abstain** (``below_threshold``): the revision stays
   unclassified and goes to human review. An abstention is never ``other``.

Input rules reproduce the benchmark's ``make_input`` exactly (HTML entities
unescaped, NFC, whitespace collapsed, title, newline, content), so a head
trained there sees the same text here. The rule name is part of the identity.
"""

import html
import math
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal

from backend.shared.contracts.taxonomy import TOPIC_TAGS, TopicTag

OTHER: Final[TopicTag] = "other"
TAIL_CHARS: Final = 300
FULL_CHAR_CAP: Final = 8_000
InputStrategy = Literal["head1000", "head2000", "headtail1000", "full"]
INPUT_STRATEGIES: Final[tuple[InputStrategy, ...]] = (
    "head1000",
    "head2000",
    "headtail1000",
    "full",
)
AbstainReason = Literal["below_threshold", "empty_input"]


class ClassifierConfigurationError(ValueError):
    """An artifact or decision policy is inconsistent with the taxonomy."""


def clean(text: str) -> str:
    """Unescape HTML entities, NFC-normalize and collapse whitespace."""
    return " ".join(unicodedata.normalize("NFC", html.unescape(text)).split())


def input_version(strategy: InputStrategy) -> str:
    """Versioned name of an input rule (recorded with every result)."""
    return f"{strategy}.clean-nfc.v1"


def make_input(title: str, content: str, strategy: InputStrategy) -> str:
    """Classifier input text of one revision (same as the benchmark)."""
    head, body = clean(title), clean(content)
    whole = head + "\n" + body
    match strategy:
        case "head1000":
            return whole[:1000]
        case "head2000":
            return whole[:2000]
        case "headtail1000":
            if len(whole) <= 1000:  # noqa: PLR2004 - rule constant
                return whole
            room = 1000 - len(head) - 1 - 3 - TAIL_CHARS
            if room <= 0:
                return whole[:1000]
            return head + "\n" + body[:room] + " … " + body[-TAIL_CHARS:]
        case "full":
            return whole[:FULL_CHAR_CAP]


@dataclass(frozen=True, slots=True)
class DecisionPolicy:
    """Per-tag thresholds and the multi-label cap, under one version name."""

    decision_version: str
    thresholds: Mapping[str, float]
    max_tags: int = 3

    def __post_init__(self) -> None:
        """Exactly one finite threshold in ``(0, 1]`` per taxonomy tag."""
        if set(self.thresholds) != set(TOPIC_TAGS):
            msg = "thresholds must cover exactly the taxonomy tags"
            raise ClassifierConfigurationError(msg)
        if any(
            not math.isfinite(value) or not 0 < value <= 1
            for value in self.thresholds.values()
        ):
            msg = "thresholds must be finite and in (0, 1]"
            raise ClassifierConfigurationError(msg)
        if self.max_tags < 1:
            msg = "max_tags must be positive"
            raise ClassifierConfigurationError(msg)


@dataclass(frozen=True, slots=True)
class TopicDecision:
    """Decided tags, or an abstention with its reason."""

    topics: tuple[TopicTag, ...]
    abstain_reason: AbstainReason | None

    @property
    def status(self) -> Literal["labeled", "abstained"]:
        """``abstained`` exactly when no tag was decided."""
        return "abstained" if self.abstain_reason is not None else "labeled"


def check_scores(scores: Mapping[str, float]) -> None:
    """Scores cover every tag once and are finite probabilities."""
    if set(scores) != set(TOPIC_TAGS):
        msg = "scores must cover exactly the taxonomy tags"
        raise ClassifierConfigurationError(msg)
    if any(not math.isfinite(v) or not 0 <= v <= 1 for v in scores.values()):
        msg = "scores must be finite and in [0, 1]"
        raise ClassifierConfigurationError(msg)


def decide(scores: Mapping[str, float], policy: DecisionPolicy) -> TopicDecision:
    """Apply the multi-label rule; low scores abstain (never become ``other``)."""
    check_scores(scores)
    ranked: list[TopicTag] = sorted(
        TOPIC_TAGS, key=lambda tag: (-scores[tag], TOPIC_TAGS.index(tag))
    )
    specific: list[TopicTag] = [
        tag for tag in ranked if tag != OTHER and scores[tag] >= policy.thresholds[tag]
    ]
    if specific:
        return TopicDecision(tuple(specific[: policy.max_tags]), None)
    if scores[OTHER] >= policy.thresholds[OTHER] and ranked[0] == OTHER:
        return TopicDecision((OTHER,), None)
    return TopicDecision((), "below_threshold")


@dataclass(frozen=True, slots=True)
class ClassifierIdentity:
    """What produced a result: artifact, input rule and decision policy."""

    classifier_id: str
    model_version: str
    input_version: str
    decision_version: str
    taxonomy_version: str


@dataclass(frozen=True, slots=True)
class TopicClassification:
    """One revision's scores and decision under one classifier identity."""

    scores: Mapping[str, float]
    decision: TopicDecision
