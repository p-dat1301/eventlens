#!/bin/sh
# Containerized tagging operations E2E (scripts/rag/tagging_ops_e2e.py).
#   scripts/rag/tagging-ops-e2e.sh V1_DIR V2_DIR ARTIFACT_DIR
# Fills the model volume from ARTIFACT_DIR (sha256-verified), builds the
# tagging worker image, then runs the checks. No OpenAI call.
set -eu
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
sh "$ROOT/scripts/rag/topic-models-volume.sh" "${3:?artifact dir}"
docker compose -f "$ROOT/docker/tagging-eval.compose.yaml" build worker
MODEL=$("$ROOT/.venv/bin/python" -c "import sys; from pathlib import Path; from backend.rag.infra.classifiers.artifact import load_artifact; print(load_artifact(Path(sys.argv[1])).model_version)" "$3")
OUT="$ROOT/.omo/evidence/tagging-ops-e2e/$(date -u +%Y%m%dT%H%M%SZ)"
"$ROOT/.venv/bin/python" "$ROOT/scripts/rag/tagging_ops_e2e.py" "$1" "$2" "$MODEL" "$OUT" >/dev/null
echo "report: $OUT/report.json"
