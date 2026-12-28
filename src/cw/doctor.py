"""Read-only workspace diagnostics (V1.3 §01).

Nothing here creates, repairs, migrates or refreshes anything: the index is opened
with a read-only connection, the tokenizer vocabulary is read from the local cache
without network access, and no model is called. Unauthorized access aborts the run
with VaultAccessError instead of being downgraded to a finding.
"""

import json
import os
import sqlite3
import subprocess
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

from . import __version__
from .config import load_settings
from .content.asset_graph import check_asset_graph
from .content.indexer import asset_files, parse
from .core.database import INDEX_VERSION, open_readonly
from .core.exceptions import (
    ProjectError,
    UnsupportedFormatError,
    VaultAccessError,
    WorkbenchError,
)
from .core.formats import effective_version
from .core.hashing import digest
from .core.models import BackgroundAsset, HistoryAsset, RecipeAsset
from .core.operations import describe_pending
from .core.tokenizer import DEFAULT_TOKENIZER_ID, check_tokenizer_offline
from .core.vault import Binding
from .work.handoff import iter_task_folders, read_folder
from .work.project import resolve

Severity = Literal["error", "warning", "info"]

GITIGNORE_PATHS = (
    "sources/{vault}/conversations/x",
    "operations/{vault}/x",
    "index/context.db",
    "packages/{vault}/x",
)
TRACKED_PATHS = (
    "sources/{vault}/conversations",
    "operations/{vault}",
    "index",
    "packages/{vault}",
)


@dataclass
class Inventory:
    """What the asset scan learned about the bound Vault, for later checks."""

    active_projects: set[str] = field(default_factory=set)
    active_recipes: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class Finding:
    severity: Severity
    code: str
    message: str


def exit_code(findings: list[Finding]) -> int:
    """Usage errors take precedence over incomplete checks and bad data."""
    if any(f.code == "project_directory_invalid" for f in findings):
        return 2
    return 1 if any(f.severity == "error" for f in findings) else 0


def render(findings: list[Finding]) -> str:
    return json.dumps(
        {"exit_code": exit_code(findings), "findings": [asdict(f) for f in findings]},
        ensure_ascii=False,
        indent=2,
    )


def diagnose(binding: Binding, project_dir: Path | None = None) -> list[Finding]:
    findings: list[Finding] = []

    def add(severity: Severity, code: str, message: str) -> None:
        findings.append(Finding(severity, code, message))

    add("info", "versions", f"cw {__version__}; index structure {INDEX_VERSION}")
    inventory = Inventory()
    scanned = _check_assets(binding, add, inventory)
    _check_index(binding, scanned, add)
    _check_operations(binding, add)
    _check_work_state(binding, add)
    if project_dir is not None:
        _check_project(binding, project_dir, inventory, add)
    _check_tokenizer(add)
    _check_git_hygiene(binding, add)
    return findings


