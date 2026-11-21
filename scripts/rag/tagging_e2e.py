"""Topic tagging E2E on an owned ``*_eval`` database (no OpenAI, text-free).

Run through ``scripts/rag/tagging-e2e.sh`` (it owns the PostgreSQL container).

 1. import the v1 + v2 handoff batches (real articles)
 2. ``eventlens-rag-worker tag`` with the fastText **baseline** artifact,
    untrusted: classifications stored, no label published
 3. ``tag`` with the E5 **candidate** artifact, trusted *only in this eval
    run* to exercise the label path (it is not a production approval)
 4. repeat tag and repeat import: nothing new is scored or stored
 5. update one article (new upstream version): exactly one revision is
    classified again, its labels follow the new revision
 6. rag-api catalog (ASGI): topic facets, topic filter subset check, detail
    label provenance (classifier, model version, confidence)

Every number is a technical smoke figure. The artifacts were trained on
silver-v1 agent labels, so tag distributions here say nothing about accuracy.

Usage: tagging_e2e.py DB_URL V1_DIR V2_DIR E5_ARTIFACT FT_ARTIFACT OUT_DIR
"""

# ruff: noqa: T201, D103, INP001, S603, S608, PLR2004

import asyncio
import json
import os
import resource
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import httpx2
import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))
import live_e2e as shared  # noqa: E402 - sibling script helpers

from backend.rag.api_main import create_app  # noqa: E402
from backend.rag.composition import news_runtime, runtime_from_environment  # noqa: E402
from backend.rag.infra.classifiers.artifact import load_artifact  # noqa: E402
from backend.rag.infra.postgres.eval_database import require_eval_database  # noqa: E402

Json = dict[str, object]
ROOT = Path(__file__).resolve().parents[2]
TOKEN = "tagging-e2e-" + "t" * 40


def worker_tag(db: str, artifact: Path, trusted: str) -> Json:
    env = {k: v for k, v in os.environ.items() if k in {"PATH", "HOME", "LANG"}} | {
        "EVENTLENS_RAG_DATABASE_URL": db,
        "EVENTLENS_RAG_TOPIC_CLASSIFIER_DIR": str(artifact),
        "EVENTLENS_RAG_TRUSTED_TOPIC_CLASSIFIERS": trusted,
        "EVENTLENS_RAG_TOPIC_TRUST_SCOPE": "eval",
        "OMP_NUM_THREADS": "4",
    }
    before = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    started = time.perf_counter()
    done = subprocess.run(
        [str(ROOT / ".venv/bin/eventlens-rag-worker"), "tag", "--max-articles", "5000"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=3600,
    )
    wall = time.perf_counter() - started
    peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    if done.returncode:
        return {"exit": done.returncode, "stderr_tail": done.stderr[-300:]}
    report = cast("Json", json.loads(done.stdout.strip().splitlines()[-1]))
    # macOS reports ru_maxrss in bytes; the children peak is a process maximum.
    return report | {
        "wall_seconds_incl_model_load": round(wall, 2),
        "children_peak_rss_mb": round(max(peak, before) / 1_048_576, 1),
    }


def tag_stats(db: str, model_version: str) -> Json:
    rows = shared.rows(
        db,
        """SELECT c.status, c.topics, c.abstain_reason
        FROM rag_topic_classifications c
        JOIN rag_article_current cur ON cur.article_id = c.article_id
            AND cur.content_hash = c.content_hash
        WHERE c.model_version = %(m)s""",
        {"m": model_version},
    )
    tags = Counter(tag for _, topics, _ in rows for tag in topics)
    per_article = Counter(len(topics) for _, topics, _ in rows)
    return {
        "current_revisions_classified": len(rows),
        "status": dict(Counter(status for status, _, _ in rows)),
        "abstain_reasons": dict(Counter(r for _, _, r in rows if r)),
        "tags_per_article": dict(sorted(per_article.items())),
        "predicted_tag_counts": dict(sorted(tags.items())),
        "other_count": tags.get("other", 0),
    }


async def api_checks(db: str, model_version: str) -> Json:
    env = {
        "EVENTLENS_API_RAG_DATABASE_URL": db,
        "EVENTLENS_RAG_INTERNAL_SERVICE_TOKEN": TOKEN,
    }
    runtime = runtime_from_environment({})
    app = create_app(runtime, news_runtime(env, runtime))
    headers = {"Authorization": f"Bearer {TOKEN}"}
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://e2e"
    ) as client:
        topics = (await client.get("/internal/v1/catalog/topics", headers=headers)).json()
        facets = (await client.get("/internal/v1/catalog/facets", headers=headers)).json()
        counts = {f["id"]: f["count"] for f in facets["topics"]}
        top = max(counts, key=lambda k: counts[k]) if counts else None
        filtered = 0
        subset_ok = True
        if top is not None:
            listed = await client.get(
                "/internal/v1/catalog/articles",
                params={"topic_ids": top, "limit": 50},
                headers=headers,
            )
            items = cast("list[Json]", listed.json()["items"])
            filtered = len(items)
            subset_ok = all(
                any(t["id"] == top for t in cast("list[Json]", i["topics"])) for i in items
            )
        labelled = shared.rows(
            db,
            """SELECT l.article_id::text FROM rag_article_labels l
            JOIN rag_article_current cur ON cur.article_id = l.article_id
                AND cur.content_hash = l.content_hash
            WHERE l.provenance = 'classifier' LIMIT 1""",
        )
        detail_labels: list[Json] = []
        if labelled:
            detail = await client.get(
                f"/internal/v1/catalog/articles/{labelled[0][0]}", headers=headers
            )
            detail_labels = [
                {k: lab[k] for k in ("id", "provenance", "match_method", "model_version")}
                | {"has_confidence": lab["confidence"] is not None}
                for lab in cast("list[Json]", detail.json()["labels"])
                if lab["kind"] == "topic"
            ]
    return {
        "taxonomy_version": topics["taxonomy_version"],
        "topic_count": len(topics["items"]),
        "facet_topics_with_articles": len(counts),
        "topics_unclassified": facets["topics_unclassified"],
        "filter_topic": top,
        "filter_first_page": filtered,
        "filter_items_all_carry_topic": subset_ok,
        "detail_labels": detail_labels,
        "detail_model_version_matches": all(
            d["model_version"] == model_version for d in detail_labels
        ),
    }


