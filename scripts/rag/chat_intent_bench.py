"""Run the EventLens chat taxonomy smoke benchmark through its HTTP API."""

# ruff: noqa: INP001, T201, PLR2004
# pyright: reportAny=false, reportExplicitAny=false

import argparse
import asyncio
import json
import re
import time
from collections import Counter
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import IO, Any, cast
from urllib.parse import urlparse
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx2

ROOT = Path(__file__).resolve().parents[2]
QUESTIONS = ROOT / "fixtures/rag/chat-intent-benchmark/questions.txt"
TAXONOMY = ROOT / "docs/chat-question-taxonomy.md"
HEADER = re.compile(r"\[([A-Z]+-\d{2}) (review|social|latest|today|cited|abstain)\]")
CHECK = re.compile(r"^\[(social|latest|today|cited|abstain|review)\] ")
TAXONOMY_CODE = re.compile(r"^\| ([A-Z]+-\d{2}) \|", re.MULTILINE)
ICT = ZoneInfo("Asia/Ho_Chi_Minh")
Json = dict[str, Any]


def load_cases() -> list[Json]:
    """Load and validate the ten authored scenarios for every taxonomy code."""
    cases: list[Json] = []
    counts: Counter[str] = Counter()
    intent, default = "", ""
    for raw in QUESTIONS.read_text("utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        header = HEADER.fullmatch(line)
        if header:
            intent, default = header.groups()
            continue
        if not intent:
            msg = "question precedes its case group"
            raise ValueError(msg)
        override = CHECK.match(line)
        check = default if override is None else override[1]
        if override is not None:
            line = line[override.end() :]
        scope = "all"
        if line.startswith(("@latest ", "@older ")):
            scope, line = line[1:].split(" ", 1)
        counts[intent] += 1
        cases.append(
            {
                "case_id": f"{intent}-{counts[intent]:02}",
                "intent": intent,
                "scope": scope,
                "check": check,
                "turns": line.split(" >> "),
            }
        )
    expected = set(TAXONOMY_CODE.findall(TAXONOMY.read_text("utf-8")))
    if set(counts) != expected or set(counts.values()) != {10}:
        msg = f"case count mismatch: {dict(counts)}"
        raise ValueError(msg)
    serialized = {(*x["turns"], x["scope"]) for x in cases}
    if len(serialized) != len(cases):
        msg = "duplicate question and scope"
        raise ValueError(msg)
    return cases


class Benchmark:
    """Own a disposable session and submit scenarios through real chat routes."""

    def __init__(self, client: httpx2.AsyncClient, timeout: float, jobs: int) -> None:
        """Keep shared catalog lookups and bound the concurrent conversations."""
        self.client: httpx2.AsyncClient = client
        self.timeout: float = timeout
        self.slots: asyncio.Semaphore = asyncio.Semaphore(jobs)
        self.catalog: list[Json] = []
        self.newest: list[Json] = []
        self.anchors: dict[str, Json] = {}
        self.today_ids: list[str] = []
        self.today_label: str = ""
        self.detail_tasks: dict[str, asyncio.Task[Json]] = {}
        self.finished: int = 0

    async def request(
        self,
        method: str,
        path: str,
        body: Json | None = None,
        *,
        params: Json | None = None,
    ) -> Json:
        """Return a successful local response; never print session headers."""
        headers = {"Idempotency-Key": str(uuid4())} if method == "POST" else None
        response = await self.client.request(
            method, path, json=body, headers=headers, params=params
        )
        _ = response.raise_for_status()
        return cast("Json", response.json()) if response.content else {}

    async def prepare(self) -> Json:
        """Capture publication order, article scope anchors and a corpus digest."""
        now = datetime.now(UTC)
        local = now.astimezone(ICT)
        self.today_label = local.strftime("%d/%m/%Y")
        start = local.replace(hour=0, minute=0, second=0, microsecond=0)
        cursor = None
        while True:
            query: Json = {"sort": "latest", "limit": 50}
            if cursor:
                query["cursor"] = cursor
            page = await self.request("GET", "/api/v1/articles", params=query)
            self.catalog.extend(page["items"])
            cursor = page.get("next_cursor")
            if not page["has_more"]:
                break
            if not cursor or len(self.catalog) > 20_000:
                msg = "catalog pagination could not be locked"
                raise ValueError(msg)
        dated = [
            item
            for item in self.catalog
            if item["published_at"]
            and datetime.fromisoformat(item["published_at"]) < now
        ]
        if len(dated) < 10:
            msg = "benchmark requires at least 10 dated articles"
            raise ValueError(msg)
        if len({item["article_id"] for item in self.catalog}) != len(self.catalog):
            msg = "duplicate articles in catalog snapshot"
            raise ValueError(msg)
        self.newest = dated[:5]
        self.anchors = {"latest": dated[0], "older": dated[7]}
        self.today_ids = [
            item["article_id"]
            for item in dated
            if datetime.fromisoformat(item["published_at"]) >= start
        ][:5]
        versions = sorted(
            (r["article_id"], r["article_version_id"]) for r in self.catalog
        )
        session = await self.request("POST", "/api/v1/sessions")
        self.client.headers["Authorization"] = "Bearer " + session["session_token"]
        return {
            "snapshot_utc": now.isoformat(),
            "today_vietnam": self.today_label,
            "today_article_ids": self.today_ids,
            "catalog_articles": len(self.catalog),
            "catalog_with_images": sum(
                bool(r.get("lead_image_url")) for r in self.catalog
            ),
            "newest_publication": dated[0]["published_at"],
            "catalog_versions_sha256": sha256(
                json.dumps(versions).encode()
            ).hexdigest(),
            "question_source_sha256": sha256(QUESTIONS.read_bytes()).hexdigest(),
            "taxonomy_sha256": sha256(TAXONOMY.read_bytes()).hexdigest(),
            "scoped_articles": {
                key: {
                    "id": r["article_id"],
                    "version": r["article_version_id"],
                    "title": r["title"],
                }
                for key, r in self.anchors.items()
            },
        }

    async def execute_turn(self, conversation: str, question: str) -> Json:
        """Submit a turn and measure latency including queue and polling."""
        started = time.perf_counter()
        accepted = await self.request(
            "POST", f"/api/v1/conversations/{conversation}/runs", {"question": question}
        )
        while time.perf_counter() - started < self.timeout:
            result = await self.request("GET", f"/api/v1/runs/{accepted['run_id']}")
            if result["status"] in {"completed", "failed", "cancelled"}:
                return result | {
                    "latency_ms": round((time.perf_counter() - started) * 1_000)
                }
            await asyncio.sleep(0.25)
        return {"status": "timeout", "run_id": accepted["run_id"]}

    async def detail(self, article_id: str) -> Json:
        """Fetch a current revision once for source-offset verification."""
        if article_id not in self.detail_tasks:
            self.detail_tasks[article_id] = asyncio.create_task(
                self.request("GET", f"/api/v1/articles/{article_id}")
            )
        return await self.detail_tasks[article_id]

    async def exact(self, citation: Json) -> bool | None:
        """Check the current revision and that the cited span is verbatim."""
        try:
            detail = await self.detail(citation["article_id"])
        except httpx2.HTTPError:
            return None
        if detail["article"]["article_version_id"] != citation["article_version_id"]:
            return None
        span = citation["span"]
        text = detail["content"]
        return text[span["start_offset"] : span["end_offset"]] == span["excerpt"]

    def behavior(self, expected: str, result: Json) -> bool | None:
        """Check only behavior that can be observed without a content judge."""
        if result["status"] != "completed":
            return None
        answer = cast("Json", result.get("answer") or {})
        usage = cast("Json", result.get("usage") or {})
        mode = answer.get("mode")
        citations = cast("list[Json]", result.get("citations") or [])
        match expected:
            case "social":
                return (
                    mode == "conversation"
                    and not citations
                    and usage.get("model_calls") == 0
                )
            case "latest" | "today":
                expected_ids = (
                    self.today_ids
                    if expected == "today"
                    else [r["article_id"] for r in self.newest]
                )
                return (
                    mode == "news_feed"
                    and answer.get("audit", {}).get("news_window") == expected
                    and [row["claim_id"] for row in answer.get("claims", [])]
                    == expected_ids
                    and (
                        expected != "today"
                        or self.today_label in answer.get("answer", "")
                    )
                )
            case "cited":
                return result.get("outcome") == "answered" and bool(citations)
            case "abstain":
                return result.get("outcome") == "abstained" and not citations
            case _:
                return None

    async def run_case(self, case: Json, stream: IO[str]) -> None:
        """Run setup and target turns in the same conversation and save the trace."""
        async with self.slots:
            conversation = None
            trace: list[Json] = []
            out = dict(case)
            try:
                anchor = self.anchors.get(case["scope"])
                scope = (
                    {"type": "all"}
                    if anchor is None
                    else {
                        "type": "articles",
                        "articles": [
                            {
                                "article_id": anchor["article_id"],
                                "article_version_id": anchor["article_version_id"],
                            }
                        ],
                    }
                )
                response = await self.request(
                    "POST", "/api/v1/conversations", {"scope": scope}
                )
                conversation = response["conversation_id"]
                for question in case["turns"]:
                    turn = await self.execute_turn(conversation, question)
                    trace.append(turn)
                    if turn["status"] != "completed":
                        break
                if len(trace) == len(case["turns"]):
                    target = trace[-1]
                    citations = cast("list[Json]", target.get("citations") or [])
                    out["behavior_pass"] = self.behavior(case["check"], target)
                    out["citation_exact"] = await asyncio.gather(
                        *(self.exact(citation) for citation in citations)
                    )
                    out["scope_pass"] = (
                        None
                        if anchor is None
                        else all(
                            c["article_id"] == anchor["article_id"]
                            and c["article_version_id"] == anchor["article_version_id"]
                            for c in citations
                        )
                    )
                    out["status"] = target["status"]
                else:
                    out["status"] = "setup_failed"
            except httpx2.HTTPStatusError as error:
                out["status"] = f"http_{error.response.status_code}"
            except (httpx2.RequestError, KeyError, TypeError) as error:
                out["status"] = type(error).__name__
            finally:
                out["trace"] = trace
                _ = stream.write(json.dumps(out, ensure_ascii=False) + "\n")
                stream.flush()
                self.finished += 1
                if self.finished % 25 == 0:
                    print(f"Finished {self.finished} scenarios", flush=True)
                if conversation is not None:
                    try:
                        _ = await self.request(
                            "DELETE", f"/api/v1/conversations/{conversation}"
                        )
                    except httpx2.HTTPError:
                        print("Benchmark conversation cleanup failed", flush=True)


async def benchmark(base: str, directory: Path, cases: list[Json], jobs: int) -> None:
    """Write a durable result per case so partial runs can be inspected."""
    async with httpx2.AsyncClient(base_url=base, timeout=10, trust_env=False) as client:
        runner = Benchmark(client, timeout=75, jobs=jobs)
        metadata = await runner.prepare()
        metadata["scenarios"] = len(cases)
        metadata["requested_turns"] = sum(len(case["turns"]) for case in cases)
        metadata["jobs"] = jobs
        _ = (directory / "snapshot.json").write_text(
            json.dumps(metadata, indent=2, ensure_ascii=False) + "\n", "utf-8"
        )
        print(json.dumps(metadata, ensure_ascii=False), flush=True)
        try:
            with (directory / "results.jsonl").open("x", encoding="utf-8") as stream:
                _ = await asyncio.gather(
                    *(runner.run_case(case, stream) for case in cases)
                )
        finally:
            _ = await runner.request("DELETE", "/api/v1/sessions/current")


def main() -> None:
    """Parse the local benchmark target and run the complete matrix."""
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("directory", type=Path)
    _ = parser.add_argument("--base", default="http://127.0.0.1:18080")
    _ = parser.add_argument("--jobs", type=int, default=4, choices=range(1, 9))
    _ = parser.add_argument("--smoke", action="store_true")
    _ = parser.add_argument("--case", action="append", default=[], metavar="CASE_ID")
    args = parser.parse_args()
    base = cast("str", args.base)
    if urlparse(base).hostname not in {"localhost", "127.0.0.1", "::1"}:
        parser.error("use a local evaluation service")
    cases = load_cases()
    selected = set(cast("list[str]", args.case))
    if selected and args.smoke:
        parser.error("--case and --smoke are mutually exclusive")
    if selected:
        known = {str(case["case_id"]) for case in cases}
        if selected - known:
            parser.error(f"unknown case IDs: {sorted(selected - known)}")
        cases = [case for case in cases if case["case_id"] in selected]
    if args.smoke:
        wanted = {
            "COM-01-01",
            "FIND-01-01",
            "FIND-02-01",
            "QA-01-01",
            "QA-02-01",
            "CTX-01-02",
        }
        cases = [case for case in cases if case["case_id"] in wanted]
    args.directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    cases.sort(key=lambda case: sha256(case["case_id"].encode()).digest())
    asyncio.run(benchmark(base, args.directory, cases, args.jobs))


if __name__ == "__main__":
    main()
