"""Generate a handoff note from one imported session (V1.3 §05).

This is the only work-state path that calls a model. Everything that can refuse the
request is checked before the call, and cw, not the model, sets the source reference
and keeps what the previous note still had open.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from ..config import Settings, load_settings
from ..core.escaping import escape_xml_text
from ..core.exceptions import (
    HandoffError,
    HandoffLimitError,
    UnsupportedFormatError,
    WorkbenchError,
)
from ..core.hashing import digest
from ..core.redaction import Redactor
from ..core.tokenizer import estimate_tokens
from ..core.vault import Binding
from ..llm.policy import ConfirmCallback, enforce_remote_policy
from ..llm.prompts import load_prompt, wrap_untrusted_material
from ..llm.providers import (
    LLMClient,
    OpenAICompatibleClient,
    parse_json_response,
    resolve_provider,
)
from .handoff import (
    MAX_ITEMS,
    StoredNote,
    check_identity,
    is_repository_path,
    load_task_notes,
    record_handoff,
    task_folder,
)
from .project import TaskRef, git_branch, resolve_handoff_task
from .sessions import SessionMismatch, locate_snapshot, snapshot_body

TEMPLATE = "handoff_from_session_v1"
# Lists cw carries forward itself, so a model cannot lose a risk by not repeating it.
CARRIED = (
    "in_progress",
    "proposed_decisions",
    "pitfalls",
    "next_steps",
    "open_questions",
)
# A carried item that now appears in one of these lists has moved on.
MOVED_TO = {"next_steps": ("in_progress", "done"), "in_progress": ("done",)}
# A message header written by the session parser. Message text is always quoted
# with "> ", so it cannot forge one.
_BOUNDARY = re.compile(r"(?m)^(?=## Turn \d+$|\*\*(?:user|assistant|tool|result)\*\* )")
_USER = re.compile(r"(?m)^\*\*user\*\* ")
# The header lines of a message, bounded so that no body text can pass for one.
_HEADER = re.compile(
    r"\A(?:## Turn \d{1,9}\s*)?"
    r"(?:\*\*(?:user|assistant|tool|result)\*\* [^\n]{1,64}(?=\n|\Z))?"
)
_SLACK = 40  # wrapper joins and the omission marker
_MIN_TRANSCRIPT = 200
_MIN_PIECE = 60  # a smaller fragment of a message tells the model nothing


@dataclass(frozen=True)
class FromSession:
    id: str
    task_key: str
    expires_at: str
    session_ref: str
    previous_handoff_id: str | None
    carried_over: int
    tool: str
    omitted_messages: int  # paragraphs for a manual snapshot, here and below
    shortened_messages: int
    truncated: bool
    redactions: dict[str, int]
    warnings: list[str] = field(default_factory=list)


def handoff_from_session(
    binding: Binding,
    doc_id: str,
    *,
    project_dir: Path,
    task: str | None = None,
    provider: str | None = None,
    model_id: str | None = None,
    client: LLMClient | None = None,
    confirm: ConfirmCallback | None = None,
) -> FromSession:
    """Verify, ask the model, merge with the previous note and record the result."""
    settings = load_settings(binding.home)
    ref = resolve_handoff_task(binding, project_dir, task)
    redactor = Redactor(settings.redaction.extra_patterns)
    check_identity(redactor, ref, git_branch(ref.directory))

    found = locate_snapshot(binding, doc_id)
    if not found:
        raise WorkbenchError(
            f"Not an imported session snapshot of vault '{binding.vault}'"
        )
    path, meta, raw = found
    if meta.project != ref.project or meta.task_key != ref.task_key:
        raise SessionMismatch("The session belongs to another project or task")
    snapshot = path.relative_to(binding.home).as_posix()

    notes = load_task_notes(binding, ref.project, ref.task)
    if notes.unsupported:
        raise UnsupportedFormatError(notes.unsupported[0])
    previous = notes.latest
    carried = _numbered(previous) if previous else {}

    chosen, provider_cfg, chosen_model = resolve_provider(
        settings.llm, provider, model_id
    )
    system = load_prompt(binding.home, TEMPLATE).content
    # Rules may have been added since the import, so redact again before sending.
    units, opening = _units(meta.tool, redactor.redact(snapshot_body(raw)))
    head, sources = _head(binding, ref, settings, previous, carried)

    def session_block(text: str) -> str:
        return wrap_untrusted_material(
            source_scope=binding.vault,
            rel_path=snapshot,
            content_hash=digest(raw),
            content=text,
        )

    limit = settings.work_state.from_session_max_input_tokens
    fixed = estimate_tokens(system + head + session_block(""))
    room = limit - fixed - _SLACK
    if room < _MIN_TRANSCRIPT:
        raise WorkbenchError(
            f"work_state.from_session_max_input_tokens is {limit}, too small to "
            "include any of the session; raise it"
        )
    transcript, omitted, shortened = _fit(units, opening, room)

    enforce_remote_policy(
        binding,
        chosen,
        provider_cfg,
        chosen_model,
        source_scopes=[binding.vault],
        source_paths=[snapshot, *sources],
        purpose="handoff from-session (session snapshot"
        + (" and the previous handoff note)" if previous else ")"),
        confirm=confirm,
    )
    active = client if client is not None else OpenAICompatibleClient(settings.llm)
    response = active.complete(
        provider=chosen,
        model_id=chosen_model,
        system_prompt=system,
        user_prompt=head + session_block(transcript),
        temperature=0.0,
    )
    content, carried_over, capped = _merge(
        parse_json_response(response.content), previous, carried
    )

    previous_id = previous.note.id if previous else None
    try:
        recorded = record_handoff(
            binding,
            content,
            project_dir=project_dir,
            task=ref.task,
            previous_handoff_id=previous_id,
            tool=meta.tool,
            session=(doc_id, digest(raw)),
            # The model call is slow; the declaration may have been edited since.
            expected_task_key=ref.task_key,
        )
    except HandoffLimitError as exc:
        if not carried_over:
            raise
        raise HandoffLimitError(
            f"{exc} ({carried_over} open item(s) were carried over from the previous "
            "note and are never trimmed.)"
        ) from exc
    return FromSession(
        id=recorded.id,
        task_key=recorded.task_key,
        expires_at=recorded.expires_at.isoformat(),
        session_ref=doc_id,
        previous_handoff_id=previous_id,
        carried_over=carried_over,
        tool=meta.tool,
        omitted_messages=omitted,
        shortened_messages=shortened,
        truncated=bool(omitted or shortened),
        redactions=recorded.redactions,
        warnings=[*capped, *(f"Ignored handoff note {n}" for n in notes.invalid)],
    )


# --- input ----------------------------------------------------------------------------


def _numbered(previous: StoredNote) -> dict[str, tuple[str, str]]:
    items = [(name, text) for name in CARRIED for text in getattr(previous.note, name)]
    return {f"P{number}": item for number, item in enumerate(items, 1)}


def _head(
    binding: Binding,
    ref: TaskRef,
    settings: Settings,
    previous: StoredNote | None,
    carried: dict[str, tuple[str, str]],
) -> tuple[str, list[str]]:
    """The user prompt before the transcript, and the extra files it discloses."""
    state = settings.work_state
    ceiling = min(state.max_tokens_per_note, state.max_tokens_total)
    open_items = {key: {"list": n, "text": t} for key, (n, t) in carried.items()}
    used = estimate_tokens(json.dumps(open_items, ensure_ascii=False)) if carried else 0
    target = max(ceiling - used - 200, 200)
    head = f"Task: {ref.task_key}\nKeep your JSON under about {target} tokens.\n\n"
    if not previous:
        return head, []
    relative = (
        f"{task_folder(binding.vault, ref.project, ref.task)}/{previous.note.id}.md"
    )
    body = {
        "goal": previous.note.goal,
        "done": previous.note.done,
        "open_items": open_items,
    }
    head += wrap_untrusted_material(
        source_scope=binding.vault,
        rel_path=relative,
        content_hash=previous.content_hash,
        content=json.dumps(body, ensure_ascii=False, indent=1),
    )
    return head + "\n\n", [relative]


def _units(tool: str, body: str) -> tuple[list[str], int]:
    """Split into messages (logs) or paragraphs (manual) and find the opening one."""
    if tool == "manual":
        return [p.strip() for p in re.split(r"\n\s*\n", body) if p.strip()], 0
    units: list[str] = []
    heading = ""
    for block in _BOUNDARY.split(body):
        if block.startswith("## Turn "):
            heading = block
        elif block.strip():
            units.append((heading + block).strip())
            heading = ""
    opening = next((i for i, unit in enumerate(units) if _USER.search(unit)), 0)
    return units, opening


def _cost(text: str) -> int:
    return estimate_tokens(escape_xml_text(text))


def _clip(text: str, limit: int, *, end: bool) -> str:
    """The longest start, or end, of ``text`` that costs at most ``limit`` tokens."""
    low, high = 0, min(len(text), limit * 20)
    while low < high:
        middle = (low + high + 1) // 2
        piece = text[-middle:] if end else text[:middle]
        if _cost(piece) <= limit:
            low = middle
        else:
            high = middle - 1
    return text[len(text) - low :] if end else text[:low]


def _shorten(unit: str, limit: int) -> str:
    """Both ends of one message within ``limit`` tokens, under its header lines."""
    header = _HEADER.match(unit).group()
    body = unit[len(header) :]
    spare = limit - _cost(f"{header}\n[... cut ...]\n") - 4
    if spare < 2:
        return ""
    start = header + _clip(body, spare // 2, end=False)
    finish = _clip(body, spare - spare // 2, end=True)
    return "\n".join(part for part in (start, "[... cut ...]", finish) if part)


def _fit(units: list[str], opening: int, room: int) -> tuple[str, int, int]:
    """The text to send, how many messages were left out and how many shortened.

    The opening request is guaranteed a quarter of the room and also gets whatever
    newer messages leave. Cut by message, not by turn: one turn can hold hundreds
    of tool calls.
    """
    whole = "\n\n".join(units)
    if _cost(whole) <= room:
        return whole, 0, 0
    first = units[opening]
    if len(units) == 1:
        return _shorten(first, room), 0, 1
    reserve = min(_cost(first), room // 4)
    left = room - reserve
    others = [index for index in range(len(units)) if index != opening]
    kept: dict[int, str] = {}
    cut: list[int] = []  # newest first
    for index in reversed(others):
        unit = units[index]
        cost = _cost(unit)
        # While older messages are waiting, no single one may take half the room.
        share = left if index == others[0] else min(left, room // 2)
        if cost + 2 > share:
            if share < _MIN_PIECE:
                break
            unit = _shorten(unit, share - 2)
            if not unit:
                break
            cut.append(index)
            cost = _cost(unit)
        kept[index] = unit
        left -= cost + 2
    # Unused room goes to the opening request first, then to shortened messages.
    head_room = reserve + left
    head = first if _cost(first) <= head_room else _shorten(first, head_room)
    left = head_room - _cost(head)
    for index in cut:
        size = _cost(kept[index])
        whole_size = _cost(units[index])
        kept[index] = (
            units[index]
            if whole_size <= size + left
            else _shorten(units[index], size + left)
        )
        left -= _cost(kept[index]) - size
    shortened = sum(kept[i] != units[i] for i in cut) + (head != first)
    omitted = len(others) - len(kept)
    marker = [f"[... {omitted} messages omitted ...]"] if omitted else []
    before = [kept[i] for i in sorted(kept) if i < opening]
    after = [kept[i] for i in sorted(kept) if i > opening]
    # What was left out is older than everything kept, apart from the opening.
    parts = [*marker, *before, head, *after] if before else [head, *marker, *after]
    return "\n\n".join(parts), omitted, shortened


# --- output ---------------------------------------------------------------------------


def _strings(reply: dict[str, object], name: str) -> list[str]:
    value = reply.get(name)
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        # Name the field only: the value may quote the session.
        raise HandoffError(f"Model output field '{name}' must be a list of strings")
    return [x.strip() for x in value if x.strip()]


def _merge(
    reply: dict[str, object],
    previous: StoredNote | None,
    carried: dict[str, tuple[str, str]],
) -> tuple[dict[str, object], int, list[str]]:
    """Whitelisted model fields plus every previous open item not marked resolved."""
    goal = reply.get("goal")
    if not isinstance(goal, str) or not goal.strip():
        if not previous:
            raise HandoffError("Model output has no goal")
        goal = previous.note.goal
    new = {name: _strings(reply, name) for name in ("done", *CARRIED)}
    resolved = set(_strings(reply, "resolved"))

    kept: dict[str, list[str]] = {name: [] for name in CARRIED}
    for key, (name, text) in carried.items():
        moved = any(text.strip() in new[other] for other in MOVED_TO.get(name, ()))
        if key not in resolved and not moved:
            kept[name].append(text)

    # Neither list is carried over, so a long one is shortened rather than refused.
    # A file hint that is not a repository path is just dropped.
    hints = {
        "done": new["done"],
        "files": [f for f in _strings(reply, "files") if is_repository_path(f)],
    }
    warnings = [
        f"Model output: kept the first {MAX_ITEMS} of {len(items)} '{name}' entries"
        for name, items in hints.items()
        if len(items) > MAX_ITEMS
    ]
    content: dict[str, object] = {
        "goal": goal.strip(),
        **{name: items[:MAX_ITEMS] for name, items in hints.items()},
    }
    for name in CARRIED:
        items = list(kept[name])
        seen = {item.strip() for item in items}
        items.extend(dict.fromkeys(t for t in new[name] if t not in seen))
        content[name] = items
    return content, sum(map(len, kept.values())), warnings
