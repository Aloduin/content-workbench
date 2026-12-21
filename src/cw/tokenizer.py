"""Unified approximate token estimator shared across indexing, manifest, and compiler."""

from __future__ import annotations

import base64
import hashlib
import os
import stat
import tempfile
from dataclasses import dataclass
from functools import cache
from pathlib import Path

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


# Public cl100k_base resource and checksum from tiktoken_ext.openai_public.
# Read bytes directly: get_encoding() can succeed entirely from process memory.
_VOCAB_URL = "https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken"
_VOCAB_SHA256 = "223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7"


def _cache_directory() -> Path:
    for key in ("TIKTOKEN_CACHE_DIR", "DATA_GYM_CACHE_DIR"):
        if key in os.environ:
            if not os.environ[key]:
                raise ValueError("tokenizer cache disabled")
            return Path(os.environ[key])
    # tempfile.gettempdir() can write a probe file on first use.
    if tempfile.tempdir is not None:
        return Path(os.fsdecode(tempfile.tempdir)) / "data-gym-cache"
    candidates = [os.environ.get(key) for key in ("TMPDIR", "TEMP", "TMP")]
    candidates.extend(
        [
            os.path.expanduser(r"~\AppData\Local\Temp"),
            r"C:\TEMP",
            r"C:\TMP",
            r"\TEMP",
            r"\TMP",
        ]
        if os.name == "nt"
        else ["/tmp", "/var/tmp", "/usr/tmp"]
    )
    for folder in candidates:
        if folder and Path(folder).is_dir() and os.access(folder, os.W_OK | os.X_OK):
            return Path(folder) / "data-gym-cache"
    raise ValueError("Cannot identify the tokenizer cache")


def check_tokenizer_offline(tokenizer_id: str = DEFAULT_TOKENIZER_ID) -> None:
    """Verify the on-disk vocabulary without tiktoken's network or global cache."""
    try:
        if tokenizer_id != DEFAULT_TOKENIZER_ID:
            raise ValueError("Unknown offline vocabulary")
        name = hashlib.sha1(_VOCAB_URL.encode()).hexdigest()
        path = _cache_directory().absolute() / name
        for part in reversed((path, *path.parents)):
            info = part.lstat()
            if stat.S_ISLNK(info.st_mode) or (
                getattr(info, "st_file_attributes", 0)
                & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise ValueError("Linked cache path")
        if not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError("Invalid cache file")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != _VOCAB_SHA256:
            raise ValueError("Vocabulary hash mismatch")
        for line in data.splitlines():
            token, rank = line.split()
            base64.b64decode(token, validate=True)
            int(rank)
    except (OSError, ValueError, RuntimeError) as exc:
        raise WorkbenchError(
            f"Tokenizer '{tokenizer_id}' is not available offline. "
            "Prepare the cache and set TIKTOKEN_CACHE_DIR."
        ) from exc
