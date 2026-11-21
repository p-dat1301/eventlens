"""OpenAI-compatible embeddings over an injected transport (mock-only in T6).

Implements the T3 ``EmbeddingPort`` unchanged; no new port or schema. Frozen
contract: ``POST {endpoint}{transport.embeddings_path}`` with body
``{"model", "input"}``; status 200 only; exactly one ``data`` item whose
``embedding`` has the approved dimension (1536) of finite numbers; the
reported model, when present, must equal the approved model ID or version.
One request per ``embed``, no retries, no redirects; failures raise
``EmbeddingProviderError`` with a stable ``ProviderFailureCode`` only.

``embed_many`` sends up to ``MAX_BATCH_INPUTS`` texts in one request (the
``input`` array form) and requires exactly one item per input, ``index`` in
order. Reported ``usage.prompt_tokens`` (indexing and query) accumulate in an
``EmbeddingMeter`` so cost reports use provider numbers, never estimates.
"""

import json
import math
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final, cast

from backend.rag.application.use_cases.activation import endpoint_allowed
from backend.rag.domain.activation import (
    ActivationDecision,
    ActivationPolicy,
    CanonicalEndpoint,
)
from backend.rag.domain.embedding import EmbeddingVector
from backend.rag.domain.synthesis_errors import (
    ActivationFailureCode,
    ProviderActivationError,
    ProviderFailureCode,
)
from backend.rag.infra.llm.openai_synthesis import (
    HTTP_OK,
    HTTP_REDIRECT_MAX,
    HTTP_REDIRECT_MIN,
    HTTP_SERVER_ERROR_MAX,
    HTTP_SERVER_ERROR_MIN,
    HTTP_TOO_MANY_REQUESTS,
    SynthesisTransport,
    TransportResponse,
    TransportTimeoutError,
)

DEFAULT_EMBEDDING_TIMEOUT_SECONDS: Final = 15.0
MAX_BATCH_INPUTS: Final = 64


class EmbeddingMeter:
    """Thread-safe totals of embedding requests and reported prompt tokens."""

    def __init__(self) -> None:
        """Start at zero."""
        self._lock: threading.Lock = threading.Lock()
        self.requests: int = 0
        self.inputs: int = 0
        self.reported_tokens: int = 0
        self.unreported_requests: int = 0

    def record(self, inputs: int, tokens: int | None) -> None:
        """Add one successful request."""
        with self._lock:
            self.requests += 1
            self.inputs += inputs
            if tokens is None:
                self.unreported_requests += 1
            else:
                self.reported_tokens += tokens


class EmbeddingProviderError(RuntimeError):
    """Embedding provider failure carrying only a stable code."""

    def __init__(self, reason: ProviderFailureCode) -> None:
        """Expose only the reason code."""
        super().__init__(reason.value)
        self.reason: ProviderFailureCode = reason


def _status(status: int) -> ProviderFailureCode | None:
    if status == HTTP_OK:
        return None
    if HTTP_REDIRECT_MIN <= status <= HTTP_REDIRECT_MAX:
        return ProviderFailureCode.REDIRECT_REJECTED
    if status == HTTP_TOO_MANY_REQUESTS:
        return ProviderFailureCode.RATE_LIMITED
    if HTTP_SERVER_ERROR_MIN <= status <= HTTP_SERVER_ERROR_MAX:
        return ProviderFailureCode.UNAVAILABLE
    return ProviderFailureCode.HTTP_STATUS


def _reject_constant(_: str) -> object:
    raise ValueError


def _decode(body: object) -> object:
    if isinstance(body, bytes | bytearray):
        try:
            body = bytes(body).decode("utf-8")
        except UnicodeDecodeError:
            return ProviderFailureCode.INVALID_JSON
    if not isinstance(body, str):
        return ProviderFailureCode.BAD_SHAPE
    try:
        decoded = cast("object", json.loads(body, parse_constant=_reject_constant))
    except (ValueError, RecursionError):
        return ProviderFailureCode.INVALID_JSON
    return decoded


def _as_dict(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict):
        return None
    items = cast("dict[object, object]", value)
    return {str(key): item for key, item in items.items()}


