"""CPU topic scorers: E5-small + linear head (candidate), fastText (baseline).

Both need the optional ``tagging`` dependency group (torch, transformers,
numpy, fasttext); the imports happen only when an artifact is loaded, so the
API and every other command run without them. Nothing is downloaded: the E5
encoder loads from a local directory whose ``model.safetensors`` must match
the pinned sha256, and ``HF_HUB_OFFLINE`` is forced while loading.

Scores reproduce the benchmark adapters (``models.py``): E5 uses the
``query: `` prefix, truncation at the pinned token cap, attention-masked mean
pooling and L2 normalization, then ``sigmoid(w·x + b)`` per tag (the exported
one-vs-rest logistic heads); fastText uses its OVA probabilities after the
same lower-casing/punctuation split.
"""

# pyright: reportAny=false, reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false, reportExplicitAny=false

import importlib
import math
import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Final, cast

from backend.rag.domain.topic_classification import ClassifierConfigurationError
from backend.rag.infra.classifiers.artifact import (
    TopicArtifact,
    file_sha256,
    read_json,
)
from backend.shared.contracts.taxonomy import TOPIC_TAGS

ENCODER_DIR_ENV: Final = "EVENTLENS_RAG_TOPIC_ENCODER_DIR"
_PUNCT = re.compile(r"([^\w\s])")


def _module(name: str) -> Any:  # noqa: ANN401 - optional untyped dependency
    try:
        return importlib.import_module(name)
    except ImportError as error:
        msg = f"topic tagging needs the optional 'tagging' group ({name} missing)"
        raise ClassifierConfigurationError(msg) from error


def _clip(value: float) -> float:
    return min(1.0, max(0.0, value)) if math.isfinite(value) else 0.0


class E5LogRegScorer:
    """Frozen multilingual-e5-small encoder + exported per-tag logistic heads."""

    def __init__(
        self, artifact: TopicArtifact, encoder_dir: Path | None = None
    ) -> None:
        """Verify the pinned encoder weights, then load encoder and head."""
        spec = artifact.manifest.encoder
        if spec is None:
            msg = "e5 artifact without encoder spec"
            raise ClassifierConfigurationError(msg)
        directory = encoder_dir or Path(
            os.environ.get(ENCODER_DIR_ENV, "") or spec.default_local_path
        )
        for name, digest in spec.weights_sha256.items():
            if file_sha256(directory / name) != digest:
                msg = f"encoder file {name} does not match the pinned sha256"
                raise ClassifierConfigurationError(msg)
        os.environ["HF_HUB_OFFLINE"] = "1"
        transformers = _module("transformers")
        self._torch: Any = _module("torch")
        self._tok: Any = transformers.AutoTokenizer.from_pretrained(str(directory))
        self._enc: Any = transformers.AutoModel.from_pretrained(str(directory)).eval()
        head = read_json(artifact.path("head.json"))
        if tuple(cast("list[str]", head["tags"])) != TOPIC_TAGS:
            msg = "head tag order differs from the taxonomy"
            raise ClassifierConfigurationError(msg)
        self._coef: Any = self._torch.tensor(head["coef"], dtype=self._torch.float32)
        self._bias: Any = self._torch.tensor(
            head["intercept"], dtype=self._torch.float32
        )
        self._prefix: str = spec.prefix
        self._max_tokens: int = spec.max_tokens

    def score_many(
        self, texts: Sequence[str], batch: int = 32
    ) -> list[dict[str, float]]:
        """Per-tag probabilities for each text, in order."""
        torch = self._torch
        out: list[dict[str, float]] = []
        with torch.inference_mode():
            for start in range(0, len(texts), batch):
                chunk = [self._prefix + text for text in texts[start : start + batch]]
                enc = self._tok(
                    chunk,
                    truncation=True,
                    max_length=self._max_tokens,
                    padding=True,
                    return_tensors="pt",
                )
                hidden = self._enc(**enc).last_hidden_state
                mask = enc["attention_mask"].unsqueeze(-1).float()
                pooled = (hidden * mask).sum(1) / mask.sum(1)
                vectors = torch.nn.functional.normalize(pooled, dim=1)
                probs = torch.sigmoid(vectors @ self._coef.T + self._bias).tolist()
                out.extend(
                    {
                        tag: _clip(float(p))
                        for tag, p in zip(TOPIC_TAGS, row, strict=True)
                    }
                    for row in cast("list[list[float]]", probs)
                )
        return out


def fasttext_text(text: str) -> str:
    """Benchmark preprocessing: lower-case, punctuation as separate tokens."""
    return " ".join(_PUNCT.sub(r" \1 ", text.lower()).split())


class FastTextScorer:
    """fastText one-vs-all baseline."""

    def __init__(self, artifact: TopicArtifact) -> None:
        """Load the verified ``model.bin``."""
        fasttext = _module("fasttext")
        self._model: Any = fasttext.load_model(str(artifact.path("model.bin")))

    def score_many(self, texts: Sequence[str]) -> list[dict[str, float]]:
        """Per-tag OVA probabilities for each text, in order."""
        out: list[dict[str, float]] = []
        for text in texts:
            # Low-level call: FastText.predict wraps it in np.array(copy=False),
            # which numpy 2 rejects (fasttext 0.9.3 defect); same values.
            pairs = self._model.f.predict(fasttext_text(text), -1, 0.0, "strict")
            scores: dict[str, float] = dict.fromkeys(TOPIC_TAGS, 0.0)
            for prob, label in pairs:
                tag = str(label).removeprefix("__label__")
                if tag in scores:
                    scores[tag] = _clip(float(prob))
            out.append(scores)
        return out


def load_scorer(artifact: TopicArtifact) -> E5LogRegScorer | FastTextScorer:
    """Scorer matching the artifact kind."""
    if artifact.manifest.kind == "e5-logreg":
        return E5LogRegScorer(artifact)
    return FastTextScorer(artifact)
