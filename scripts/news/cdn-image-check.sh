#!/bin/sh
# Lead images in a real Chromium against a real stack on an eval database.
#   scripts/news/cdn-image-check.sh DB_URL [OUT_DIR]
# Starts rag-api (:18101), crud-api (:18100) and the Vite web (:18180) on the
# host, runs src/frontend/web/scripts/cdn-image-check.ts, then stops them.
set -eu
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
DB=${1:?eval database url}
OUT=${2:-$ROOT/.omo/evidence/cdn-image-check/$(date -u +%Y%m%dT%H%M%SZ)}
mkdir -p "$OUT"
TOKEN="cdn-check-$(python3 -c 'import secrets;print(secrets.token_hex(24))')"
CURSOR=$(python3 -c 'import secrets;print(secrets.token_hex(32))')
pids=""
cleanup() { for p in $pids; do kill "$p" 2>/dev/null || true; done; }
trap cleanup EXIT HUP INT TERM
EVENTLENS_API_RAG_DATABASE_URL="$DB" EVENTLENS_RAG_INTERNAL_SERVICE_TOKEN="$TOKEN" \
    EVENTLENS_RAG_CURSOR_SECRET="$CURSOR" \
    "$ROOT/.venv/bin/uvicorn" backend.rag.api_main:app --port 18101 --log-level warning &
pids="$pids $!"
EVENTLENS_CRUD_RAG_CATALOG_URL=http://127.0.0.1:18101 EVENTLENS_CRUD_RAG_SERVICE_TOKEN="$TOKEN" \
    "$ROOT/.venv/bin/uvicorn" backend.crud.main:app --port 18100 --log-level warning &
pids="$pids $!"
cd "$ROOT/src/frontend/web"
EVENTLENS_CRUD_API_URL=http://127.0.0.1:18100 EVENTLENS_RAG_API_URL=http://127.0.0.1:18101 \
    ./node_modules/.bin/vite --host 127.0.0.1 --port 18180 --strictPort >/dev/null 2>&1 &
pids="$pids $!"
cd "$ROOT"
i=0
until curl -fsS -o /dev/null http://127.0.0.1:18180/api/v1/topics; do
    i=$((i + 1)); [ "$i" -lt 60 ] || { echo "stack not ready" >&2; exit 3; }; sleep 1
done
( cd "$ROOT/src/frontend/web" && bun scripts/cdn-image-check.ts http://127.0.0.1:18180 "$OUT/report.json" )
echo "report: $OUT/report.json"
