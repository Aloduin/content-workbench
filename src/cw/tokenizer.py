"""Unified approximate token estimator shared across indexing, manifest, and compiler."""

from __future__ import annotations

import hashlib
import os
import tempfile
from dataclasses import dataclass
from functools import cache

import tiktoken
import tiktoken.load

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


def check_tokenizer_offline(tokenizer_id: str = DEFAULT_TOKENIZER_ID) -> None:
    """Prove the vocabulary loads from the local cache alone.

    Network access, cache population and removal of a corrupt cache entry are all
    disabled by swapping tiktoken's cached reader for a read-only one.
    """

    def read_only(blobpath: str, expected_hash: str | None = None) -> bytes:
        cache_dir = (
            os.environ.get("TIKTOKEN_CACHE_DIR")
            or os.environ.get("DATA_GYM_CACHE_DIR")
            or os.path.join(tempfile.gettempdir(), "data-gym-cache")
        )
        if not cache_dir:
            raise FileNotFoundError("tokenizer cache disabled")
        name = hashlib.sha1(blobpath.encode()).hexdigest()
        with open(os.path.join(cache_dir, name), "rb") as stream:
            data = stream.read()
        if expected_hash and not tiktoken.load.check_hash(data, expected_hash):
            raise ValueError("tokenizer cache hash mismatch")
        return data

    original = tiktoken.load.read_file_cached
    tiktoken.load.read_file_cached = read_only
    try:
        tiktoken.get_encoding(tokenizer_id)
    except Exception as exc:
        raise WorkbenchError(
            f"Tokenizer '{tokenizer_id}' is not available offline. "
            "Prepare the cache and set TIKTOKEN_CACHE_DIR."
        ) from exc
    finally:
        tiktoken.load.read_file_cached = original
