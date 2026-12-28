"""Byte-preserving YAML scalar edits for review (comments, quotes and EOLs survive).

Only plain or simply quoted single-line scalars are rewritten. Anchors, aliases,
tags, block scalars and any key that is not unique make the edit ambiguous, and the
caller must fall back to manual review instead of guessing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import yaml

from ..core.exceptions import ReviewError

_FRONT = re.compile(
    r"---[ \t]*\r?\n(.*?)^---[ \t]*(?:\r?\n|\Z)", re.MULTILINE | re.DOTALL
)
_AMBIGUOUS = "Cannot edit the YAML unambiguously; review this file manually"


@dataclass(frozen=True)
class RefEdit:
    line: int
    before: str
    after: str


def _mapping_value(node: yaml.Node, key: str) -> yaml.Node | None:
    if not isinstance(node, yaml.MappingNode):
        raise ReviewError(_AMBIGUOUS)
    hits = [
        value
        for name, value in node.value
        if isinstance(name, yaml.ScalarNode) and name.value == key
    ]
    if len(hits) > 1:
        raise ReviewError(_AMBIGUOUS)
    return hits[0] if hits else None


def _compose(text: str) -> yaml.Node:
    try:
        node = yaml.compose(text, Loader=yaml.SafeLoader)
    except yaml.YAMLError as exc:
        raise ReviewError(_AMBIGUOUS) from exc
    if node is None:
        raise ReviewError(_AMBIGUOUS)
    return node


def _span(node: yaml.Node | None, text: str, offset: int) -> tuple[int, int, str]:
    """Return (start, end, quote) of a simple scalar token, else refuse."""
    if not isinstance(node, yaml.ScalarNode) or node.style in ("|", ">"):
        raise ReviewError(_AMBIGUOUS)
    start, end = node.start_mark.index, node.end_mark.index
    token = text[start:end]
    if token and token[0] in "'\"":
        quote = token[0]
        inner = token[1:-1]
        if token[-1] != quote or inner != node.value:
            raise ReviewError(_AMBIGUOUS)
        return start + offset, end + offset, quote
    if token != node.value:
        raise ReviewError(_AMBIGUOUS)
    return start + offset, end + offset, ""


def _render(value: str, quote: str) -> str:
    if quote:
        return quote + value + quote
    if yaml.safe_load(value) != value:
        return '"' + value + '"'
    return value


def _header(text: str, markdown: bool) -> tuple[int, str]:
    if not markdown:
        return 0, text
    match = _FRONT.match(text)
    if not match:
        raise ReviewError(_AMBIGUOUS)
    return match.start(1), match.group(1)


def _split_bom(raw: str) -> tuple[str, str]:
    return ("\ufeff", raw[1:]) if raw.startswith("\ufeff") else ("", raw)


def set_top_level_scalar(
    text: str, key: str, old: str, new: str, *, markdown: bool
) -> str:
    """Replace one top-level scalar, requiring its current value to be ``old``."""
    bom, text = _split_bom(text)
    offset, header = _header(text, markdown)
    node = _mapping_value(_compose(header), key)
    if not isinstance(node, yaml.ScalarNode) or node.value != old:
        raise ReviewError(f"Expected {key}: {old}")
    start, end, quote = _span(node, header, offset)
    return bom + text[:start] + _render(new, quote) + text[end:]


def replace_history_refs(text: str, old: str, new: str) -> tuple[str, list[RefEdit]]:
    """Rewrite ``l1_assets.histories[].id`` scalars equal to ``old`` in a Recipe."""
    bom, text = _split_bom(text)
    root = _compose(text)
    layer = _mapping_value(root, "l1_assets")
    histories = _mapping_value(layer, "histories") if layer is not None else None
    if histories is None:
        return bom + text, []
    if not isinstance(histories, yaml.SequenceNode):
        raise ReviewError(_AMBIGUOUS)
    seen: set[int] = set()
    spans: list[tuple[int, int, str]] = []
    for item in histories.value:
        node = _mapping_value(item, "id")
        if not isinstance(node, yaml.ScalarNode) or node.value != old:
            continue
        if id(node) in seen:
            raise ReviewError(_AMBIGUOUS)
        seen.add(id(node))
        spans.append(_span(node, text, 0))
    edits: list[RefEdit] = []
    for start, end, quote in sorted(spans, reverse=True):
        line_start = text.rfind("\n", 0, start) + 1
        line_end = text.find("\n", end)
        line_end = len(text) if line_end == -1 else line_end
        before = text[line_start:line_end].rstrip("\r")
        text = text[:start] + _render(new, quote) + text[end:]
        after = text[line_start : line_end + len(_render(new, quote)) - (end - start)]
        edits.append(
            RefEdit(text.count("\n", 0, start) + 1, before, after.rstrip("\r"))
        )
    return bom + text, sorted(edits, key=lambda e: e.line)
