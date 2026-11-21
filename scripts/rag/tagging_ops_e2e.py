"""Tagging operations E2E: the containerized worker tags imports by itself.

  .venv/bin/python scripts/rag/tagging_ops_e2e.py V1_DIR V2_DIR MODEL_VERSION OUT_DIR

Uses docker/tagging-eval.compose.yaml (PostgreSQL rag_eval + tagging worker,
model volume read-only). No OpenAI call. Checks, counts only:

 A. default (untrusted): import v1 -> worker tags 200 without being asked;
    import v2 -> 400; zero labels published
 B. restart: stop worker, import an update (new revision), start worker ->
    the new revision is tagged, nothing else is re-scored; repeat import -> 0
 C. guard: trusting a non-production artifact without TRUST_SCOPE=eval
    makes the worker refuse to start
 D. eval trust: labels synced; a live update while the worker runs is tagged
    and its labels follow the new revision; rag-api catalog shows them
"""

# ruff: noqa: T201, D103, INP001, S603, S607, S608, PLR2004

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import cast

sys.path.insert(0, str(Path(__file__).resolve().parent))
import live_e2e as shared  # noqa: E402
import tagging_e2e as tagging  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ["docker", "compose", "-f", str(ROOT / "docker/tagging-eval.compose.yaml")]
Json = dict[str, object]


def dc(*args: str, env: dict[str, str] | None = None, check: bool = True) -> str:
    done = subprocess.run(
        [*COMPOSE, *args],
        env={**os.environ, **(env or {})},
        capture_output=True,
        text=True,
        check=False,
        timeout=600,
    )
    if check and done.returncode:
        raise RuntimeError(f"compose {args[0]} failed: {done.stderr[-300:]}")
    return done.stdout + done.stderr


def classified(db: str, model: str) -> int:
    return int(
        cast(
            "int",
            shared.scalar(
                db,
                """SELECT count(*) FROM rag_topic_classifications c
                JOIN rag_article_current cur ON cur.article_id = c.article_id
                    AND cur.content_hash = c.content_hash
                WHERE c.model_version = %(m)s""",
                {"m": model},
            ),
        )
    )


def total(db: str, model: str) -> int:
    return int(
        cast(
            "int",
            shared.scalar(
                db,
                "SELECT count(*) FROM rag_topic_classifications WHERE model_version = %(m)s",
                {"m": model},
            ),
        )
    )


def wait_for(db: str, model: str, want: int, timeout: float = 600) -> float:
    started = time.perf_counter()
    while time.perf_counter() - started < timeout:
        if classified(db, model) >= want:
            return round(time.perf_counter() - started, 1)
        time.sleep(1)
    raise TimeoutError(f"{classified(db, model)} of {want} classified")


def labels(db: str) -> int:
    return int(
        cast(
            "int",
            shared.scalar(
                db,
                "SELECT count(*) FROM rag_current_labels WHERE provenance='classifier'",
            ),
        )
    )


def main() -> None:
    v1, v2, model, out = sys.argv[1:5]
    report: Json = {"schema": "tagging-ops-e2e.v1", "model_version": model}
    _ = dc("up", "--detach", "--wait", "postgres")
    port = dc("port", "postgres", "5432").strip().rsplit(":", 1)[-1]
    db = f"postgresql://rag_eval:rag-eval-only@127.0.0.1:{port}/rag_eval"
    _ = subprocess.run(
        [str(ROOT / ".venv/bin/eventlens-rag"), "migrate"],
        env={**os.environ, "EVENTLENS_RAG_DATABASE_URL": db},
        check=True,
        capture_output=True,
    )
    try:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            b1 = shared.subset(Path(v1), 10_000, work / "v1")
            b2 = shared.subset(Path(v2), 10_000, work / "v2")
            # A: default, untrusted
            _ = dc("up", "--detach", "worker")
            report["a_import_v1"] = shared.import_batch(db, b1)
            report["a_v1_tagged_after_s"] = wait_for(db, model, 200)
            report["a_import_v2"] = shared.import_batch(db, b2)
            report["a_400_tagged_after_s"] = wait_for(db, model, 400)
            report["a_labels_untrusted"] = labels(db)
            # B: restart with an update imported while the worker is down
            _ = dc("stop", "worker")
            article, update = shared.update_one(Path(v2), work / "upd1")
            report["b_update_import_while_down"] = shared.import_batch(db, update)
            report["b_pending_while_down"] = 400 - classified(db, model)
            _ = dc("start", "worker")
            report["b_retagged_after_restart_s"] = wait_for(db, model, 400)
            report["b_rows_total"] = total(db, model)
            report["b_repeat_import"] = [
                shared.import_batch(db, b1),
                shared.import_batch(db, b2),
            ]
            time.sleep(5)
            report["b_rows_after_repeat"] = total(db, model)
            report["b_updated_article"] = article
            _ = dc("stop", "worker")
            # C: guard
            refused = dc(
                "run",
                "--rm",
                "worker",
                "tag",
                "--max-articles",
                "1",
                env={"TAGGING_TRUSTED": model, "TAGGING_TRUST_SCOPE": ""},
                check=False,
            )
            report["c_guard_refused"] = "TRUST_SCOPE=eval" in refused
            # D: eval-scoped trust, live update while running
            trust = {"TAGGING_TRUSTED": model, "TAGGING_TRUST_SCOPE": "eval"}
            _ = dc("up", "--detach", "--force-recreate", "worker", env=trust)
            started = time.perf_counter()
            while labels(db) == 0 and time.perf_counter() - started < 120:
                time.sleep(1)
            report["d_labels_after_trust"] = labels(db)
            report["d_labels_synced_after_s"] = round(time.perf_counter() - started, 1)
            second, upd2 = shared.update_one(Path(v1), work / "upd2")
            report["d_live_update_import"] = shared.import_batch(db, upd2)
            report["d_live_update_tagged_after_s"] = wait_for(db, model, 400, 120)
            time.sleep(4)
            report["d_live_update_revision"] = shared.rows(
                db,
                """SELECT (SELECT count(*) FROM rag_topic_classifications c
                           WHERE c.article_id = cur.article_id
                             AND c.content_hash = cur.content_hash),
                          (SELECT count(*) FROM rag_current_labels l
                           WHERE l.article_id = cur.article_id
                             AND l.provenance = 'classifier'),
                          (SELECT count(*) FROM rag_article_documents d
                           WHERE d.article_id = cur.article_id)
                FROM rag_article_current cur WHERE cur.article_id = %(a)s""",
                {"a": second},
            )
            report["d_api"] = asyncio.run(tagging.api_checks(db, model))
        logs = dc("logs", "--no-color", "worker", check=False)
        lines = [x.split("| ", 1)[-1].strip() for x in logs.splitlines()]
        events = [json.loads(x) for x in lines if x.startswith("{")]
        report["worker_log"] = {
            "started": sum(e.get("event") == "worker_started" for e in events),
            "tagging_events": sum(e.get("event") == "topic_tagging" for e in events),
            "scored_total": sum(
                int(e.get("scored", 0))
                for e in events
                if e.get("event") == "topic_tagging"
            ),
            "tracebacks": logs.count("Traceback"),
        }
    finally:
        _ = dc("down", "--volumes", "--remove-orphans", check=False)
    target = Path(out)
    target.mkdir(parents=True, exist_ok=True)
    text = json.dumps(report, indent=1, sort_keys=True, default=str)
    (target / "report.json").write_text(text + "\n", "utf-8")
    print(text)


if __name__ == "__main__":
    main()
