"""Topic-classifier artifacts (``topic-classifier-artifact.v1``) on local disk.

An artifact directory holds ``manifest.json`` plus the files it lists with
their sha256 (``head.json`` for E5 + linear head, ``model.bin`` for fastText).
Loading verifies every listed digest; the ``model_version`` is
``<classifier_id>@<first 16 hex of sha256(manifest bytes)>``, so any change to
the head, thresholds, input rule or training record is a new version.

The manifest's ``status`` (candidate / baseline) and ``production: false`` are
recorded facts, not permissions: publishing labels additionally requires the
operator to list the model version in ``EVENTLENS_RAG_TRUSTED_TOPIC_CLASSIFIERS``.
"""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from pydantic import Field

from backend.rag.domain.topic_classification import (
    ClassifierConfigurationError,
    ClassifierIdentity,
    DecisionPolicy,
    InputStrategy,
    input_version,
)
from backend.shared.contracts.base import ContractModel, NonEmptyText, Sha256
from backend.shared.contracts.taxonomy import TAXONOMY_VERSION, TOPIC_TAGS


class DecisionSpec(ContractModel):
    """Per-tag thresholds tuned for one artifact."""

    decision_version: NonEmptyText
    thresholds: dict[str, float]
    fallback_0_5_tags: tuple[str, ...]
    max_tags: int = Field(ge=1, le=19)


class EncoderSpec(ContractModel):
    """Pinned sentence encoder (E5) and how texts are encoded."""

    repo: NonEmptyText
    revision: NonEmptyText
    weights_sha256: dict[str, Sha256]
    default_local_path: NonEmptyText
    prefix: str
    max_tokens: int = Field(ge=8, le=512)
    pooling: Literal["mean+l2"]
    long_text: Literal["truncate"]


class ArtifactManifest(ContractModel):
    """Everything needed to rebuild scores and explain a label."""

    schema_: Literal["topic-classifier-artifact.v1"] = Field(alias="schema")
    classifier_id: NonEmptyText
    kind: Literal["e5-logreg", "fasttext-ova"]
    status: Literal["candidate", "baseline", "production"]
    production: bool
    tags: tuple[str, ...]
    taxonomy_version: NonEmptyText
    input_strategy: Literal["head1000", "head2000", "headtail1000", "full"]
    decision: DecisionSpec
    training: dict[str, object]
    encoder: EncoderSpec | None
    files: dict[str, Sha256]
    created_at: NonEmptyText


@dataclass(frozen=True, slots=True)
class TopicArtifact:
    """A verified artifact directory."""

    directory: Path
    manifest: ArtifactManifest
    model_version: str

    @property
    def strategy(self) -> InputStrategy:
        """Input rule the head was trained with."""
        return self.manifest.input_strategy

    @property
    def policy(self) -> DecisionPolicy:
        """Decision policy shipped with the artifact."""
        decision = self.manifest.decision
        return DecisionPolicy(
            decision_version=decision.decision_version,
            thresholds=dict(decision.thresholds),
            max_tags=decision.max_tags,
        )

    @property
    def identity(self) -> ClassifierIdentity:
        """Identity recorded with every classification."""
        return ClassifierIdentity(
            classifier_id=self.manifest.classifier_id,
            model_version=self.model_version,
            input_version=input_version(self.strategy),
            decision_version=self.manifest.decision.decision_version,
            taxonomy_version=self.manifest.taxonomy_version,
        )

    def path(self, name: str) -> Path:
        """A listed (already verified) artifact file."""
        if name not in self.manifest.files:
            msg = f"artifact lists no {name}"
            raise ClassifierConfigurationError(msg)
        return self.directory / name


def file_sha256(path: Path) -> str:
    """Streaming sha256 of a (possibly large) file."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def load_artifact(directory: Path) -> TopicArtifact:
    """Parse the manifest and verify the taxonomy and every file digest."""
    raw = (directory / "manifest.json").read_bytes()
    manifest = ArtifactManifest.model_validate(json.loads(raw), strict=False)
    if manifest.tags != TOPIC_TAGS or manifest.taxonomy_version != TAXONOMY_VERSION:
        msg = "artifact taxonomy differs from topic-taxonomy.v2"
        raise ClassifierConfigurationError(msg)
    for name, digest in manifest.files.items():
        if file_sha256(directory / name) != digest:
            msg = f"artifact file {name} does not match its manifest digest"
            raise ClassifierConfigurationError(msg)
    version = f"{manifest.classifier_id}@{hashlib.sha256(raw).hexdigest()[:16]}"
    return TopicArtifact(directory, manifest, version)


def read_json(path: Path) -> dict[str, object]:
    """JSON object file."""
    return cast("dict[str, object]", json.loads(path.read_text(encoding="utf-8")))
