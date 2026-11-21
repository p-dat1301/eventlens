"""Live OpenAI wiring without network: key file, pinned trust, adapters."""

# pyright: reportAny=false, reportUnknownMemberType=false, reportUnknownLambdaType=false, reportUnknownArgumentType=false

from collections.abc import Callable
from pathlib import Path

import pytest

from backend.rag.application.synthesis_policies import (
    live_activation_policy,
    live_activation_policy_sha256,
    live_synthesis_policy,
)
from backend.rag.application.use_cases.index import EnsureGeneration
from backend.rag.composition import (
    FIXTURES as COMPOSITION_FIXTURES,
)
from backend.rag.composition import (
    NewsConfigurationError,
    generation_embeddings,
    live_activation_refusal,
)
from backend.rag.domain.article_document import ArticleDocument
from backend.rag.domain.embedding import EmbeddingIdentity
from backend.rag.domain.staging import StageRequest
from backend.rag.domain.synthesis_errors import (
    ActivationFailureCode,
    ProviderActivationError,
    ProviderFailureCode,
)
from backend.rag.domain.synthesis_policy import (
    HARD_MAX_INPUT_TOKENS,
    LivePricing,
)
from backend.rag.infra.embeddings.openai_embeddings import (
    MAX_BATCH_INPUTS,
    EmbeddingProviderError,
)
from backend.rag.infra.llm.byte_tokens import Utf8ByteTokenCounter
from backend.rag.infra.llm.openai_synthesis import TransportResponse
from backend.rag.infra.retrieval.memory_retrieval import load_fixture_articles
from backend.rag.infra.secrets import (
    API_KEY_FILE_ENV,
    SecretFileError,
    parse_api_key,
    resolve_provider_environ,
)
from backend.rag.live import LIVE_POLICY_PIN, activate_live
from provider_support import RecordingTransport, forbid_network, ok

KEY = "sk-live-canary-0123456789abcdefXYZ"


def key_file(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "openai.env"
    _ = path.write_text(text, encoding="utf-8")
    return path


def environ(path: Path, **overrides: str) -> dict[str, str]:
    env = {
        "EVENTLENS_OPENAI_BASE_URL": "https://api.openai.com/v1",
        "EVENTLENS_CHAT_MODEL": "gpt-4o",
        "EVENTLENS_EMBEDDING_MODEL": "text-embedding-3-small",
        API_KEY_FILE_ENV: str(path),
    }
    env.update(overrides)
    return env


def embedding_body(count: int, tokens: int = 7) -> dict[str, object]:
    return {
        "model": "text-embedding-3-small",
        "data": [
            {"index": index, "embedding": [0.01 * (index + 1)] * 1536}
            for index in range(count)
        ],
        "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
    }


# --- key file ---------------------------------------------------------------


def test_dotenv_reference_and_export_resolve_to_one_key() -> None:
    text = (
        "# local\n"
        f"export OPENAI_API_KEY={KEY}\n"
        "export EVENTLENS_RAG_SUMMARY_API_KEY=$OPENAI_API_KEY\n"
    )

    key = parse_api_key(text)

    assert key.value == KEY
    assert KEY not in repr(key)
    assert KEY not in str(key)


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        (
            f"OPENAI_API_KEY={KEY}\nEVENTLENS_OPENAI_API_KEY=sk-other-key-000000000000\n",
            "conflicting_keys",
        ),
        ("OPENAI_API_KEY=\n", "key_missing"),
        ("OTHER=1\n", "key_missing"),
        ("short\n", "key_malformed"),
        ("sk key with spaces inside it here\n", "key_malformed"),
    ],
)
def test_bad_key_files_fail_with_a_code_and_never_echo_values(
    text: str, reason: str
) -> None:
    with pytest.raises(SecretFileError) as caught:
        _ = parse_api_key(text)

    assert caught.value.reason == reason
    assert KEY not in str(caught.value)


def test_raw_secret_file_is_a_key(tmp_path: Path) -> None:
    resolved = resolve_provider_environ(
        {API_KEY_FILE_ENV: str(key_file(tmp_path, KEY + "\n"))}
    )

    assert resolved == {"EVENTLENS_OPENAI_API_KEY": KEY}


