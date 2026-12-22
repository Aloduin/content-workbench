"""Deterministic L1 + L2 Context Compiler with V1.2 budget and status enforcement."""

from __future__ import annotations

import hashlib
import json
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from .cache import L3DigestResult, generate_or_load_l3_digest
from .config import load_settings
from .database import database
from .exceptions import TokenBudgetError, VaultAccessError, WorkbenchError
from .handoff import StoredNote, load_task_notes
from .indexer import VISIBLE, digest, permissions
from .llm import ConfirmCallback, LLMClient
from .manifest import PARSER_VERSIONS, DocumentManifest, get_or_build_manifest
from .models import (
    BackgroundAsset,
    Budget,
    HistoryAsset,
    Identifier,
    Priority,
    RecipeAsset,
    Reserve,
    SkillAsset,
    Text,
    load_asset,
)
from .operations import stable_vault
from .project import NO_PROJECT, NO_TASK_KEY, ProjectContext, resolve
from .renderer import (
    escape_xml_text,
    render_background_item,
    render_context_package,
    render_current_task,
    render_empty_wrapper,
    render_handoff_item,
    render_history_item,
    render_manifest_item,
    render_security_notice,
    render_skill_item,
    render_work_state,
)
from .tokenizer import DEFAULT_TOKENIZER_ID, estimate_tokens
from .vault import Binding, checked_path, is_draft_history_path

COMPILER_VERSION = "1.3.0"
OUTPUT_SCHEMA_VERSION = "1.3.0"


class CompileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_prompt: Text
    recipe_id: Identifier | None = None
    target_mode: Literal["mcp_agent", "web_chat"] | None = None
    add_l1_ids: list[str] = Field(default_factory=list)
    add_l2_doc_ids: list[Identifier] = Field(default_factory=list)
    l3_mode: Literal["off", "auto", "force"] | None = None
    token_budget: int | None = Field(default=None, gt=0)
    # Omitted directories use the working directory at compile time.
    project_dir: Path | None = None
    task: str | None = None
    include_work_state: bool = True


class DebuggerItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    vault: str | None = None
    title: str | None = None
    layer: Literal["L1", "L2", "L3", "WORK_STATE", "TASK", "SYSTEM"]
    included: bool
    reason: str
    token_count: int | None = None
    content_hash: str | None = None
    provenance: str | None = None
    publication_id: str | None = None


class DebuggerReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    estimated: bool = True
    tokenizer_id: str
    total_tokens: int
    budget_total: int
    budget_used_ratio: float
    budget_breakdown: dict[str, object] = Field(default_factory=dict)
    included: list[DebuggerItem]
    excluded: list[DebuggerItem]
    references: list[dict[str, object]]
    cache: dict[str, object]
    versions: dict[str, object]
    warnings: list[str]
    project: dict[str, object] = Field(default_factory=dict)
    work_state: dict[str, object] = Field(default_factory=dict)


class CompileResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    package_id: str
    rendered_context: str
    debugger: DebuggerReport
    saved_path: str | None = None


@dataclass
class _LoadedL1:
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
class _LoadedL2:
    doc_id: str
    manifest: DocumentManifest
    required: bool
    priority: Priority
    declaration_index: int
    rendered: str
    tokens: int


def _default_budget(total: int) -> Budget:
    return Budget(
        total=total,
        l1_max=4500,
        l2_manifest_max=1000,
        l3_digest_max=2500,
        reserve=Reserve(security_notice=150, current_task=800, xml_overhead=250),
    )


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


def _skill_audit_fields(
    vault: str, asset: BackgroundAsset | HistoryAsset | SkillAsset
) -> dict[str, str | None]:
    if isinstance(asset, SkillAsset) and vault == "shared":
        return {
            "provenance": asset.provenance,
            "publication_id": asset.publication_id,
        }
    return {"provenance": None, "publication_id": None}


