"""Best-effort secret redaction shared by handoff notes and session import (V1.3 §05).

Matches are replaced with ``[REDACTED:<rule>]`` and only the number of hits per rule
is reported; matched values never appear in results or errors. This reduces
accidental disclosure but cannot guarantee that nothing sensitive remains.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

_MARK = "[REDACTED:"

_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "private_key",
        # An unterminated block is redacted to the end of the text.
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----.*?"
            r"(?:-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|\Z)",
            re.DOTALL,
        ),
    ),
    ("model_key", re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{8,}")),
    ("model_key", re.compile(r"(?<![A-Za-z0-9])hf_[A-Za-z0-9]{20,}")),
    ("cloud_key", re.compile(r"(?<![A-Z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Z0-9])")),
    ("cloud_key", re.compile(r"(?<![A-Za-z0-9])AIza[A-Za-z0-9_-]{30,}")),
    ("github_token", re.compile(r"(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9]{20,}")),
    ("github_token", re.compile(r"(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{20,}")),
    ("gitlab_token", re.compile(r"(?<![A-Za-z0-9])glpat-[A-Za-z0-9_-]{16,}")),
    ("slack_token", re.compile(r"(?<![A-Za-z0-9])xox[abprs]-[A-Za-z0-9-]{10,}")),
    (
        "jwt",
        re.compile(r"(?<![A-Za-z0-9])eyJ[A-Za-z0-9_-]{5,}\.eyJ[\w-]{5,}\.[\w-]{5,}"),
    ),
)

_URL_CREDENTIALS = re.compile(
    r"(?<=://)(?!\[REDACTED:)[^\s/@:'\"]*:[^\s/@'\"]+(?=@)|"
    r"(?<=://)(?!\[REDACTED:)[^\s/@:'\"]{16,}(?=@)"
)
_ASSIGNMENT = re.compile(
    # Upper-case *_KEY/_TOKEN/_SECRET as in .env files; in any case only names that
    # clearly hold credentials, so task_key or cache_key stay readable. The ASCII
    # lookarounds also match a name written directly after CJK text.
    r"(?P<name>(?<![A-Za-z0-9_])(?:[A-Z0-9_]*_(?:KEY|TOKEN|SECRET)|"
    r"(?i:[A-Z0-9_]*(?:password|passwd|api_?key|access_?key|secret_?key|"
    r"private_?key|_token|_secret)))(?![A-Za-z0-9_])"
    r"[\"']?[ \t]*[=:][ \t]*)"
    r"(?P<value>\"(?!\[REDACTED:)[^\"\n]+\"|'(?!\[REDACTED:)[^'\n]+'|"
    r"(?![\"']|\[REDACTED:)[^\s,;]+)"
)
_GENERIC_HOME = re.compile(
    r"(?:(?<![A-Za-z])[A-Za-z]:[\\/]+Users[\\/]+|(?<![\w.~-])/(?:home|Users)/)"
    r"[^\\/\s\"'<>|:]+"
)


def _home_pattern() -> re.Pattern[str] | None:
    """The current user's home directory in either separator style."""
    try:
        parts = [p for p in re.split(r"[\\/]+", str(Path.home())) if p]
    except RuntimeError:
        return None
    if len(parts) < 2 and not (parts and parts[0] == "root"):
        return None  # never collapse "/" or a bare drive
    prefix = "" if parts[0].endswith(":") else r"[\\/]"
    body = r"[\\/]+".join(re.escape(p) for p in parts)
    return re.compile(prefix + body + r"(?![\w-])", re.IGNORECASE)


def unterminated_private_key(text: str) -> tuple[int, int] | None:
    """Line of a BEGIN marker without END, and how many lines redaction removes."""
    for match in _RULES[0][1].finditer(text):
        if not re.search(r"-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----\Z", match[0]):
            line = text.count("\n", 0, match.start()) + 1
            return line, len(text.rstrip("\n").split("\n")) - line + 1
    return None


class Redactor:
    """Apply built-in and configured rules, accumulating hit counts across calls."""

    def __init__(self, extra_patterns: Sequence[str] = ()) -> None:
        self.hits: Counter[str] = Counter()
        self._extra = [
            (f"custom_{number}", re.compile(pattern))
            for number, pattern in enumerate(extra_patterns, 1)
        ]
        self._home = _home_pattern()

    def redact(self, text: str) -> str:
        for rule, pattern in (*_RULES, *self._extra):
            text = self._replace(pattern, f"{_MARK}{rule}]", rule, text)
        text = self._replace(
            _URL_CREDENTIALS, f"{_MARK}url_credentials]", "url_credentials", text
        )
        text, count = _ASSIGNMENT.subn(rf"\g<name>{_MARK}env_assignment]", text)
        self._count("env_assignment", count)
        if self._home is not None:
            text = self._replace(self._home, "~", "home_path", text)
        return self._replace(_GENERIC_HOME, "~", "home_path", text)

    def _replace(
        self, pattern: re.Pattern[str], replacement: str, rule: str, text: str
    ) -> str:
        text, count = pattern.subn(lambda _: replacement, text)
        self._count(rule, count)
        return text

    def _count(self, rule: str, count: int) -> None:
        if count:
            self.hits[rule] += count