def test_key_and_key_file_together_are_ambiguous(tmp_path: Path) -> None:
    path = key_file(tmp_path, KEY)
    with pytest.raises(SecretFileError, match="key_and_key_file_both_set"):
        _ = resolve_provider_environ(
            {API_KEY_FILE_ENV: str(path), "EVENTLENS_OPENAI_API_KEY": KEY}
        )


# --- policies and trust -----------------------------------------------------


def test_live_policies_bind_real_prices_and_the_pinned_digest() -> None:
    policy, synthesis = live_activation_policy(), live_synthesis_policy()
    pricing = synthesis.pricing

    assert (
        policy.issuer,
        policy.policy_id,
        live_activation_policy_sha256(),
    ) == LIVE_POLICY_PIN
    assert policy.budget.synthesis_policy_id == synthesis.policy_id
    assert isinstance(pricing, LivePricing)
    assert (pricing.input_per_token, pricing.output_per_token) == (2_500, 10_000)
    assert pricing.embedding_per_token == 20
    budget = synthesis.budget
    full_call = (
        budget.max_input_tokens_per_request * pricing.input_per_token
        + budget.output_reservation_per_call * pricing.output_per_token
    )
    assert pricing.request_cost_cap == full_call
    assert budget.max_input_tokens_per_request <= HARD_MAX_INPUT_TOKENS


def test_live_activation_approves_only_with_pin_models_and_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    forbid_network(monkeypatch)
    path = key_file(tmp_path, f"OPENAI_API_KEY={KEY}\n")

    live = activate_live(environ(path), transport=RecordingTransport([]))

    assert live.decision.mode == "live"
    assert live.decision.endpoint is not None
    assert live.decision.endpoint.host == "api.openai.com"
    assert live.embedding_identity == EmbeddingIdentity(
        model="text-embedding-3-small",
        version="text-embedding-3-small",
        corpus_generation="eventlens-news.openai.v1",
    )
    assert KEY not in repr(live.decision)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (lambda env: env.pop(API_KEY_FILE_ENV), ActivationFailureCode.API_KEY_MISSING),
        (
            lambda env: env.update(EVENTLENS_CHAT_MODEL="gpt-4o-mini"),
            ActivationFailureCode.MODEL_MISMATCH,
        ),
        (
            lambda env: env.update(EVENTLENS_OPENAI_BASE_URL="https://evil.example/v1"),
            ActivationFailureCode.ENDPOINT_NOT_ALLOWED,
        ),
        # A sourced dotenv exports OPENAI_*; live mode treats it as an override.
        (
            lambda env: env.update(OPENAI_API_KEY=KEY),
            ActivationFailureCode.ENDPOINT_INVALID,
        ),
        (
            lambda env: env.update(HTTPS_PROXY="http://proxy.local:3128"),
            ActivationFailureCode.PROXY_NOT_ALLOWED,
        ),
    ],
)
def test_live_activation_fails_closed(
    tmp_path: Path,
    change: Callable[[dict[str, str]], object],
    reason: ActivationFailureCode,
) -> None:
    env = environ(key_file(tmp_path, KEY))
    _ = change(env)

    with pytest.raises(ProviderActivationError) as caught:
        _ = activate_live(env, transport=RecordingTransport([]))

    assert caught.value.reason is reason
    assert live_activation_refusal(env) == reason.value


def test_unpinned_policy_digest_is_untrusted(tmp_path: Path) -> None:
    pins = frozenset({(LIVE_POLICY_PIN[0], LIVE_POLICY_PIN[1], "0" * 64)})

    with pytest.raises(ProviderActivationError) as caught:
        _ = activate_live(
            environ(key_file(tmp_path, KEY)), RecordingTransport([]), pins
        )

    assert caught.value.reason is ActivationFailureCode.UNTRUSTED_ISSUER


def test_live_activation_refusal_is_empty_when_approved(tmp_path: Path) -> None:
    assert live_activation_refusal(environ(key_file(tmp_path, KEY))) == ""


# --- tokenizer ---------------------------------------------------------------


