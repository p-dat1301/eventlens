#!/bin/sh
# Live OpenAI E2E (scripts/rag/live_e2e.py) on an owned, throwaway pgvector
# container whose database is rag_eval (the importer refuses anything else).
# Needs EVENTLENS_OPENAI_API_KEY_FILE (default .private/openai.env), the v1 and
# v2 handoff directories (articles.jsonl + manifest.json) and N records per
# export (default 15). Calls OpenAI: ~N*2 articles embedded, ~8 query
# embeddings, 4 gpt-4o chat runs. Writes .omo/evidence/live-e2e/<run>/report.json
# (IDs, counts, codes, timings; never article text or the key).
set -eu
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
V1_DIR=${1:?v1 handoff dir}
V2_DIR=${2:?v2 handoff dir}
N=${3:-15}
RUN="$(date -u +%Y%m%dT%H%M%SZ)"
OUT="$ROOT/.omo/evidence/live-e2e/$RUN"
export EVENTLENS_OPENAI_API_KEY_FILE="${EVENTLENS_OPENAI_API_KEY_FILE:-$ROOT/.private/openai.env}"
name="eventlens-live-e2e-$$"
cleanup() { docker rm -f "$name" >/dev/null 2>&1 || true; }
trap cleanup EXIT HUP INT TERM
docker run --detach --name "$name" --publish 127.0.0.1::5432 \
    --env POSTGRES_DB=rag_eval --env POSTGRES_USER=rag_eval \
    --env POSTGRES_PASSWORD=rag-eval-only --tmpfs /var/lib/postgresql/data \
    pgvector/pgvector:0.8.0-pg17 >/dev/null
i=0
until docker exec "$name" pg_isready -U rag_eval -d rag_eval >/dev/null 2>&1; do
    i=$((i + 1)); [ "$i" -lt 40 ] || exit 3; sleep 1
done
sleep 2
port=$(docker port "$name" 5432 | head -n 1 | cut -d: -f2)
DB="postgresql://rag_eval:rag-eval-only@127.0.0.1:$port/rag_eval"
EVENTLENS_RAG_DATABASE_URL="$DB" "$ROOT/.venv/bin/eventlens-rag" migrate
# Live activation refuses ambient proxy/TLS overrides; run with a clean env.
env -u HTTPS_PROXY -u HTTP_PROXY -u ALL_PROXY -u NO_PROXY \
    -u https_proxy -u http_proxy -u all_proxy -u no_proxy \
    "$ROOT/.venv/bin/python" "$ROOT/scripts/rag/live_e2e.py" \
    "$DB" "$V1_DIR" "$V2_DIR" "$OUT" "$N"
echo "report: $OUT/report.json"
