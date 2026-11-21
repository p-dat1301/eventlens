"""Topic classifier rules and artifacts (pure; no model weights)."""

import hashlib
import json
from collections.abc import Sequence
from pathlib import Path

import pytest

from backend.rag.composition import NewsConfigurationError, build_topic_tagger
from backend.rag.domain.topic_classification import (
    ClassifierConfigurationError,
    DecisionPolicy,
    decide,
    input_version,
    make_input,
)
from backend.rag.infra.classifiers.artifact import load_artifact
from backend.shared.contracts.taxonomy import TAXONOMY_VERSION, TOPIC_TAGS


def policy(**thresholds: float) -> DecisionPolicy:
    return DecisionPolicy(
        "unit.v1", {tag: thresholds.get(tag, 0.5) for tag in TOPIC_TAGS}, max_tags=3
    )


def scores(**values: float) -> dict[str, float]:
    return {tag: values.get(tag, 0.0) for tag in TOPIC_TAGS}


def test_taxonomy_has_nineteen_tags_in_guide_order() -> None:
    assert len(TOPIC_TAGS) == 19
    assert TOPIC_TAGS[0] == "politics"
    assert TOPIC_TAGS[-1] == "other"
    assert {"finance", "law", "sports", "real_estate"} <= set(TOPIC_TAGS)
    assert TAXONOMY_VERSION == "topic-taxonomy.v2"


def test_specific_tags_pass_their_threshold_best_first_capped() -> None:
    decided = decide(
        scores(finance=0.9, economy=0.7, business=0.6, law=0.55, other=0.95),
        policy(),
    )

    assert decided.topics == ("finance", "economy", "business")
    assert decided.status == "labeled"


def test_other_only_when_no_specific_tag_and_it_ranks_first() -> None:
    assert decide(scores(other=0.8, sports=0.3), policy()).topics == ("other",)
    # other passes but a specific tag scores higher (below its threshold)
    assert decide(scores(other=0.6, sports=0.7), policy(sports=0.9)).status == (
        "abstained"
    )


def test_low_scores_abstain_and_never_become_other() -> None:
    decided = decide(scores(weather=0.4, other=0.3), policy())

    assert decided.topics == ()
    assert decided.abstain_reason == "below_threshold"


def test_thresholds_and_scores_must_cover_the_taxonomy() -> None:
    with pytest.raises(ClassifierConfigurationError):
        _ = DecisionPolicy("x", {"politics": 0.5})
    with pytest.raises(ClassifierConfigurationError):
        _ = decide({"politics": 0.9}, policy())
    with pytest.raises(ClassifierConfigurationError):
        _ = decide(scores(politics=1.5), policy())


def test_input_rule_matches_the_benchmark_cleaning() -> None:
    title = "Giá vàng &amp; tỷ giá"
    content = "Dòng 1\n\nDòng   2 " + "x" * 2000

    text = make_input(title, content, "head1000")

    assert text.startswith("Giá vàng & tỷ giá\nDòng 1 Dòng 2 x")
    assert len(text) == 1000
    tail = make_input(title, content, "headtail1000")
    assert len(tail) == 1000
    assert tail.endswith("x" * 300)
    assert input_version("head1000") == "head1000.clean-nfc.v1"


def write_artifact(directory: Path, **overrides: object) -> Path:
    directory.mkdir(parents=True)
    head = json.dumps({"tags": list(TOPIC_TAGS), "coef": [], "intercept": []})
    _ = (directory / "head.json").write_text(head)
    manifest: dict[str, object] = {
        "schema": "topic-classifier-artifact.v1",
        "classifier_id": "e5small-lr",
        "kind": "e5-logreg",
        "status": "candidate",
        "production": False,
        "tags": list(TOPIC_TAGS),
        "taxonomy_version": TAXONOMY_VERSION,
        "input_strategy": "head1000",
        "decision": {
            "decision_version": "thresholds-unit.v1",
            "thresholds": dict.fromkeys(TOPIC_TAGS, 0.5),
            "fallback_0_5_tags": [],
            "max_tags": 3,
        },
        "training": {"labels_source": "unit fixture"},
        "encoder": None,
        "files": {"head.json": hashlib.sha256(head.encode()).hexdigest()},
        "created_at": "2026-11-15T00:00:00+00:00",
    }
    manifest.update(overrides)
    _ = (directory / "manifest.json").write_text(json.dumps(manifest))
    return directory


def test_artifact_identity_comes_from_the_verified_manifest(tmp_path: Path) -> None:
    artifact = load_artifact(write_artifact(tmp_path / "a"))
    other = load_artifact(write_artifact(tmp_path / "b", status="baseline"))

    identity = artifact.identity
    assert identity.model_version.startswith("e5small-lr@")
    assert identity.model_version != other.identity.model_version
    assert identity.input_version == "head1000.clean-nfc.v1"
    assert identity.decision_version == "thresholds-unit.v1"
    assert artifact.manifest.production is False


def test_tampered_or_foreign_artifacts_are_refused(tmp_path: Path) -> None:
    tampered = write_artifact(tmp_path / "t")
    _ = (tampered / "head.json").write_text("{}")
    with pytest.raises(ClassifierConfigurationError, match="digest"):
        _ = load_artifact(tampered)
    with pytest.raises(ClassifierConfigurationError, match="taxonomy"):
        _ = load_artifact(write_artifact(tmp_path / "f", tags=list(TOPIC_TAGS[:11])))


class _NoScorer:
    def score_many(self, texts: Sequence[str]) -> list[dict[str, float]]:
        del texts
        return []


def test_non_production_artifact_is_trusted_only_in_eval_scope(tmp_path: Path) -> None:
    artifact = load_artifact(write_artifact(tmp_path / "a"))
    env = {
        "EVENTLENS_RAG_TOPIC_CLASSIFIER_DIR": str(tmp_path / "a"),
        "EVENTLENS_RAG_TRUSTED_TOPIC_CLASSIFIERS": artifact.model_version,
    }
    url = "postgresql://nobody:x@127.0.0.1:1/none_eval"

    with pytest.raises(NewsConfigurationError, match="TRUST_SCOPE=eval"):
        _ = build_topic_tagger(url, env, scorer=_NoScorer())
    untrusted = build_topic_tagger(
        url, {**env, "EVENTLENS_RAG_TRUSTED_TOPIC_CLASSIFIERS": ""}, scorer=_NoScorer()
    )
    scoped = build_topic_tagger(
        url, {**env, "EVENTLENS_RAG_TOPIC_TRUST_SCOPE": "eval"}, scorer=_NoScorer()
    )

    assert untrusted.use_case.trusted == frozenset()
    assert untrusted.production is False
    assert scoped.use_case.trusted == {artifact.model_version}