def test_byte_counter_bounds_and_prefixes_on_code_points() -> None:
    counter = Utf8ByteTokenCounter()
    text = "Hà Nội mưa 😀"

    assert counter.count(text) == len(text.encode())
    end = counter.prefix_end(text, 4)
    assert text[:end] == "Hà "  # "Hà " is 4 bytes; "N" would make 5
    assert counter.prefix_end(text, 0) == 0
    assert counter.prefix_end(text, 10_000) == len(text)
    assert counter.count(text[: counter.prefix_end(text, 13)]) <= 13


# --- embeddings ---------------------------------------------------------------


def test_embed_many_batches_in_order_and_meters_reported_tokens(
    tmp_path: Path,
) -> None:
    count = MAX_BATCH_INPUTS + 3
    transport = RecordingTransport(
        [ok(embedding_body(MAX_BATCH_INPUTS, 100)), ok(embedding_body(3, 5))]
    )
    live = activate_live(environ(key_file(tmp_path, KEY)), transport=transport)

    vectors = live.embedder().embed_many([f"đoạn {i}" for i in range(count)])

    assert len(vectors) == count
    assert vectors[-1].values[0] == pytest.approx(0.03)
    assert [len(call["payload"]["input"]) for call in transport.calls] == [64, 3]
    assert transport.calls[0]["url"] == "https://api.openai.com:443/v1/embeddings"
    assert transport.calls[0]["headers"]["Authorization"] == f"Bearer {KEY}"
    assert (live.meter.requests, live.meter.reported_tokens) == (2, 105)


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (ok(embedding_body(1)), ProviderFailureCode.BAD_SHAPE),  # 2 inputs asked
        (ok({}, status=429), ProviderFailureCode.RATE_LIMITED),
        (ok({}, status=503), ProviderFailureCode.UNAVAILABLE),
        (
            ok({**embedding_body(2), "model": "text-embedding-3-large"}),
            ProviderFailureCode.MODEL_MISMATCH,
        ),
    ],
)
def test_embed_many_failures_keep_only_a_code(
    tmp_path: Path, response: TransportResponse, reason: ProviderFailureCode
) -> None:
    live = activate_live(
        environ(key_file(tmp_path, KEY)), transport=RecordingTransport([response])
    )

    with pytest.raises(EmbeddingProviderError) as caught:
        _ = live.embedder().embed_many(["a", "b"])

    assert caught.value.reason is reason
    assert KEY not in str(caught.value)


def test_indexing_uses_one_batched_request_per_article(tmp_path: Path) -> None:
    def answer(
        url: str, headers: object, payload: dict[str, list[str]], timeout: float
    ) -> TransportResponse:
        del url, headers, timeout
        return ok(embedding_body(len(payload["input"])))

    transport = RecordingTransport([answer])
    live = activate_live(environ(key_file(tmp_path, KEY)), transport=transport)
    staged: list[StageRequest] = []

    class Staging:
        def find_complete(
            self, article: ArticleDocument, identity: EmbeddingIdentity
        ) -> int | None:
            del article, identity
            return None

        def stage(self, request: StageRequest) -> int:
            staged.append(request)
            return 1

    article = load_fixture_articles(COMPOSITION_FIXTURES)[0]
    result = EnsureGeneration(Staging(), live.embedder(), live.embedding_identity)
    _ = result.execute(article)

    assert len(transport.calls) == 1
    assert transport.calls[0]["payload"]["model"] == "text-embedding-3-small"
    assert len(staged[0].vectors) == len(transport.calls[0]["payload"]["input"])
    assert {v.version for v in staged[0].vectors} == {"text-embedding-3-small"}


def test_live_embeddings_refuse_instead_of_falling_back(tmp_path: Path) -> None:
    env = environ(
        key_file(tmp_path, KEY),
        EVENTLENS_RAG_EMBEDDING_PROVIDER="live",
        EVENTLENS_EMBEDDING_MODEL="text-embedding-3-large",
    )

    with pytest.raises(NewsConfigurationError, match="model_mismatch"):
        _ = generation_embeddings(env)
    assert generation_embeddings({})[1] == EmbeddingIdentity()
