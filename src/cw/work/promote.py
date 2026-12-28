"""Promote a handoff note into a History draft (V1.3 §04).

The conversion is deterministic and calls no model. It only ever creates a draft:
publishing stays with ``cw review``, where each candidate decision is confirmed.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from ..config import load_settings
from ..content.review import Entry, scan_vault
from ..core.exceptions import HandoffError, UnsupportedFormatError, WorkbenchError
from ..core.models import Decision, HistoryAsset, Session, Task, dump_asset, load_asset
from ..core.operations import stable_vault
from ..core.vault import PROMOTED_PREFIX, Binding, checked_path, is_draft_history_path
from .handoff import ID_PATTERN, HandoffNote, StoredNote, iter_task_folders, read_folder
from .sessions import find_snapshot, rename_exclusive

UNFINISHED = ("open", "in_progress", "blocked")
_NOTE_LINE = re.compile(r"^- 交接单：`([\w.-]+)`$", re.MULTILINE)
_HASH_LINE = re.compile(r"^- 内容哈希：`(sha256:[0-9a-f]{64})`$", re.MULTILINE)

Source = Literal["none", "verified", "unavailable"]


@dataclass(frozen=True)
class Promotion:
    draft_id: str
    path: str
    status: str
    created: bool
    previous_snapshot_id: str | None
    source: Source
    expired: bool
    stale_predecessor: bool = False  # the draft can no longer be approved


@dataclass(frozen=True)
class Candidate:
    """An entry this promotion added, listed in the draft body for the reviewer."""

    kind: Literal["decision", "task", "open_question"]
    ref: str
    origin: str


def promote_handoff(binding: Binding, handoff_id: str) -> Promotion:
    """Create the History draft for one note, or report the one that already exists."""
    if not re.fullmatch(ID_PATTERN, handoff_id):
        raise HandoffError("Expected a handoff ID such as ho-<UTC time>-<suffix>")
    with stable_vault(binding):
        stored = _locate(binding, handoff_id)
        note = stored.note
        found = find_snapshot(binding, note) if note.session_ref else None
        source: Source = (
            "none" if not note.session_ref else "verified" if found else "unavailable"
        )
        expired = note.expires_at <= datetime.now(UTC)
        draft_id = PROMOTED_PREFIX + handoff_id
        entries = scan_vault(binding)

        existing = [e for e in entries if e.asset.id == draft_id]
        if existing:
            entry = _same_promotion(existing, stored)
            assert isinstance(entry.asset, HistoryAsset)
            stale = False
            if is_draft_history_path(entry.rel):
                current = _active_snapshot(entries, note.project)
                current_id = current.id if current else None
                stale = entry.asset.previous_snapshot_id != current_id
            return Promotion(
                draft_id,
                entry.rel,
                entry.asset.status,
                False,
                entry.asset.previous_snapshot_id,
                _recorded_source(binding, note, entry.asset),
                expired,
                stale,
            )

        previous = _active_snapshot(entries, note.project)
        session = None
        if found:
            path, meta, _ = found
            session = Session(
                tool=meta.tool,
                source_scope=binding.vault,
                path=path.relative_to(binding.home).as_posix(),
                content_hash=note.session_content_hash,
            )
        retired = _retired_decisions(entries, previous)
        asset, body = _draft(stored, previous, retired, session)
        relative = f"vaults/{binding.vault}/histories/drafts/{draft_id}.md"
        binding.validate_asset_policy(binding.vault, asset)
        binding.validate_refs(binding.vault, asset)
        _publish(binding, relative, dump_asset(asset, body))
        return Promotion(
            draft_id,
            relative,
            "draft",
            True,
            asset.previous_snapshot_id,
            source,
            expired,
        )


def _locate(binding: Binding, handoff_id: str) -> StoredNote:
    """Exactly one file of the bound Vault may claim this ID, and it must be valid."""
    name = f"{handoff_id}.md"
    folders = [
        folder
        for folder in iter_task_folders(binding)
        if checked_path(binding.home, f"{folder}/{name}").exists()
    ]
    if not folders:
        raise HandoffError(f"Handoff {handoff_id} not found in vault '{binding.vault}'")
    if len(folders) > 1:
        raise HandoffError(f"Handoff {handoff_id} exists in more than one task")
    notes = read_folder(
        binding,
        folders[0],
        extra_patterns=load_settings(binding.home).redaction.extra_patterns,
    )
    for stored in (*notes.valid, *notes.expired):
        if stored.note.id == handoff_id:
            return stored
    prefix = f"{name}: "
    for line in notes.unsupported:
        if line.startswith(prefix):
            raise UnsupportedFormatError(line)
    for line in notes.invalid:
        if line.startswith(prefix):
            raise HandoffError(f"Invalid handoff {line}")
    raise HandoffError(f"Handoff {handoff_id} could not be read")


def _same_promotion(existing: list[Entry], stored: StoredNote) -> Entry:
    """Return the earlier result only if it came from exactly this note content."""
    entry = existing[0]
    if (
        len(existing) != 1
        or not isinstance(entry.asset, HistoryAsset)
        or entry.asset.project != stored.note.project
        or _NOTE_LINE.findall(entry.body) != [stored.note.id]
    ):
        raise WorkbenchError(
            f"Asset ID '{entry.asset.id}' already belongs to something else"
        )
    if _HASH_LINE.findall(entry.body) != [stored.content_hash]:
        raise WorkbenchError(
            f"Handoff content hash differs from the one recorded in {entry.rel}; "
            "nothing was changed"
        )
    return entry


def _recorded_source(
    binding: Binding, note: HandoffNote, draft: HistoryAsset
) -> Source:
    """What the existing draft holds, not what could be verified today."""
    if not note.session_ref:
        return "none"
    recorded = any(
        s.source_scope == binding.vault and s.content_hash == note.session_content_hash
        for s in draft.source_sessions
    )
    return "verified" if recorded else "unavailable"


def _published(entries: list[Entry]) -> list[HistoryAsset]:
    """History outside drafts/; a file there was never approved, whatever it says."""
    return [
        e.asset
        for e in entries
        if isinstance(e.asset, HistoryAsset) and not is_draft_history_path(e.rel)
    ]


def _active_snapshot(entries: list[Entry], project: str) -> HistoryAsset | None:
    actives = [
        a for a in _published(entries) if a.project == project and a.status == "active"
    ]
    if len(actives) > 1:
        raise WorkbenchError(
            f"Project '{project}' has {len(actives)} active snapshots; run cw doctor"
        )
    return actives[0] if actives else None


def _retired_decisions(entries: list[Entry], previous: HistoryAsset | None) -> set[str]:
    """Summaries superseded anywhere on the chain.

    A promoted snapshot carries only active decisions, so the immediate
    predecessor alone forgets what an earlier one retired.
    """
    by_id = {a.id: a for a in _published(entries)}
    retired: set[str] = set()
    seen: set[str] = set()
    current = previous
    while current and current.id not in seen:
        seen.add(current.id)
        retired.update(
            d.summary.strip() for d in current.decisions if d.status == "superseded"
        )
        current = by_id.get(current.previous_snapshot_id)
    return retired


def _entry_id(prefix: str, handoff_id: str, field: str, index: int) -> str:
    key = json.dumps([handoff_id, field, index], separators=(",", ":"))
    return f"{prefix}-{hashlib.sha256(key.encode()).hexdigest()[:16]}"


def _draft(
    stored: StoredNote,
    previous: HistoryAsset | None,
    retired: set[str],
    session: Session | None,
) -> tuple[HistoryAsset, str]:
    """Carry the active snapshot forward and add the note's entries. No merging."""
    note = stored.note
    day = note.created_at.astimezone(UTC).date()
    decisions = (
        [d for d in previous.decisions if d.status == "active"] if previous else []
    )
    tasks = (
        [t for t in previous.open_tasks if t.status in UNFINISHED] if previous else []
    )
    finished = (
        [t for t in previous.open_tasks if t.status == "done"] if previous else []
    )
    questions = list(previous.open_questions) if previous else []
    sessions = list(previous.source_sessions) if previous else []
    added: list[Candidate] = []
    seen_questions = {q.strip() for q in questions}

    def ask(text: str, origin: str) -> None:
        if text.strip() not in seen_questions:
            seen_questions.add(text.strip())
            questions.append(text)
            added.append(Candidate("open_question", f"#{len(questions)}", origin))

    for index, text in enumerate(note.open_questions):
        ask(text.strip(), f"open_questions[{index}]")

    known = {d.summary.strip() for d in decisions}
    for index, text in enumerate(note.proposed_decisions):
        summary, origin = text.strip(), f"proposed_decisions[{index}]"
        if summary in known:
            continue
        if summary in retired:
            ask(
                f"决策冲突：“{summary}”在前序快照中已被取代，"
                f"交接单 {note.id} 再次提出，待确认",
                origin,
            )
            continue
        known.add(summary)
        key = _entry_id("dec", note.id, "proposed_decisions", index)
        decisions.append(Decision(id=key, status="active", date=day, summary=summary))
        added.append(Candidate("decision", key, origin))

    for field, status in (("in_progress", "in_progress"), ("next_steps", "open")):
        for index, text in enumerate(getattr(note, field)):
            title, origin = text.strip(), f"{field}[{index}]"
            same = [t for t in tasks if t.title.strip() == title]
            if not same:
                same = [t for t in finished if t.title.strip() == title]
                tasks.extend(same)  # keep the original status visible
            if same:
                if all(t.status != status for t in same):
                    ask(
                        f"任务状态冲突：“{title}”原状态为 {same[0].status}，"
                        f"交接单 {note.id} 记为 {status}，待确认",
                        origin,
                    )
                continue
            key = _entry_id("task", note.id, field, index)
            tasks.append(Task(id=key, title=title, status=status, updated_at=day))
            added.append(Candidate("task", key, origin))

    for items in (decisions, tasks):
        if len({item.id for item in items}) != len(items):
            raise WorkbenchError(
                "Entry IDs collide with the active snapshot; fix its duplicate IDs"
            )
    if session and session not in sessions:
        sessions.append(session)

    asset = HistoryAsset(
        id=PROMOTED_PREFIX + note.id,
        type="history",
        title=f"{note.project} 阶段快照（提升自交接单）",
        project=note.project,
        snapshot_date=datetime.now(UTC).date(),
        status="draft",
        previous_snapshot_id=previous.id if previous else None,
        source_sessions=sessions,
        decisions=decisions,
        open_tasks=tasks,
        open_questions=questions,
        tags=list(previous.tags) if previous else [note.project],
    )
    return asset, _body(stored, session, added)


