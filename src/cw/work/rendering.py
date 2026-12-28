"""The XML of the work state layer, used to size notes on write and to compile."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..core.escaping import escape_xml_attr, escape_xml_text

if TYPE_CHECKING:
    from .handoff import HandoffNote


def render_handoff_item(note: HandoffNote) -> str:
    attrs = (
        f'id="{escape_xml_attr(note.id)}" '
        f'tool="{escape_xml_attr(note.tool)}" '
        f'created_at="{note.created_at.isoformat()}" '
        f'expires_at="{note.expires_at.isoformat()}" '
        f'branch="{escape_xml_attr(note.branch or "")}"'
    )
    lines = [f"<handoff {attrs}>", f"  <goal>{escape_xml_text(note.goal)}</goal>"]
    for name in (
        "done",
        "in_progress",
        "proposed_decisions",
        "pitfalls",
        "next_steps",
        "files",
        "open_questions",
    ):
        items = getattr(note, name)
        if not items:
            continue
        unconfirmed = name in ("proposed_decisions", "open_questions")
        note_attr = ' note="unconfirmed_not_fact"' if unconfirmed else ""
        lines.append(f"  <{name}{note_attr}>")
        lines.extend(f"    <item>{escape_xml_text(item)}</item>" for item in items)
        lines.append(f"  </{name}>")
    lines.append("</handoff>")
    return "\n".join(lines)


def render_work_state(blocks: list[str]) -> str:
    return (
        '<work_state trust_level="unreviewed_work_state">\n'
        + "\n".join(blocks)
        + "\n</work_state>"
    )
