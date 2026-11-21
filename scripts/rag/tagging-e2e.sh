#!/bin/sh
# Topic tagging E2E (scripts/rag/tagging_e2e.py) on an owned, throwaway
# pgvector container (database rag_eval). No OpenAI call and no key is read.
# Args: v1 dir, v2 dir (articles.jsonl + manifest.json), E5 artifact dir,
# fastText artifact dir. Needs the optional `tagging` group (uv sync --group
# tagging) and the pinned E5 encoder (EVENTLENS_RAG_TOPIC_ENCODER_DIR or the
# artifact's default_local_path). Report: .omo/evidence/tagging-e2e/<run>/.
set -eu
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
V1_DIR=${1:?v1 handoff dir}
V2_DIR=${2:?v2 handoff dir}
E5=${3:?e5 artifact dir}
FT=${4:?fasttext artifact dir}
OUT="$ROOT/.omo/evidence/tagging-e2e/$(date -u +%Y%m%dT%H%M%SZ)"
name="eventlens-tagging-e2e-$$"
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
"$ROOT/.venv/bin/python" "$ROOT/scripts/rag/tagging_e2e.py" \
    "$DB" "$V1_DIR" "$V2_DIR" "$E5" "$FT" "$OUT" >/dev/null
echo "report: $OUT/report.json"
