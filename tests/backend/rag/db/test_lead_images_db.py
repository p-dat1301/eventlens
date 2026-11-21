"""Handoff v2 lead images on real PostgreSQL: bound per upstream version.

v2 JSONL -> validation -> provenance + ``rag_source_version_images`` -> catalog
card/detail. The image follows the upstream ``article_version_id`` of the
current revision, so a new revision never shows an older version's image.
"""

from datetime import UTC, datetime
from typing import cast
from uuid import UUID

import psycopg
import pytest

from backend.rag.application.handoff_validation import validate_handoff
from backend.rag.application.ports.source_versions import ProvenanceConflictError
from backend.rag.application.use_cases.import_handoff import (
    HandoffExclusionError,
    ImportHandoff,
)
from backend.rag.composition import FIXTURE_CALLER
from backend.rag.domain.catalog import CatalogSort, catalog_filters
from backend.rag.infra.access.fixture_access import FixtureAccessPolicy
from backend.rag.infra.postgres.article_catalog import PostgresArticleCatalog
from backend.rag.infra.postgres.engine import rag_engine
from backend.rag.infra.postgres.source_versions import PostgresSourceVersions
from handoff_support import batch, batch_v2, record, record_v2

NEWER = (
    "Tuyến phà Riverside hoạt động lại bình thường từ sáng nay.\n\nLịch mới áp dụng."
)


def importer(url: str) -> ImportHandoff:
    return ImportHandoff(
        PostgresSourceVersions(rag_engine(url)),
        FixtureAccessPolicy(),
        lambda: datetime(2026, 11, 15, tzinfo=UTC),
    )


def image_rows(url: str) -> int:
    with psycopg.connect(url) as connection:
        row = connection.execute(
            "SELECT count(*) FROM rag_source_version_images"
        ).fetchone()
    return cast("tuple[int]", row)[0]


def card_image(url: str, article_id: str) -> str | None:
    return (
        PostgresArticleCatalog(rag_engine(url))
        .article(UUID(article_id))
        .card.lead_image_url
    )


def test_v2_import_exposes_images_and_repeat_adds_nothing(retrieval_url: str) -> None:
    with_image, without = record_v2(), record_v2(lead_image_url=None)
    report = validate_handoff(*batch_v2([with_image, without]))

    first = importer(retrieval_url).execute(report, FIXTURE_CALLER)
    second = importer(retrieval_url).execute(report, FIXTURE_CALLER)

    assert (first.images_declared, first.images_inserted) == (1, 1)
    assert (second.images_declared, second.images_inserted) == (1, 0)
    assert image_rows(retrieval_url) == 1
    assert (
        card_image(retrieval_url, str(with_image["article_id"]))
        == (with_image["lead_image_url"])
    )
    assert card_image(retrieval_url, str(without["article_id"])) is None
    page = PostgresArticleCatalog(rag_engine(retrieval_url)).list_page(
        catalog_filters(), CatalogSort.LATEST, None, 10
    )
    listed = {str(row.card.article_id): row.card.lead_image_url for row in page[0]}
    assert listed[str(with_image["article_id"])] == with_image["lead_image_url"]


def test_v2_adds_the_image_of_a_version_first_imported_by_v1(
    retrieval_url: str,
) -> None:
    item = record()
    _ = importer(retrieval_url).execute(
        validate_handoff(*batch([item])), FIXTURE_CALLER
    )
    assert card_image(retrieval_url, str(item["article_id"])) is None

    upgraded = {**item, "lead_image_url": "https://cdn.example.vn/v1-later.jpg"}
    receipt = importer(retrieval_url).execute(
        validate_handoff(*batch_v2([upgraded])), FIXTURE_CALLER
    )
    again = importer(retrieval_url).execute(
        validate_handoff(*batch([item])), FIXTURE_CALLER
    )

    assert (receipt.provenance_inserted, receipt.images_inserted) == (0, 1)
    assert again.images_inserted == 0
    assert card_image(retrieval_url, str(item["article_id"])) == (
        "https://cdn.example.vn/v1-later.jpg"
    )


def test_new_revision_never_shows_the_previous_versions_image(
    retrieval_url: str,
) -> None:
    old = record_v2(updated_at_source="2026-10-20T08:00:00Z")
    _ = importer(retrieval_url).execute(
        validate_handoff(*batch_v2([old])), FIXTURE_CALLER
    )
    newer = record_v2(
        article_id=old["article_id"],
        canonical_url=old["canonical_url"],
        content=NEWER,
        word_count=len(NEWER.split()),
        updated_at_source="2026-10-21T08:00:00Z",
        fetched_at="2026-10-21T08:05:00Z",
        lead_image_url=None,
    )

    receipt = importer(retrieval_url).execute(
        validate_handoff(*batch_v2([newer])), FIXTURE_CALLER
    )

    assert (receipt.revisions_inserted, receipt.current) == (1, 1)
    assert image_rows(retrieval_url) == 1  # the old version keeps its own image
    assert card_image(retrieval_url, str(old["article_id"])) is None


def test_other_image_for_the_same_version_rolls_back_the_batch(
    retrieval_url: str,
) -> None:
    item = record_v2()
    _ = importer(retrieval_url).execute(
        validate_handoff(*batch_v2([item])), FIXTURE_CALLER
    )
    changed = {**item, "lead_image_url": "https://cdn.example.vn/khac.jpg"}
    fresh = record_v2()

    with pytest.raises(ProvenanceConflictError):
        _ = importer(retrieval_url).execute(
            validate_handoff(*batch_v2([fresh, changed])), FIXTURE_CALLER
        )

    assert image_rows(retrieval_url) == 1
    assert card_image(retrieval_url, str(item["article_id"])) == item["lead_image_url"]


def test_batch_repeating_an_excluded_exports_article_is_refused(
    retrieval_url: str,
) -> None:
    earlier = record()
    _ = importer(retrieval_url).execute(
        validate_handoff(*batch([earlier], export_id="earlier-batch")), FIXTURE_CALLER
    )
    repeated = record_v2(
        article_id=earlier["article_id"], canonical_url=earlier["canonical_url"]
    )

    with pytest.raises(HandoffExclusionError):
        _ = importer(retrieval_url).execute(
            validate_handoff(*batch_v2([repeated, record_v2()])), FIXTURE_CALLER
        )

    assert image_rows(retrieval_url) == 0
