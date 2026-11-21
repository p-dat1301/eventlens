"""gpt-4o chat over real evidence on the locked retrieval test split (candidates).

  chat_eval.py DB_URL QUESTIONS_DIR OUT_DIR [N_ANSWERABLE]

Runs N answerable test questions (deterministic order by sha256(qid)) and every
no-answer test question through rag-api + the live worker executor (hybrid
baseline retrieval, gpt-4o). Per run: outcome, citation exact-slice check,
whether any cited article is a candidate gold article, latency, provider
tokens and cost. Labels are machine candidates; "grounded" means the cited
slice is verbatim current text, not that a human judged the answer correct.
"""

# ruff: noqa: T201, D103, INP001, PLR2004

import asyncio
import hashlib
import json
import sys
from pathlib import Path
from statistics import median
from typing import cast

sys.path.insert(0, str(Path(__file__).resolve().parent))
import live_e2e as shared  # noqa: E402

from backend.rag.composition import build_run_executor  # noqa: E402

Json = dict[str, object]


def main() -> None:
    db, qdir, out = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])
    n = int(sys.argv[4]) if len(sys.argv) > 4 else 15
    questions = [
        q for q in cast("list[Json]", json.loads((qdir / "questions.json").read_bytes())["questions"])
        if q["split"] == "test"
    ]
    order = sorted(questions, key=lambda q: hashlib.sha256(str(q["qid"]).encode()).hexdigest())
    chosen = [q for q in order if q["answerable"]][:n] + [q for q in order if not q["answerable"]]
    env = shared.base_env(db)
    runs = asyncio.run(
        shared.chat(db, env, [str(q["question"]) for q in chosen], build_run_executor(db, env))
    )
    rows: list[Json] = []
    for question, run in zip(chosen, runs, strict=True):
        citations = cast("Json", run["citations"])
        gold = {str(g["article_id"]) for g in cast("list[Json]", question["gold"])}
        usage = cast("Json", run.get("usage") or {})
        rows.append({
            "qid": question["qid"], "corpus": question["corpus"],
            "answerable": question["answerable"], "status": run["status"],
            "outcome": run["outcome"], "failure_code": run["failure_code"],
            "citations": citations["count"], "exact_slice": citations["exact_slice"],
            "cites_gold_article": bool(gold & set(cast("list[str]", citations["article_ids"]))),
            "seconds": run["seconds"],
            "provider_input_tokens": usage.get("provider_input_tokens"),
            "provider_output_tokens": usage.get("provider_output_tokens"),
        })
    ans = [r for r in rows if r["answerable"]]
    none = [r for r in rows if not r["answerable"]]
    tin = sum(cast("int", r["provider_input_tokens"] or 0) for r in rows)
    tout = sum(cast("int", r["provider_output_tokens"] or 0) for r in rows)
    summary = {
        "label_status": "machine candidates (not reviewed)",
        "answerable": {
            "n": len(ans),
            "answered": sum(r["outcome"] == "answered" for r in ans),
            "abstained": sum(r["outcome"] == "abstained" for r in ans),
            "failed": sum(r["status"] == "failed" for r in ans),
            "answered_citing_gold_article": sum(
                r["outcome"] == "answered" and r["cites_gold_article"] for r in ans),
        },
        "no_answer": {
            "n": len(none),
            "abstained": sum(r["outcome"] == "abstained" for r in none),
            "answered": sum(r["outcome"] == "answered" for r in none),
            "failed": sum(r["status"] == "failed" for r in none),
        },
        "citations": {
            "total": sum(cast("int", r["citations"]) for r in rows),
            "exact_slice": sum(cast("int", r["exact_slice"]) for r in rows),
        },
        "latency_s": {"p50": median(cast("float", r["seconds"]) for r in rows),
                      "max": max(cast("float", r["seconds"]) for r in rows)},
        "tokens": {"input": tin, "output": tout},
        "cost_nano_usd": tin * 2500 + tout * 10000,
        "failure_codes": sorted({str(r["failure_code"]) for r in rows if r["failure_code"]}),
    }
    out.mkdir(parents=True, exist_ok=True)
    text = json.dumps({"summary": summary, "runs": rows}, indent=1)
    (out / "chat-eval.json").write_text(text + "\n", "utf-8")
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
