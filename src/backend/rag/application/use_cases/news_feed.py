"""Resolve broad news requests against publication time in the catalog."""

from datetime import UTC, datetime
from typing import Final
from zoneinfo import ZoneInfo

from backend.rag.application.ports.catalog import ArticleCatalogStore
from backend.rag.domain.catalog import CatalogRow, CatalogSort, catalog_filters
from backend.rag.domain.conversation import RunCompletion, RunOutcome
from backend.rag.domain.query_intent import NewsFeedWindow

_LIMIT: Final = 5
_NEWS_ZONE: Final = ZoneInfo("Asia/Ho_Chi_Minh")


def news_day(value: datetime) -> str:
    """Format a date in the catalog's Vietnamese news timezone."""
    return value.astimezone(_NEWS_ZONE).strftime("%d/%m/%Y")


def news_day_start(value: datetime) -> datetime:
    """Return local midnight as a UTC timestamp for storage filters."""
    local = value.astimezone(_NEWS_ZONE)
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)


def _article_line(row: CatalogRow) -> str:
    article = row.card
    date = (
        "" if article.published_at is None else f" · {news_day(article.published_at)}"
    )
    return f"{article.title} · {article.source.name}{date}"


def _empty_message(
    catalog: ArticleCatalogStore, window: NewsFeedWindow, now: datetime
) -> str:
    if window is NewsFeedWindow.LATEST:
        return "Kho tin hiện chưa có bài xác định được ngày đăng."
    newest, _ = catalog.list_page(
        catalog_filters(published_before=now), CatalogSort.LATEST, None, 1
    )
    latest_date = newest[0].card.published_at if newest else None
    missing = f"Kho tin hiện chưa có bài đăng hôm nay ({news_day(now)})."
    if latest_date is None:
        return missing
    return f"{missing} Bài mới nhất trong kho đăng ngày {news_day(latest_date)}."


def build_news_feed(
    catalog: ArticleCatalogStore,
    window: NewsFeedWindow,
    now: datetime,
    effective_scope: dict[str, object],
) -> RunCompletion:
    """Read current articles by date and render only catalog facts."""
    since = news_day_start(now) if window is NewsFeedWindow.TODAY else None
    rows, as_of = catalog.list_page(
        catalog_filters(published_after=since, published_before=now),
        CatalogSort.LATEST,
        None,
        _LIMIT,
    )
    if rows:
        introduction = (
            f"Tin đăng hôm nay ({news_day(now)}) trong kho EventLens."
            if window is NewsFeedWindow.TODAY
            else "Những bài mới nhất trong kho EventLens, theo ngày đăng."
        )
    else:
        introduction = _empty_message(catalog, window, now)
    lines = [_article_line(row) for row in rows]
    return RunCompletion(
        outcome=RunOutcome.ANSWERED,
        abstention_reason=None,
        answer={
            "answer": introduction,
            "claims": [
                {
                    "claim_id": str(row.card.article_id),
                    "text": line,
                    "temporal_claim": None,
                }
                for row, line in zip(rows, lines, strict=True)
            ],
            "uncertainties": [],
            "retrieved_at": as_of.isoformat(),
            "model_version": "catalog-news-feed.v1",
            "mode": "news_feed",
            "retrieval_mode": "publication_date",
            "audit": {"news_window": window.value},
        },
        assistant_text="\n".join([introduction, *lines]),
        citations=(),
        effective_scope=effective_scope,
        as_of=as_of,
        source_versions={
            str(row.card.article_id): row.card.article_version_id for row in rows
        },
        usage={"model_calls": 0, "embedding_calls": 0},
        retrieval_query="",
        history_message_ids=(),
    )
