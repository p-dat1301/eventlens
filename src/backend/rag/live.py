"""Live OpenAI provider wiring (composition-owned trust, one activation).

Live mode exists only through ``activate_live``: the bundled live activation
policy must match ``LIVE_POLICY_PIN`` (issuer, policy ID and the sha256 of the
exact file bytes, pinned here in code), and every ``evaluate_activation`` check
must pass against the environment. Editing the policy file therefore disables
live mode until this pin is reviewed and updated. The key comes from
``EVENTLENS_OPENAI_API_KEY_FILE`` (or ``EVENTLENS_OPENAI_API_KEY``) and lives
only inside the ``ActivationDecision``; adapters receive it from there.

Required environment (configuration checked by the policy, never permission):
``EVENTLENS_OPENAI_BASE_URL=https://api.openai.com/v1``,
``EVENTLENS_CHAT_MODEL=gpt-4o``,
``EVENTLENS_EMBEDDING_MODEL=text-embedding-3-small`` and the key (file).
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Final

from backend.rag.application.synthesis_policies import (
    live_activation_policy,
    live_activation_policy_sha256,
    live_synthesis_policy,
)
from backend.rag.application.use_cases.activation import activate
from backend.rag.domain.activation import ActivationDecision, ActivationPolicy
from backend.rag.domain.embedding import EmbeddingIdentity
from backend.rag.domain.synthesis_policy import LivePricing, SynthesisPolicy
from backend.rag.infra.access.trust import PinnedIssuers
from backend.rag.infra.embeddings.openai_embeddings import (
    EmbeddingMeter,
    OpenAICompatibleEmbedder,
)
from backend.rag.infra.llm.byte_tokens import Utf8ByteTokenCounter
from backend.rag.infra.llm.http_transport import UrllibJsonTransport
from backend.rag.infra.llm.openai_synthesis import (
    OpenAICompatibleSynthesizer,
    SynthesisTransport,
)
from backend.rag.infra.llm.summarizers import OpenAICompatibleSummarizer
from backend.rag.infra.secrets import resolve_provider_environ

LIVE_POLICY_PIN: Final = (
    "eventlens-live-operator",
    "provider-activation.live.openai.v1",
    "270d198041635990694573a3462b9eb5bbd8b7295f35aff86d38ec9abad4bf19",
)
# Vectors of one live identity are comparable only with each other; changing
# the model, chunker or normalization yields a new identity and a reindex.
LIVE_CORPUS_GENERATION: Final = "eventlens-news.openai.v1"


@dataclass(frozen=True, slots=True)
class LiveProvider:
    """One approved live activation and the adapters bound to it."""

    decision: ActivationDecision
    policy: ActivationPolicy
    synthesis: SynthesisPolicy
    transport: SynthesisTransport
    counter: Utf8ByteTokenCounter = field(default_factory=Utf8ByteTokenCounter)
    meter: EmbeddingMeter = field(default_factory=EmbeddingMeter)

    @property
    def embedding_identity(self) -> EmbeddingIdentity:
        """Identity of every live vector, for indexing and query alike."""
        binding = self.decision.embedding_model
        return EmbeddingIdentity(
            model=binding.model_id,
            version=binding.model_version,
            dimension=binding.embedding_dimension or 0,
            corpus_generation=LIVE_CORPUS_GENERATION,
        )

    @property
    def pricing(self) -> LivePricing:
        """Approved live list prices (the live synthesis policy guarantees it)."""
        pricing = self.synthesis.pricing
        if not isinstance(pricing, LivePricing):  # pragma: no cover - validated
            msg = "live synthesis policy without live pricing"
            raise TypeError(msg)
        return pricing

    def synthesizer(self) -> OpenAICompatibleSynthesizer:
        """Chat adapter for grounded answers."""
        return OpenAICompatibleSynthesizer(self.transport, self.decision, self.policy)

    def embedder(self) -> OpenAICompatibleEmbedder:
        """Embedding adapter sharing this provider's usage meter."""
        return OpenAICompatibleEmbedder(
            self.transport, self.decision, self.policy, meter=self.meter
        )

    def summarizer(self) -> OpenAICompatibleSummarizer:
        """Optional article summaries with the same endpoint, key and model."""
        endpoint = self.decision.endpoint
        key = self.decision.api_key
        if endpoint is None or key is None:  # pragma: no cover - live decision
            msg = "live decision without endpoint or key"
            raise TypeError(msg)
        chat = self.decision.chat_model
        return OpenAICompatibleSummarizer(
            transport=self.transport,
            base_url=endpoint.url(""),
            model=chat.model_id,
            model_version=chat.model_version,
            api_key=key.value,
            reported_aliases=frozenset({chat.model_version}),
        )


def activate_live(
    environ: Mapping[str, str],
    transport: SynthesisTransport | None = None,
    pins: frozenset[tuple[str, str, str]] | None = None,
) -> LiveProvider:
    """Approve live mode or raise ``ProviderActivationError``/``SecretFileError``.

    Nothing is sent before every check passes; the transport is only built
    afterwards (stdlib HTTPS, no proxy, no redirect, no retry).
    """
    policy = live_activation_policy()
    synthesis = live_synthesis_policy()
    counter = Utf8ByteTokenCounter()
    decision = activate(
        policy,
        live_activation_policy_sha256(),
        synthesis,
        resolve_provider_environ(environ),
        "live",
        PinnedIssuers(frozenset({LIVE_POLICY_PIN}) if pins is None else pins),
        counter.identity,
    )
    return LiveProvider(
        decision=decision,
        policy=policy,
        synthesis=synthesis,
        transport=transport or UrllibJsonTransport(),
        counter=counter,
    )