def _check_assets(
    binding: Binding, add, inventory: Inventory | None = None
) -> dict[str, str] | None:
    """Scan authorized assets. Returns rel_path -> hash, or None if any file failed."""
    owners = [binding.vault] + (["shared"] if binding.shared_skills else [])
    hashes: dict[str, str] = {}
    known: dict[tuple[str, str], tuple[str, str | None]] = {}
    histories: list[HistoryAsset] = []
    recipes: list[tuple[str, RecipeAsset]] = []
    versions: Counter[str] = Counter()
    clean = True
    for owner in owners:
        try:
            files = list(asset_files(binding, owner))
        except FileNotFoundError:
            clean = False
            add(
                "error",
                "directory_missing",
                f"vaults/{owner} is incomplete; run cw init",
            )
            continue
        seen: dict[str, str] = {}
        for path, relative, kind in files:
            raw = path.read_bytes()
            try:
                asset, _ = parse(path, raw, kind)
                binding.validate_asset_policy(owner, asset)
            except VaultAccessError:
                raise
            except UnsupportedFormatError as exc:
                clean = False
                add("error", "format_unsupported", f"{relative}: {exc}")
                continue
            except WorkbenchError as exc:
                clean = False
                add("error", "asset_invalid", f"{relative}: {exc}")
                continue
            binding.validate_refs(owner, asset)
            hashes[relative] = digest(raw)
            versions[f"{kind}:v{effective_version(asset.format_version)}"] += 1
            if asset.id in seen:
                clean = False
                add(
                    "error",
                    "duplicate_id",
                    f"duplicate asset ID '{asset.id}' in vault '{owner}': "
                    f"{seen[asset.id]} and {relative}",
                )
            seen[asset.id] = relative
            known[owner, asset.id] = (asset.type, getattr(asset, "project", None))
            if inventory is not None and owner == binding.vault:
                if isinstance(asset, RecipeAsset) and asset.status == "active":
                    inventory.active_recipes.add(asset.id)
                elif (
                    isinstance(asset, BackgroundAsset | HistoryAsset)
                    and asset.status == "active"
                ):
                    inventory.active_projects.add(asset.project)
            if isinstance(asset, RecipeAsset):
                recipes.append((owner, asset))
            elif isinstance(asset, HistoryAsset):
                histories.append(asset)
    summary = ", ".join(f"{k}={v}" for k, v in sorted(versions.items())) or "none"
    add("info", "format_versions", f"asset format versions: {summary}")
    check_asset_graph(binding, known, histories, recipes, add)
    return hashes if clean else None


def _check_project(
    binding: Binding, project_dir: Path, inventory: Inventory, add
) -> None:
    """Validate the repository declaration against this Vault (read-only)."""
    try:
        context = resolve(binding.vault, project_dir)
    except ProjectError as exc:
        add("error", exc.code, str(exc))
        return
    declaration = context.declaration
    if declaration is None:
        add(
            "info",
            "project_declaration",
            "no .cw/project.yaml found from the project directory",
        )
        return
    task = context.task
    add(
        "info",
        "project_declaration",
        f"project '{declaration.project}', "
        + (
            f"task_key '{task.task_key}' ({task.source})"
            if task is not None and task.task_key
            else "no default task (use an explicit task)"
        ),
    )
    if declaration.project not in inventory.active_projects:
        add(
            "warning",
            "project_no_active_assets",
            f"project '{declaration.project}' has no active Background or History "
            f"in vault '{binding.vault}'",
        )
    recipe = declaration.default_recipe
    if recipe is not None and recipe not in inventory.active_recipes:
        add(
            "error",
            "default_recipe_unusable",
            f"default_recipe '{recipe}' is not an active recipe in vault '{binding.vault}'",
        )


def _check_index(binding: Binding, scanned: dict[str, str] | None, add) -> None:
    try:
        with open_readonly(binding.home) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version != INDEX_VERSION:
                add(
                    "error",
                    "index_version",
                    f"index structure version is {version}, expected {INDEX_VERSION}; "
                    "back up and rebuild the index",
                )
                return
            owners = [binding.vault] + (["shared"] if binding.shared_skills else [])
            rows = db.execute(
                "SELECT rel_path, content_hash FROM assets_meta WHERE vault IN "
                f"({','.join('?' * len(owners))})",
                owners,
            ).fetchall()
    except FileNotFoundError:
        add("error", "index_missing", "index/context.db is missing; run cw index")
        return
    except sqlite3.Error:
        add(
            "error",
            "index_unreadable",
            "Cannot safely read the index. Close active writers and retry. Do not delete SQLite journals.",
        )
        return
    if scanned is None:
        return
    indexed = {row["rel_path"]: row["content_hash"] for row in rows}
    if indexed != scanned:
        add("warning", "index_stale", "index differs from files; run cw index")


def _check_operations(binding: Binding, add) -> None:
    lines = describe_pending(binding)
    if lines:
        add(
            "error",
            "operation_incomplete",
            "unfinished review operation(s); compile and review are blocked. "
            "Recover by hand per docs/phase-2.md:\n  " + "\n  ".join(lines),
        )


