"""PostgreSQL lexical vs semantic vs hybrid on one corpus, chunking and question set.

  retrieval_bench.py lock   DB_URL V1_QUESTIONS V2_CANDIDATES OUT_DIR
  retrieval_bench.py run    DB_URL OUT_DIR SPLIT [PROFILE ...] [--reviewed VERSION]
  retrieval_bench.py sheet  DB_URL OUT_DIR          (human review sheet)
  retrieval_bench.py apply-review OUT_DIR VERSION [DB_URL]
      (after every test row is decided; DB_URL required for edited quotes)

``lock`` resolves the gpt-4o v2 candidates against the current NFC revisions
(missing/ambiguous quotes are dropped and counted), merges them with the v1
candidate set, assigns v2 dev/test deterministically (seed
``retrieval-bench-v1v2``, 40 % dev per category; v1 keeps its own splits,
``holdout`` stays out) and writes ``questions.json`` plus ``split-lock.json``
(sha256 of the file and of the sorted test IDs). It refuses to overwrite.

``run`` verifies the lock, then retrieves every question of SPLIT through the
production ``RetrieveEvidence`` (live text-embedding-3-small identity for the
vector branch) with three switches: lexical only, semantic only, hybrid; for
``dev`` it also tries each hybrid tuning PROFILE (dev selects; test only
reports the profile chosen on dev, passed explicitly). Metrics per mode:
Recall@5/10 (graded articles), MRR (first grade-2 article) and nDCG@10 on the
fused article ranking (depth 10, before the context budget), gold-span
coverage in the evidence actually delivered after the budget, no-answer
behaviour, latency
p50/p95, query-embedding requests/tokens/cost and peak RSS.

All labels are machine candidates until a reviewer accepts them; the report
says so on every table.
"""

# ruff: noqa: T201, D103, INP001, PLR2004, C901, PLR0915, PLR0912, TRY003, EM101, EM102

import csv
import hashlib
import io
import json
import math
import os
import resource
import sys
import time
from collections import Counter
from pathlib import Path
from statistics import mean, median
from typing import cast
from uuid import UUID

from backend.rag.application.retrieval_profiles import bundled_tuning
from backend.rag.application.use_cases.retrieve import RetrievalOptions
from backend.rag.composition import FIXTURE_CALLER, compose_briefing
from backend.rag.domain.query import BriefingQuery
from backend.rag.evaluation.search_bench.candidates import (
    Revision,
    assign_splits,
    question_from_candidate,
)
from backend.rag.infra.postgres.engine import rag_engine
from backend.rag.infra.postgres.eval_database import require_eval_database
from backend.rag.infra.repositories.postgres_source_references import (
    PostgresSourceReferences,
)
from backend.rag.infra.retrieval.postgres_retrieval import PostgresRetrievalStore
from backend.rag.live import activate_live

Json = dict[str, object]
SEED = "retrieval-bench-v1v2"
MODES = {
    "lexical": RetrievalOptions(vector_enabled=False, rerank_enabled=False),
    "semantic": RetrievalOptions(lexical_enabled=False, rerank_enabled=False),
    "hybrid": RetrievalOptions(rerank_enabled=False),
}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def corpus(db: str) -> dict[UUID, Revision]:
    import psycopg  # noqa: PLC0415

    with psycopg.connect(db) as connection:
        rows = connection.execute(
            """SELECT d.article_id, d.normalized_content, cur.content_hash,
                      d.document_json->>'source_domain', d.source_published_at
            FROM rag_article_current cur JOIN rag_article_documents d
              ON d.article_id = cur.article_id AND d.content_hash = cur.content_hash
            WHERE cur.tombstoned_at IS NULL"""
        ).fetchall()
    return {UUID(str(r[0])): Revision(r[1], r[2], r[3], r[4]) for r in rows}