def _as_list(value: object) -> list[object] | None:
    return cast("list[object]", value) if isinstance(value, list) else None


def _values(raw: list[object] | None, dimension: int) -> tuple[float, ...] | None:
    if raw is None or len(raw) != dimension:
        return None
    values: list[float] = []
    for entry in raw:
        if isinstance(entry, bool) or not isinstance(entry, int | float):
            return None
        number = float(entry)
        if not math.isfinite(number):
            return None
        values.append(number)
    return tuple(values)


def _usage_tokens(body: dict[str, object]) -> int | None:
    usage = _as_dict(body.get("usage"))
    tokens = None if usage is None else usage.get("prompt_tokens")
    if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 0:
        return None
    return tokens


def _vectors(
    decoded: object, accepted: frozenset[str], dimension: int, count: int
) -> tuple[tuple[tuple[float, ...], ...], int | None] | ProviderFailureCode:
    """``count`` vectors in input order plus reported prompt tokens."""
    body = _as_dict(decoded)
    if body is None:
        return ProviderFailureCode.BAD_SHAPE
    reported = body.get("model")
    if reported is not None and reported not in accepted:
        return ProviderFailureCode.MODEL_MISMATCH
    data = _as_list(body.get("data"))
    if data is None or len(data) != count:
        return ProviderFailureCode.BAD_SHAPE
    vectors: list[tuple[float, ...]] = []
    for position, entry in enumerate(data):
        item = _as_dict(entry)
        index = None if item is None else item.get("index", position)
        if item is None or index != position:
            return ProviderFailureCode.BAD_SHAPE
        values = _values(_as_list(item.get("embedding")), dimension)
        if values is None:
            return ProviderFailureCode.BAD_SHAPE
        vectors.append(values)
    return tuple(vectors), _usage_tokens(body)


def _vector(
    decoded: object, accepted: frozenset[str], dimension: int
) -> tuple[float, ...] | ProviderFailureCode:
    body = _as_dict(decoded)
    if body is None:
        return ProviderFailureCode.BAD_SHAPE
    reported = body.get("model")
    if reported is not None and reported not in accepted:
        return ProviderFailureCode.MODEL_MISMATCH
    data = _as_list(body.get("data"))
    item = _as_dict(data[0]) if data is not None and len(data) == 1 else None
    raw = None if item is None else _as_list(item.get("embedding"))
    if raw is None or len(raw) != dimension:
        return ProviderFailureCode.BAD_SHAPE
    values: list[float] = []
    for entry in raw:
        if isinstance(entry, bool) or not isinstance(entry, int | float):
            return ProviderFailureCode.BAD_SHAPE
        number = float(entry)
        if not math.isfinite(number):
            return ProviderFailureCode.BAD_SHAPE
        values.append(number)
    return tuple(values)


def _reported_tokens(response: object) -> int | None:
    if not isinstance(response, TransportResponse) or response.status != HTTP_OK:
        return None
    body = _as_dict(_decode(response.body))
    return None if body is None else _usage_tokens(body)


