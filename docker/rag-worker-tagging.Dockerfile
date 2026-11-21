# rag-worker with the optional CPU topic-tagging group (torch, transformers,
# numpy, fasttext). Model weights are NOT baked in: mount the volume prepared
# by scripts/rag/topic-models-volume.sh at /models (read-only). The worker
# verifies every sha256 (artifact files and the pinned E5 safetensors) when it
# loads the artifact and refuses to start on a mismatch.
# fasttext 0.9.3 has no wheel for this platform: compile it in a build stage
# (g++), then ship only /app so the runtime image carries no compiler.
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS build
RUN apt-get update \
    && apt-get install --yes --no-install-recommends g++ \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY . .
RUN uv sync --frozen --no-dev --group tagging

FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim
WORKDIR /app
COPY --from=build /app /app

ENV HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1 \
    EVENTLENS_RAG_TOPIC_CLASSIFIER_DIR=/models/topic-classifier \
    EVENTLENS_RAG_TOPIC_ENCODER_DIR=/models/e5-small
# Call the venv entry point directly: `uv run --no-dev` would drop the group.
ENTRYPOINT ["/app/.venv/bin/eventlens-rag-worker"]
CMD ["serve", "--query-workers", "0", "--summary-workers", "0"]