def lock(db: str, v1_path: Path, v2_path: Path, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    revisions = corpus(db)
    v1 = cast("Json", json.loads(v1_path.read_text("utf-8")))
    raw = [
        cast("Json", json.loads(x))
        for x in v2_path.read_text("utf-8").splitlines()
        if x
    ]
    splits = assign_splits(raw, SEED, 0.4)
    resolved: list[Json] = []
    dropped: Counter[str] = Counter()
    for item in raw:
        try:
            question = question_from_candidate(
                item, revisions, splits[str(item["candidate_id"])]
            )
        except ValueError as error:
            dropped[str(error).split(": ", 1)[-1][:40]] += 1
            continue
        record = json.loads(question.model_dump_json())
        record |= {"corpus": "v2", "drafted_by": item.get("drafted_by")}
        resolved.append(record)
    questions = [
        q | {"corpus": "v1"}
        for q in cast("list[Json]", v1["questions"])
        if q["split"] in {"dev", "test"}
    ] + resolved
    body = json.dumps(
        {
            "schema": "retrieval-bench-questions.v1",
            "label_status": "machine_candidate (v1: agent drafts; v2: gpt-4o drafts); "
            "not reviewed by a human; not gold",
            "split_seed": SEED,
            "v1_source_sha256": sha(v1_path.read_bytes()),
            "v2_candidates_sha256": sha(v2_path.read_bytes()),
            "v2_dropped": dict(dropped),
            "questions": questions,
        },
        ensure_ascii=False,
        indent=1,
    ).encode()
    with (out / "questions.json").open("xb") as handle:
        handle.write(body)
    test_ids = sorted(str(q["qid"]) for q in questions if q["split"] == "test")
    lock_body = {
        "questions_sha256": sha(body),
        "test_ids_sha256": sha("\n".join(test_ids).encode()),
        "counts": dict(Counter(f"{q['corpus']}:{q['split']}" for q in questions)),
        "v2_dropped": dict(dropped),
        "rule": (
            "tune only on dev; test is reported once per configuration chosen on dev"
        ),
    }
    with (out / "split-lock.json").open("x", encoding="utf-8") as handle:
        handle.write(json.dumps(lock_body, indent=1) + "\n")
    print(json.dumps(lock_body))


def gains(question: Json) -> dict[str, int]:
    return {
        str(g["article_id"]): int(g["grade"])
        for g in cast("list[Json]", question["gold"])
    }


def metrics(
    question: Json, ranked: list[str], spans: dict[str, list[tuple[int, int]]]
) -> Json:
    gold = gains(question)
    if not gold:
        return {}
    found = [a for a in ranked if a in gold]
    first = next((i for i, a in enumerate(ranked, 1) if gold.get(a) == 2), None)
    dcg = sum(
        (2 ** gold.get(a, 0) - 1) / math.log2(i + 1)
        for i, a in enumerate(ranked[:10], 1)
    )
    ideal = sorted(gold.values(), reverse=True)
    idcg = sum((2**g - 1) / math.log2(i + 1) for i, g in enumerate(ideal[:10], 1))
    gold_spans = [
        (str(g["article_id"]), int(s["start"]), int(s["end"]))
        for g in cast("list[Json]", question["gold"])
        for s in cast("list[Json]", g["spans"])
    ]
    covered = sum(
        any(start < e and s < end for s, e in spans.get(article, []))
        for article, start, end in gold_spans
    )
    del found
    return {
        "recall@5": sum(a in gold for a in ranked[:5]) / len(gold),
        "recall@10": sum(a in gold for a in ranked[:10]) / len(gold),
        "mrr": 0.0 if first is None else 1 / first,
        "ndcg@10": dcg / idcg if idcg else 0.0,
        "span_coverage": covered / len(gold_spans) if gold_spans else 0.0,
    }


def percentile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return (
        ordered[min(len(ordered) - 1, round(q * (len(ordered) - 1)))]
        if ordered
        else 0.0
    )


def _load_question_set(out: Path, reviewed_version: str | None) -> tuple[Json, str]:
    body = (out / "questions.json").read_bytes()
    locked = cast("Json", json.loads((out / "split-lock.json").read_text("utf-8")))
    if sha(body) != locked["questions_sha256"]:
        raise SystemExit("questions.json changed after the lock")
    source = cast("Json", json.loads(body))
    if reviewed_version is None:
        return source, sha(body)
    reviewed_bytes = (out / f"questions-reviewed-{reviewed_version}.json").read_bytes()
    question_body = cast("Json", json.loads(reviewed_bytes))
    if question_body.get("source_questions_sha256") != sha(body):
        raise SystemExit("reviewed questions do not match the locked source")
    original = {str(q["qid"]): q for q in cast("list[Json]", source["questions"])}
    for q in cast("list[Json]", question_body["questions"]):
        old = original.get(str(q["qid"]))
        if old is None or q["split"] != old["split"]:
            raise SystemExit("reviewed questions changed the locked split")
    return question_body, sha(reviewed_bytes)


def run(
    db: str,
    out: Path,
    split: str,
    profiles: list[str],
    reviewed_version: str | None = None,
) -> None:
    question_body, question_sha = _load_question_set(out, reviewed_version)
    questions = [
        q for q in cast("list[Json]", question_body["questions"]) if q["split"] == split
    ]
    if not questions:
        raise SystemExit(f"no {split} questions in selected question set")
    engine = rag_engine(db)
    _ = require_eval_database(db)
    live = activate_live(os.environ)
    configs = [(mode, "baseline") for mode in MODES] + [
        ("hybrid", name) for name in profiles if name != "baseline"
    ]
    report: Json = {
        "schema": "retrieval-bench-run.v1",
        "split": split,
        "questions": len(questions),
        "label_status": question_body["label_status"],
        "question_set_sha256": question_sha,
        "embedding": {
            "model": live.embedding_identity.model,
            "corpus_generation": live.embedding_identity.corpus_generation,
        },
        "results": {},
    }
    results = cast("Json", report["results"])
    for mode, profile in configs:
        runtime = compose_briefing(
            PostgresRetrievalStore(engine),
            references=PostgresSourceReferences(engine),
            live=live,
            tuning=bundled_tuning(profile),
        )
        retriever = runtime.use_case.services.retriever
        before = (live.meter.requests, live.meter.reported_tokens)
        rows: list[Json] = []
        latencies: list[float] = []
        no_answer: list[Json] = []
        for question in questions:
            query = BriefingQuery(
                schema_version="briefing_query.v1",
                query=str(question["question"]),
                publication_time_basis="source_published_at",
                result_limit=10,
                context_budget=12_000,
            )
            started = time.perf_counter()
            draft = retriever.retrieve_primary(
                retriever.apply_filters(
                    query, FIXTURE_CALLER, runtime.use_case.new_control(), MODES[mode]
                )
            )
            fused = retriever.fuse(draft)
            result = retriever.assemble(fused)
            latencies.append((time.perf_counter() - started) * 1000)
            # Ranking depth: article order after fusion, before the context
            # budget cuts evidence (the budget keeps only ~3-6 articles).
            ranked = list(
                dict.fromkeys(
                    str(item.candidate.chunk.article_id) for item in fused.ranked or ()
                )
            )[:10]
            delivered = [str(a.article_id) for a in result.articles]
            spans = {
                str(a.article_id): [
                    (s.span.start_offset, s.span.end_offset) for s in a.spans
                ]
                for a in result.articles
            }
            if question["answerable"]:
                rows.append(
                    metrics(question, ranked, spans)
                    | {"corpus": question["corpus"], "returned": len(delivered)}
                )
            else:
                no_answer.append(
                    {"returned": len(delivered), "status": str(result.status)}
                )

        def agg(items: list[Json]) -> Json:
            keys = ("recall@5", "recall@10", "mrr", "ndcg@10", "span_coverage")
            return (
                {k: round(mean(cast("float", r[k]) for r in items), 4) for k in keys}
                | {"n": len(items)}
                if items
                else {"n": 0}
            )

        requests = live.meter.requests - before[0]
        tokens = live.meter.reported_tokens - before[1]
        results[f"{mode}:{profile}"] = {
            "all": agg(rows),
            "v1": agg([r for r in rows if r["corpus"] == "v1"]),
            "v2": agg([r for r in rows if r["corpus"] == "v2"]),
            "no_answer": {
                "n": len(no_answer),
                "empty_result": sum(x["returned"] == 0 for x in no_answer),
                "median_returned": median([x["returned"] for x in no_answer])
                if no_answer
                else 0,
            },
            "returned_articles": {
                "median": median([cast("int", r["returned"]) for r in rows])
                if rows
                else 0,
                "min": min((cast("int", r["returned"]) for r in rows), default=0),
            },
            "latency_ms": {
                "p50": round(percentile(latencies, 0.5), 1),
                "p95": round(percentile(latencies, 0.95), 1),
            },
            "query_embedding": {
                "requests": requests,
                "tokens": tokens,
                "cost_nano_usd": tokens * live.pricing.embedding_per_token,
            },
        }
        print(json.dumps({f"{mode}:{profile}": results[f"{mode}:{profile}"]["all"]}))
    report["peak_rss_mb"] = round(
        resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1_048_576, 1
    )
    with (out / f"run-{split}-{int(time.time())}.json").open(
        "x", encoding="utf-8"
    ) as handle:
        handle.write(json.dumps(report, indent=1) + "\n")


SHEET_FIELDS = (
    "qid",
    "split",
    "corpus",
    "category",
    "question",
    "answerable",
    "article_id",
    "grade",
    "title",
    "canonical_url",
    "evidence_excerpt",
    "reference_answer",
    "decision",
    "edited_question",
    "edited_quote",
    "edited_grade",
    "reviewer",
    "notes",
)


def sheet(db: str, out: Path) -> None:
    """Human review sheet (one row per qrel); decision = accept|edit|reject."""
    import csv  # noqa: PLC0415

    import psycopg  # noqa: PLC0415

    questions = cast(
        "list[Json]", json.loads((out / "questions.json").read_bytes())["questions"]
    )
    with psycopg.connect(db) as connection:
        docs = {
            str(r[0]): (r[1], r[2], r[3])
            for r in connection.execute(
                """SELECT d.article_id, d.title, d.document_json->>'canonical_url',
                          d.normalized_content
                FROM rag_article_current cur JOIN rag_article_documents d
                  ON d.article_id = cur.article_id
                 AND d.content_hash = cur.content_hash"""
            ).fetchall()
        }
    path = out / "review-sheet-v1.csv"
    with path.open("x", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, SHEET_FIELDS)
        writer.writeheader()
        for q in sorted(questions, key=lambda x: (x["split"] != "test", str(x["qid"]))):
            golds = cast("list[Json]", q["gold"]) or [{}]
            for gold in golds:
                title, url, text = docs.get(str(gold.get("article_id")), ("", "", ""))
                spans = cast("list[Json]", gold.get("spans") or [])
                excerpt = " … ".join(
                    text[int(cast("int", s["start"])) : int(cast("int", s["end"]))]
                    for s in spans
                )
                writer.writerow(
                    {
                        "qid": q["qid"],
                        "split": q["split"],
                        "corpus": q["corpus"],
                        "category": q["category"],
                        "question": q["question"],
                        "answerable": q["answerable"],
                        "article_id": gold.get("article_id", ""),
                        "grade": gold.get("grade", ""),
                        "title": title,
                        "canonical_url": url,
                        "evidence_excerpt": excerpt,
                        "reference_answer": q.get("reference_answer") or "",
                        "decision": "",
                        "edited_question": "",
                        "edited_quote": "",
                        "edited_grade": "",
                        "reviewer": "",
                        "notes": "",
                    }
                )
    print(json.dumps({"sheet": str(path), "questions": len(questions)}))


def _quote_documents(
    db: str | None, rows: list[dict[str, str]]
) -> dict[str, tuple[str, str]]:
    edited = {
        r["article_id"]
        for r in rows
        if r["decision"].strip().lower() == "edit" and r["edited_quote"].strip()
    }
    if "" in edited:
        raise SystemExit("no-answer question cannot have an edited quote")
    if not edited:
        return {}
    if db is None:
        raise SystemExit("DB_URL is required to resolve edited quotes")
    import psycopg  # noqa: PLC0415

    _ = require_eval_database(db)
    documents: dict[str, tuple[str, str]] = {}
    with psycopg.connect(db) as connection:
        for article_id in edited:
            record = connection.execute(
                """SELECT d.normalized_content, d.content_hash
                FROM rag_article_current cur JOIN rag_article_documents d
                  ON d.article_id = cur.article_id AND d.content_hash = cur.content_hash
                WHERE cur.article_id = %s AND cur.tombstoned_at IS NULL""",
                (UUID(article_id),),
            ).fetchone()
            if record is None:
                raise SystemExit(f"edited quote article is not current: {article_id}")
            documents[article_id] = (str(record[0]), str(record[1]))
    return documents


def _reviewed_questions(
    questions: list[Json],
    rows: list[dict[str, str]],
    documents: dict[str, tuple[str, str]],
) -> list[Json]:
    from collections import defaultdict  # noqa: PLC0415

    by_qid: dict[str, list[dict[str, str]]] = defaultdict(list)
    for row in rows:
        by_qid[row["qid"]].append(row)
    expected_qids = {str(q["qid"]) for q in questions}
    if set(by_qid) != expected_qids:
        raise SystemExit("review sheet question IDs differ from locked questions")
    reviewed: list[Json] = []
    for question in questions:
        qid = str(question["qid"])
        qrows = by_qid[qid]
        golds = cast("list[Json]", question["gold"])
        expected_articles = Counter(str(g["article_id"]) for g in golds) or Counter(
            {"": 1}
        )
        if Counter(row["article_id"] for row in qrows) != expected_articles:
            raise SystemExit(f"review sheet article IDs differ for {qid}")
        decisions = [row["decision"].strip().lower() for row in qrows]
        if not any(decisions) and question["split"] == "dev":
            continue
        if any(d not in {"accept", "edit", "reject"} for d in decisions):
            raise SystemExit(f"invalid or incomplete decisions for {qid}")
        if any(not row["reviewer"].strip() for row in qrows):
            raise SystemExit(f"missing reviewer for {qid}")
        edits = {
            row["edited_question"].strip()
            for row in qrows
            if row["decision"].strip().lower() == "edit"
            and row["edited_question"].strip()
        }
        if len(edits) > 1:
            raise SystemExit(f"conflicting question edits for {qid}")
        new_gold: list[Json] = []
        gold_by_article = {str(g["article_id"]): g for g in golds}
        for row in qrows:
            gold = gold_by_article.get(row["article_id"], {})
            decision = row["decision"].strip().lower()
            original_grade = row.get("grade", "").strip()
            if original_grade and (not gold or original_grade != str(gold["grade"])):
                raise SystemExit(f"review sheet grade differs for {qid}")
            edited_grade = row.get("edited_grade", "").strip()
            if decision != "edit" and (
                row["edited_question"].strip()
                or row["edited_quote"].strip()
                or edited_grade
            ):
                raise SystemExit(f"edits require decision=edit for {qid}")
            if decision == "reject":
                continue
            if decision == "edit" and not (
                row["edited_question"].strip()
                or row["edited_quote"].strip()
                or edited_grade
            ):
                raise SystemExit(f"edit has no changed field for {qid}")
            if not gold:
                if row["edited_quote"].strip():
                    raise SystemExit(
                        f"no-answer question cannot have edited quote: {qid}"
                    )
                if edited_grade:
                    raise SystemExit(
                        f"no-answer question cannot have edited grade: {qid}"
                    )
                continue
            changed = dict(gold)
            if edited_grade:
                if edited_grade not in {"1", "2"}:
                    raise SystemExit(f"edited grade must be 1 or 2 for {qid}")
                changed["grade"] = int(edited_grade)
            quote = row["edited_quote"].strip()
            if quote:
                content, content_hash = documents[row["article_id"]]
                if content_hash != gold["content_hash"]:
                    raise SystemExit(f"edited quote revision changed for {qid}")
                if content.count(quote) != 1:
                    raise SystemExit(f"edited quote must occur exactly once for {qid}")
                start = content.index(quote)
                changed["spans"] = [{"start": start, "end": start + len(quote)}]
            new_gold.append(changed)
        if question["answerable"] and not new_gold:
            continue
        if not question["answerable"] and all(d == "reject" for d in decisions):
            continue
        reviewed.append(
            question
            | {
                "question": next(iter(edits)) if edits else question["question"],
                "gold": new_gold,
                "label_status": "reviewed_edited"
                if edits or any(d != "accept" for d in decisions)
                else "reviewed_accepted",
                "reviewer": ", ".join(
                    sorted({row["reviewer"].strip() for row in qrows})
                ),
                "notes": " | ".join(
                    row["notes"].strip() for row in qrows if row["notes"].strip()
                ),
            }
        )
    return reviewed


def apply_review(out: Path, version: str, db: str | None = None) -> None:
    """Resolve each qrel row separately and create an immutable reviewed set."""
    sheet_bytes = (out / "review-sheet-v1.csv").read_bytes()
    rows = list(csv.DictReader(io.StringIO(sheet_bytes.decode("utf-8"), newline="")))
    undecided = [
        r["qid"] for r in rows if r["split"] == "test" and not r["decision"].strip()
    ]
    if undecided:
        raise SystemExit(
            f"{len(undecided)} test rows undecided (human step), e.g. {undecided[:3]}"
        )
    source_bytes = (out / "questions.json").read_bytes()
    locked = cast("Json", json.loads((out / "split-lock.json").read_bytes()))
    if sha(source_bytes) != locked["questions_sha256"]:
        raise SystemExit("questions.json changed after the lock")
    body = cast("Json", json.loads(source_bytes))
    reviewed = _reviewed_questions(
        cast("list[Json]", body["questions"]), rows, _quote_documents(db, rows)
    )
    target = out / f"questions-reviewed-{version}.json"
    with target.open("x", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                body
                | {
                    "label_status": "human reviewed",
                    "source_questions_sha256": sha(source_bytes),
                    "review_sheet_sha256": sha(sheet_bytes),
                    "questions": reviewed,
                },
                ensure_ascii=False,
                indent=1,
            )
            + "\n"
        )
    print(
        json.dumps(
            {
                "reviewed": len(reviewed),
                "file": str(target),
                "note": "use run ... --reviewed " + version,
            }
        )
    )


def main() -> None:
    if sys.argv[1] == "lock":
        lock(sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4]), Path(sys.argv[5]))
    elif sys.argv[1] == "sheet":
        sheet(sys.argv[2], Path(sys.argv[3]))
    elif sys.argv[1] == "apply-review":
        apply_review(
            Path(sys.argv[2]), sys.argv[3], sys.argv[4] if len(sys.argv) > 4 else None
        )
    elif sys.argv[1] == "run":
        args = sys.argv[5:]
        reviewed_version = None
        if "--reviewed" in args:
            position = args.index("--reviewed")
            if position + 1 >= len(args):
                raise SystemExit("--reviewed needs VERSION")
            reviewed_version = args[position + 1]
            args = args[:position] + args[position + 2 :]
        run(sys.argv[2], Path(sys.argv[3]), sys.argv[4], args, reviewed_version)
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main()
