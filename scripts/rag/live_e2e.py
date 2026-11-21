"""Live OpenAI end-to-end check on an owned ``*_eval`` database (text-free).

Run through ``scripts/rag/live-e2e.sh`` (it owns the PostgreSQL container).
Steps, each recorded as counts/IDs/codes only (never article text or the key):

 1. import N v1 + N v2 handoff records (subsets with re-derived manifests)
 2. rebuild with fixture vectors ("old data"), then live rebuild = reindex to
    text-embedding-3-small; a second live rebuild must make zero requests
 3. repeat imports change nothing and need no embedding request
 4. update one article (new upstream version, newer time): exactly one
    revision is re-embedded; the old revision's vectors are no longer current
 5. vector sanity: each probe article's title, embedded as a query, ranks
    against current live vectors (top-1/top-5 article hit; sanity, not a
    benchmark: the query text comes from the article itself)
 6. chat through rag-api (ASGI) + worker executor with gpt-4o: answerable
    questions, one unanswerable question; citations checked against the
    exact NFC slice of the cited current revision; latency, tokens, cost
 7. provider failures (HTTP 500, 429, timeout, invalid JSON) through the
    same executor with a scripted transport: runs fail with a stable code
 8. the key never appears in run/message rows or in this report

Usage: live_e2e.py DB_URL V1_DIR V2_DIR OUT_DIR [N]
"""

# ruff: noqa: T201, PLR2004, D103, INP001, S603, FURB162

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import cast
from uuid import uuid4

import httpx2
import psycopg

from backend.rag.api_main import create_app
from backend.rag.application.handoff_validation import validate_handoff
from backend.rag.application.use_cases.import_handoff import ImportHandoff
from backend.rag.composition import (
    FIXTURE_CALLER,
    build_run_executor,
    news_runtime,
    runtime_from_environment,
)
from backend.rag.infra.access.fixture_access import FixtureAccessPolicy
from backend.rag.infra.llm.openai_synthesis import (
    TransportResponse,
    TransportTimeoutError,
)
from backend.rag.infra.postgres.engine import rag_engine
from backend.rag.infra.postgres.eval_database import require_eval_database
from backend.rag.infra.postgres.source_versions import PostgresSourceVersions
from backend.rag.infra.retrieval.postgres_retrieval import vector_literal
from backend.rag.infra.secrets import read_api_key_file
from backend.rag.live import activate_live

Json = dict[str, object]
ROOT = Path(__file__).resolve().parents[2]
UNANSWERABLE = "Giá vé chuyến bay thương mại lên sao Hỏa năm 2090 là bao nhiêu?"
SERVICE_TOKEN = "e2e-" + "t" * 40


def base_env(db: str) -> dict[str, str]:
    """Clean environment: no ambient proxy/TLS override, key only by file."""
    keep = {k: v for k, v in os.environ.items() if k in {"PATH", "HOME", "LANG"}}
    return keep | {
        "EVENTLENS_RAG_DATABASE_URL": db,
        "EVENTLENS_API_RAG_DATABASE_URL": db,
        "EVENTLENS_RAG_INTERNAL_SERVICE_TOKEN": SERVICE_TOKEN,
        "EVENTLENS_RAG_ANSWER_PROVIDER": "live",
        "EVENTLENS_RAG_EMBEDDING_PROVIDER": "live",
        "EVENTLENS_OPENAI_BASE_URL": "https://api.openai.com/v1",
        "EVENTLENS_CHAT_MODEL": "gpt-4o",
        "EVENTLENS_EMBEDDING_MODEL": "text-embedding-3-small",
        "EVENTLENS_OPENAI_API_KEY_FILE": os.environ["EVENTLENS_OPENAI_API_KEY_FILE"],
    }


def subset(directory: Path, count: int, out: Path) -> Path:
    """First ``count`` records with every manifest count re-derived."""
    lines = (directory / "articles.jsonl").read_text("utf-8").splitlines()[:count]
    records = [cast("Json", json.loads(line)) for line in lines]
    return write_batch(
        records,
        cast("Json", json.loads((directory / "manifest.json").read_text("utf-8"))),
        out,
    )