def _body(stored: StoredNote, session: Session | None, added: list[Candidate]) -> str:
    """Provenance for the reviewer. History bodies never enter a context package."""
    note = stored.note
    if session:
        reference = f"`{note.session_ref}`（已核验）"
    elif note.session_ref:
        reference = "原文不可用，未核验"
    else:
        reference = "未关联"
    lines = [
        "## 来源说明",
        "",
        f"- 交接单：`{note.id}`",
        f"- 内容哈希：`{stored.content_hash}`",
        f"- 任务：`{note.task_key}`",
        f"- 会话引用：{reference}",
        "",
        "## 候选条目（未经确认，发布前逐项核对）",
        "",
    ]
    lines += [f"- {c.kind} `{c.ref}` ← {c.origin}" for c in added] or ["- 无新增"]
    return "\n".join(lines) + "\n"


def _publish(binding: Binding, relative: str, content: str) -> None:
    """Exclusive and atomic: an interrupted run leaves no half-written draft."""
    target = binding.asset_path(binding.vault, relative)
    load_asset(Path(relative), content.encode("utf-8"))
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f".{target.name}.{secrets.token_hex(4)}.tmp")
    try:
        with temp.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        rename_exclusive(temp, target)
    except FileExistsError as exc:
        raise WorkbenchError(f"Refusing to overwrite {relative}") from exc
    finally:
        temp.unlink(missing_ok=True)