def _save_context_package(
    binding: Binding,
    *,
    package_id: str,
    compiled_at: str,
    recipe_id: str | None,
    recipe_hash: str | None,
    target_mode: str,
    task_hash: str,
    selected_l1: list[_LoadedL1],
    selected_l2: list[_LoadedL2],
    l3_result: L3DigestResult | None,
    l3_manifests: list[DocumentManifest],
    debugger: DebuggerReport,
    rendered_context: str,
) -> str:
    assets_meta = []
    for item in selected_l1:
        entry: dict[str, object] = {
            "vault": item.vault,
            "id": item.asset_id,
            "type": item.kind,
            "content_hash": item.content_hash,
            "layer": "L1",
        }
        if isinstance(item.asset, SkillAsset) and item.vault == "shared":
            entry["provenance"] = item.asset.provenance
            if item.asset.publication_id:
                entry["publication_id"] = item.asset.publication_id
            if item.asset.provenance == "private_retained":
                entry["traceability"] = "仅可追溯到已发布副本"
        assets_meta.append(entry)

    source_manifests = (
        [item.manifest for item in selected_l2] if selected_l2 else l3_manifests
    )
    sources_meta = [
        {
            "doc_id": m.doc_id,
            "source_scope": m.source_scope,
            "content_hash": m.content_hash,
            "parser_id": m.parser_id,
            "parser_version": m.parser_version,
        }
        for m in source_manifests
    ]
    frontmatter: dict[str, object] = {
        "package_id": package_id,
        "compiled_at": compiled_at,
        "vault": binding.vault,
        "recipe_id": recipe_id,
        "recipe_hash": recipe_hash,
        "target_mode": target_mode,
        "task_hash": task_hash,
        "compiler_version": COMPILER_VERSION,
        "output_schema_version": OUTPUT_SCHEMA_VERSION,
        "assets": assets_meta,
        "sources": sources_meta,
        "work_state": debugger.work_state.get("included", []),
    }
    if l3_result is not None:
        frontmatter["llm"] = {
            "provider": l3_result.provider,
            "model_id": l3_result.model_id,
            "prompt_version": l3_result.prompt_version,
            "prompt_content_hash": l3_result.prompt_content_hash,
            "generation_params_hash": l3_result.generation_params_hash,
            "l3_cache_key": l3_result.cache_key,
            "l3_cache_hit": l3_result.cache_hit,
        }
    frontmatter["debugger"] = debugger.model_dump(mode="json")
    header = yaml.safe_dump(frontmatter, allow_unicode=True, sort_keys=False)
    rel = f"packages/{binding.vault}/{package_id}.md"
    path = checked_path(binding.home, rel)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as stream:
        stream.write(f"---\n{header}---\n{rendered_context}\n")
    return rel


