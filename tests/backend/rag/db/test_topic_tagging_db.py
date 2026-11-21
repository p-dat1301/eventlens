"""Topic tagging on real PostgreSQL: classify -> store -> sync -> catalog.

A deterministic keyword scorer stands in for the CPU model (the real E5 and
fastText scorers are exercised by the live tagging E2E, not by CI).
"""

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import cast
from uuid import UUID

import psycopg

from backend.rag.application.handoff_validation import validate_handoff
from backend.rag.application.use_cases.classify_topics import ClassifyTopics
from backend.rag.application.use_cases.import_handoff import ImportHandoff
from backend.rag.composition import FIXTURE_CALLER
from backend.rag.domain.catalog import CatalogSort, catalog_filters
from backend.rag.domain.topic_classification import (
    ClassifierIdentity,
    DecisionPolicy,
)
from backend.rag.infra.access.fixture_access import FixtureAccessPolicy
from backend.rag.infra.postgres.article_catalog import PostgresArticleCatalog
from backend.rag.infra.postgres.engine import rag_engine
from backend.rag.infra.postgres.source_versions import PostgresSourceVersions
from backend.rag.infra.postgres.topic_classifications import (
    PostgresTopicClassifications,
)
from backend.shared.contracts.taxonomy import TAXONOMY_VERSION, TOPIC_TAGS
from handoff_support import batch, record

FINANCE = "Ngân hàng điều chỉnh lãi suất huy động.\n\nTỷ giá ổn định trong tuần."
SPORTS = "Đội tuyển thắng trận chung kết.\n\nHuấn luyện viên khen các cầu thủ."
VAGUE = "Một câu chuyện đời thường.\n\nKhông có chủ đề rõ ràng."
KEYWORDS = {"lãi suất": "finance", "trận": "sports", "luật": "law"}


class KeywordScorer:
    """0.9 for tags whose keyword occurs, 0.1 otherwise."""

    def __init__(self) -> None:
        self.calls: int = 0

    def score_many(self, texts: Sequence[str]) -> list[dict[str, float]]:
        self.calls += len(texts)
        out: list[dict[str, float]] = []
        for text in texts:
            hits = {tag for word, tag in KEYWORDS.items() if word in text}
            out.append({tag: 0.9 if tag in hits else 0.1 for tag in TOPIC_TAGS})
        return out


def identity(version: str = "keyword@1") -> ClassifierIdentity:
    return ClassifierIdentity(
        "keyword",
        version,
        "head1000.clean-nfc.v1",
        "thresholds-unit.v1",
        TAXONOMY_VERSION,
    )


def tagger(
    url: str, scorer: KeywordScorer, *, trusted: bool, version: str = "keyword@1"
) -> ClassifyTopics:
    return ClassifyTopics(
        store=PostgresTopicClassifications(rag_engine(url)),
        scorer=scorer,
        identity=identity(version),
        strategy="head1000",
        policy=DecisionPolicy("thresholds-unit.v1", dict.fromkeys(TOPIC_TAGS, 0.5)),
        trusted=frozenset({version}) if trusted else frozenset(),
    )


def import_records(url: str, records: list[dict[str, object]]) -> None:
    _ = ImportHandoff(
        PostgresSourceVersions(rag_engine(url)),
        FixtureAccessPolicy(),
        lambda: datetime(2026, 11, 15, tzinfo=UTC),
    ).execute(validate_handoff(*batch(records)), FIXTURE_CALLER)


def body(text: str) -> dict[str, object]:
    return {"content": text, "word_count": len(text.split())}


def label_rows(url: str) -> list[tuple[str, str, str, str]]:
    with psycopg.connect(url) as connection:
        found = connection.execute(
            """SELECT article_id::text, topic_code, provenance, model_version
            FROM rag_article_labels WHERE provenance = 'classifier'
            ORDER BY 1, 2"""
        ).fetchall()
    return cast("list[tuple[str, str, str, str]]", found)


