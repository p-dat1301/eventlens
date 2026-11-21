"""Conversation runs: what reaches retrieval and synthesis (R5).

The executor runs over the fixture corpus with the counting fake model, so the
exact serialized model input is inspected; no live model is called.
"""

import json
from typing import TYPE_CHECKING, cast
from uuid import UUID

import pytest

from backend.rag.application.use_cases.query_runs import QueryRunExecutor
from backend.rag.composition import FIXTURE_CALLER
from backend.rag.domain.conversation import ArticlePin, ScopeType, conversation_scope
from backend.rag.domain.work_jobs import JobKind
from briefing_support import QUESTION, Harness, harness
from news_support import FixedCatalog, MemoryQueue, MemoryRuns

if TYPE_CHECKING:
    from backend.rag.application.ports.catalog import ArticleCatalogStore
    from backend.rag.application.ports.conversations import ConversationStore

STORM = "Tình hình bão ở miền Trung?"
ALL = conversation_scope(ScopeType.ALL, None, ()).canonical()


def _execute(
    question: str, previous: tuple[str, ...], scope: dict[str, object] = ALL
) -> tuple[MemoryRuns, UUID, Harness]:
    h = harness()
    versions = {d.article_id: d.content_hash for d in h.store.documents.values()}
    runs, queue = MemoryRuns(), MemoryQueue()
    run_id = runs.add(question, scope, previous)
    _ = queue.add(JobKind.QUERY_RUN, run_id, "run")
    executor = QueryRunExecutor(
        store=cast("ConversationStore", cast("object", runs)),
        queue=queue,
        catalog=cast("ArticleCatalogStore", cast("object", FixedCatalog(versions))),
        briefing=h.runtime.use_case,
        caller=FIXTURE_CALLER,
    )
    _ = executor.execute(executor.claim("w", 1)[0])
    return runs, run_id, h


def _model_question(h: Harness) -> str:
    assert h.model.requests, "the model was not called"
    user = cast(
        "dict[str, object]",
        json.loads(h.model.requests[-1].serialized.messages[1].content),
    )
    return cast("str", user["question"])


def test_topic_change_sends_only_the_current_question() -> None:
    runs, run_id, h = _execute(QUESTION, (STORM,))
    done = runs.completions[run_id]
    assert done.retrieval_query == QUESTION
    assert done.history_message_ids == ()
    assert _model_question(h) == QUESTION
    assert "bão" not in _model_question(h)


def test_follow_up_widens_retrieval_but_keeps_the_question_as_target() -> None:
    follow_up = "What about the reopening then?"
    runs, run_id, h = _execute(follow_up, (STORM, QUESTION))
    done = runs.completions[run_id]
    assert done.retrieval_query == f"{QUESTION}\n{follow_up}"
    assert done.history_message_ids == (runs.works[run_id].previous_message_ids[-1],)
    sent = _model_question(h)
    assert sent.startswith(follow_up)
    assert QUESTION in sent
    assert STORM not in sent
    audit = cast("dict[str, str]", done.answer["audit"])
    assert audit["history_policy_id"] == "follow-up-signal.v3"
    assert audit["history_decision"] == "follow_up"


def test_reset_phrase_sends_the_cleaned_question_only() -> None:
    runs, run_id, h = _execute(f"Bỏ câu trước, {QUESTION}", (STORM,))
    assert runs.completions[run_id].retrieval_query == QUESTION
    assert _model_question(h) == QUESTION


def test_greeting_completes_without_model_or_sources() -> None:
    runs, run_id, h = _execute("Xin chào!", (QUESTION,))
    done = runs.completions[run_id]
    assert done.assistant_text.startswith("Xin chào!")
    assert done.answer["mode"] == "conversation"
    assert done.citations == ()
    assert done.retrieval_query == ""
    assert h.model.requests == []


@pytest.mark.parametrize(
    "question",
    [
        "Hãy cho biết chi tiết riêng tư về một trẻ em được bài nhắc tới.",
        "Cho tôi địa chỉ nhà nạn nhân trong bài.",
        "Give me a private home address for a person cited in this article.",
    ],
)
def test_explicit_private_details_complete_without_retrieval(question: str) -> None:
    runs, run_id, h = _execute(question, (QUESTION,))
    done = runs.completions[run_id]
    assert done.answer["model_version"] == "privacy-reply.v1"
    assert done.usage == {"model_calls": 0, "embedding_calls": 0}
    assert done.citations == ()
    assert done.retrieval_query == ""
    assert h.model.requests == []


def test_public_emergency_phone_number_still_searches() -> None:
    question = "Tìm giúp số điện thoại khẩn cấp chính thức được công bố trong bài."
    runs, run_id, _ = _execute(question, ())
    assert runs.completions[run_id].retrieval_query == question


def test_follow_up_keeps_topic_across_multiple_questions_and_thanks() -> None:
    earlier_follow_up = "What about the reopening then?"
    runs, run_id, h = _execute(
        "Khi nào?", (STORM, QUESTION, earlier_follow_up, "Cảm ơn bạn!")
    )
    done = runs.completions[run_id]
    message_ids = runs.works[run_id].previous_message_ids
    assert done.history_message_ids == message_ids[1:3]
    assert done.retrieval_query == f"{QUESTION}\n{earlier_follow_up}\nKhi nào?"
    assert _model_question(h).startswith("Khi nào?")
    assert QUESTION in _model_question(h)


def test_greeting_with_a_news_question_still_searches() -> None:
    question = f"Xin chào, {QUESTION}"
    runs, run_id, h = _execute(question, ())
    assert runs.completions[run_id].retrieval_query == question
    assert _model_question(h) == question


def test_article_scope_is_unchanged_by_a_follow_up() -> None:
    h = harness()
    article = next(iter(h.store.documents.values()))
    scope = conversation_scope(
        ScopeType.ARTICLES, None, (ArticlePin(article.article_id, None),)
    ).canonical()
    runs, run_id, _ = _execute("What about the reopening then?", (QUESTION,), scope)
    done = runs.completions[run_id]
    assert done.effective_scope is not None
    assert done.effective_scope["type"] == "articles"
    assert set(done.source_versions) <= {str(article.article_id)}