def _load_work_state(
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
        excluded.append(_note_item(stored, included=False, reason="expired"))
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
    from .sessions import available

    verified = [available(binding, s.note) for s in notes]
    if not all(verified):
        diagnostics.append("source_unavailable")
    return notes, diagnostics


def _note_item(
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


def compile_context(
    binding: Binding,
    request: CompileRequest,
    *,
    save_package: bool = True,
    client: LLMClient | None = None,
    confirm: ConfirmCallback | None = None,
) -> CompileResult:
    """Compile an L1 + L2/L3 Context Package with strict Vault isolation and budget control."""
    settings = load_settings(binding.home)
    tokenizer_id = DEFAULT_TOKENIZER_ID
    excluded: list[DebuggerItem] = []
    warnings: list[str] = []
    cache_info: dict[str, object] = {"l2_manifest_hits": {}, "l3_cache_hit": None}
    l3_result: L3DigestResult | None = None
    l3_manifests: list[DocumentManifest] = []

    # V1.3 §03: an invalid declaration or Vault mismatch rejects before anything is read.
    project_ctx = resolve(
        binding.vault, request.project_dir or Path.cwd(), request.task
    )
    recipe_from_project = (
        request.recipe_id is None and project_ctx.default_recipe is not None
    )
    recipe_id = project_ctx.default_recipe if recipe_from_project else request.recipe_id

    notes, note_diagnostics = _load_work_state(
        binding, request, project_ctx, settings.work_state.max_notes, excluded, warnings
    )

    with stable_vault(binding), database(binding.home) as db:
        # Step 1: Load optional Recipe and determine effective target / route / budget.
        recipe: RecipeAsset | None = None
        recipe_hash: str | None = None
        if recipe_id is not None:
            _, recipe_rel, recipe_raw, loaded_recipe, _ = _load_asset_from_db(
                db, binding, binding.vault, recipe_id, "recipe"
            )
            if not isinstance(loaded_recipe, RecipeAsset):
                raise WorkbenchError(f"Asset '{recipe_id}' is not a recipe")
            if loaded_recipe.status != "active":
                raise WorkbenchError(
                    f"Recipe '{loaded_recipe.id}' must have status 'active' "
                    f"(got '{loaded_recipe.status}' at {recipe_rel})."
                )
            recipe = loaded_recipe
            recipe_hash = digest(recipe_raw)

        target_mode: Literal["mcp_agent", "web_chat"] = (
            request.target_mode
            if request.target_mode is not None
            else (recipe.default_target if recipe is not None else "mcp_agent")
        )
        l3_mode: Literal["off", "auto", "force"] = (
            request.l3_mode
            if request.l3_mode is not None
            else (recipe.l3_policy.mode if recipe is not None else "auto")
        )
        budget = (
            recipe.token_budget.model_copy(deep=True)
            if recipe is not None
            else _default_budget(8000)
        )
        if request.token_budget is not None:
            budget.total = request.token_budget

        output_requirements = list(recipe.output_requirements) if recipe else []

        # Collect L1 candidate specs (deduplicated by (vault, id))
        l1_specs: list[tuple[str, str, str | None, bool, Priority, int]] = []
        seen_l1: set[tuple[str, str]] = set()
        decl_idx = 0
        if recipe is not None:
            for group, expected_kind, allow_shared in (
                ("backgrounds", "background", False),
                ("histories", "history", False),
                ("skills", "skill", True),
            ):
                for item in getattr(recipe.l1_assets, group):
                    v, aid = binding.parse_asset_ref(item.id, allow_shared=allow_shared)
                    key = (v, aid)
                    if key in seen_l1:
                        continue
                    seen_l1.add(key)
                    l1_specs.append(
                        (v, aid, expected_kind, item.required, item.priority, decl_idx)
                    )
                    decl_idx += 1

        for raw_ref in request.add_l1_ids:
            v, aid = binding.parse_asset_ref(raw_ref, allow_shared=True)
            key = (v, aid)
            if key in seen_l1:
                continue
            seen_l1.add(key)
            # Explicit add_l1_ids cannot bypass status filtering; optional high-priority.
            l1_specs.append((v, aid, None, False, "high", decl_idx))
            decl_idx += 1

        # Collect L2/L3 doc specs (deduplicated by doc_id)
        doc_specs: list[tuple[str, bool, Priority, int]] = []
        seen_docs: set[str] = set()
        if recipe is not None:
            for doc in recipe.l2_sources:
                if doc.doc_id in seen_docs:
                    continue
                seen_docs.add(doc.doc_id)
                doc_specs.append((doc.doc_id, doc.required, doc.priority, decl_idx))
                decl_idx += 1
        for doc_id in request.add_l2_doc_ids:
            if doc_id in seen_docs:
                continue
            seen_docs.add(doc_id)
            doc_specs.append((doc_id, False, "high", decl_idx))
            decl_idx += 1

        # Route determination (V1.1 §4.2 Step 4)
        route: Literal["L2", "L3", "NONE"]
        if target_mode == "mcp_agent":
            route = "L3" if l3_mode == "force" else "L2"
        else:
            if l3_mode == "off":
                route = "NONE"
                warnings.append(
                    "原始资料未被提供（target_mode=web_chat 且 l3_mode=off），"
                    "当前上下文包仅包含 L1 资产，不含 L2 Manifest 或 L3 Digest。"
                )
            else:
                route = "L3"

        # Step 2: Load & status-filter L1 assets, and enforce History V1.2 Item 01 rules.
        eligible_l1: list[_LoadedL1] = []
        checked_history_projects: set[str] = set()
        for target_vault, target_id, expected_kind, required, priority, idx in l1_specs:
            vault_name, rel_path, raw, asset, body = _load_asset_from_db(
                db, binding, target_vault, target_id, expected_kind
            )
            if isinstance(asset, RecipeAsset):
                raise WorkbenchError(
                    f"Recipe '{asset.id}' cannot be added via add_l1_ids; use recipe_id."
                )
            if vault_name == "shared" and not isinstance(asset, SkillAsset):
                raise VaultAccessError("Only shared skills may be loaded from shared")

            if (
                isinstance(asset, HistoryAsset)
                and asset.project not in checked_history_projects
            ):
                _check_single_active_history_per_project(binding, asset.project)
                checked_history_projects.add(asset.project)

            reason = _status_exclusion_reason(rel_path, asset)
            if reason is not None:
                if required:
                    raise WorkbenchError(
                        f"Required asset '{vault_name}:{asset.id}' is not eligible "
                        f"for compilation ({reason})."
                    )
                audit = _skill_audit_fields(vault_name, asset)
                excluded.append(
                    DebuggerItem(
                        id=asset.id,
                        vault=vault_name,
                        title=asset.title,
                        layer="L1",
                        included=False,
                        reason=reason,
                        content_hash=digest(raw),
                        provenance=audit["provenance"],
                        publication_id=audit["publication_id"],
                    )
                )
                continue

            if isinstance(asset, BackgroundAsset):
                rendered_item = render_background_item(vault_name, asset, body)
                kind: Literal["background", "history", "skill"] = "background"
            elif isinstance(asset, HistoryAsset):
                rendered_item = render_history_item(vault_name, asset)
                kind = "history"
                for dec in asset.decisions:
                    if dec.status == "superseded":
                        excluded.append(
                            DebuggerItem(
                                id=f"{asset.id}:{dec.id}",
                                vault=vault_name,
                                title=dec.summary,
                                layer="L1",
                                included=False,
                                reason=(
                                    f"decision_superseded_by:{dec.superseded_by}"
                                    if dec.superseded_by
                                    else "decision_superseded"
                                ),
                            )
                        )
                for task in asset.open_tasks:
                    if task.status == "done":
                        excluded.append(
                            DebuggerItem(
                                id=f"{asset.id}:{task.id}",
                                vault=vault_name,
                                title=task.title,
                                layer="L1",
                                included=False,
                                reason="task_done",
                            )
                        )
            else:
                rendered_item = render_skill_item(vault_name, asset, body)
                kind = "skill"

            eligible_l1.append(
                _LoadedL1(
                    vault=vault_name,
                    asset_id=asset.id,
                    kind=kind,
                    title=asset.title,
                    content_hash=digest(raw),
                    rel_path=rel_path,
                    required=required,
                    priority=priority,
                    declaration_index=idx,
                    rendered=rendered_item,
                    tokens=estimate_tokens(rendered_item, tokenizer_id),
                    asset=asset,
                )
            )

        # Load & validate L2/L3 document permissions and manifests
        eligible_l2: list[_LoadedL2] = []
        for doc_id, required, priority, idx in doc_specs:
            manifest = get_or_build_manifest(
                db, binding, doc_id, tokenizer_id=tokenizer_id
            )
            cache_info["l2_manifest_hits"][doc_id] = manifest.cache_hit
            if manifest.toc_confidence == "unsupported_scanned_pdf":
                warnings.append(
                    f"文档 {doc_id} ({manifest.relative_path}) 为扫描版 PDF，MVP 不支持 OCR。"
                )
            if route == "NONE":
                excluded.append(
                    DebuggerItem(
                        id=doc_id,
                        title=manifest.relative_path,
                        layer="L2",
                        included=False,
                        reason="web_chat_l3_off",
                        content_hash=manifest.content_hash,
                    )
                )
                continue
            if route == "L3":
                l3_manifests.append(manifest)
                continue
            rendered_doc = render_manifest_item(manifest)
            eligible_l2.append(
                _LoadedL2(
                    doc_id=doc_id,
                    manifest=manifest,
                    required=required,
                    priority=priority,
                    declaration_index=idx,
                    rendered=rendered_doc,
                    tokens=estimate_tokens(rendered_doc, tokenizer_id),
                )
            )

        # Step 3: Token Budget Allocation (V1.2 Item 05 exact deterministic rules)
        use_l2_block = route == "L2" and bool(eligible_l2)
        use_l3_block = route == "L3" and bool(l3_manifests)
        actual_sec = estimate_tokens(render_security_notice(), tokenizer_id)
        actual_task = estimate_tokens(
            render_current_task(request.task_prompt, output_requirements), tokenizer_id
        )
        actual_xml = estimate_tokens(
            render_empty_wrapper(include_l2=use_l2_block, include_l3=use_l3_block),
            tokenizer_id,
        )
        fixed_sec = max(budget.reserve.security_notice, actual_sec)
        fixed_task = max(budget.reserve.current_task, actual_task)
        fixed_xml = max(budget.reserve.xml_overhead, actual_xml)
        fixed_overhead = fixed_sec + fixed_task + fixed_xml

        if fixed_overhead > budget.total:
            raise TokenBudgetError(
                f"Fixed overhead ({fixed_overhead} tokens) exceeds total budget ({budget.total}).",
                layer="FIXED",
                required_tokens=fixed_overhead,
                available_tokens=budget.total,
                related_ids=["security_notice", "current_task", "xml_overhead"],
            )

        available_content = budget.total - fixed_overhead

        # Phase A: Required L1
        req_l1 = [item for item in eligible_l1 if item.required]
        opt_l1 = [item for item in eligible_l1 if not item.required]
        req_l1_tokens = sum(item.tokens for item in req_l1)
        if req_l1_tokens > budget.l1_max:
            raise TokenBudgetError(
                f"Required L1 assets ({req_l1_tokens} tokens) exceed l1_max ({budget.l1_max}).",
                layer="L1",
                required_tokens=req_l1_tokens,
                available_tokens=budget.l1_max,
                related_ids=[f"{i.vault}:{i.asset_id}" for i in req_l1],
            )
        if req_l1_tokens > available_content:
            raise TokenBudgetError(
                f"Required L1 assets ({req_l1_tokens} tokens) exceed available budget "
                f"({available_content} after fixed overhead {fixed_overhead}).",
                layer="L1",
                required_tokens=req_l1_tokens,
                available_tokens=available_content,
                related_ids=[f"{i.vault}:{i.asset_id}" for i in req_l1],
            )

        # Phase B: Required Reference Layer (L2 or L3) BEFORE optional L1
        req_l2 = [item for item in eligible_l2 if item.required]
        opt_l2 = [item for item in eligible_l2 if not item.required]
        req_l2_tokens = sum(item.tokens for item in req_l2)
        used_l3 = 0

        if use_l2_block:
            l2_available = min(
                budget.l2_manifest_max, available_content - req_l1_tokens
            )
            if req_l2_tokens > budget.l2_manifest_max:
                raise TokenBudgetError(
                    f"Required L2 manifests ({req_l2_tokens} tokens) exceed l2_manifest_max "
                    f"({budget.l2_manifest_max}).",
                    layer="L2",
                    required_tokens=req_l2_tokens,
                    available_tokens=budget.l2_manifest_max,
                    related_ids=[i.doc_id for i in req_l2],
                )
            if req_l2_tokens > l2_available:
                raise TokenBudgetError(
                    f"Required L2 manifests ({req_l2_tokens} tokens) exceed remaining budget "
                    f"({l2_available}).",
                    layer="L2",
                    required_tokens=req_l2_tokens,
                    available_tokens=l2_available,
                    related_ids=[i.doc_id for i in req_l2],
                )

    # All L1/Recipe inputs are materialized. Never hold the approval lock
    # while awaiting a provider or remote disclosure confirmation.
    if use_l3_block:
        with database(binding.home) as db:
            l3_available = min(budget.l3_digest_max, available_content - req_l1_tokens)
            l3_prompt_ver = (
                recipe.l3_policy.prompt_version
                if recipe is not None
                else "l3_digest_v1"
            )
            l3_provider = recipe.l3_policy.provider if recipe is not None else None
            l3_model = recipe.l3_policy.model_id if recipe is not None else None
            l3_result = generate_or_load_l3_digest(
                db,
                binding,
                l3_manifests,
                task_prompt=request.task_prompt,
                output_requirements=output_requirements,
                l3_budget_limit=l3_available,
                prompt_version=l3_prompt_ver,
                provider=l3_provider,
                model_id=l3_model,
                compiler_version=COMPILER_VERSION,
                output_schema_version=OUTPUT_SCHEMA_VERSION,
                tokenizer_id=tokenizer_id,
                client=client,
                confirm=confirm,
            )
            used_l3 = estimate_tokens(
                escape_xml_text(l3_result.digest_markdown), tokenizer_id
            )
            if used_l3 > l3_available:
                raise TokenBudgetError(
                    f"L3 digest ({used_l3} tokens) exceeds remaining L3 budget ({l3_available}).",
                    layer="L3",
                    required_tokens=used_l3,
                    available_tokens=l3_available,
                    related_ids=[m.doc_id for m in l3_manifests],
                )
            cache_info["l3_cache_hit"] = l3_result.cache_hit
            cache_info["l3_cache_key"] = l3_result.cache_key

    # Phase C: Optional items (high -> normal, L1 before L2 on tie, then declaration order)
    selected_l1: list[_LoadedL1] = list(req_l1)
    selected_l2: list[_LoadedL2] = list(req_l2)
    used_l1 = req_l1_tokens
    used_l2 = req_l2_tokens
    optional_selection_order: list[
        tuple[Literal["L1", "L2", "WORK_STATE"], _LoadedL1 | _LoadedL2 | StoredNote]
    ] = []

    # Whole notes, newest first; the layer total includes the outer XML.
    selected_notes: list[StoredNote] = []
    used_work_state = 0
    for stored in notes:
        candidate_tokens = estimate_tokens(
            render_work_state(
                [render_handoff_item(s.note) for s in (*selected_notes, stored)]
            ),
            tokenizer_id,
        )
        remaining_total = available_content - used_l1 - used_l2 - used_l3
        if (
            candidate_tokens <= settings.work_state.max_tokens_total
            and candidate_tokens <= remaining_total
        ):
            selected_notes.append(stored)
            used_work_state = candidate_tokens
            optional_selection_order.append(("WORK_STATE", stored))
        else:
            excluded.append(
                _note_item(stored, included=False, reason="budget_exceeded")
            )
            note_diagnostics.append("budget_exceeded")

    optional_candidates: list[
        tuple[int, int, int, Literal["L1", "L2"], _LoadedL1 | _LoadedL2]
    ] = []
    for item in opt_l1:
        optional_candidates.append(
            (0 if item.priority == "high" else 1, 0, item.declaration_index, "L1", item)
        )
    for item in opt_l2:
        optional_candidates.append(
            (0 if item.priority == "high" else 1, 1, item.declaration_index, "L2", item)
        )
    optional_candidates.sort(key=lambda t: (t[0], t[1], t[2]))

    for _, _, _, layer_tag, candidate in optional_candidates:
        remaining_total = (
            available_content - used_l1 - used_l2 - used_l3 - used_work_state
        )
        if layer_tag == "L1":
            assert isinstance(candidate, _LoadedL1)
            if (
                used_l1 + candidate.tokens <= budget.l1_max
                and candidate.tokens <= remaining_total
            ):
                selected_l1.append(candidate)
                used_l1 += candidate.tokens
                optional_selection_order.append(("L1", candidate))
            else:
                audit = _skill_audit_fields(candidate.vault, candidate.asset)
                excluded.append(
                    DebuggerItem(
                        id=candidate.asset_id,
                        vault=candidate.vault,
                        title=candidate.title,
                        layer="L1",
                        included=False,
                        reason="budget_exceeded",
                        token_count=candidate.tokens,
                        content_hash=candidate.content_hash,
                        provenance=audit["provenance"],
                        publication_id=audit["publication_id"],
                    )
                )
        else:
            assert isinstance(candidate, _LoadedL2)
            if (
                used_l2 + candidate.tokens <= budget.l2_manifest_max
                and candidate.tokens <= remaining_total
            ):
                selected_l2.append(candidate)
                used_l2 += candidate.tokens
                optional_selection_order.append(("L2", candidate))
            else:
                excluded.append(
                    DebuggerItem(
                        id=candidate.doc_id,
                        title=candidate.manifest.relative_path,
                        layer="L2",
                        included=False,
                        reason="budget_exceeded",
                        token_count=candidate.tokens,
                        content_hash=candidate.manifest.content_hash,
                    )
                )

    # Phase D: Render full final text & re-estimate (V1.2 Item 05 Step 4)
    def _render_current() -> str:
        bgs = [
            i.rendered
            for i in sorted(selected_l1, key=lambda x: x.declaration_index)
            if i.kind == "background"
        ]
        hists = [
            i.rendered
            for i in sorted(selected_l1, key=lambda x: x.declaration_index)
            if i.kind == "history"
        ]
        skills = [
            i.rendered
            for i in sorted(selected_l1, key=lambda x: x.declaration_index)
            if i.kind == "skill"
        ]
        manifests = [
            i.rendered for i in sorted(selected_l2, key=lambda x: x.declaration_index)
        ]
        return render_context_package(
            background_blocks=bgs,
            history_blocks=hists,
            manifest_blocks=manifests,
            digest_block=l3_result.digest_markdown if l3_result is not None else None,
            task_prompt=request.task_prompt,
            output_requirements=output_requirements,
            skill_blocks=skills,
            work_state_blocks=[render_handoff_item(s.note) for s in selected_notes],
        )

    rendered_context = _render_current()
    final_tokens = estimate_tokens(rendered_context, tokenizer_id)
    while final_tokens > budget.total and optional_selection_order:
        layer_tag, dropped = optional_selection_order.pop()
        if layer_tag == "WORK_STATE":
            assert isinstance(dropped, StoredNote)
            selected_notes.remove(dropped)
            used_work_state = (
                estimate_tokens(
                    render_work_state(
                        [render_handoff_item(s.note) for s in selected_notes]
                    ),
                    tokenizer_id,
                )
                if selected_notes
                else 0
            )
            excluded.append(
                _note_item(dropped, included=False, reason="budget_exceeded")
            )
            note_diagnostics.append("budget_exceeded")
        elif layer_tag == "L1":
            assert isinstance(dropped, _LoadedL1)
            selected_l1.remove(dropped)
            used_l1 -= dropped.tokens
            audit = _skill_audit_fields(dropped.vault, dropped.asset)
            excluded.append(
                DebuggerItem(
                    id=dropped.asset_id,
                    vault=dropped.vault,
                    title=dropped.title,
                    layer="L1",
                    included=False,
                    reason="budget_exceeded_final_render",
                    token_count=dropped.tokens,
                    content_hash=dropped.content_hash,
                    provenance=audit["provenance"],
                    publication_id=audit["publication_id"],
                )
            )
        else:
            assert isinstance(dropped, _LoadedL2)
            selected_l2.remove(dropped)
            used_l2 -= dropped.tokens
            excluded.append(
                DebuggerItem(
                    id=dropped.doc_id,
                    title=dropped.manifest.relative_path,
                    layer="L2",
                    included=False,
                    reason="budget_exceeded_final_render",
                    token_count=dropped.tokens,
                    content_hash=dropped.manifest.content_hash,
                )
            )
        rendered_context = _render_current()
        final_tokens = estimate_tokens(rendered_context, tokenizer_id)

    if final_tokens > budget.total:
        raise TokenBudgetError(
            f"Final rendered context ({final_tokens} tokens) exceeds total budget ({budget.total}).",
            layer="TOTAL",
            required_tokens=final_tokens,
            available_tokens=budget.total,
            related_ids=[f"{i.vault}:{i.asset_id}" for i in selected_l1]
            + [i.doc_id for i in selected_l2]
            + [m.doc_id for m in l3_manifests],
        )

    # Assemble Debugger Report
    included_items: list[DebuggerItem] = [
        DebuggerItem(
            id="security_notice",
            layer="SYSTEM",
            included=True,
            reason="package_level_trust_notice",
            token_count=actual_sec,
        ),
        DebuggerItem(
            id="current_task",
            layer="TASK",
            included=True,
            reason="current_task_and_output_requirements",
            token_count=actual_task,
        ),
    ]
    for item in sorted(selected_l1, key=lambda x: x.declaration_index):
        audit = _skill_audit_fields(item.vault, item.asset)
        included_items.append(
            DebuggerItem(
                id=item.asset_id,
                vault=item.vault,
                title=item.title,
                layer="L1",
                included=True,
                reason="required_l1" if item.required else f"optional_{item.priority}",
                token_count=item.tokens,
                content_hash=item.content_hash,
                provenance=audit["provenance"],
                publication_id=audit["publication_id"],
            )
        )
    for stored in selected_notes:
        included_items.append(
            _note_item(
                stored,
                included=True,
                reason="unreviewed_work_state",
                tokens=estimate_tokens(render_handoff_item(stored.note), tokenizer_id),
            )
        )
    references: list[dict[str, object]] = []
    for item in sorted(selected_l2, key=lambda x: x.declaration_index):
        included_items.append(
            DebuggerItem(
                id=item.doc_id,
                title=item.manifest.relative_path,
                layer="L2",
                included=True,
                reason="required_l2" if item.required else f"optional_{item.priority}",
                token_count=item.tokens,
                content_hash=item.manifest.content_hash,
            )
        )
        references.append(
            {
                "doc_id": item.doc_id,
                "source_scope": item.manifest.source_scope,
                "relative_path": item.manifest.relative_path,
                "content_hash": item.manifest.content_hash,
                "parser_id": item.manifest.parser_id,
                "parser_version": item.manifest.parser_version,
                "toc_confidence": item.manifest.toc_confidence,
            }
        )
    if l3_result is not None:
        included_items.append(
            DebuggerItem(
                id=l3_result.cache_key,
                vault=binding.vault,
                title="L3 Task-Specific Digest",
                layer="L3",
                included=True,
                reason="l3_cache_hit" if l3_result.cache_hit else "l3_generated",
                token_count=used_l3,
            )
        )
        for m in sorted(l3_manifests, key=lambda x: x.doc_id):
            references.append(
                {
                    "doc_id": m.doc_id,
                    "source_scope": m.source_scope,
                    "relative_path": m.relative_path,
                    "content_hash": m.content_hash,
                    "parser_id": m.parser_id,
                    "parser_version": m.parser_version,
                    "toc_confidence": m.toc_confidence,
                }
            )

    versions_info: dict[str, object] = {
        "compiler_version": COMPILER_VERSION,
        "output_schema_version": OUTPUT_SCHEMA_VERSION,
        "parser_versions": dict(PARSER_VERSIONS),
        "default_provider": settings.llm.default_provider,
    }
    if l3_result is not None:
        versions_info.update(
            {
                "l3_provider": l3_result.provider,
                "l3_model_id": l3_result.model_id,
                "l3_prompt_version": l3_result.prompt_version,
                "l3_prompt_content_hash": l3_result.prompt_content_hash,
                "l3_generation_params_hash": l3_result.generation_params_hash,
            }
        )

    debugger = DebuggerReport(
        estimated=True,
        tokenizer_id=tokenizer_id,
        total_tokens=final_tokens,
        budget_total=budget.total,
        budget_used_ratio=round(final_tokens / budget.total, 4),
        budget_breakdown={
            "reserves": budget.reserve.model_dump(mode="json"),
            "actual_fixed": {
                "security_notice": actual_sec,
                "current_task": actual_task,
                "xml_overhead": actual_xml,
            },
            "fixed_overhead": fixed_overhead,
            "l1_tokens": used_l1,
            "l1_max": budget.l1_max,
            "l2_tokens": used_l2,
            "l2_manifest_max": budget.l2_manifest_max,
            "l3_tokens": used_l3,
            "l3_digest_max": budget.l3_digest_max,
            "work_state_tokens": used_work_state,
            "work_state_max": settings.work_state.max_tokens_total,
            "final_tokens": final_tokens,
        },
        included=included_items,
        excluded=excluded,
        references=references,
        cache=cache_info,
        versions=versions_info,
        warnings=warnings,
        project=project_ctx.report(recipe_applied=recipe_from_project),
        work_state={
            "included": [
                {
                    "id": s.note.id,
                    "tool": s.note.tool,
                    "created_at": s.note.created_at.isoformat(),
                    "content_hash": s.content_hash,
                }
                for s in selected_notes
            ],
            "diagnostics": list(dict.fromkeys(note_diagnostics)),
        },
    )

    compiled_at = datetime.now(UTC).isoformat()
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    package_id = f"cp-{binding.vault}-{stamp}-{secrets.token_hex(3)}"
    task_hash = (
        "sha256:"
        + hashlib.sha256(
            json.dumps(
                {
                    "task_prompt": request.task_prompt,
                    "output_requirements": output_requirements,
                },
                sort_keys=True,
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()
    )

    saved_path: str | None = None
    if save_package:
        saved_path = _save_context_package(
            binding,
            package_id=package_id,
            compiled_at=compiled_at,
            recipe_id=recipe.id if recipe else None,
            recipe_hash=recipe_hash,
            target_mode=target_mode,
            task_hash=task_hash,
            selected_l1=selected_l1,
            selected_l2=selected_l2,
            l3_result=l3_result,
            l3_manifests=l3_manifests,
            debugger=debugger,
            rendered_context=rendered_context,
        )

    return CompileResult(
        package_id=package_id,
        rendered_context=rendered_context,
        debugger=debugger,
        saved_path=saved_path,
    )


def copy_to_clipboard(text: str) -> tuple[bool, str | None]:
    """Attempt to copy rendered context to system clipboard without hiding failures."""
    try:
        import pyperclip

        pyperclip.copy(text)
    except (ImportError, OSError, RuntimeError) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    return True, None


def export_rendered_context(
    binding: Binding,
    export_path: Path,
    content: str,
    *,
    force: bool = False,
) -> dict[str, object]:
    """Safely export rendered_context without touching sources/ or other Vaults."""
    raw_target = export_path.expanduser()
    parent = raw_target.parent
    if not parent.exists():
        raise WorkbenchError(f"Export parent directory does not exist: {parent}")
    if parent.is_symlink() or raw_target.is_symlink():
        raise VaultAccessError("Symlink export targets are forbidden")
    resolved = raw_target.resolve()
    home = binding.home.resolve()

    other_vault = "personal" if binding.vault == "work" else "work"
    forbidden_roots = [
        home / "sources",
        home / "config",
        home / "index",
        home / "vaults" / other_vault,
        home / "vaults" / "shared",
        home / "packages" / other_vault,
    ]
    for root in forbidden_roots:
        try:
            resolved.relative_to(root.resolve())
        except ValueError:
            continue
        raise VaultAccessError(f"Export target is inside protected path: {root}")

    if resolved.exists():
        if resolved.is_dir():
            raise WorkbenchError(f"Export target is a directory: {resolved}")
        stat = resolved.stat()
        if stat.st_nlink > 1:
            raise VaultAccessError("Linked export targets are forbidden")
        if not force:
            raise WorkbenchError(
                f"Export target already exists: {resolved} "
                f"(size={stat.st_size} bytes). Use --force to overwrite."
            )
        previous_info: dict[str, object] | None = {
            "path": str(resolved),
            "size_bytes": stat.st_size,
            "modified_at": datetime.fromtimestamp(stat.st_mtime, UTC).isoformat(),
        }
    else:
        previous_info = None

    resolved.write_text(content, encoding="utf-8")
    return {
        "exported_path": str(resolved),
        "overwritten": previous_info is not None,
        "previous_file": previous_info,
    }
