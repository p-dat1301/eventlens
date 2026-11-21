"""Follow-up contextualization policy (R5, docs/review-repo-20261104.md).

Policy ``follow-up-signal.v3``: a question is standalone unless it carries an
explicit continuation signal ("còn …", "… thì sao", "vụ này", …); a reset
phrase ("Bỏ câu trước, …") drops history. Earlier questions can widen
retrieval, with the current question as the answer target.
"""

import json
from typing import cast

import pytest

from backend.rag.domain.conversation import (
    HISTORY_POLICY_ID,
    MAX_QUESTION_CHARS,
    contextualize,
    retrieval_query,
)

STORM = "Tình hình bão ở miền Trung?"


def test_topic_change_does_not_inherit_the_previous_question() -> None:
    assert retrieval_query("Giá vàng hôm nay?", (STORM,)) == "Giá vàng hôm nay?"


@pytest.mark.parametrize(
    "question",
    [
        "Thời tiết Đà Nẵng?",
        "Giá xăng tuần này tăng hay giảm?",
        "Ai thắng trận chung kết bóng đá nữ SEA Games năm nay và tỉ số bao nhiêu?",
        (
            "Những bài viết nào nói về dự án đường sắt tốc độ cao Bắc - Nam và "
            "tiến độ giải phóng mặt bằng ở các tỉnh miền Trung trong tháng này?"
        ),
    ],
    ids=["short", "short-2", "medium", "long"],
)
def test_standalone_questions_are_retrieved_alone(question: str) -> None:
    context = contextualize(question, (STORM,))
    assert context.decision == "standalone"
    assert context.retrieval_query == question
    assert context.history == ()


@pytest.mark.parametrize(
    "question",
    [
        "Còn ở Hà Nội thì sao?",
        "còn hướng ngược lại?",
        "Thế còn thiệt hại về người?",
        "Ở Quảng Ngãi thì sao?",
        "Vụ này đã có ai bị xử lý chưa?",
        "Chi tiết hơn về điều đó?",
    ],
)
def test_explicit_follow_up_uses_the_previous_question(question: str) -> None:
    context = contextualize(question, ("Giá vàng hôm nay?", STORM))
    assert context.decision == "follow_up"
    assert context.history == (STORM,)
    assert context.retrieval_query == f"{STORM}\n{question}"
    assert context.question == question


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("Bỏ câu trước, giá xăng hôm nay thế nào?", "giá xăng hôm nay thế nào?"),
        ("bỏ qua câu trước: còn giá vàng?", "còn giá vàng?"),
        ("Câu hỏi mới: còn ở Hà Nội thì sao?", "còn ở Hà Nội thì sao?"),
    ],
)
def test_reset_phrase_drops_history_even_with_follow_up_words(
    question: str, expected: str
) -> None:
    context = contextualize(question, (STORM,))
    assert context.decision == "reset"
    assert context.history == ()
    assert context.retrieval_query == expected
    assert context.question == expected
    assert "bão" not in context.retrieval_query


def test_empty_history_is_always_standalone() -> None:
    context = contextualize("Còn ở Hà Nội thì sao?", ())
    assert context.decision == "standalone"
    assert context.retrieval_query == "Còn ở Hà Nội thì sao?"


def test_long_history_stays_within_the_query_budget() -> None:
    previous = "Bão " + "rất " * 600 + "lớn?"
    assert len(previous) > MAX_QUESTION_CHARS
    question = "Còn " + "ở " * 900 + "Huế thì sao?"
    context = contextualize(question, (previous,))
    assert context.decision == "follow_up"
    assert len(context.retrieval_query) <= MAX_QUESTION_CHARS
    assert context.retrieval_query.endswith(question)
    assert len(context.synthesis_question) <= MAX_QUESTION_CHARS * 2


def test_synthesis_question_keeps_the_current_question_as_the_target() -> None:
    context = contextualize("Còn ở Hà Nội thì sao?", (STORM,))
    target = context.synthesis_question
    assert target.startswith("Còn ở Hà Nội thì sao?")
    assert STORM in target
    assert "Ngữ cảnh" in target
    standalone = contextualize("Giá vàng hôm nay?", (STORM,))
    assert standalone.synthesis_question == "Giá vàng hôm nay?"


def test_policy_is_versioned() -> None:
    assert HISTORY_POLICY_ID == "follow-up-signal.v3"


def test_recent_follow_ups_keep_the_topic_anchor_at_the_history_limit() -> None:
    previous = (STORM, "Ở đâu?", "Khi nào?", "Bao nhiêu?", "Cảm ơn!", "Vì sao?")
    context = contextualize("Ai vậy?", previous)
    assert context.history == (STORM, "Bao nhiêu?", "Vì sao?")
    assert context.history_indexes == (0, 3, 5)


def test_follow_up_after_reset_does_not_recover_the_old_topic() -> None:
    context = contextualize("Khi nào?", (STORM, "Bỏ câu trước", "Xin chào!"))
    assert context.history == ()
    assert context.retrieval_query == "Khi nào?"


def test_no_answer_text_can_reach_the_query() -> None:
    """Only questions are accepted: the signature has no answer channel."""
    context = contextualize("Còn ở Hà Nội thì sao?", (STORM,))
    payload = cast("dict[str, object]", json.loads(json.dumps(context.audit())))
    assert set(payload) == {"policy_id", "decision", "history_questions"}
