"""Choosing, loading and status-filtering what a compile may include."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from ..content.indexer import VISIBLE, permissions
from ..content.manifest import DocumentManifest, get_or_build_manifest
from ..core.exceptions import VaultAccessError, WorkbenchError
from ..core.hashing import digest
from ..core.models import (
    BackgroundAsset,
    HistoryAsset,
    Priority,
    RecipeAsset,
    SkillAsset,
    load_asset,
)
from ..core.tokenizer import estimate_tokens
from ..core.vault import Binding, checked_path, is_draft_history_path
from ..work.handoff import StoredNote, load_task_notes
from ..work.project import NO_PROJECT, NO_TASK_KEY, ProjectContext
from ..work.sessions import available
from .renderer import (
    render_background_item,
    render_history_item,
    render_manifest_item,
    render_skill_item,
)
from .schema import CompileRequest, DebuggerItem


@dataclass(frozen=True)
class _L1Spec:
    vault: str
    asset_id: str
    expected_type: str | None
    required: bool
    priority: Priority
    declaration_index: int


@dataclass(frozen=True)
class _DocSpec:
    doc_id: str
    required: bool
    priority: Priority
    declaration_index: int


@dataclass
class LoadedL1:
    vault: str
    asset_id: str
    kind: Literal["background", "history", "skill"]
    title: str
    content_hash: str
    rel_path: str
    required: bool
    priority: Priority
    declaration_index: int
    rendered: str
    tokens: int
    asset: BackgroundAsset | HistoryAsset | SkillAsset


@dataclass
class LoadedL2:
    doc_id: str
    manifest: DocumentManifest
    required: bool
    priority: Priority
    declaration_index: int
    rendered: str
    tokens: int


@dataclass
class Trace:
    """What was left out and why, collected across the stages of one compile."""

    excluded: list[DebuggerItem] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    note_diagnostics: list[str] = field(default_factory=list)


def _check_single_active_history_per_project(binding: Binding, project: str) -> None:
    histories_dir = checked_path(binding.home, f"vaults/{binding.vault}/histories")
    if not histories_dir.is_dir():
        return
    active_ids: list[str] = []
    for child in sorted(histories_dir.iterdir()):
        if child.suffix.lower() != ".md" or not child.is_file():
            continue
        rel = child.relative_to(binding.home).as_posix()
        path = binding.asset_path(binding.vault, rel)
        asset, _ = load_asset(path, path.read_bytes())
        if (
            isinstance(asset, HistoryAsset)
            and asset.project == project
            and asset.status == "active"
        ):
            active_ids.append(asset.id)
    if len(active_ids) > 1:
        raise WorkbenchError(
            f"Multiple active History snapshots conflict for project '{project}' "
            f"in vault '{binding.vault}': {', '.join(active_ids)}"
        )


def _load_asset_from_db(
    db,
    binding: Binding,
    target_vault: str,
    target_id: str,
    expected_type: str | None,
) -> tuple[
    str, str, bytes, BackgroundAsset | HistoryAsset | SkillAsset | RecipeAsset, str
]:
    params = {**permissions(binding), "target_vault": target_vault, "id": target_id}
    type_clause = "AND a.type=:type" if expected_type is not None else ""
    if expected_type is not None:
        params["type"] = expected_type
    row = db.execute(
        f"""SELECT a.vault, a.id, a.type, a.rel_path, a.content_hash
        FROM assets_meta a
        WHERE a.vault=:target_vault AND a.id=:id {type_clause} AND {VISIBLE}""",
        params,
    ).fetchone()
    if not row:
        raise VaultAccessError(
            f"Asset '{target_vault}:{target_id}' missing or outside authorized scope"
        )
    rel_path: str = row["rel_path"]
    path = binding.asset_path(row["vault"], rel_path)
    if not path.is_file():
        raise WorkbenchError(f"Indexed asset missing on disk: {rel_path}")
    raw = path.read_bytes()
    asset, body = load_asset(path, raw)
    if asset.id != target_id or asset.type != row["type"]:
        raise WorkbenchError(
            f"Indexed asset metadata mismatch at {rel_path}; re-index."
        )
    binding.validate_asset_policy(row["vault"], asset)
    binding.validate_refs(row["vault"], asset)
    return row["vault"], rel_path, raw, asset, body


def _status_exclusion_reason(
    rel_path: str, asset: BackgroundAsset | HistoryAsset | SkillAsset
) -> str | None:
    if isinstance(asset, HistoryAsset):
        if is_draft_history_path(rel_path):
            return "draft_directory"
        if asset.status != "active":
            return f"status_{asset.status}"
        return None
    if isinstance(asset, BackgroundAsset):
        if asset.status != "active":
            return f"status_{asset.status}"
        return None
    if asset.status != "verified":
        return f"status_{asset.status}"
    return None


def skill_audit_fields(
    vault: str, asset: BackgroundAsset | HistoryAsset | SkillAsset
) -> dict[str, str | None]:
    if isinstance(asset, SkillAsset) and vault == "shared":
        return {
            "provenance": asset.provenance,
            "publication_id": asset.publication_id,
        }
    return {"provenance": None, "publication_id": None}


def load_work_state(
    binding: Binding,
    request: CompileRequest,
    project_ctx: ProjectContext,
    max_notes: int,
    excluded: list[DebuggerItem],
    warnings: list[str],
) -> tuple[list[StoredNote], list[str]]:
    """Newest usable handoff notes for the task, plus why any were left out."""
    if not request.include_work_state:
        return [], ["disabled"]
    declaration, task = project_ctx.declaration, project_ctx.task
    if declaration is None:
        return [], [NO_PROJECT]
    if task is None or task.task is None:
        return [], [NO_TASK_KEY]
    found = load_task_notes(binding, declaration.project, task.task)
    diagnostics: list[str] = []
    for stored in found.expired:
        excluded.append(note_item(stored, included=False, reason="expired"))
    if found.expired:
        diagnostics.append("expired")
    bad = [*found.invalid, *found.unsupported]
    if bad:
        diagnostics.append("invalid")
        warnings.extend(f"Ignored handoff note {line}" for line in bad)
    notes = found.valid[:max_notes]
    warnings.extend(
        f"Sensitive text in handoff note {s.note.id} was redacted on read"
        for s in notes
        if s.redacted
    )
    verified = [available(binding, s.note) for s in notes]
    if not all(verified):
        diagnostics.append("source_unavailable")
    return notes, diagnostics


def note_item(
    stored: StoredNote, *, included: bool, reason: str, tokens: int | None = None
) -> DebuggerItem:
    return DebuggerItem(
        id=stored.note.id,
        title=f"{stored.note.tool} {stored.note.created_at.isoformat()}",
        layer="WORK_STATE",
        included=included,
        reason=reason,
        token_count=tokens,
        content_hash=stored.content_hash,
    )


def load_recipe(
    db, binding: Binding, recipe_id: str | None
) -> tuple[RecipeAsset | None, str | None]:
    """The named Recipe, which must be active, and the hash of its file."""
    if recipe_id is None:
        return None, None
    _, rel_path, raw, recipe, _ = _load_asset_from_db(
        db, binding, binding.vault, recipe_id, "recipe"
    )
    if not isinstance(recipe, RecipeAsset):
        raise WorkbenchError(f"Asset '{recipe_id}' is not a recipe")
    if recipe.status != "active":
        raise WorkbenchError(
            f"Recipe '{recipe.id}' must have status 'active' "
            f"(got '{recipe.status}' at {rel_path})."
        )
    return recipe, digest(raw)


def collect_l1_specs(
    binding: Binding, recipe: RecipeAsset | None, add_l1_ids: list[str]
) -> list[_L1Spec]:
    """Recipe assets in declaration order, then explicit additions, each once."""
    wanted: dict[tuple[str, str], _L1Spec] = {}

    def want(
        ref: str,
        *,
        allow_shared: bool,
        expected_type: str | None,
        required: bool,
        priority: Priority,
    ) -> None:
        vault, asset_id = binding.parse_asset_ref(ref, allow_shared=allow_shared)
        spec = _L1Spec(vault, asset_id, expected_type, required, priority, len(wanted))
        wanted.setdefault((vault, asset_id), spec)

    if recipe is not None:
        for group, expected_type, allow_shared in (
            ("backgrounds", "background", False),
            ("histories", "history", False),
            ("skills", "skill", True),
        ):
            for item in getattr(recipe.l1_assets, group):
                want(
                    item.id,
                    allow_shared=allow_shared,
                    expected_type=expected_type,
                    required=item.required,
                    priority=item.priority,
                )
    for ref in add_l1_ids:
        # Explicit additions cannot bypass status filtering; optional, high priority.
        want(
            ref,
            allow_shared=True,
            expected_type=None,
            required=False,
            priority="high",
        )
    return list(wanted.values())


def collect_doc_specs(
    recipe: RecipeAsset | None, add_doc_ids: list[str], first_index: int
) -> list[_DocSpec]:
    """Recipe documents, then explicit additions, each once."""
    wanted: dict[str, _DocSpec] = {}
    for doc in recipe.l2_sources if recipe is not None else []:
        wanted.setdefault(
            doc.doc_id,
            _DocSpec(doc.doc_id, doc.required, doc.priority, first_index + len(wanted)),
        )
    for doc_id in add_doc_ids:
        wanted.setdefault(
            doc_id, _DocSpec(doc_id, False, "high", first_index + len(wanted))
        )
    return list(wanted.values())


def _history_exclusions(vault: str, asset: HistoryAsset) -> list[DebuggerItem]:
    """Superseded decisions and finished tasks, which History rendering leaves out."""
    decisions = [
        DebuggerItem(
            id=f"{asset.id}:{dec.id}",
            vault=vault,
            title=dec.summary,
            layer="L1",
            included=False,
            reason=(
                f"decision_superseded_by:{dec.superseded_by}"
                if dec.superseded_by
                else "decision_superseded"
            ),
        )
        for dec in asset.decisions
        if dec.status == "superseded"
    ]
    tasks = [
        DebuggerItem(
            id=f"{asset.id}:{task.id}",
            vault=vault,
            title=task.title,
            layer="L1",
            included=False,
            reason="task_done",
        )
        for task in asset.open_tasks
        if task.status == "done"
    ]
    return decisions + tasks


def load_l1(
    db,
    binding: Binding,
    specs: list[_L1Spec],
    tokenizer_id: str,
    excluded: list[DebuggerItem],
) -> list[LoadedL1]:
    """Load and status-filter L1 assets, enforcing the V1.2 item 01 History rules."""
    loaded: list[LoadedL1] = []
    checked_history_projects: set[str] = set()
    for spec in specs:
        vault, rel_path, raw, asset, body = _load_asset_from_db(
            db, binding, spec.vault, spec.asset_id, spec.expected_type
        )
        if isinstance(asset, RecipeAsset):
            raise WorkbenchError(
                f"Recipe '{asset.id}' cannot be added via add_l1_ids; use recipe_id."
            )
        if vault == "shared" and not isinstance(asset, SkillAsset):
            raise VaultAccessError("Only shared skills may be loaded from shared")
        if (
            isinstance(asset, HistoryAsset)
            and asset.project not in checked_history_projects
        ):
            _check_single_active_history_per_project(binding, asset.project)
            checked_history_projects.add(asset.project)

        reason = _status_exclusion_reason(rel_path, asset)
        if reason is not None:
            if spec.required:
                raise WorkbenchError(
                    f"Required asset '{vault}:{asset.id}' is not eligible "
                    f"for compilation ({reason})."
                )
            excluded.append(
                DebuggerItem(
                    id=asset.id,
                    vault=vault,
                    title=asset.title,
                    layer="L1",
                    included=False,
                    reason=reason,
                    content_hash=digest(raw),
                    **skill_audit_fields(vault, asset),
                )
            )
            continue

        kind: Literal["background", "history", "skill"]
        if isinstance(asset, BackgroundAsset):
            kind, rendered = "background", render_background_item(vault, asset, body)
        elif isinstance(asset, HistoryAsset):
            kind, rendered = "history", render_history_item(vault, asset)
            excluded.extend(_history_exclusions(vault, asset))
        else:
            kind, rendered = "skill", render_skill_item(vault, asset, body)
        loaded.append(
            LoadedL1(
                vault=vault,
                asset_id=asset.id,
                kind=kind,
                title=asset.title,
                content_hash=digest(raw),
                rel_path=rel_path,
                required=spec.required,
                priority=spec.priority,
                declaration_index=spec.declaration_index,
                rendered=rendered,
                tokens=estimate_tokens(rendered, tokenizer_id),
                asset=asset,
            )
        )
    return loaded


def load_documents(
    db,
    binding: Binding,
    specs: list[_DocSpec],
    route: Literal["L2", "L3", "NONE"],
    tokenizer_id: str,
    cache_hits: dict[str, bool],
    trace: Trace,
) -> tuple[list[LoadedL2], list[DocumentManifest]]:
    """Check access to each document, then list it, digest it or leave it out."""
    listed: list[LoadedL2] = []
    digested: list[DocumentManifest] = []
    for spec in specs:
        manifest = get_or_build_manifest(
            db, binding, spec.doc_id, tokenizer_id=tokenizer_id
        )
        cache_hits[spec.doc_id] = manifest.cache_hit
        if manifest.toc_confidence == "unsupported_scanned_pdf":
            trace.warnings.append(
                f"文档 {spec.doc_id} ({manifest.relative_path}) 为扫描版 PDF，MVP 不支持 OCR。"
            )
        if route == "NONE":
            trace.excluded.append(
                DebuggerItem(
                    id=spec.doc_id,
                    title=manifest.relative_path,
                    layer="L2",
                    included=False,
                    reason="web_chat_l3_off",
                    content_hash=manifest.content_hash,
                )
            )
        elif route == "L3":
            digested.append(manifest)
        else:
            rendered = render_manifest_item(manifest)
            listed.append(
                LoadedL2(
                    doc_id=spec.doc_id,
                    manifest=manifest,
                    required=spec.required,
                    priority=spec.priority,
                    declaration_index=spec.declaration_index,
                    rendered=rendered,
                    tokens=estimate_tokens(rendered, tokenizer_id),
                )
            )
    return listed, digested
