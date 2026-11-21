"""Review decisions must survive multiple qrels and reach the benchmark input."""

# The benchmark is a standalone script loaded dynamically for these tests.
# pyright: reportAny=false, reportUnusedCallResult=false

import csv
import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[4] / "scripts/rag/retrieval_bench.py"
SPEC = importlib.util.spec_from_file_location("retrieval_bench_review_test", SCRIPT)
assert SPEC is not None
assert SPEC.loader is not None
bench = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bench)


def _question_set() -> list[dict[str, object]]:
    return [
        {
            "qid": "multi",
            "split": "test",
            "question": "Old question?",
            "answerable": True,
            "gold": [
                {
                    "article_id": "article-a",
                    "content_hash": "hash-a",
                    "grade": 2,
                    "spans": [{"start": 0, "end": 5}],
                },
                {
                    "article_id": "article-b",
                    "content_hash": "hash-b",
                    "grade": 1,
                    "spans": [{"start": 0, "end": 4}],
                },
            ],
        },
        {
            "qid": "no-answer",
            "split": "test",
            "question": "No answer?",
            "answerable": False,
            "gold": [],
        },
    ]


def _row(qid: str, article: str, decision: str, **edits: str) -> dict[str, str]:
    return {
        "qid": qid,
        "split": "test",
        "article_id": article,
        "decision": decision,
        "reviewer": "human-1",
        "edited_question": edits.get("question", ""),
        "edited_quote": edits.get("quote", ""),
        "edited_grade": edits.get("grade", ""),
        "notes": "",
    }


def test_multiple_qrels_use_each_row_even_when_reordered() -> None:
    rows = [
        _row("multi", "article-b", "reject"),
        _row("no-answer", "", "accept"),
        _row(
            "multi",
            "article-a",
            "edit",
            question="New question?",
            quote="revised",
            grade="1",
        ),
    ]
    reviewed = bench._reviewed_questions(  # noqa: SLF001
        _question_set(), rows, {"article-a": ("alpha revised beta", "hash-a")}
    )
    assert [q["qid"] for q in reviewed] == ["multi", "no-answer"]
    assert reviewed[0]["question"] == "New question?"
    assert reviewed[0]["gold"] == [
        {
            "article_id": "article-a",
            "content_hash": "hash-a",
            "grade": 1,
            "spans": [{"start": 6, "end": 13}],
        }
    ]
    assert reviewed[1]["gold"] == []


def test_reviewed_file_is_used_and_tied_to_source_lock(tmp_path: Path) -> None:
    body = {"label_status": "machine candidate", "questions": _question_set()}
    source = json.dumps(body).encode()
    (tmp_path / "questions.json").write_bytes(source)
    (tmp_path / "split-lock.json").write_text(
        json.dumps({"questions_sha256": bench.sha(source)}), encoding="utf-8"
    )
    rows = [
        _row("multi", "article-b", "reject"),
        _row("multi", "article-a", "accept"),
        _row("no-answer", "", "accept"),
    ]
    with (tmp_path / "review-sheet-v1.csv").open(
        "w", encoding="utf-8", newline=""
    ) as out:
        writer = csv.DictWriter(out, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)

    bench.apply_review(tmp_path, "v1")
    reviewed, digest = bench._load_question_set(tmp_path, "v1")  # noqa: SLF001
    assert len(reviewed["questions"]) == 2
    assert len(reviewed["questions"][0]["gold"]) == 1
    assert digest == bench.sha((tmp_path / "questions-reviewed-v1.json").read_bytes())
    assert bench._load_question_set(tmp_path, None)[0]["label_status"] == (  # noqa: SLF001
        "machine candidate"
    )

    (tmp_path / "questions.json").write_bytes(source + b"\n")
    with pytest.raises(SystemExit, match="changed after the lock"):
        bench._load_question_set(tmp_path, "v1")  # noqa: SLF001


def test_incomplete_test_qrel_still_blocks_review(tmp_path: Path) -> None:
    body = {"questions": _question_set()}
    source = json.dumps(body).encode()
    (tmp_path / "questions.json").write_bytes(source)
    (tmp_path / "split-lock.json").write_text(
        json.dumps({"questions_sha256": bench.sha(source)}), encoding="utf-8"
    )
    rows = [
        _row("multi", "article-a", "accept"),
        _row("multi", "article-b", ""),
        _row("no-answer", "", "accept"),
    ]
    with (tmp_path / "review-sheet-v1.csv").open(
        "w", encoding="utf-8", newline=""
    ) as out:
        writer = csv.DictWriter(out, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
    with pytest.raises(SystemExit, match="1 test rows undecided"):
        bench.apply_review(tmp_path, "v1")