def write_batch(records: list[Json], manifest: Json, out: Path) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    raw = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records).encode()
    published = sorted(str(r["published_at"]) for r in records if r["published_at"])
    fetched = sorted(str(r["fetched_at"]) for r in records)
    manifest = dict(manifest)
    manifest.update(
        articles_sha256=sha256(raw).hexdigest(),
        articles_bytes=len(raw),
        record_count=len(records),
        language_counts=dict(Counter(str(r["language"]) for r in records)),
        source_counts=dict(Counter(str(r["source_domain"]) for r in records)),
        parse_version_counts=dict(Counter(str(r["parse_version"]) for r in records)),
        quality_status_counts=dict(Counter(str(r["quality_status"]) for r in records)),
        missing_published_at_count=sum(1 for r in records if not r["published_at"]),
        published_at_min=published[0] if published else None,
        published_at_max=published[-1] if published else None,
        fetched_at_min=fetched[0],
        fetched_at_max=fetched[-1],
    )
    if "lead_image_url_count" in manifest:
        images = sum(1 for r in records if r.get("lead_image_url"))
        manifest.update(
            lead_image_url_count=images,
            missing_lead_image_url_count=len(records) - images,
        )
    (out / "articles.jsonl").write_bytes(raw)
    (out / "manifest.json").write_text(json.dumps(manifest), "utf-8")
    return out


def import_batch(db: str, batch: Path) -> Json:
    report = validate_handoff(
        (batch / "articles.jsonl").read_bytes(), (batch / "manifest.json").read_bytes()
    )
    if not report.ok:
        return {"ok": False, "errors": len(report.errors)}
    receipt = ImportHandoff(
        PostgresSourceVersions(rag_engine(db)),
        FixtureAccessPolicy(),
        lambda: datetime.now(UTC),
    ).execute(report, FIXTURE_CALLER)
    return {
        "records": receipt.records,
        "revisions_inserted": receipt.revisions_inserted,
        "provenance_inserted": receipt.provenance_inserted,
        "images_inserted": receipt.images_inserted,
    }


def rebuild(env: Mapping[str, str], provider: str) -> Json:
    started = time.perf_counter()
    done = subprocess.run(
        [str(ROOT / ".venv/bin/eventlens-rag"), "rebuild"],
        env={**env, "EVENTLENS_RAG_EMBEDDING_PROVIDER": provider},
        capture_output=True,
        text=True,
        check=False,
        timeout=1800,
    )
    if done.returncode:
        return {"exit": done.returncode, "stderr_tail": done.stderr[-200:]}
    report = cast("Json", json.loads(done.stdout.strip().splitlines()[-1]))
    return report | {"seconds": round(time.perf_counter() - started, 2)}


def scalar(db: str, sql: str, params: Mapping[str, object] | None = None) -> object:
    with psycopg.connect(db) as connection:
        row = connection.execute(sql, params or {}).fetchone()
    return None if row is None else row[0]


def rows(db: str, sql: str, params: Mapping[str, object] | None = None) -> list[tuple]:
    with psycopg.connect(db) as connection:
        return list(connection.execute(sql, params or {}).fetchall())


ACTIVE_IDENTITY = """
SELECT g.embedding_model, g.embedding_version, g.corpus_generation, count(*)
FROM rag_article_current cur
JOIN rag_index_generations g ON g.generation = cur.active_index_generation
WHERE cur.tombstoned_at IS NULL
GROUP BY 1, 2, 3 ORDER BY 1, 2, 3"""


def update_one(directory: Path, out: Path) -> tuple[str, Path]:
    """New upstream version of the first record with one appended sentence."""
    first = cast(
        "Json",
        json.loads((directory / "articles.jsonl").read_text("utf-8").splitlines()[0]),
    )
    later = datetime.fromisoformat(str(first["fetched_at"]).replace("Z", "+00:00"))
    later += timedelta(days=1)
    stamp = later.strftime("%Y-%m-%dT%H:%M:%SZ")
    content = str(first["content"]) + "\n\nBài viết đã được cập nhật thêm thông tin."
    updated = first | {
        "article_version_id": str(uuid4()),
        "content": content,
        "word_count": len(content.split()),
        "content_hash": sha256(content.encode()).hexdigest(),
        "updated_at_source": stamp,
        "fetched_at": stamp,
    }
    manifest = cast(
        "Json", json.loads((directory / "manifest.json").read_text("utf-8"))
    )
    manifest["export_id"] = str(manifest["export_id"]) + "-e2e-update"
    manifest["exported_at"] = stamp
    selection = cast("Json", manifest["selection"])
    if "exclude_export_ids" in selection:
        manifest["selection"] = selection | {
            "exclude_export_ids": [],
            "excluded_article_count": 0,
        }
    return str(first["article_id"]), write_batch([updated], manifest, out)


