"""Summarize a chat benchmark run without treating citation checks as accuracy."""

# ruff: noqa: INP001, T201
# pyright: reportAny=false, reportExplicitAny=false

import argparse
import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, cast

Json = dict[str, Any]


def _quantile(values: list[int], p: float) -> int | None:
    return None if not values else sorted(values)[math.ceil(len(values) * p) - 1]


def _totals(cases: list[Json]) -> Json:
    targets = [
        case["trace"][-1]
        for case in cases
        if len(case["trace"]) == len(case["turns"]) and case["trace"]
    ]
    complete = [turn for turn in targets if turn["status"] == "completed"]
    turns = [turn for case in cases for turn in case["trace"]]
    usage = [cast("Json", turn.get("usage") or {}) for turn in turns]
    citations = [exact for case in cases for exact in case.get("citation_exact", [])]
    latencies = [turn["latency_ms"] for turn in complete if "latency_ms" in turn]
    return {
        "scenarios": len(cases),
        "observed_turns": len(turns),
        "status": dict(Counter(case["status"] for case in cases)),
        "outcome": dict(Counter(turn.get("outcome") for turn in complete)),
        "answer_modes": dict(
            Counter(
                cast("Json", turn.get("answer") or {}).get("mode") for turn in complete
            )
        ),
        "failure_codes": dict(
            Counter(
                (turn["error"]["code"] + ":" + str(turn["error"].get("reason")))
                for turn in turns
                if turn.get("error")
            )
        ),
        "behavior_expected": sum(case["check"] != "review" for case in cases),
        "behavior_checked": sum(
            case.get("behavior_pass") is not None for case in cases
        ),
        "behavior_pass": sum(case.get("behavior_pass") is True for case in cases),
        "scoped_with_citations": sum(
            bool(case.get("citation_exact")) and case.get("scope_pass") is not None
            for case in cases
        ),
        "scope_violations": sum(case.get("scope_pass") is False for case in cases),
        "citations": len(citations),
        "citations_verifiable": sum(exact is not None for exact in citations),
        "citations_exact": sum(exact is True for exact in citations),
        "target_latency_ms": {
            "n": len(latencies),
            "p50": _quantile(latencies, 0.50),
            "p95": _quantile(latencies, 0.95),
        },
        "recorded_usage": {
            "model_calls": sum(turn.get("model_calls") or 0 for turn in usage),
            "provider_input_tokens": sum(
                turn.get("provider_input_tokens") or 0 for turn in usage
            ),
            "provider_output_tokens": sum(
                turn.get("provider_output_tokens") or 0 for turn in usage
            ),
        },
    }


def summarize(directory: Path) -> Json:
    """Read the append-only result stream and calculate reproducible counts."""
    snapshot = cast("Json", json.loads((directory / "snapshot.json").read_bytes()))
    cases = [
        cast("Json", json.loads(line))
        for line in (directory / "results.jsonl").read_text("utf-8").splitlines()
    ]
    if len({case["case_id"] for case in cases}) != len(cases):
        msg = "duplicate case IDs in the result stream"
        raise ValueError(msg)
    by_intent: defaultdict[str, list[Json]] = defaultdict(list)
    by_check: defaultdict[str, list[Json]] = defaultdict(list)
    by_group: defaultdict[str, list[Json]] = defaultdict(list)
    for case in cases:
        by_intent[case["intent"]].append(case)
        by_check[case["check"]].append(case)
        by_group[case["intent"].split("-")[0]].append(case)
    return {
        "snapshot": snapshot,
        "finished": len(cases) == snapshot["scenarios"],
        "totals": _totals(cases),
        "by_group": {key: _totals(rows) for key, rows in sorted(by_group.items())},
        "by_check": {key: _totals(rows) for key, rows in sorted(by_check.items())},
        "by_intent": {key: _totals(rows) for key, rows in sorted(by_intent.items())},
    }


def main() -> None:
    """Print totals and optionally write the full report to the run directory."""
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("directory", type=Path)
    _ = parser.add_argument("--save", action="store_true")
    args = parser.parse_args()
    report = summarize(args.directory)
    if args.save:
        output = args.directory / "summary.json"
        _ = output.write_text(
            json.dumps(report, indent=2, ensure_ascii=False) + "\n", "utf-8"
        )
    print(json.dumps({"finished": report["finished"], **report["totals"]}))


if __name__ == "__main__":
    main()