def topic_ids(url: str, topic: str) -> set[str]:
    page, _ = PostgresArticleCatalog(rag_engine(url)).list_page(
        catalog_filters(topic_ids=(topic,)), CatalogSort.LATEST, None, 50
    )
    return {str(row.card.article_id) for row in page}


def test_untrusted_classifier_stores_scores_but_publishes_no_label(
    retrieval_url: str,
) -> None:
    finance = record(**body(FINANCE))
    import_records(retrieval_url, [finance])

    report = tagger(retrieval_url, KeywordScorer(), trusted=False).execute(100)

    assert (report.scored, report.recorded, report.trusted) == (1, 1, False)
    assert report.labels is None
    assert label_rows(retrieval_url) == []
    with psycopg.connect(retrieval_url) as connection:
        row = connection.execute(
            """SELECT status, topics, scores ->> 'finance', model_version
            FROM rag_topic_classifications"""
        ).fetchone()
    assert row == ("labeled", ["finance"], "0.9", "keyword@1")


def test_trusted_tags_reach_filters_and_abstention_stays_unclassified(
    retrieval_url: str,
) -> None:
    finance, sports, vague = (
        record(**body(FINANCE)),
        record(**body(SPORTS)),
        record(**body(VAGUE)),
    )
    import_records(retrieval_url, [finance, sports, vague])
    scorer = KeywordScorer()

    first = tagger(retrieval_url, scorer, trusted=True).execute(100)
    again = tagger(retrieval_url, scorer, trusted=True).execute(100)

    assert (first.labeled, first.abstained) == (2, 1)
    assert first.labels is not None
    assert first.labels.inserted == 2
    assert (again.scored, again.recorded) == (0, 0)
    assert scorer.calls == 3  # a stored classification is never redone
    assert topic_ids(retrieval_url, "finance") == {str(finance["article_id"])}
    assert topic_ids(retrieval_url, "sports") == {str(sports["article_id"])}
    assert topic_ids(retrieval_url, "other") == set()  # abstain is not "other"
    catalog = PostgresArticleCatalog(rag_engine(retrieval_url))
    detail = catalog.article(UUID(str(finance["article_id"])))
    (label,) = detail.labels
    assert (label.provenance, label.match_method) == ("classifier", "topic_classifier")
    assert (label.model_version, label.confidence) == ("keyword@1", 0.9)
    assert catalog.article(UUID(str(vague["article_id"]))).card.topics == ()
    facets = catalog.facets(catalog_filters())
    assert facets.topics_unclassified >= 1
    assert {"finance", "sports"} <= {item.facet_id for item in facets.topics}


def test_updated_article_is_classified_again_and_old_labels_leave(
    retrieval_url: str,
) -> None:
    original = record(updated_at_source="2026-10-20T08:00:00Z", **body(FINANCE))
    import_records(retrieval_url, [original])
    scorer = KeywordScorer()
    _ = tagger(retrieval_url, scorer, trusted=True).execute(100)
    changed = record(
        article_id=original["article_id"],
        canonical_url=original["canonical_url"],
        updated_at_source="2026-10-21T08:00:00Z",
        fetched_at="2026-10-21T08:05:00Z",
        **body("Quốc hội thông qua luật mới.\n\nLuật có hiệu lực năm sau."),
    )
    import_records(retrieval_url, [changed])

    report = tagger(retrieval_url, scorer, trusted=True).execute(100)

    assert report.scored == 1
    assert topic_ids(retrieval_url, "finance") == set()
    assert topic_ids(retrieval_url, "law") == {str(original["article_id"])}


def test_trusting_another_version_replaces_the_previous_labels(
    retrieval_url: str,
) -> None:
    finance = record(**body(FINANCE))
    import_records(retrieval_url, [finance])
    _ = tagger(retrieval_url, KeywordScorer(), trusted=True).execute(100)

    report = tagger(
        retrieval_url, KeywordScorer(), trusted=True, version="keyword@2"
    ).execute(100)

    assert report.labels is not None
    assert (report.labels.removed, report.labels.inserted) == (1, 1)
    assert {row[3] for row in label_rows(retrieval_url)} == {"keyword@2"}
