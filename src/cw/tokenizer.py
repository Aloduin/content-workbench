"""Unified approximate token estimator shared across indexing, manifest, and compiler."""

from __future__ import annotations

from dataclasses import dataclass
from functools import cache

import tiktoken

from .exceptions import WorkbenchError

DEFAULT_TOKENIZER_ID = "cl100k_base"


@dataclass(frozen=True)
class TokenEstimate:
    tokens: int
    tokenizer_id: str
    estimated: bool = True


@cache
def _encoding(tokenizer_id: str) -> tiktoken.Encoding:
    try:
        return tiktoken.get_encoding(tokenizer_id)
    except Exception as exc:
        raise WorkbenchError(
            f"Cannot load tokenizer '{tokenizer_id}'. "
            "Check network or TIKTOKEN_CACHE_DIR."
        ) from exc


def estimate_tokens(text: str, tokenizer_id: str = DEFAULT_TOKENIZER_ID) -> int:
    """Return an approximate token count using the unified tokenizer."""
    return len(_encoding(tokenizer_id).encode_ordinary(text))


def count_tokens(text: str, tokenizer_id: str = DEFAULT_TOKENIZER_ID) -> TokenEstimate:
    return TokenEstimate(
        tokens=estimate_tokens(text, tokenizer_id),
        tokenizer_id=tokenizer_id,
        estimated=True,
    )
