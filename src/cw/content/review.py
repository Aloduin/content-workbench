"""Human review of drafts: list, show, approve, reject (V1.3 §02).

Approval is the only way an AI-written draft becomes verified or active, so every
confirmation happens before the first business write, the Vault lock is held for
the whole operation, and a write-ahead record makes an interrupted run diagnosable.
Nothing here is reachable from MCP, and there is no ``--yes`` bypass.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import secrets
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal, Protocol

from pydantic import ValidationError

from ..core import operations
from ..core.database import database
from ..core.exceptions import ReviewError, WorkbenchError
from ..core.hashing import digest
from ..core.models import (
    HEADINGS,
    BackgroundAsset,
    Decision,
    HistoryAsset,
    RecipeAsset,
    Reusable,
    SkillAsset,
)
from ..core.vault import (
    Binding,
    checked_path,
    is_draft_history_path,
    is_promoted_history,
)
from .asset_graph import check_asset_graph
from .indexer import _index, asset_files, parse
from .skill_eval import (
    SkillEvalReport,
    SkillEvalSuite,
    _heading_sections,
    _run_static_checks,
    default_suite_path,
    load_eval_suite,
)
from .yamledit import RefEdit, replace_history_refs, set_top_level_scalar

Kind = Literal["background", "history", "skill"]
Action = Literal["approve", "reject"]
TestStatus = Literal["passed", "failed", "stale", "missing"]

APPROVED: dict[str, str] = {
    "background": "active",
    "history": "active",
    "skill": "verified",
}
REJECTED: dict[str, str] = {
    "background": "archived",
    "history": "archived",
    "skill": "deprecated",
}

# Test seam: called with a named point so tests can inject a crash anywhere.
fault: Callable[[str], None] | None = None


def _hit(point: str) -> None:
    if fault is not None:
        fault(point)


class Confirmer(Protocol):
    def interactive(self) -> bool: ...

    def show(self, text: str) -> None: ...

    def ask(self, prompt: str, expected: str) -> bool: ...


@dataclass(frozen=True)
class Entry:
    asset: Reusable
    body: str
    rel: str
    raw: bytes

    @property
    def kind(self) -> str:
        return self.asset.type

    @property
    def text(self) -> str:
        return self.raw.decode("utf-8")


@dataclass(frozen=True)
class SkillTest:
    status: TestStatus
    detail: str
    report: str | None
    static: str | None
    inputs: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Change:
    path: str
    action: Literal["replace", "create", "delete"]
    before: bytes | None
    after: bytes | None


@dataclass(frozen=True)
class Plan:
    action: Action
    vault: str
    asset_id: str
    kind: str
    draft_rel: str
    changes: tuple[Change, ...]
    recipe_edits: tuple[tuple[str, RefEdit], ...]
    skill: SkillTest | None
    previous_id: str | None
    suite_hash: str | None

    def fingerprint(self) -> str:
        data = {
            "action": self.action,
            "id": self.asset_id,
            "suite_hash": self.suite_hash,
            "changes": [
                [c.path, c.action, operations.sha(c.before), operations.sha(c.after)]
                for c in self.changes
            ],
            "skill": None
            if self.skill is None
            else [self.skill.status, self.skill.report, list(self.skill.inputs)],
        }
        return hashlib.sha256(
            json.dumps(data, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()


# ---------------------------------------------------------------- scanning


def scan_vault(binding: Binding) -> list[Entry]:
    """Parse every asset in the bound Vault. Any invalid file stops the review."""
    entries: list[Entry] = []
    for path, relative, kind in asset_files(binding, binding.vault):
        raw = path.read_bytes()
        try:
            asset, body = parse(path, raw, kind)
            binding.validate_asset_policy(binding.vault, asset)
        except WorkbenchError as exc:
            raise ReviewError(f"Fix invalid assets first (cw doctor): {exc}") from exc
        binding.validate_refs(binding.vault, asset)
        entries.append(Entry(asset, body, relative, raw))
    return entries


def _reviewable(entry: Entry) -> bool:
    if entry.asset.status != "draft":
        return False
    if entry.kind == "history":
        return is_draft_history_path(entry.rel)
    return entry.kind in ("background", "skill")


def find_draft(entries: list[Entry], asset_id: str) -> Entry:
    matches = [e for e in entries if e.asset.id == asset_id]
    if not matches:
        raise ReviewError(f"Draft '{asset_id}' not found in this Vault")
    if len(matches) > 1:
        raise ReviewError(f"Duplicate asset ID '{asset_id}'; run cw doctor")
    entry = matches[0]
    if not _reviewable(entry):
        raise ReviewError(
            f"'{asset_id}' is not a reviewable draft "
            f"({entry.kind}, status {entry.asset.status})"
        )
    return entry


# ----------------------------------------------------------- skill reports


def _report_pattern(skill_id: str) -> re.Pattern[str]:
    return re.compile(rf"{re.escape(skill_id)}-\d{{8}}T\d{{6}}Z-[0-9a-f]{{6}}\.json")


def skill_test(
    binding: Binding, entry: Entry, suite_hash: str | None = None
) -> SkillTest:
    """Match reports to this exact Skill content; a changed Skill never inherits them."""
    asset = entry.asset
    assert isinstance(asset, SkillAsset)
    content_hash = digest(entry.raw)
    folder = checked_path(binding.home, f"packages/{binding.vault}/skill_evals")
    pattern = _report_pattern(asset.id)
    matching: list[tuple[datetime, SkillEvalReport, str]] = []
    others = 0
    inputs: list[tuple[str, str]] = []
    if folder.is_dir():
        for child in sorted(folder.iterdir()):
            if not pattern.fullmatch(child.name):
                continue
            relative = child.relative_to(binding.home).as_posix()
            path = checked_path(binding.home, relative)
            try:
                raw = path.read_bytes()
                report = SkillEvalReport.model_validate_json(raw)
                when = datetime.fromisoformat(report.executed_at)
            except (OSError, ValidationError, ValueError) as exc:
                raise ReviewError(
                    f"Skill test report {child.name} is unreadable or corrupt"
                ) from exc
            inputs.append((relative, digest(raw)))
            same = (
                report.skill_id == asset.id
                and report.skill_vault == binding.vault
                and report.skill_version == asset.version
                and report.skill_content_hash == content_hash
                and (suite_hash is None or report.suite_hash == suite_hash)
            )
            if same:
                matching.append((when, report, relative))
            else:
                others += 1
    complete = sorted((m for m in matching if not m[1].static_only), key=lambda m: m[0])
    static = sorted((m for m in matching if m[1].static_only), key=lambda m: m[0])
    static_state = None
    if static:
        static_state = "passed" if static[-1][1].static_checks.passed else "failed"
    frozen = tuple(inputs)
    if complete:
        _, report, relative = complete[-1]
        clean = (
            report.static_checks.passed
            and bool(report.cases)
            and all(case.auto_passed for case in report.cases)
            and report.human_review.status != "rejected"
        )
        if clean:
            return SkillTest(
                "passed",
                "latest matching report passed",
                relative,
                static_state,
                frozen,
            )
        return SkillTest(
            "failed",
            "latest matching report has failures",
            relative,
            static_state,
            frozen,
        )
    if others and not static:
        return SkillTest(
            "stale",
            "reports exist only for another content hash, version or suite",
            None,
            static_state,
            frozen,
        )
    detail = "only a static check exists" if static else "no report"
    return SkillTest("missing", detail, None, static_state, frozen)


def _suite(entry: Entry, path: Path | None) -> tuple[SkillEvalSuite | None, str | None]:
    if path is None:
        path = default_suite_path(entry.asset.id)
        if not path.exists() and not path.is_symlink():
            return None, None
    path = path.absolute()
    checked_path(Path(path.anchor), path.relative_to(path.anchor).as_posix())
    suite, checksum = load_eval_suite(path)
    if suite.skill_id != entry.asset.id:
        raise ReviewError("Test suite skill_id does not match the draft")
    return suite, checksum


def _static_review(
    binding: Binding, entry: Entry, suite: SkillEvalSuite | None
) -> list[str]:
    """Static checks run on the spot. Returns failure messages (empty = passed)."""
    asset = entry.asset
    assert isinstance(asset, SkillAsset)
    problems: list[str] = []
    sections = _heading_sections(entry.body)
    for heading in HEADINGS:
        if not sections.get(heading, "").strip():
            problems.append(f"missing or empty section: {heading}")
    try:
        binding.validate_asset_policy(binding.vault, asset)
        binding.validate_refs(binding.vault, asset)
    except WorkbenchError as exc:
        problems.append(f"source policy: {exc}")
    if suite is not None:
        report = _run_static_checks(binding, binding.vault, asset, entry.body, suite)
        if not report.passed:
            problems.append("static checks against the test suite failed")
    return problems


# ------------------------------------------------------------------- plans


def _validate(rel: str, data: bytes, kind: str, status: str | None) -> None:
    asset, _ = parse(Path(rel), data, kind)
    if status is not None and asset.status != status:
        raise ReviewError(f"Planned content for {rel} has unexpected status")


def _status_change(entry: Entry, old: str, new: str) -> bytes:
    text = set_top_level_scalar(
        entry.text, "status", old, new, markdown=entry.rel.endswith(".md")
    )
    return text.encode("utf-8")


def build_plan(
    binding: Binding,
    entries: list[Entry],
    draft: Entry,
    action: Action,
    *,
    suite_path: Path | None = None,
) -> Plan:
    asset = draft.asset
    kind = draft.kind
    target = (APPROVED if action == "approve" else REJECTED)[kind]
    skill: SkillTest | None = None
    suite_hash = None
    if kind == "skill":
        suite, suite_hash = _suite(draft, suite_path)
        skill = skill_test(binding, draft, suite_hash)
        if action == "approve":
            if skill.status == "failed":
                raise ReviewError(
                    "The matching Skill test failed; fix the Skill and re-run cw skill-test"
                )
            problems = _static_review(binding, draft, suite)
            if problems:
                raise ReviewError("Static checks failed: " + "; ".join(problems))
    changes: list[Change] = []
    recipe_edits: list[tuple[str, RefEdit]] = []
    previous: str | None = None
    if kind == "history" and action == "approve":
        assert isinstance(asset, HistoryAsset)
        previous = asset.previous_snapshot_id
        actives = [
            e
            for e in entries
            if e.kind == "history"
            and e.asset.project == asset.project
            and e.asset.status == "active"
            and not is_draft_history_path(e.rel)
        ]
        if previous is None and actives:
            raise ReviewError(
                f"Project '{asset.project}' already has an active snapshot; "
                "the draft must declare previous_snapshot_id"
            )
        if previous is not None and (
            len(actives) != 1 or actives[0].asset.id != previous
        ):
            raise ReviewError(
                f"previous_snapshot_id '{previous}' is not the single active snapshot "
                f"of project '{asset.project}'"
            )
        new_rel = f"vaults/{binding.vault}/histories/{asset.id}.md"
        if checked_path(binding.home, new_rel).exists():
            raise ReviewError(f"Target already exists: {new_rel}")
        if actives:
            old = actives[0]
            changes.append(
                Change(
                    old.rel,
                    "replace",
                    old.raw,
                    _status_change(old, "active", "archived"),
                )
            )
        changes.append(
            Change(new_rel, "create", None, _status_change(draft, "draft", target))
        )
        changes.append(Change(draft.rel, "delete", draft.raw, None))
        if previous is not None:
            for recipe in (e for e in entries if isinstance(e.asset, RecipeAsset)):
                text, edits = replace_history_refs(recipe.text, previous, asset.id)
                if edits:
                    changes.append(
                        Change(recipe.rel, "replace", recipe.raw, text.encode("utf-8"))
                    )
                    recipe_edits.extend((recipe.rel, edit) for edit in edits)
    else:
        changes.append(
            Change(
                draft.rel, "replace", draft.raw, _status_change(draft, "draft", target)
            )
        )
    for change in changes:
        if change.after is None:
            continue
        if change.action == "create":
            _validate(change.path, change.after, "history", "active")
        elif change.path == draft.rel:
            _validate(change.path, change.after, kind, target)
        else:
            _validate(change.path, change.after, _kind_of(change.path), None)
    _preflight(binding, entries, changes)
    return Plan(
        action,
        binding.vault,
        asset.id,
        kind,
        draft.rel,
        tuple(changes),
        tuple(recipe_edits),
        skill,
        previous,
        suite_hash,
    )


def _preflight(binding: Binding, entries: list[Entry], changes: list[Change]) -> None:
    """Check the post-review inventory in memory, before any write or prompt."""
    projected = {entry.rel: entry.asset for entry in entries}
    for change in changes:
        if change.after is None:
            del projected[change.path]
        else:
            projected[change.path] = parse(
                Path(change.path), change.after, _kind_of(change.path)
            )[0]
    known = {}
    histories = []
    recipes = []

    def register(owner: str, asset: Reusable) -> None:
        binding.validate_asset_policy(owner, asset)
        binding.validate_refs(owner, asset)
        key = (owner, asset.id)
        if key in known:
            raise ReviewError(f"Duplicate asset ID '{asset.id}'; run cw doctor")
        known[key] = (asset.type, getattr(asset, "project", None))
        if isinstance(asset, HistoryAsset):
            histories.append(asset)
        elif isinstance(asset, RecipeAsset):
            recipes.append((owner, asset))

    for asset in projected.values():
        register(binding.vault, asset)
    if binding.shared_skills:
        for path, _, kind in asset_files(binding, "shared"):
            register("shared", parse(path, path.read_bytes(), kind)[0])

    def fail(_severity: str, code: str, message: str) -> None:
        raise ReviewError(f"{code}: {message}")

    check_asset_graph(binding, known, histories, recipes, fail)


def _kind_of(rel: str) -> str:
    return {
        "backgrounds": "background",
        "histories": "history",
        "skills": "skill",
        "recipes": "recipe",
    }[rel.split("/")[2]]


# ----------------------------------------------------------------- display


def _source_summary(asset: Reusable) -> str:
    if isinstance(asset, BackgroundAsset):
        paths = [ref.path for ref in asset.source_refs]
    elif isinstance(asset, HistoryAsset):
        paths = [ref.path for ref in asset.source_sessions]
    elif isinstance(asset, SkillAsset):
        paths = [ref.path for ref in asset.source_refs]
    else:
        paths = []
    if not paths:
        return "-"
    return paths[0] + (f" (+{len(paths) - 1})" if len(paths) > 1 else "")


def list_drafts(binding: Binding) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for entry in scan_vault(binding):
        if not _reviewable(entry):
            continue
        asset = entry.asset
        date = (
            str(asset.snapshot_date)
            if isinstance(asset, HistoryAsset)
            else str(asset.updated_at)
            if isinstance(asset, BackgroundAsset)
            else "-"
        )
        test = "-"
        if isinstance(asset, SkillAsset):
            try:
                test = skill_test(binding, entry, _suite(entry, None)[1]).status
            except ReviewError:
                test = "error"
        rows.append(
            {
                "id": asset.id,
                "type": entry.kind,
                "project": getattr(asset, "project", "-"),
                "date": date,
                "source": _source_summary(asset),
                "skill_test": test,
            }
        )
    return sorted(rows, key=lambda r: (r["type"], r["id"]))


def _previous_text(entries: list[Entry], draft: Entry) -> tuple[str, str] | None:
    asset = draft.asset
    if not isinstance(asset, HistoryAsset):
        return None
    wanted = asset.previous_snapshot_id
    for entry in entries:
        if entry.kind != "history" or entry.asset.project != asset.project:
            continue
        if (wanted and entry.asset.id == wanted) or (
            not wanted
            and entry.asset.status == "active"
            and not is_draft_history_path(entry.rel)
        ):
            return entry.rel, entry.text
    return None


def candidate_decisions(entries: list[Entry], draft: Entry) -> list[Decision]:
    """Active decisions a promoted draft adds or rewords; each needs confirmation.

    Compared with the predecessor itself, not the draft body, so editing the
    draft cannot drop an entry from the list without removing the decision.
    """
    asset = draft.asset
    if not isinstance(asset, HistoryAsset) or not is_promoted_history(asset.id):
        return []
    known = {
        (decision.id, decision.summary)
        for entry in entries
        if isinstance(entry.asset, HistoryAsset)
        and entry.asset.id == asset.previous_snapshot_id
        for decision in entry.asset.decisions
        if decision.status == "active"
    }
    return [
        decision
        for decision in asset.decisions
        if decision.status == "active" and (decision.id, decision.summary) not in known
    ]


def _printable(text: str) -> str:
    """Keep untrusted text on one line and free of terminal control sequences.

    Space separators and the emoji joiner are ordinary text; control and bidi
    characters stay escaped.
    """
    return "".join(
        c
        if c.isprintable() or c == "\u200d" or unicodedata.category(c) == "Zs"
        else repr(c)[1:-1]
        for c in text
    )


def render_draft(
    binding: Binding, draft: Entry, entries: list[Entry], suite_path: Path | None
) -> str:
    lines = [
        f"Draft:   {draft.asset.id} ({draft.kind})",
        f"Path:    {draft.rel}",
        f"Hash:    {digest(draft.raw)}",
        "Schema:  valid",
    ]
    if draft.kind == "skill":
        suite, suite_hash = _suite(draft, suite_path)
        state = skill_test(binding, draft, suite_hash)
        lines.append(f"Skill test: {state.status} - {state.detail}")
        if state.report:
            lines.append(f"  report: {state.report}")
        if state.static:
            lines.append(f"  static-only report: {state.static}")
        problems = _static_review(binding, draft, suite)
        lines.append("Static:  " + ("passed" if not problems else "; ".join(problems)))
    candidates = candidate_decisions(entries, draft)
    if candidates:
        lines.append("Candidate decisions (unconfirmed; approve asks about each):")
        lines.extend(
            f"  - {item.id} ({item.date}): {_printable(item.summary)}"
            for item in candidates
        )
    previous = _previous_text(entries, draft)
    lines.append("")
    lines.append(draft.text)
    if previous is not None:
        rel, text = previous
        lines.append(f"Diff against {rel}:")
        lines.extend(
            difflib.unified_diff(
                text.splitlines(),
                draft.text.splitlines(),
                "previous",
                "draft",
                lineterm="",
            )
        )
    return "\n".join(lines)


def render_plan(plan: Plan) -> str:
    lines = [f"Plan: {plan.action} {plan.asset_id} in vault {plan.vault}"]
    for number, change in enumerate(plan.changes, 1):
        lines.append(
            f"  {number}. {change.action:<7} {change.path}  "
            f"{operations.sha(change.before) or '-'} -> {operations.sha(change.after) or '-'}"
        )
    if plan.recipe_edits:
        lines.append(f"Recipe references to replace ({len(plan.recipe_edits)}):")
        for rel, edit in plan.recipe_edits:
            lines.append(f"  {rel}:{edit.line}")
            lines.append(f"    - {edit.before.strip()}")
            lines.append(f"    + {edit.after.strip()}")
    if plan.skill is not None:
        lines.append(f"Skill test: {plan.skill.status} ({plan.skill.detail})")
    return "\n".join(lines)


# ------------------------------------------------------------------- apply


@dataclass(frozen=True)
class Outcome:
    operation_id: str
    changes: tuple[str, ...]


def _write_replace(path: Path, data: bytes) -> None:
    temp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    with temp.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)


def _apply(binding: Binding, change: Change) -> None:
    path = checked_path(binding.home, change.path)
    current = path.read_bytes() if path.is_file() else None
    if change.action == "create":
        if current is not None or path.exists():
            raise ReviewError(f"Target appeared unexpectedly: {change.path}")
        with path.open("xb") as stream:
            assert change.after is not None
            stream.write(change.after)
            stream.flush()
            os.fsync(stream.fileno())
        return
    if current != change.before:
        raise ReviewError(f"File changed unexpectedly: {change.path}")
    if change.action == "delete":
        path.unlink()
    else:
        assert change.after is not None
        _write_replace(path, change.after)


def _step(change: Change) -> operations.Step:
    def text(data: bytes | None) -> str | None:
        return None if data is None else data.decode("utf-8")

    return operations.Step(
        path=change.path,
        action=change.action,
        before_hash=operations.sha(change.before),
        after_hash=operations.sha(change.after),
        before_text=text(change.before),
        after_text=text(change.after),
    )


def _verify(binding: Binding, plan: Plan) -> None:
    entries = scan_vault(binding)
    matches = [e for e in entries if e.asset.id == plan.asset_id]
    expected = (APPROVED if plan.action == "approve" else REJECTED)[plan.kind]
    if len(matches) != 1 or matches[0].asset.status != expected:
        raise ReviewError(f"'{plan.asset_id}' is not in the planned final state")
    if plan.kind == "history" and plan.action == "approve":
        actives: dict[str, int] = {}
        for entry in entries:
            if (
                entry.kind == "history"
                and entry.asset.status == "active"
                and not is_draft_history_path(entry.rel)
            ):
                project = entry.asset.project
                actives[project] = actives.get(project, 0) + 1
        if any(count != 1 for count in actives.values()):
            raise ReviewError("A project has more than one active snapshot")
        if plan.previous_id is not None:
            for entry in entries:
                if (
                    isinstance(entry.asset, RecipeAsset)
                    and replace_history_refs(
                        entry.text, plan.previous_id, plan.asset_id
                    )[1]
                ):
                    raise ReviewError("A Recipe still references the archived snapshot")
    with database(binding.home) as db:
        for change in plan.changes:
            path = binding.asset_path(binding.vault, change.path)
            row = db.execute(
                "SELECT id,status,content_hash FROM assets_meta WHERE vault=? AND rel_path=?",
                (binding.vault, change.path),
            ).fetchone()
            if change.after is None:
                if path.exists() or row is not None:
                    raise ReviewError(
                        f"Deletion not reflected in files and index: {change.path}"
                    )
                continue
            if not path.is_file() or path.read_bytes() != change.after:
                raise ReviewError(f"File differs from approved plan: {change.path}")
            asset, _ = parse(path, change.after, _kind_of(change.path))
            if not row or tuple(row) != (asset.id, asset.status, digest(change.after)):
                raise ReviewError(f"Index differs from approved plan: {change.path}")


def _run(
    binding: Binding,
    asset_id: str,
    action: Action,
    confirmer: Confirmer,
    suite_path: Path | None,
) -> Outcome:
    if not confirmer.interactive():
        raise ReviewError(
            "Review needs an interactive terminal for input and output; "
            "piped, scripted and MCP use is refused"
        )
    with operations.vault_lock(binding):
        operations.ensure_no_pending(binding)
        entries = scan_vault(binding)
        draft = find_draft(entries, asset_id)
        plan = build_plan(binding, entries, draft, action, suite_path=suite_path)
        confirmer.show(render_draft(binding, draft, entries, suite_path))
        confirmer.show(render_plan(plan))
        verb = action
        if not confirmer.ask(f"Type the draft ID '{asset_id}' to {verb}: ", asset_id):
            raise ReviewError("Confirmation declined; nothing was changed")
        candidates = candidate_decisions(entries, draft) if action == "approve" else []
        for number, item in enumerate(candidates, 1):
            if not confirmer.ask(
                f"Candidate decision {number}/{len(candidates)}: "
                f"{_printable(item.summary)}\n"
                "Type 'yes' to publish it as an active decision: ",
                "yes",
            ):
                raise ReviewError(
                    "Confirmation declined; nothing was changed. Remove rejected "
                    "entries from the draft and retry."
                )
        unverified = (
            plan.skill is not None
            and action == "approve"
            and plan.skill.status in ("missing", "stale")
        )
        if unverified and not confirmer.ask(
            f"No valid Skill test report ({plan.skill.status}). "
            f"Type the draft ID '{asset_id}' again to approve without one: ",
            asset_id,
        ):
            raise ReviewError("Confirmation declined; nothing was changed")
        if plan.recipe_edits:
            phrase = f"replace {len(plan.recipe_edits)}"
            if not confirmer.ask(
                f"Type '{phrase}' to update every Recipe reference listed above: ",
                phrase,
            ):
                raise ReviewError("Confirmation declined; nothing was changed")
        # The user may have taken minutes; revalidate everything before writing.
        operations.ensure_no_pending(binding)
        entries = scan_vault(binding)
        draft = find_draft(entries, asset_id)
        latest = build_plan(binding, entries, draft, action, suite_path=suite_path)
        if latest.fingerprint() != plan.fingerprint():
            raise ReviewError(
                "Inputs changed during review; nothing was changed. Retry."
            )
        log = operations.OperationLog.begin(
            binding, action, asset_id, [_step(c) for c in plan.changes]
        )
        op_id = log.record.operation_id
        try:
            confirmer.show(
                f"Operation {op_id}. If interrupted, run cw doctor --vault {binding.vault}."
            )
            _hit("after_record")
            for number, change in enumerate(plan.changes):
                _hit(f"before_step_{number}")
                _apply(binding, change)
                _hit(f"after_write_{number}")
                log.mark_done(number)
                _hit(f"after_step_{number}")
            _hit("before_index")
            _index(binding, False, list_docs=False)
            _hit("after_index")
            _hit("before_clear")
            _verify(binding, plan)
        except (Exception, KeyboardInterrupt) as exc:
            raise ReviewError(
                f"Operation {op_id} did not finish and its record was kept. "
                "Run cw doctor and follow the recovery steps in docs/phase-2.md. "
                f"Cause: {exc}"
            ) from exc
        try:
            log.clear()
        except (OSError, KeyboardInterrupt) as exc:
            raise ReviewError(
                f"Check operation {op_id} with cw doctor before retrying."
            ) from exc
        return Outcome(op_id, tuple(c.path for c in plan.changes))


def approve(
    binding: Binding,
    asset_id: str,
    confirmer: Confirmer,
    *,
    suite_path: Path | None = None,
) -> Outcome:
    return _run(binding, asset_id, "approve", confirmer, suite_path)


def reject(binding: Binding, asset_id: str, confirmer: Confirmer) -> Outcome:
    return _run(binding, asset_id, "reject", confirmer, None)