@dataclass(frozen=True, slots=True)
class OpenAICompatibleEmbedder:
    """``EmbeddingPort`` adapter bound to an approved live activation."""

    transport: SynthesisTransport
    decision: ActivationDecision
    policy: ActivationPolicy
    timeout_seconds: float = DEFAULT_EMBEDDING_TIMEOUT_SECONDS
    meter: EmbeddingMeter = field(default_factory=EmbeddingMeter)
    _endpoint: CanonicalEndpoint = field(init=False, repr=False)
    _headers: Mapping[str, str] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        """Fail closed unless the decision is a consistent live approval."""
        decision = self.decision
        if (
            decision.mode != "live"
            or decision.policy_id != self.policy.policy_id
            or decision.embedding_model != self.policy.embedding_model
        ):
            raise ProviderActivationError(ActivationFailureCode.NOT_APPROVED)
        endpoint = decision.endpoint
        if endpoint is None or not endpoint_allowed(endpoint, self.policy.endpoints):
            raise ProviderActivationError(ActivationFailureCode.ENDPOINT_NOT_ALLOWED)
        if decision.api_key is None or not decision.api_key.value:
            raise ProviderActivationError(ActivationFailureCode.API_KEY_MISSING)
        if not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ProviderActivationError(ActivationFailureCode.POLICY_INVALID)
        object.__setattr__(self, "_endpoint", endpoint)
        object.__setattr__(
            self,
            "_headers",
            {
                "Authorization": f"Bearer {decision.api_key.value}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )

    def embed(self, text: str) -> EmbeddingVector:
        """POST once and validate model, dimension and finite values."""
        binding = self.decision.embedding_model
        payload = {"model": binding.model_id, "input": text}
        url = self._endpoint.url(self.policy.transport.embeddings_path)
        result: tuple[float, ...] | ProviderFailureCode
        tokens: int | None = None
        try:
            response = self.transport.post_json(
                url, self._headers, payload, self.timeout_seconds
            )
        except TransportTimeoutError:
            result = ProviderFailureCode.TIMEOUT
        except Exception:  # noqa: BLE001 - transport boundary: keep only a code
            result = ProviderFailureCode.UNAVAILABLE
        else:
            result = self._interpret(response)
            tokens = _reported_tokens(response)
        if isinstance(result, ProviderFailureCode):
            raise EmbeddingProviderError(result)
        self.meter.record(1, tokens)
        return EmbeddingVector(
            model=binding.model_id, version=binding.model_version, values=result
        )

    def embed_many(self, texts: Sequence[str]) -> tuple[EmbeddingVector, ...]:
        """Embed in order, ``MAX_BATCH_INPUTS`` texts per request, no retry."""
        binding = self.decision.embedding_model
        out: list[EmbeddingVector] = []
        for start in range(0, len(texts), MAX_BATCH_INPUTS):
            batch = list(texts[start : start + MAX_BATCH_INPUTS])
            out.extend(
                EmbeddingVector(binding.model_id, binding.model_version, values)
                for values in self._post_batch(batch)
            )
        return tuple(out)

    def _post_batch(self, batch: list[str]) -> tuple[tuple[float, ...], ...]:
        binding = self.decision.embedding_model
        url = self._endpoint.url(self.policy.transport.embeddings_path)
        payload = {"model": binding.model_id, "input": batch}
        result: object
        try:
            response = self.transport.post_json(
                url, self._headers, payload, self.timeout_seconds
            )
        except TransportTimeoutError:
            raise EmbeddingProviderError(ProviderFailureCode.TIMEOUT) from None
        except Exception:  # noqa: BLE001 - transport boundary: keep only a code
            raise EmbeddingProviderError(ProviderFailureCode.UNAVAILABLE) from None
        result = self._interpret_many(response, len(batch))
        if isinstance(result, ProviderFailureCode):
            raise EmbeddingProviderError(result)
        vectors, tokens = result
        self.meter.record(len(batch), tokens)
        return vectors

    def _interpret_many(
        self, response: object, count: int
    ) -> tuple[tuple[tuple[float, ...], ...], int | None] | ProviderFailureCode:
        if not isinstance(response, TransportResponse):
            return ProviderFailureCode.BAD_SHAPE
        code = _status(response.status)
        if code is not None:
            return code
        decoded = _decode(response.body)
        if isinstance(decoded, ProviderFailureCode):
            return decoded
        binding = self.decision.embedding_model
        if binding.embedding_dimension is None:
            return ProviderFailureCode.BAD_SHAPE
        accepted = frozenset({binding.model_id, binding.model_version})
        return _vectors(decoded, accepted, binding.embedding_dimension, count)

    def _interpret(self, response: object) -> tuple[float, ...] | ProviderFailureCode:
        if not isinstance(response, TransportResponse):
            return ProviderFailureCode.BAD_SHAPE
        code = _status(response.status)
        if code is not None:
            return code
        decoded = _decode(response.body)
        if isinstance(decoded, ProviderFailureCode):
            return decoded
        binding = self.decision.embedding_model
        dimension = binding.embedding_dimension
        if dimension is None:
            return ProviderFailureCode.BAD_SHAPE
        accepted = frozenset({binding.model_id, binding.model_version})
        return _vector(decoded, accepted, dimension)