def main() -> None:
    db, v1, v2, e5_dir, ft_dir, out = sys.argv[1:7]
    require_eval_database(db)
    e5, ft = load_artifact(Path(e5_dir)), load_artifact(Path(ft_dir))
    report: Json = {
        "schema": "tagging-e2e-report.v1",
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "artifacts": {
            name: {
                "model_version": a.model_version,
                "status": a.manifest.status,
                "production": a.manifest.production,
                "input_version": a.identity.input_version,
                "decision_version": a.identity.decision_version,
                "labels_source": a.manifest.training.get("labels_source"),
                "fallback_0_5_tags": list(a.manifest.decision.fallback_0_5_tags),
            }
            for name, a in (("e5", e5), ("fasttext", ft))
        },
        "note": "smoke only; artifacts trained on silver-v1 agent labels (not gold)",
    }
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        v1_batch = shared.subset(Path(v1), 10_000, work / "v1")
        v2_batch = shared.subset(Path(v2), 10_000, work / "v2")
        report["import_first"] = [
            shared.import_batch(db, v1_batch),
            shared.import_batch(db, v2_batch),
        ]
        report["tag_fasttext_untrusted"] = worker_tag(db, Path(ft_dir), "")
        report["labels_after_untrusted"] = shared.scalar(
            db, "SELECT count(*) FROM rag_article_labels WHERE provenance='classifier'"
        )
        report["tag_e5_trusted_eval_only"] = worker_tag(db, Path(e5_dir), e5.model_version)
        report["tag_e5_repeat"] = worker_tag(db, Path(e5_dir), e5.model_version)
        report["import_repeat"] = [
            shared.import_batch(db, v1_batch),
            shared.import_batch(db, v2_batch),
        ]
        report["tag_e5_after_repeat_import"] = worker_tag(
            db, Path(e5_dir), e5.model_version
        )
        updated_id, update = shared.update_one(Path(v2), work / "update")
        report["update_import"] = shared.import_batch(db, update)
        report["tag_e5_after_update"] = worker_tag(db, Path(e5_dir), e5.model_version)
        report["updated_article"] = {
            "article_id": updated_id,
            "classifications": shared.scalar(
                db,
                """SELECT count(*) FROM rag_topic_classifications
                WHERE article_id = %(a)s AND model_version = %(m)s""",
                {"a": updated_id, "m": e5.model_version},
            ),
            "labels_on_old_revision_current": shared.scalar(
                db,
                """SELECT count(*) FROM rag_current_labels l
                JOIN rag_article_current cur ON cur.article_id = l.article_id
                WHERE l.article_id = %(a)s AND l.content_hash <> cur.content_hash""",
                {"a": updated_id},
            ),
        }
    report["stats_e5"] = tag_stats(db, e5.model_version)
    report["stats_fasttext"] = tag_stats(db, ft.model_version)
    report["api"] = asyncio.run(api_checks(db, e5.model_version))
    target = Path(out)
    target.mkdir(parents=True, exist_ok=True)
    text = json.dumps(report, ensure_ascii=False, indent=1, sort_keys=True, default=str)
    (target / "report.json").write_text(text + "\n", "utf-8")
    print(text)


if __name__ == "__main__":
    main()
