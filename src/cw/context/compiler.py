"""Deterministic L1 + L2 Context Compiler with V1.2 budget and status enforcement."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from ..config import load_settings
from ..content.cache import L3DigestResult, generate_or_load_l3_digest
from ..content.manifest import DocumentManifest
from ..core.database import database
from ..core.escaping import escape_xml_text
from ..core.exceptions import TokenBudgetError
from ..core.models import RecipeAsset
from ..core.operations import stable_vault
from ..core.tokenizer import DEFAULT_TOKENIZER_ID, estimate_tokens
from ..core.vault import Binding
from ..llm.policy import ConfirmCallback
from ..llm.providers import LLMClient
from ..work.project import resolve
from .budget import (
    Selection,
    check_required,
    measure_overhead,
    render_selection,
    render_within,
    resolve_budget,
    take_notes,
    take_optional,
)
from .loading import (
    Trace,
    collect_doc_specs,
    collect_l1_specs,
    load_documents,
    load_l1,
    load_recipe,
    load_work_state,
)
from .report import (
    budget_breakdown,
    hash_task,
    included_items,
    reference_list,
    save_context_package,
    version_info,
    work_state_report,
)
from .schema import CompileRequest, CompileResult, DebuggerReport

COMPILER_VERSION = "1.3.0"
OUTPUT_SCHEMA_VERSION = "1.3.0"


def _route(
    target_mode: Literal["mcp_agent", "web_chat"],
    l3_mode: Literal["off", "auto", "force"],
    warnings: list[str],
) -> Literal["L2", "L3", "NONE"]:
    """Which reference layer the target gets (V1.1 §4.2 Step 4)."""
    if target_mode == "mcp_agent":
        return "L3" if l3_mode == "force" else "L2"
    if l3_mode != "off":
        return "L3"
    warnings.append(
        "原始资料未被提供（target_mode=web_chat 且 l3_mode=off），"
        "当前上下文包仅包含 L1 资产，不含 L2 Manifest 或 L3 Digest。"
    )
    return "NONE"


def _digest_references(
    binding: Binding,
    request: CompileRequest,
    recipe: RecipeAsset | None,
    output_requirements: list[str],
    manifests: list[DocumentManifest],
    limit: int,
    tokenizer_id: str,
    client: LLMClient | None,
    confirm: ConfirmCallback | None,
) -> tuple[L3DigestResult, int]:
    """Generate or reuse the L3 digest and return it with its token count."""
    policy = recipe.l3_policy if recipe is not None else None
    # An over-budget digest raises inside the transaction, so it is not cached.
    with database(binding.home) as db:
        result = generate_or_load_l3_digest(
            db,
            binding,
            manifests,
            task_prompt=request.task_prompt,
            output_requirements=output_requirements,
            l3_budget_limit=limit,
            prompt_version=policy.prompt_version if policy else "l3_digest_v1",
            provider=policy.provider if policy else None,
            model_id=policy.model_id if policy else None,
            compiler_version=COMPILER_VERSION,
            output_schema_version=OUTPUT_SCHEMA_VERSION,
            tokenizer_id=tokenizer_id,
            client=client,
            confirm=confirm,
        )
        used = estimate_tokens(escape_xml_text(result.digest_markdown), tokenizer_id)
        if used > limit:
            raise TokenBudgetError(
                f"L3 digest ({used} tokens) exceeds remaining L3 budget ({limit}).",
                layer="L3",
                required_tokens=used,
                available_tokens=limit,
                related_ids=[m.doc_id for m in manifests],
            )
    return result, used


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
    trace = Trace()
    l2_cache_hits: dict[str, bool] = {}
    cache_info: dict[str, object] = {
        "l2_manifest_hits": l2_cache_hits,
        "l3_cache_hit": None,
    }

    # V1.3 §03: an invalid declaration or Vault mismatch rejects before anything is read.
    project_ctx = resolve(
        binding.vault, request.project_dir or Path.cwd(), request.task
    )
    recipe_from_project = (
        request.recipe_id is None and project_ctx.default_recipe is not None
    )
    recipe_id = project_ctx.default_recipe if recipe_from_project else request.recipe_id
    notes, trace.note_diagnostics = load_work_state(
        binding,
        request,
        project_ctx,
        settings.work_state.max_notes,
        trace.excluded,
        trace.warnings,
    )

    with stable_vault(binding), database(binding.home) as db:
        # What was asked for: the Recipe, the budget and the route to references.
        recipe, recipe_hash = load_recipe(db, binding, recipe_id)
        target_mode = request.target_mode or (
            recipe.default_target if recipe else "mcp_agent"
        )
        l3_mode = request.l3_mode or (recipe.l3_policy.mode if recipe else "auto")
        budget = resolve_budget(request, recipe, settings.compiler.default_token_budget)
        output_requirements = list(recipe.output_requirements) if recipe else []
        l1_specs = collect_l1_specs(binding, recipe, request.add_l1_ids)
        doc_specs = collect_doc_specs(recipe, request.add_l2_doc_ids, len(l1_specs))
        route = _route(target_mode, l3_mode, trace.warnings)

        l1 = load_l1(db, binding, l1_specs, tokenizer_id, trace.excluded)
        l2, digested = load_documents(
            db, binding, doc_specs, route, tokenizer_id, l2_cache_hits, trace
        )

        # Budget (V1.2 item 05): fixed overhead, required L1, required references.
        use_l2 = route == "L2" and bool(l2)
        use_l3 = route == "L3" and bool(digested)
        overhead = measure_overhead(
            budget,
            request.task_prompt,
            output_requirements,
            use_l2=use_l2,
            use_l3=use_l3,
            tokenizer_id=tokenizer_id,
        )
        required_l1 = [item for item in l1 if item.required]
        required_l2 = [item for item in l2 if item.required]
        used_l1, used_l2 = check_required(
            required_l1, required_l2, budget, overhead, use_l2=use_l2
        )

    selection = Selection(
        available=budget.total - overhead.charged,
        l1=list(required_l1),
        l2=list(required_l2),
        used_l1=used_l1,
        used_l2=used_l2,
    )

    # All L1/Recipe inputs are materialized. Never hold the approval lock
    # while awaiting a provider or remote disclosure confirmation.
    l3_result: L3DigestResult | None = None
    if use_l3:
        l3_result, selection.used_l3 = _digest_references(
            binding,
            request,
            recipe,
            output_requirements,
            digested,
            min(budget.l3_digest_max, selection.available - used_l1),
            tokenizer_id,
            client,
            confirm,
        )
        cache_info["l3_cache_hit"] = l3_result.cache_hit
        cache_info["l3_cache_key"] = l3_result.cache_key

    take_notes(
        selection, notes, settings.work_state.max_tokens_total, tokenizer_id, trace
    )
    take_optional(
        selection,
        [item for item in (*l1, *l2) if not item.required],
        budget,
        trace.excluded,
    )
    rendered_context, final_tokens = render_within(
        selection,
        budget.total,
        lambda: render_selection(
            selection, request.task_prompt, output_requirements, l3_result
        ),
        digested,
        tokenizer_id,
        trace,
    )

    debugger = DebuggerReport(
        estimated=True,
        tokenizer_id=tokenizer_id,
        total_tokens=final_tokens,
        budget_total=budget.total,
        budget_used_ratio=round(final_tokens / budget.total, 4),
        budget_breakdown=budget_breakdown(
            budget,
            overhead,
            selection,
            settings.work_state.max_tokens_total,
            final_tokens,
        ),
        included=included_items(binding, selection, overhead, l3_result, tokenizer_id),
        excluded=trace.excluded,
        references=reference_list(selection, digested, l3_result),
        cache=cache_info,
        versions=version_info(
            settings.llm.default_provider,
            l3_result,
            compiler_version=COMPILER_VERSION,
            output_schema_version=OUTPUT_SCHEMA_VERSION,
        ),
        warnings=trace.warnings,
        project=project_ctx.report(recipe_applied=recipe_from_project),
        work_state=work_state_report(selection.notes, trace.note_diagnostics),
    )

    compiled_at = datetime.now(UTC).isoformat()
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    package_id = f"cp-{binding.vault}-{stamp}-{secrets.token_hex(3)}"

    saved_path: str | None = None
    if save_package:
        saved_path = save_context_package(
            binding,
            package_id=package_id,
            compiled_at=compiled_at,
            recipe_id=recipe.id if recipe else None,
            recipe_hash=recipe_hash,
            target_mode=target_mode,
            task_hash=hash_task(request.task_prompt, output_requirements),
            selected_l1=selection.l1,
            selected_l2=selection.l2,
            l3_result=l3_result,
            l3_manifests=digested,
            debugger=debugger,
            rendered_context=rendered_context,
            compiler_version=COMPILER_VERSION,
            output_schema_version=OUTPUT_SCHEMA_VERSION,
        )

    return CompileResult(
        package_id=package_id,
        rendered_context=rendered_context,
        debugger=debugger,
        saved_path=saved_path,
    )
