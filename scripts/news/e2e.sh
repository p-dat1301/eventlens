#!/bin/sh
# News browser E2E on a disposable stack built from the current checkout.
#
#   sh scripts/news/e2e.sh none|fixture
#
# 1. per-run Compose project + random secrets (env only, never a file);
# 2. PostgreSQL (tmpfs) -> migrate -> deterministic fixture corpus
#    (fixtures/rag/articles, 30 synthetic articles; no handoff, no Downloads);
# 3. rag-api, crud-api, rag-worker, production web (Nginx reverse proxy);
# 4. readiness with deadlines; e2e/news.e2e.ts in the declared AI mode;
# 5. the gate fails on any failure, error or skip (JUnit), or zero tests;
# 6. always: logs + JUnit + screenshots into $NEWS_E2E_OUT, then `down -v`.
#
# Needs docker (compose v2), bun and curl. No provider credential is read.
set -eu

MODE="${1:?usage: $0 none|fixture}"
case "$MODE" in none | fixture) ;; *) echo "mode must be none or fixture" >&2; exit 2 ;; esac

ROOT=$(cd "$(dirname "$0")/../.." && pwd)
RUN_ID="${NEWS_E2E_RUN_ID:-$(date +%Y%m%d%H%M%S)-$$}"
OUT="${NEWS_E2E_OUT:-$ROOT/.omo/evidence/news-e2e/$RUN_ID}/$MODE"
READY_SECONDS="${NEWS_E2E_READY_SECONDS:-180}"
export COMPOSE_PROJECT_NAME="eventlens-news-e2e-$MODE-$(printf '%s' "$RUN_ID" | tr -c 'a-z0-9' '-')"
export NEWS_E2E_AI_MODE="$MODE"
secret() { od -An -N24 -tx1 /dev/urandom | tr -d ' \n'; }
NEWS_E2E_DB_PASSWORD=$(secret)
NEWS_E2E_SERVICE_TOKEN=$(secret)
NEWS_E2E_CURSOR_SECRET=$(secret)
export NEWS_E2E_DB_PASSWORD NEWS_E2E_SERVICE_TOKEN NEWS_E2E_CURSOR_SECRET

mkdir -p "$OUT/screenshots"
STEPS="$OUT/steps.tsv"
printf 'step\texit\tseconds\n' >"$STEPS"
dc() { docker compose -f "$ROOT/docker/news-e2e.compose.yaml" "$@"; }

step() {
    name=$1
    shift
    started=$(date +%s)
    set +e
    "$@" >"$OUT/$name.log" 2>&1
    code=$?
    set -e
    printf '%s\t%s\t%s\n' "$name" "$code" "$(($(date +%s) - started))" >>"$STEPS"
    if [ "$code" -ne 0 ]; then
        echo "step $name failed ($code); see $OUT/$name.log" >&2
        tail -n 40 "$OUT/$name.log" >&2 || true
        exit "$code"
    fi
}

cleanup() {
    code=$?
    set +e
    dc ps --all >"$OUT/compose-ps.txt" 2>&1
    # Service logs; the generated secrets are not printed by any service.
    dc logs --no-color --timestamps >"$OUT/compose.log" 2>&1
    dc down --volumes --remove-orphans >"$OUT/cleanup.log" 2>&1
    down=$?
    # Only this run's images (named after the project); shared base images stay.
    docker image rm "$COMPOSE_PROJECT_NAME-backend:local" "$COMPOSE_PROJECT_NAME-web:local" \
        >>"$OUT/cleanup.log" 2>&1
    left=$(docker ps --all --quiet --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME" | wc -l | tr -d ' ')
    vols=$(docker volume ls --quiet --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME" | wc -l | tr -d ' ')
    printf 'project\t%s\ndown_exit\t%s\ncontainers_left\t%s\nvolumes_left\t%s\ngate_exit\t%s\n' \
        "$COMPOSE_PROJECT_NAME" "$down" "$left" "$vols" "$code" >"$OUT/cleanup.tsv"
    if [ "$code" -eq 0 ] && { [ "$down" -ne 0 ] || [ "$left" -ne 0 ] || [ "$vols" -ne 0 ]; }; then
        echo "cleanup incomplete; see $OUT/cleanup.tsv" >&2
        code=1
    fi
    exit "$code"
}
trap cleanup EXIT
trap 'exit 130' HUP INT TERM

wait_until() {
    deadline=$(($(date +%s) + READY_SECONDS))
    until "$@"; do
        if [ "$(date +%s)" -ge "$deadline" ]; then
            echo "not ready after ${READY_SECONDS}s: $*" >&2
            return 1
        fi
        sleep 1
    done
}

corpus_ready() {
    curl -fsS "$BASE/api/v1/articles?limit=1" 2>/dev/null | grep -q '"article_id"'
}

# Fixture mode: every fixture article has its (simulated) summary, so summary
# assertions never race the worker. Mode none never publishes one.
summaries_ready() {
    curl -fsS "$BASE/api/v1/articles?limit=50" 2>/dev/null | python3 -c '
import json, sys
items = json.load(sys.stdin)["items"]
sys.exit(0 if items and all(i.get("summary_preview") for i in items) else 1)'
}

step build dc build
step postgres dc up --detach --wait --wait-timeout "$READY_SECONDS" postgres
step migrate dc run --rm tools eventlens-rag migrate
step load-fixtures dc run --rm tools eventlens-rag load-fixtures
step services dc up --detach --wait --wait-timeout "$READY_SECONDS" rag-api crud-api rag-worker web
PORT=$(dc port web 80 | sed 's/.*://')
BASE="http://127.0.0.1:$PORT"
step ready wait_until corpus_ready
if [ "$MODE" = fixture ]; then step summaries wait_until summaries_ready; fi
WORKER=$(dc ps --quiet rag-worker)

# Pinned Chromium (CI) or local Chrome; the suite asserts the declared mode.
in_dir() { (cd "$1" && shift && "$@"); }
step e2e in_dir "$ROOT/src/frontend/web/e2e" env \
    EVENTLENS_E2E_BASE_URL="$BASE" \
    EVENTLENS_E2E_AI_MODE="$MODE" \
    EVENTLENS_E2E_WORKER_CONTAINER="$WORKER" \
    EVENTLENS_E2E_SCREENSHOTS="$OUT/screenshots" \
    bun test ./news.e2e.ts --timeout 90000 \
    --reporter=junit --reporter-outfile="$OUT/junit.xml"

# Required tests only: any skip/todo/failure/error, or no test at all, fails.
step junit-gate python3 - "$OUT/junit.xml" <<'EOF'
import sys
import xml.etree.ElementTree as ET

root = ET.parse(sys.argv[1]).getroot()
suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
total = {k: sum(int(s.get(k, 0)) for s in suites) for k in ("tests", "failures", "errors", "skipped")}
print(total)
cases = root.iter("testcase")
skipped = [c.get("name") for c in cases if c.find("skipped") is not None]
if total["tests"] == 0 or total["failures"] or total["errors"] or total["skipped"] or skipped:
    print("gate failed", skipped, file=sys.stderr)
    sys.exit(1)
EOF
echo "news e2e ($MODE): passed; evidence in $OUT"
