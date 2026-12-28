"""The content hash format used across assets, sources and caches."""

import hashlib


def digest(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()
