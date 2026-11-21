"""UTF-8 byte count as a strict upper bound on byte-level BPE token counts.

Byte-level BPE tokenizers (the OpenAI ``o200k``/``cl100k`` families) emit
tokens that each cover at least one UTF-8 byte, so the byte length of a text is
never below its token count. Budgets enforced with this counter therefore never
under-count; the provider-reported usage settles the real number afterwards.
Prefix ends fall on code-point boundaries, so ``text[:end]`` is an unmodified
substring. No tokenizer library, download or network access is needed.
"""

from typing import Final

from backend.rag.domain.tokenizer import TokenizerIdentity

UTF8_BYTES_TOKENIZER: Final = TokenizerIdentity(
    tokenizer_id="utf8-bytes-upper-bound", version="v1"
)


class Utf8ByteTokenCounter:
    """``TokenCounter`` whose count is the UTF-8 byte length (upper bound)."""

    @property
    def identity(self) -> TokenizerIdentity:
        """Identity bound by the live activation policy."""
        return UTF8_BYTES_TOKENIZER

    def count(self, text: str) -> int:
        """UTF-8 byte length of ``text``."""
        return len(text.encode("utf-8", "surrogatepass"))

    def prefix_end(self, text: str, max_tokens: int) -> int:
        """Longest code-point prefix whose UTF-8 length is at most ``max_tokens``."""
        if max_tokens <= 0:
            return 0
        used = 0
        for index, char in enumerate(text):
            used += len(char.encode("utf-8", "surrogatepass"))
            if used > max_tokens:
                return index
        return len(text)
