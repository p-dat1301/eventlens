"""Server-side provider key from a secret file; the value never enters env.

``EVENTLENS_OPENAI_API_KEY_FILE`` names a file holding the key: either the raw
key (a Docker/Kubernetes secret) or a dotenv/shell file such as the local
``.private/openai.env`` (``[export ]NAME=value`` lines). From a dotenv file the
key is taken from ``EVENTLENS_OPENAI_API_KEY``, ``OPENAI_API_KEY`` or the older
``EVENTLENS_RAG_SUMMARY_API_KEY``; when several are present they must agree.
A whole-value reference to an earlier line (``$NAME`` or ``${NAME}``, as in
``EVENTLENS_RAG_SUMMARY_API_KEY=$OPENAI_API_KEY``) resolves to that value.
This reconciles the local file's names with the activation's single variable
without exporting ``OPENAI_*`` (which live activation rejects as an override).

Errors carry a stable code only: never the path's content, a line or the key.
"""

# ruff: noqa: EM101

import re
from collections.abc import Mapping
from pathlib import Path
from typing import ClassVar, Final

from backend.rag.application.use_cases.activation import ENV_API_KEY
from backend.rag.domain.activation import ApiKey

API_KEY_FILE_ENV: Final = "EVENTLENS_OPENAI_API_KEY_FILE"
KEY_NAMES: Final = (ENV_API_KEY, "OPENAI_API_KEY", "EVENTLENS_RAG_SUMMARY_API_KEY")
MAX_SECRET_FILE_BYTES: Final = 65_536
_ASSIGNMENT = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")
_KEY = re.compile(r"[!-~]{20,512}")
_REFERENCE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")


class SecretFileError(ValueError):
    """The key file is missing, unreadable, ambiguous or malformed."""

    code: ClassVar[str] = "provider_key_file_invalid"

    def __init__(self, reason: str) -> None:
        """Keep only a fixed reason code (no path content, no value)."""
        super().__init__(f"provider key file: {reason}")
        self.reason: str = reason


def _unquote(raw: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:  # noqa: PLR2004
        return value[1:-1]
    return value


def parse_api_key(text: str) -> ApiKey:
    """Key from raw-secret or dotenv text; raises ``SecretFileError``."""
    found: dict[str, str] = {}
    values: dict[str, str] = {}
    assignments = 0
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _ASSIGNMENT.match(stripped)
        if match is None:
            continue
        assignments += 1
        name, value = match.group(1), _unquote(match.group(2))
        reference = _REFERENCE.fullmatch(value)
        if reference is not None:
            value = values.get(reference.group(1) or reference.group(2) or "", "")
        values[name] = value
        if name in KEY_NAMES and value:
            found[name] = value
    if assignments == 0:
        candidate = text.strip()
    elif len(set(found.values())) > 1:
        raise SecretFileError("conflicting_keys")
    else:
        candidate = next(iter(found.values()), "")
    if not candidate:
        raise SecretFileError("key_missing")
    if _KEY.fullmatch(candidate) is None:
        raise SecretFileError("key_malformed")
    return ApiKey(candidate)


def read_api_key_file(path: Path) -> ApiKey:
    """Read and parse a key file (regular file, at most 64 KiB, UTF-8)."""
    try:
        if not path.is_file():
            raise SecretFileError("not_a_file")
        data = path.read_bytes()
    except OSError:
        raise SecretFileError("unreadable") from None
    if len(data) > MAX_SECRET_FILE_BYTES:
        raise SecretFileError("too_large")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise SecretFileError("not_utf8") from None
    return parse_api_key(text)


def resolve_provider_environ(environ: Mapping[str, str]) -> dict[str, str]:
    """Copy of ``environ`` with the key read from the file, file variable removed.

    The copy lives in memory only and is passed straight to activation; the
    process environment is never modified.
    """
    resolved = dict(environ)
    path = resolved.pop(API_KEY_FILE_ENV, "").strip()
    if not path:
        return resolved
    if resolved.get(ENV_API_KEY, "").strip():
        raise SecretFileError("key_and_key_file_both_set")
    resolved[ENV_API_KEY] = read_api_key_file(Path(path)).value
    return resolved
