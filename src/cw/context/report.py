"""The Debugger report and the saved Context Package."""

from __future__ import annotations

import hashlib
import json

import yaml

from ..content.cache import L3DigestResult
from ..content.manifest import PARSER_VERSIONS, DocumentManifest
from ..core.models import (
    Budget,
    SkillAsset,
)
from ..core.tokenizer import estimate_tokens
from ..core.vault import Binding, checked_path
from ..work.handoff import StoredNote
from ..work.rendering import render_handoff_item
from .budget import Overhead, Selection
from .loading import LoadedL1, LoadedL2, note_item, skill_audit_fields
from .schema import DebuggerItem, DebuggerReport


def save_context_package(
    binding: Binding,
    *,
    package_id: str,
    compiled_at: str,
    recipe_id: str | None,
    recipe_hash: str | None,
    target_mode: str,
    task_hash: str,
    selected_l1: list[LoadedL1],
    selected_l2: list[LoadedL2],
    l3_result: L3DigestResult | None,
    l3_manifests: list[DocumentManifest],
    debugger: DebuggerReport,
    rendered_context: str,
    compiler_version: str,
    output_schema_version: str,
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
        "compiler_version": compiler_version,
        "output_schema_version": output_schema_version,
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


def included_items(
    binding: Binding,
    selection: Selection,
    overhead: Overhead,
    l3_result: L3DigestResult | None,
    tokenizer_id: str,
) -> list[DebuggerItem]:
    items = [
        DebuggerItem(
            id="security_notice",
            layer="SYSTEM",
            included=True,
            reason="package_level_trust_notice",
            token_count=overhead.security_notice,
        ),
        DebuggerItem(
            id="current_task",
            layer="TASK",
            included=True,
            reason="current_task_and_output_requirements",
            token_count=overhead.current_task,
        ),
    ]
    items.extend(
        DebuggerItem(
            id=item.asset_id,
            vault=item.vault,
            title=item.title,
            layer="L1",
            included=True,
            reason="required_l1" if item.required else f"optional_{item.priority}",
            token_count=item.tokens,
            content_hash=item.content_hash,
            **skill_audit_fields(item.vault, item.asset),
        )
        for item in sorted(selection.l1, key=lambda i: i.declaration_index)
    )
    items.extend(
        note_item(
            stored,
            included=True,
            reason="unreviewed_work_state",
            tokens=estimate_tokens(render_handoff_item(stored.note), tokenizer_id),
        )
        for stored in selection.notes
    )
    items.extend(
        DebuggerItem(
            id=item.doc_id,
            title=item.manifest.relative_path,
            layer="L2",
            included=True,
            reason="required_l2" if item.required else f"optional_{item.priority}",
            token_count=item.tokens,
            content_hash=item.manifest.content_hash,
        )
        for item in sorted(selection.l2, key=lambda i: i.declaration_index)
    )
    if l3_result is not None:
        items.append(
            DebuggerItem(
                id=l3_result.cache_key,
                vault=binding.vault,
                title="L3 Task-Specific Digest",
                layer="L3",
                included=True,
                reason="l3_cache_hit" if l3_result.cache_hit else "l3_generated",
                token_count=selection.used_l3,
            )
        )
    return items


def reference_list(
    selection: Selection,
    digested: list[DocumentManifest],
    l3_result: L3DigestResult | None,
) -> list[dict[str, object]]:
    """Listed documents in declaration order, then digested ones by doc_id."""
    manifests = [
        item.manifest
        for item in sorted(selection.l2, key=lambda i: i.declaration_index)
    ]
    if l3_result is not None:
        manifests.extend(sorted(digested, key=lambda m: m.doc_id))
    return [
        {
            "doc_id": m.doc_id,
            "source_scope": m.source_scope,
            "relative_path": m.relative_path,
            "content_hash": m.content_hash,
            "parser_id": m.parser_id,
            "parser_version": m.parser_version,
            "toc_confidence": m.toc_confidence,
        }
        for m in manifests
    ]


def version_info(
    default_provider: str,
    l3_result: L3DigestResult | None,
    *,
    compiler_version: str,
    output_schema_version: str,
) -> dict[str, object]:
    versions: dict[str, object] = {
        "compiler_version": compiler_version,
        "output_schema_version": output_schema_version,
        "parser_versions": dict(PARSER_VERSIONS),
        "default_provider": default_provider,
    }
    if l3_result is not None:
        versions.update(
            {
                "l3_provider": l3_result.provider,
                "l3_model_id": l3_result.model_id,
                "l3_prompt_version": l3_result.prompt_version,
                "l3_prompt_content_hash": l3_result.prompt_content_hash,
                "l3_generation_params_hash": l3_result.generation_params_hash,
            }
        )
    return versions


def budget_breakdown(
    budget: Budget,
    overhead: Overhead,
    selection: Selection,
    work_state_max: int,
    final_tokens: int,
) -> dict[str, object]:
    return {
        "reserves": budget.reserve.model_dump(mode="json"),
        "actual_fixed": {
            "security_notice": overhead.security_notice,
            "current_task": overhead.current_task,
            "xml_overhead": overhead.xml,
        },
        "fixed_overhead": overhead.charged,
        "l1_tokens": selection.used_l1,
        "l1_max": budget.l1_max,
        "l2_tokens": selection.used_l2,
        "l2_manifest_max": budget.l2_manifest_max,
        "l3_tokens": selection.used_l3,
        "l3_digest_max": budget.l3_digest_max,
        "work_state_tokens": selection.used_work_state,
        "work_state_max": work_state_max,
        "final_tokens": final_tokens,
    }


def work_state_report(
    notes: list[StoredNote], diagnostics: list[str]
) -> dict[str, object]:
    return {
        "included": [
            {
                "id": s.note.id,
                "tool": s.note.tool,
                "created_at": s.note.created_at.isoformat(),
                "content_hash": s.content_hash,
            }
            for s in notes
        ],
        "diagnostics": list(dict.fromkeys(diagnostics)),
    }


def hash_task(task_prompt: str, output_requirements: list[str]) -> str:
    payload = json.dumps(
        {"task_prompt": task_prompt, "output_requirements": output_requirements},
        sort_keys=True,
        ensure_ascii=False,
    )
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()
