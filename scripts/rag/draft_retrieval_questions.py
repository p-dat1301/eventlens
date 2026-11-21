"""Draft candidate retrieval questions for a handoff corpus with gpt-4o.

  draft_retrieval_questions.py ARTICLES.jsonl OUT.jsonl [N_ARTICLES] [N_NO_ANSWER]

Every output line is a ``machine_candidate`` in the search-bench candidate
format (``candidate_id``, ``question``, ``category``, ``answerable``,
``gold[].quotes``). Nothing here is a label: a human must review each line
before it may be called gold. Articles are sampled deterministically per
source domain; the quote must be copied verbatim (checked later against the
NFC text, ambiguous or missing quotes are dropped). No-answer questions are
written from titles only and may still be answered somewhere in the corpus,
which the reviewer has to check.

The key is read from ``EVENTLENS_OPENAI_API_KEY_FILE`` and never printed.
Output: candidate lines only (no article text besides the short quote).
"""

# ruff: noqa: T201, D103, INP001, S310, PLR2004

import hashlib
import json
import os
import sys
import urllib.request
from collections import defaultdict
from pathlib import Path
from typing import cast

from backend.rag.infra.secrets import read_api_key_file

Json = dict[str, object]
URL = "https://api.openai.com/v1/chat/completions"
MODEL = "gpt-4o"
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["question", "category", "quote", "reference_answer"],
    "properties": {
        "question": {"type": "string"},
        "category": {
            "type": "string",
            "enum": ["proper_noun", "datetime", "paraphrase"],
        },
        "quote": {"type": "string"},
        "reference_answer": {"type": "string"},
    },
}
NO_ANSWER_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["questions"],
    "properties": {"questions": {"type": "array", "items": {"type": "string"}}},
}
ANSWERABLE = (
    "Bạn soạn câu hỏi kiểm thử cho hệ thống tìm kiếm tin tức tiếng Việt. Từ MỘT bài "
    "báo, viết một câu hỏi cụ thể mà người đọc thật có thể hỏi, trả lời được bằng một "
    "đoạn trong bài. category: proper_noun nếu hỏi về tên riêng/tổ chức/địa danh; "
    "datetime nếu hỏi về thời điểm/ngày; paraphrase nếu câu hỏi diễn đạt lại ý mà "
    "không lặp nguyên văn từ khóa của bài. quote: chép NGUYÊN VĂN một đoạn liên tục "
    "trong bài (1-2 câu, tối đa 300 ký tự) chứa câu trả lời; không sửa chữ, dấu câu. "
    "Câu hỏi không nhắc tên báo và không chép nguyên tiêu đề. Chỉ trả JSON."
)
NO_ANSWER = (
    "Bạn soạn câu hỏi KHÔNG CÓ ĐÁP ÁN cho kiểm thử tìm kiếm tin tức tiếng Việt. Dựa "
    "trên các tiêu đề cho trước, viết câu hỏi cùng chủ đề nghe hợp lý nhưng hỏi một "
    "chi tiết mà các bài như vậy gần như chắc chắn không nêu (số liệu tương lai, sự "
    "kiện ở nơi khác, người không liên quan). Mỗi câu một dòng trong mảng questions."
)


def post(
    key: str, system: str, user: str, schema: dict[str, object], max_tokens: int
) -> Json:
    body = {
        "model": MODEL,
        "temperature": 0,
        "max_tokens": max_tokens,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "draft", "strict": True, "schema": schema},
        },
    }
    request = urllib.request.Request(
        URL,
        data=json.dumps(body, ensure_ascii=False).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        payload = cast("Json", json.loads(response.read()))
    message = cast("list[Json]", payload["choices"])[0]["message"]
    usage = cast("Json", payload.get("usage") or {})
    return {
        "content": json.loads(cast("Json", message)["content"]),
        "prompt_tokens": usage.get("prompt_tokens", 0),
        "completion_tokens": usage.get("completion_tokens", 0),
        "model": payload.get("model"),
    }


def sample(records: list[Json], count: int) -> list[Json]:
    """Round-robin over source domains, each ordered by sha256(article_id)."""
    by_source: defaultdict[str, list[Json]] = defaultdict(list)
    for record in sorted(
        records, key=lambda r: hashlib.sha256(str(r["article_id"]).encode()).hexdigest()
    ):
        by_source[str(record["source_domain"])].append(record)
    picked: list[Json] = []
    while len(picked) < count and any(by_source.values()):
        for source in sorted(by_source):
            if by_source[source] and len(picked) < count:
                picked.append(by_source[source].pop(0))
    return picked


def main() -> None:
    source, out = Path(sys.argv[1]), Path(sys.argv[2])
    n_articles = int(sys.argv[3]) if len(sys.argv) > 3 else 45
    n_none = int(sys.argv[4]) if len(sys.argv) > 4 else 10
    key = read_api_key_file(Path(os.environ["EVENTLENS_OPENAI_API_KEY_FILE"])).value
    records = [
        cast("Json", json.loads(x)) for x in source.read_text("utf-8").splitlines() if x
    ]
    prefix = source.parent.name
    lines: list[Json] = []
    tokens_in = tokens_out = calls = 0
    models: set[str] = set()
    for record in sample(records, n_articles):
        text = f"Tiêu đề: {record['title']}\n\n{str(record['content'])[:4000]}"
        result = post(key, ANSWERABLE, text, SCHEMA, 400)
        calls += 1
        tokens_in += cast("int", result["prompt_tokens"])
        tokens_out += cast("int", result["completion_tokens"])
        models.add(str(result["model"]))
        draft = cast("Json", result["content"])
        lines.append(
            {
                "candidate_id": f"{prefix}-q-{len(lines) + 1:03d}",
                "question": draft["question"],
                "category": draft["category"],
                "answerable": True,
                "gold": [
                    {
                        "article_id": record["article_id"],
                        "grade": 2,
                        "quotes": [draft["quote"]],
                    }
                ],
                "reference_answer": draft["reference_answer"],
                "drafted_by": MODEL,
            }
        )
    titles = "\n".join(str(r["title"]) for r in sample(records, 20)[:20])
    result = post(
        key,
        NO_ANSWER,
        f"Viết {n_none} câu hỏi. Tiêu đề:\n{titles}",
        NO_ANSWER_SCHEMA,
        800,
    )
    calls += 1
    tokens_in += cast("int", result["prompt_tokens"])
    tokens_out += cast("int", result["completion_tokens"])
    for question in cast("list[str]", cast("Json", result["content"])["questions"])[
        :n_none
    ]:
        lines.append(
            {
                "candidate_id": f"{prefix}-n-{len(lines) + 1:03d}",
                "question": question,
                "category": "no_answer",
                "answerable": False,
                "gold": [],
                "reference_answer": None,
                "drafted_by": MODEL,
            }
        )
    with out.open("x", encoding="utf-8") as handle:
        handle.write("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in lines))
    cost = tokens_in * 2500 + tokens_out * 10000
    print(
        json.dumps(
            {
                "candidates": len(lines),
                "calls": calls,
                "models": sorted(models),
                "prompt_tokens": tokens_in,
                "completion_tokens": tokens_out,
                "cost_nano_usd": cost,
            }
        )
    )


if __name__ == "__main__":
    main()
