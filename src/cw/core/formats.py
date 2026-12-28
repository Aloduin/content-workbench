"""Source-file format versions (V1.3 §01).

Every versioned file kind declares the range of ``format_version`` this build can
read. Files that omit the field are treated as version 1 (the V1.2 layout), so no
existing asset has to be rewritten. A version above the range fails closed with an
upgrade hint instead of being parsed as an older layout.
"""

from dataclasses import dataclass

from .exceptions import UnsupportedFormatError

DEFAULT_FORMAT_VERSION = 1


@dataclass(frozen=True)
class FormatSupport:
    minimum: int
    maximum: int


SUPPORTED: dict[str, FormatSupport] = {
    "background": FormatSupport(1, 1),
    "history": FormatSupport(1, 1),
    "skill": FormatSupport(1, 1),
    "recipe": FormatSupport(1, 1),
    # Introduced by later V1.3 stages; counted from 1 and always written explicitly.
    "project": FormatSupport(1, 1),
    "handoff": FormatSupport(1, 1),
    "session": FormatSupport(1, 1),
}


def effective_version(declared: int | None) -> int:
    return DEFAULT_FORMAT_VERSION if declared is None else declared


def check_format_version(kind: object, declared: object) -> int:
    """Return the effective version, or raise when it cannot be read safely."""
    if declared is None:
        declared = DEFAULT_FORMAT_VERSION
    if isinstance(declared, bool) or not isinstance(declared, int) or declared < 1:
        raise ValueError("format_version must be a positive integer")
    support = SUPPORTED.get(kind) if isinstance(kind, str) else None
    if support is None:
        return declared
    if declared > support.maximum:
        raise UnsupportedFormatError(
            f"{kind} format_version {declared} requires a newer cw "
            f"(this version reads {support.minimum}-{support.maximum}); upgrade cw"
        )
    if declared < support.minimum:
        raise UnsupportedFormatError(
            f"{kind} format_version {declared} is below the supported range "
            f"{support.minimum}-{support.maximum}; migrate the file first"
        )
    return declared
