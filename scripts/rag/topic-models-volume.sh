#!/bin/sh
# Fill a Docker volume with one topic-classifier artifact and its pinned E5
# encoder, verifying sha256 on the host before copying and inside the volume
# after copying (HF cache symlinks are dereferenced).
#   scripts/rag/topic-models-volume.sh ARTIFACT_DIR [ENCODER_DIR] [VOLUME]
# ENCODER_DIR defaults to the artifact manifest's encoder.default_local_path
# (fastText artifacts need none). VOLUME defaults to eventlens-topic-models.
set -eu
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
ARTIFACT=${1:?artifact dir}
VOLUME=${3:-eventlens-topic-models}
# Host check: manifest digests (load_artifact) + pinned encoder weights.
ENCODER=$("$ROOT/.venv/bin/python" - "$ARTIFACT" "${2:-}" <<'PY'
import sys
from pathlib import Path
from backend.rag.infra.classifiers.artifact import file_sha256, load_artifact
artifact = load_artifact(Path(sys.argv[1]))
spec = artifact.manifest.encoder
if spec is None:
    print("")
    sys.exit(0)
encoder = Path(sys.argv[2] or spec.default_local_path)
for name, digest in spec.weights_sha256.items():
    if file_sha256(encoder / name) != digest:
        sys.exit(f"encoder {name} sha256 mismatch")
print(encoder)
PY
)
stage=$(mktemp -d "${TMPDIR:-/tmp}/topic-models.XXXXXX")
trap 'rm -rf "$stage"' EXIT
mkdir -p "$stage/topic-classifier"
cp -L "$ARTIFACT"/manifest.json "$stage/topic-classifier/"
for f in head.json model.bin; do
    [ -e "$ARTIFACT/$f" ] && cp -L "$ARTIFACT/$f" "$stage/topic-classifier/"
done
if [ -n "$ENCODER" ]; then
    mkdir -p "$stage/e5-small"
    for f in config.json model.safetensors tokenizer.json tokenizer_config.json \
        special_tokens_map.json sentencepiece.bpe.model; do
        [ -e "$ENCODER/$f" ] && cp -L "$ENCODER/$f" "$stage/e5-small/"
    done
fi
( cd "$stage" && find . -type f ! -name SHA256SUMS -exec shasum -a 256 {} + >SHA256SUMS )
docker volume create "$VOLUME" >/dev/null
docker run --rm -v "$VOLUME:/models" -v "$stage:/src:ro" alpine:3.20 sh -c \
    'rm -rf /models/* && cp -r /src/. /models/ && cd /models && sha256sum -c SHA256SUMS >/dev/null && echo "volume verified: $(wc -l <SHA256SUMS) files"'