def vector_sanity(
    db: str, env: Mapping[str, str], probes: list[tuple[str, str]]
) -> Json:
    live = activate_live(env)
    embedder = live.embedder()
    identity = live.embedding_identity
    top1 = top5 = 0
    for article_id, title in probes:
        query = embedder.embed(title).values
        ranked = rows(
            db,
            """SELECT v.article_id::text FROM rag_current_vectors v
            JOIN rag_article_current cur ON cur.article_id = v.article_id
                AND cur.content_hash = v.content_hash
                AND cur.active_index_generation = v.generation
            JOIN rag_index_generations g ON g.generation = v.generation
            WHERE g.embedding_model = %(model)s AND g.embedding_version = %(version)s
            ORDER BY v.embedding <=> %(q)s::vector(1536) LIMIT 50""",
            {
                "model": identity.model,
                "version": identity.version,
                "q": vector_literal(query),
            },
        )
        order = list(dict.fromkeys(r[0] for r in ranked))
        top1 += order[:1] == [article_id]
        top5 += article_id in order[:5]
    return {
        "probes": len(probes),
        "title_query_top1_article_hit": top1,
        "title_query_top5_article_hit": top5,
        "query_embedding_requests": live.meter.requests,
        "query_embedding_tokens": live.meter.reported_tokens,
        "note": "sanity only: queries are the articles' own titles",
    }


async def chat(
    db: str, env: Mapping[str, str], questions: list[str], executor
) -> list[Json]:  # noqa: ANN001
    runtime = runtime_from_environment({})
    app = create_app(runtime, news_runtime(env, runtime))
    out: list[Json] = []
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://e2e"
    ) as client:
        session = await client.post("/api/v1/sessions")
        owner = {"Authorization": f"Bearer {session.json()['session_token']}"}
        for question in questions:
            created = await client.post(
                "/api/v1/conversations", json={"scope": {"type": "all"}}, headers=owner
            )
            conversation = created.json()["conversation_id"]
            submitted = await client.post(
                f"/api/v1/conversations/{conversation}/runs",
                json={"question": question},
                headers=owner,
            )
            run_id = submitted.json()["run_id"]
            started = time.perf_counter()
            claimed = executor.claim("e2e-worker", 1)
            status = executor.execute(claimed[0]).status if claimed else "not_claimed"
            seconds = time.perf_counter() - started
            run = (await client.get(f"/api/v1/runs/{run_id}", headers=owner)).json()
            out.append(
                {
                    "run_id": run_id,
                    "worker_status": status,
                    "status": run["status"],
                    "outcome": run.get("outcome"),
                    "failure_code": (run.get("error") or {}).get("code"),
                    "failure_reason": (run.get("error") or {}).get("reason"),
                    "seconds": round(seconds, 2),
                    "citations": check_citations(db, run),
                    "usage": run.get("usage"),
                }
            )
    return out


def check_citations(db: str, run: Json) -> Json:
    citations = cast("list[Json]", run.get("citations") or [])
    exact = current = 0
    for item in citations:
        span = cast("Json", item["span"])
        found = rows(
            db,
            """SELECT substr(d.normalized_content, %(s)s + 1, %(n)s),
                      cur.content_hash = d.content_hash
            FROM rag_article_documents d
            JOIN rag_article_current cur ON cur.article_id = d.article_id
            WHERE d.article_id = %(a)s AND d.content_hash = %(h)s""",
            {
                "a": item["article_id"],
                "h": item["article_version_id"],
                "s": span["start_offset"],
                "n": cast("int", span["end_offset"])
                - cast("int", span["start_offset"]),
            },
        )
        if found and found[0][0] == span["excerpt"]:
            exact += 1
        if found and found[0][1]:
            current += 1
    return {
        "count": len(citations),
        "exact_slice": exact,
        "current_revision": current,
        "article_ids": sorted({str(item["article_id"]) for item in citations}),
    }