def _check_work_state(binding: Binding, add) -> None:
    """Count handoff notes; expired ones are normal, unreadable ones are errors."""
    from .work.sessions import SessionMismatch, available, candidates, validate

    def check(path):
        name = path.relative_to(binding.home).as_posix()
        try:
            validate(binding, path)
        except VaultAccessError:
            raise
        except UnsupportedFormatError as exc:
            add("error", "format_unsupported", f"{name}: {exc}")
        except (OSError, WorkbenchError):
            add("error", "session_invalid", f"{name}: invalid session snapshot")

    if binding.vault in binding.scopes:
        for tool in ("manual", "codex", "claude-code"):
            try:
                for path in candidates(binding, tool):
                    check(path)
            except VaultAccessError:
                raise
            except (OSError, WorkbenchError) as exc:
                reason = str(exc) if isinstance(exc, WorkbenchError) else "unreadable"
                add("error", "session_invalid", reason)
    current = expired = sensitive = 0
    patterns = load_settings(binding.home).redaction.extra_patterns
    for relative in iter_task_folders(binding):
        notes = read_folder(binding, relative, extra_patterns=patterns)
        for stored in (*notes.valid, *notes.expired):
            where = f"{relative}/{stored.note.id}"
            try:
                present = available(binding, stored.note)
            except SessionMismatch:
                add(
                    "error",
                    "session_reference_invalid",
                    f"{where}: session reference mismatch",
                )
                continue
            except VaultAccessError:
                raise
            except (OSError, WorkbenchError):
                add(
                    "error",
                    "session_reference_invalid",
                    f"{where}: invalid session reference",
                )
                continue
            if not present:
                add(
                    "warning",
                    "source_unavailable",
                    f"{where}: optional session snapshot unavailable",
                )
        sensitive += sum(s.redacted for s in (*notes.valid, *notes.expired))
        current += len(notes.valid)
        expired += len(notes.expired)
        for line in notes.invalid:
            add("error", "handoff_invalid", f"{relative}/{line}")
        for line in notes.unsupported:
            add("error", "format_unsupported", f"{relative}/{line}")
    if sensitive:
        add(
            "warning",
            "handoff_sensitive",
            f"{sensitive} handoff note(s) contain secret-like text; "
            "clean the files before syncing",
        )
    if expired:
        add("warning", "handoff_expired", f"{expired} expired handoff note(s)")
    add("info", "handoffs", f"handoff notes: {current} current, {expired} expired")


def _check_tokenizer(add) -> None:
    try:
        check_tokenizer_offline(DEFAULT_TOKENIZER_ID)
    except WorkbenchError as exc:
        add("error", "tokenizer_unavailable", str(exc))


def _git(binding: Binding, *args: str) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            ["git", "-C", str(binding.home), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _check_git_hygiene(binding: Binding, add) -> None:
    """If the data workspace is a Git repo, warn about syncing private material."""
    probe = _git(binding, "rev-parse", "--is-inside-work-tree")
    if probe is None:
        add("info", "git_unavailable", "git is unavailable; sync hygiene not checked")
        return
    if probe.returncode != 0 or probe.stdout.strip() != "true":
        return
    for template in GITIGNORE_PATHS:
        path = template.format(vault=binding.vault)
        result = _git(binding, "check-ignore", "-q", "--", path)
        if result is not None and result.returncode == 1:
            add("warning", "git_not_ignored", f"'{path}' is not ignored by Git")
    spec = [t.format(vault=binding.vault) for t in TRACKED_PATHS]
    tracked = _git(binding, "ls-files", "--", *spec)
    if tracked is not None and tracked.returncode == 0:
        count = len([line for line in tracked.stdout.splitlines() if line])
        if count:
            add(
                "warning",
                "git_tracked",
                f"{count} file(s) under local-only folders are already tracked by Git",
            )
