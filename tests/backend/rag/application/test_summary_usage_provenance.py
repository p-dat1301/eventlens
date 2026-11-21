"""Summary token usage (R3) and model provenance (R4), adapter → publication.

docs/review-repo-20261104.md: a provider response with ``prompt_tokens=-100``
and ``completion_tokens=true`` was published as usage ``{-100, 1}``, and a
response from an unexpected model was published under the configured
identity. Policy (docs/news-backend.md, "Summary usage and provenance"):

* usage is either ``reported`` (strict non-negative integers, consistent
  ``total_tokens``) or ``missing``/``invalid`` with no numbers stored; a usage
  problem never discards a valid summary and never triggers a second call;
* the reported model must be the configured model or an explicitly
  configured alias; anything else fails the job with ``model_mismatch``
  (non-retryable, nothing published); no reported model is recorded as
  ``not_reported``.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass, field

import pytest

from backend.rag.application.use_cases.summarize import SummarySteps
from backend.rag.domain.summary import SummaryResult
from backend.rag.domain.synthesis import ProviderUsage, UsageStatus
from backend.rag.domain.work_jobs import JobKind
from backend.rag.infra.llm.openai_synthesis import TransportResponse
from backend.rag.infra.llm.summarizers import OpenAICompatibleSummarizer
from backend.rag.workflows.summarization.workflow import SummaryRunner
from news_support import CONTENT, MemoryQueue, MemorySummaries

MODEL = "expected-model"
VERSION = "expected-model@2026-10"
ABSENT = object()


@dataclass(slots=True)
class Transport:
    """Returns one scripted body per call; counts calls."""

    bodies: list[bytes]
    calls: int = 0
    payloads: list[dict[str, object]] = field(default_factory=list[dict[str, object]])

    def post_json(
        self,
        url: str,
        headers: Mapping[str, str],
        payload: Mapping[str, object],
        timeout_seconds: float,
    ) -> TransportResponse:
        del url, headers, timeout_seconds
        self.payloads.append(dict(payload))
        body = self.bodies[min(self.calls, len(self.bodies) - 1)]
        self.calls += 1
        return TransportResponse(200, body)


def _body(content: str, *, model: object = MODEL, usage: object = ABSENT) -> bytes:
    draft = {
        "summary": content,
        "key_points": [{"text": content, "evidence": [{"quote": content}]}],
    }
    body: dict[str, object] = {
        "choices": [
            {
                "message": {"role": "assistant", "content": json.dumps(draft)},
                "finish_reason": "stop",
            }
        ]
    }
    if model is not ABSENT:
        body["model"] = model
    if usage is not ABSENT:
        body["usage"] = usage
    return json.dumps(body).encode()


@dataclass(frozen=True, slots=True)
class Flow:
    status: str
    failure: str | None
    repo: MemorySummaries
    transport: Transport

    @property
    def result(self) -> SummaryResult:
        assert len(self.repo.published) == 1, self.status
        return self.repo.published[0][2]


def _flow(
    *,
    model: object = MODEL,
    usage: object = ABSENT,
    aliases: frozenset[str] | None = None,
    jobs: int = 1,
) -> Flow:
    queue = MemoryQueue()
    repo = MemorySummaries(queue)
    sources = [repo.add(f"{CONTENT} Bài {index}.") for index in range(jobs)]
    for source in sources:
        _ = queue.add(JobKind.SUMMARY, source.article_id, source.content_hash)
    transport = Transport(
        [_body(source.content, model=model, usage=usage) for source in sources]
    )
    adapter = OpenAICompatibleSummarizer(
        transport,
        "https://models.invalid/v1",
        MODEL,
        VERSION,
        reported_aliases=aliases or frozenset(),
    )
    report = SummaryRunner(SummarySteps(repo, adapter, queue)).run(jobs, "w")
    first = report.outcomes[0]
    return Flow(first.status, first.code, repo, transport)


# --- R3: usage ----------------------------------------------------------------


def test_valid_usage_is_published_as_reported() -> None:
    flow = _flow(usage={"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10})
    assert flow.status == "published"
    assert flow.result.usage == ProviderUsage(input_tokens=7, output_tokens=3)
    assert flow.result.usage_status is UsageStatus.REPORTED


@pytest.mark.parametrize(
    "usage",
    [
        {"prompt_tokens": -100, "completion_tokens": 3},
        {"prompt_tokens": 7, "completion_tokens": True},
        {"prompt_tokens": 7.0, "completion_tokens": 3},
        {"prompt_tokens": 7.5, "completion_tokens": 3},
        {"prompt_tokens": "7", "completion_tokens": 3},
        {"prompt_tokens": 7, "completion_tokens": None},
        {"prompt_tokens": 7},
        {"completion_tokens": 3},
        {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 11},
        {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": True},
        "1000 tokens",
        [7, 3],
        {},
    ],
    ids=[
        "negative",
        "boolean",
        "integral-float",
        "float",
        "numeric-string",
        "null-field",
        "missing-completion",
        "missing-prompt",
        "total-mismatch",
        "boolean-total",
        "string-usage",
        "list-usage",
        "empty-object",
    ],
)
def test_invalid_usage_keeps_the_summary_and_stores_no_numbers(usage: object) -> None:
    flow = _flow(usage=usage)
    assert flow.status == "published"
    assert flow.result.usage is None
    assert flow.result.usage_status is UsageStatus.INVALID
    assert flow.transport.calls == 1  # never a second call to repair usage


@pytest.mark.parametrize("usage", [ABSENT, None], ids=["absent", "null"])
def test_missing_usage_is_missing_not_zero(usage: object) -> None:
    flow = _flow(usage=usage)
    assert flow.status == "published"
    assert flow.result.usage is None
    assert flow.result.usage_status is UsageStatus.MISSING


def test_bad_usage_never_stops_the_worker() -> None:
    flow = _flow(usage={"prompt_tokens": -1, "completion_tokens": 3}, jobs=3)
    assert len(flow.repo.published) == 3
    assert all(r.usage is None for _, _, r in flow.repo.published)


# --- R4: provenance -----------------------------------------------------------


def test_matching_model_is_recorded_with_the_configured_identity() -> None:
    flow = _flow(usage={"prompt_tokens": 7, "completion_tokens": 3})
    assert flow.status == "published"
    assert flow.result.reported_model == MODEL
    assert flow.result.model_match == "exact"
    identity = flow.repo.identities[0]
    assert (identity.model_id, identity.model_version) == (MODEL, VERSION)
    assert flow.transport.payloads[0]["model"] == MODEL  # requested model


def test_configured_alias_is_accepted_and_recorded_as_alias() -> None:
    flow = _flow(
        model="expected-model-2026-10-01",
        aliases=frozenset({"expected-model-2026-10-01"}),
    )
    assert flow.status == "published"
    assert flow.result.reported_model == "expected-model-2026-10-01"
    assert flow.result.model_match == "alias"


def test_unexpected_model_is_refused_not_published_under_the_configured_name() -> None:
    flow = _flow(model="unexpected-model")
    assert flow.status == "failed"
    assert flow.failure == "model_mismatch"
    assert flow.repo.published == []
    assert flow.transport.calls == 1  # not retried


def test_alias_list_is_explicit_not_a_prefix_match() -> None:
    flow = _flow(
        model="expected-model-2026-11-01",
        aliases=frozenset({"expected-model-2026-10-01"}),
    )
    assert flow.status == "failed"
    assert flow.failure == "model_mismatch"


def test_provider_without_a_model_field_is_recorded_as_not_reported() -> None:
    flow = _flow(model=ABSENT)
    assert flow.status == "published"
    assert flow.result.reported_model is None
    assert flow.result.model_match == "not_reported"


def test_guard_non_string_model_is_malformed_output() -> None:
    """Existing guard (was already enforced before R4)."""
    flow = _flow(model=42)
    assert flow.status == "failed"
    assert flow.failure == "malformed_output"