class ScriptedTransport:
    """Every call answers with one scripted failure (no network)."""

    def __init__(self, failure: str) -> None:
        self.failure = failure
        self.calls = 0

    def post_json(
        self,
        url: str,
        headers: Mapping[str, str],
        payload: Mapping[str, object],
        timeout_seconds: float,
    ) -> TransportResponse:
        del url, headers, payload, timeout_seconds
        self.calls += 1
        if self.failure == "timeout":
            raise TransportTimeoutError
        if self.failure == "invalid_json":
            return TransportResponse(200, b"{not json")
        return TransportResponse(int(self.failure), b'{"error":"scripted"}')


def main() -> None:
    db, v1_dir, v2_dir, out_dir = sys.argv[1:5]
    count = int(sys.argv[5]) if len(sys.argv) > 5 else 15
    require_eval_database(db)
    env = base_env(db)
    key = read_api_key_file(Path(env["EVENTLENS_OPENAI_API_KEY_FILE"])).value
    report: Json = {"schema": "live-e2e-report.v1", "per_export": count}
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        v1 = subset(Path(v1_dir), count, work / "v1")
        v2 = subset(Path(v2_dir), count, work / "v2")
        report["import_first"] = [import_batch(db, v1), import_batch(db, v2)]
        report["rebuild_fixture_old_data"] = rebuild(env, "fixture")
        report["identity_before_reindex"] = [list(r) for r in rows(db, ACTIVE_IDENTITY)]
        report["rebuild_live_reindex"] = rebuild(env, "live")
        report["rebuild_live_repeat"] = rebuild(env, "live")
        report["import_repeat"] = [import_batch(db, v1), import_batch(db, v2)]
        report["rebuild_after_repeat_import"] = rebuild(env, "live")
        updated_id, update = update_one(Path(v2_dir), work / "update")
        report["update_import"] = import_batch(db, update)
        report["rebuild_after_update"] = rebuild(env, "live")
        report["identity_after"] = [list(r) for r in rows(db, ACTIVE_IDENTITY)]
        report["updated_article"] = {
            "article_id": updated_id,
            "revisions": scalar(
                db,
                "SELECT count(*) FROM rag_article_documents WHERE article_id = %(a)s",
                {"a": updated_id},
            ),
            "current_vectors_of_old_revision": scalar(
                db,
                """SELECT count(*) FROM rag_current_vectors v
                JOIN rag_article_current cur ON cur.article_id = v.article_id
                WHERE v.article_id = %(a)s AND v.content_hash <> cur.content_hash""",
                {"a": updated_id},
            ),
        }
        titles = rows(
            db,
            """SELECT d.article_id::text, d.title FROM rag_article_current cur
            JOIN rag_article_documents d ON d.article_id = cur.article_id
                AND d.content_hash = cur.content_hash
            WHERE cur.tombstoned_at IS NULL ORDER BY d.article_id LIMIT 8""",
        )
        report["vector_sanity"] = vector_sanity(db, env, [(r[0], r[1]) for r in titles])
        questions = [f"{title}: điều gì đã xảy ra?" for _, title in titles[:3]]
        live_executor = build_run_executor(db, env)
        report["chat_live"] = asyncio.run(
            chat(db, env, [*questions, UNANSWERABLE], live_executor)
        )
        failures: dict[str, Json] = {}
        for failure in ("500", "429", "timeout", "invalid_json"):
            transport = ScriptedTransport(failure)
            executor = build_run_executor(
                db, env, live=activate_live(env, transport=transport)
            )
            runs = asyncio.run(chat(db, env, [questions[0]], executor))
            failures[failure] = {
                "status": runs[0]["status"],
                "failure_code": runs[0]["failure_code"],
                "failure_reason": runs[0]["failure_reason"],
                "provider_calls": transport.calls,
            }
        report["provider_failures"] = failures
    leaks = scalar(
        db,
        """SELECT count(*) FROM (
            SELECT r::text AS t FROM rag_query_runs r
            UNION ALL SELECT m::text FROM rag_messages m) x
        WHERE position(%(k)s IN t) > 0""",
        {"k": key},
    )
    rendered = json.dumps(report, ensure_ascii=False, default=str, sort_keys=True)
    report["key_leaks"] = {"db_rows": leaks, "report": int(key in rendered)}
    target = Path(out_dir)
    target.mkdir(parents=True, exist_ok=True)
    text = json.dumps(report, ensure_ascii=False, indent=1, default=str, sort_keys=True)
    (target / "report.json").write_text(text + "\n", "utf-8")
    print(text)


if __name__ == "__main__":
    main()
