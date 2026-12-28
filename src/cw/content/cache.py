"""Vault-isolated L3 Digest cache, task-focused Map-Reduce, and Promote to draft Background."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..config import load_settings
from ..core.database import database
from ..core.exceptions import TokenBudgetError, VaultAccessError, WorkbenchError
from ..core.hashing import digest
from ..core.models import (
    BackgroundAsset,
    Priority,
    Scope,
    SourceRef,
    Text,
    dump_asset,
    load_asset,
)
from ..core.tokenizer import DEFAULT_TOKENIZER_ID, estimate_tokens
from ..core.vault import Binding, checked_path
from ..llm.policy import ConfirmCallback, enforce_remote_policy
from ..llm.prompts import load_prompt, wrap_untrusted_material
from ..llm.providers import (
    LLMClient,
    OpenAICompatibleClient,
    canonical_params_hash,
    parse_json_response,
    resolve_provider,
)
from .manifest import DocumentManifest, extract_chunks, verify_source_ref_locator

BackgroundScope = Literal["overview", "architecture", "constraints", "profile"]


class L3SourceFingerprint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    doc_id: str
    source_scope: Scope
    content_hash: str
    parser_version: str


class L3DigestResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vault: Literal["personal", "work"]
    cache_key: str
    cache_hit: bool
    digest_markdown: str
    source_refs: list[SourceRef]
    sources: list[L3SourceFingerprint]
    task_focus_hash: str
    prompt_version: str
    prompt_content_hash: str
    provider: str
    model_id: str
    generation_params_hash: str
    output_schema_version: str
    compiler_version: str
    token_estimate: int
    tokenizer_id: str


class PromoteResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    asset_id: str
    vault: str
    status: Literal["draft"]
    saved_path: str
    content_hash: str
    promoted_from_cache_key: str
    source_refs_count: int


class _MapFinding(BaseModel):
    model_config = ConfigDict(extra="ignore")

    claim: Text
    category: Literal["fact", "method", "constraint", "risk", "uncertain"] = "fact"
    priority: Priority = "normal"
    verified: bool = True


class _MapPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    findings: list[_MapFinding] = Field(default_factory=list)


class _ReducePayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    digest_markdown: Text


def compute_task_focus_hash(task_prompt: str, output_requirements: list[str]) -> str:
    raw = json.dumps(
        {"task_prompt": task_prompt, "output_requirements": output_requirements},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def compute_l3_cache_key(
    *,
    vault: str,
    sources: list[L3SourceFingerprint],
    task_focus_hash: str,
    prompt_version: str,
    prompt_content_hash: str,
    provider: str,
    model_id: str,
    generation_params_hash: str,
    output_schema_version: str,
    compiler_version: str,
) -> str:
    """Compute canonical V1.2 Revision 04 L3 cache key (64-char SHA-256 hex)."""
    ordered_sources = sorted(
        [s.model_dump(mode="json") for s in sources],
        key=lambda item: item["doc_id"],
    )
    payload = {
        "vault": vault,
        "sources": ordered_sources,
        "task_focus_hash": task_focus_hash,
        "prompt_version": prompt_version,
        "prompt_content_hash": prompt_content_hash,
        "provider": provider,
        "model_id": model_id,
        "generation_params_hash": generation_params_hash,
        "output_schema_version": output_schema_version,
        "compiler_version": compiler_version,
    }
    raw = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _format_locator(locator: dict[str, int | str] | None) -> str:
    if not locator:
        return "full"
    parts = [f"{k}={v}" for k, v in sorted(locator.items())]
    return ", ".join(parts)


def _verify_cached_sources(
    db: sqlite3.Connection,
    binding: Binding,
    row: sqlite3.Row,
    *,
    strict_stale: bool,
) -> tuple[bool, list[L3SourceFingerprint], list[SourceRef]]:
    """Re-authorize all cached sources and refs against current registry & disk.

    Raises VaultAccessError if permissions/scopes were revoked.
    Returns (is_fresh, sources, source_refs); if strict_stale=True raises WorkbenchError on stale/missing.
    """
    sources = [
        L3SourceFingerprint.model_validate(item)
        for item in json.loads(row["sources_json"])
    ]
    source_refs = [
        SourceRef.model_validate(item) for item in json.loads(row["source_refs_json"])
    ]
    allowed_scopes_json = json.dumps(sorted(binding.scopes))

    # 1. Verify every source scope is still authorized in current binding (fail-closed!)
    for src in sources:
        if src.source_scope not in binding.scopes:
            raise VaultAccessError(
                f"Cached L3 source scope '{src.source_scope}' is no longer authorized "
                f"for vault '{binding.vault}'."
            )
    for ref in source_refs:
        if ref.source_scope not in binding.scopes:
            raise VaultAccessError(
                f"Cached L3 reference scope '{ref.source_scope}' is no longer authorized "
                f"for vault '{binding.vault}'."
            )

    # 2. Look up current documents table (never trust cached path alone) & check disk hashes
    for src in sources:
        doc_row = db.execute(
            """SELECT doc_id, source_scope, rel_path FROM documents
            WHERE doc_id=:doc_id
              AND source_scope IN (SELECT value FROM json_each(:scopes))""",
            {"doc_id": src.doc_id, "scopes": allowed_scopes_json},
        ).fetchone()
        if not doc_row:
            if strict_stale:
                raise WorkbenchError(
                    "缓存来源已过期或缺失，请重新编译后再执行 promote。"
                )
            return False, sources, source_refs
        if doc_row["source_scope"] != src.source_scope:
            raise VaultAccessError("Cached source scope mismatch")
        path = binding.source(doc_row["source_scope"], doc_row["rel_path"])
        if not path.is_file():
            if strict_stale:
                raise WorkbenchError(
                    "缓存来源已过期或缺失，请重新编译后再执行 promote。"
                )
            return False, sources, source_refs
        if digest(path.read_bytes()) != src.content_hash:
            if strict_stale:
                raise WorkbenchError(
                    "缓存来源已过期或缺失，请重新编译后再执行 promote。"
                )
            return False, sources, source_refs

    # 3. Verify every cached SourceRef path, hash, and locator bounds
    for ref in source_refs:
        try:
            verify_source_ref_locator(
                binding,
                source_scope=ref.source_scope,
                rel_path=ref.path,
                expected_hash=ref.content_hash,
                locator=ref.locator,
            )
        except VaultAccessError:
            raise
        except WorkbenchError:
            if strict_stale:
                raise WorkbenchError(
                    "缓存来源已过期或缺失，请重新编译后再执行 promote。"
                ) from None
            return False, sources, source_refs

    return True, sources, source_refs


def get_l3_digest(
    db: sqlite3.Connection,
    binding: Binding,
    cache_key: str,
) -> L3DigestResult | None:
    """Fetch a vault-bound L3 digest if present, authorized, and still fresh."""
    row = db.execute(
        "SELECT * FROM l3_digest_cache WHERE vault=? AND cache_key=?",
        (binding.vault, cache_key),
    ).fetchone()
    if not row:
        return None
    is_fresh, sources, source_refs = _verify_cached_sources(
        db, binding, row, strict_stale=False
    )
    if not is_fresh:
        return None
    return L3DigestResult(
        vault=row["vault"],
        cache_key=row["cache_key"],
        cache_hit=True,
        digest_markdown=row["digest_markdown"],
        source_refs=source_refs,
        sources=sources,
        task_focus_hash=row["task_focus_hash"],
        prompt_version=row["prompt_version"],
        prompt_content_hash=row["prompt_content_hash"],
        provider=row["provider"],
        model_id=row["model_id"],
        generation_params_hash=row["generation_params_hash"],
        output_schema_version=row["output_schema_version"],
        compiler_version=row["compiler_version"],
        token_estimate=row["token_estimate"],
        tokenizer_id=row["tokenizer_id"],
    )


def put_l3_digest(
    db: sqlite3.Connection,
    result: L3DigestResult,
) -> None:
    doc_ids = sorted(s.doc_id for s in result.sources)
    scopes = sorted({s.source_scope for s in result.sources})
    db.execute(
        """INSERT INTO l3_digest_cache
        (vault, cache_key, doc_ids_json, source_scopes_json, sources_json,
         task_focus_hash, prompt_version, prompt_content_hash, provider, model_id,
         generation_params_hash, output_schema_version, compiler_version,
         digest_markdown, source_refs_json, token_estimate, tokenizer_id, created_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(vault, cache_key) DO UPDATE SET
          digest_markdown=excluded.digest_markdown,
          source_refs_json=excluded.source_refs_json,
          token_estimate=excluded.token_estimate,
          created_at=excluded.created_at""",
        (
            result.vault,
            result.cache_key,
            json.dumps(doc_ids, ensure_ascii=False),
            json.dumps(scopes, ensure_ascii=False),
            json.dumps(
                [s.model_dump(mode="json") for s in result.sources],
                ensure_ascii=False,
            ),
            result.task_focus_hash,
            result.prompt_version,
            result.prompt_content_hash,
            result.provider,
            result.model_id,
            result.generation_params_hash,
            result.output_schema_version,
            result.compiler_version,
            result.digest_markdown,
            json.dumps(
                [r.model_dump(mode="json") for r in result.source_refs],
                ensure_ascii=False,
            ),
            result.token_estimate,
            result.tokenizer_id,
            datetime.now(UTC).isoformat(),
        ),
    )


def _render_traceable_findings(
    findings: list[tuple[int, str, str, SourceRef]],
) -> str:
    lines = ["### 任务定向证据摘要（来源可追溯）"]
    for _, category, text, ref in findings:
        loc = _format_locator(ref.locator)
        lines.append(
            f"- [{category}] {text} "
            f"(source: `{ref.path}` | {loc} | `{ref.content_hash[:19]}...`)"
        )
    return "\n".join(lines)


def _compress_findings_to_budget(
    findings: list[tuple[int, str, str, SourceRef]],
    *,
    budget_limit: int,
    tokenizer_id: str,
    related_ids: list[str],
) -> tuple[str, list[SourceRef]]:
    # Sort by priority rank (0=high verified, 1=normal verified, 2=uncertain)
    ordered = sorted(findings, key=lambda x: x[0])
    retained: list[tuple[int, str, str, SourceRef]] = []
    for entry in ordered:
        candidate = retained + [entry]
        text = _render_traceable_findings(candidate)
        if estimate_tokens(text, tokenizer_id) <= budget_limit:
            retained = candidate
    if not retained:
        min_text = (
            _render_traceable_findings(ordered[:1]) if ordered else "无可用证据。"
        )
        needed = estimate_tokens(min_text, tokenizer_id)
        raise TokenBudgetError(
            f"Minimum traceable L3 digest ({needed} tokens) exceeds available L3 budget "
            f"({budget_limit} tokens).",
            layer="L3",
            required_tokens=needed,
            available_tokens=budget_limit,
            related_ids=related_ids,
        )
    digest_md = _render_traceable_findings(retained)
    refs = _dedupe_refs([item[3] for item in retained])
    return digest_md, refs


def _dedupe_refs(refs: list[SourceRef]) -> list[SourceRef]:
    seen: set[str] = set()
    unique: list[SourceRef] = []
    for ref in refs:
        key = ref.model_dump_json()
        if key not in seen:
            seen.add(key)
            unique.append(ref)
    return unique


def generate_or_load_l3_digest(
    db: sqlite3.Connection,
    binding: Binding,
    manifests: list[DocumentManifest],
    *,
    task_prompt: str,
    output_requirements: list[str],
    l3_budget_limit: int,
    prompt_version: str = "l3_digest_v1",
    provider: str | None = None,
    model_id: str | None = None,
    compiler_version: str = "1.2.0",
    output_schema_version: str = "1.2.0",
    tokenizer_id: str = DEFAULT_TOKENIZER_ID,
    client: LLMClient | None = None,
    confirm: ConfirmCallback | None = None,
) -> L3DigestResult:
    """Return a re-authorized cached L3 digest or generate via Map-Reduce within budget."""
    if not manifests:
        raise WorkbenchError("No source documents provided for L3 digest.")
    if l3_budget_limit <= 0:
        raise TokenBudgetError(
            f"Available L3 budget ({l3_budget_limit}) is insufficient.",
            layer="L3",
            required_tokens=1,
            available_tokens=max(0, l3_budget_limit),
            related_ids=[m.doc_id for m in manifests],
        )

    ordered_manifests = sorted(manifests, key=lambda m: m.doc_id)
    sources = [
        L3SourceFingerprint(
            doc_id=m.doc_id,
            source_scope=m.source_scope,
            content_hash=m.content_hash,
            parser_version=m.parser_version,
        )
        for m in ordered_manifests
    ]

    settings = load_settings(binding.home)
    chosen_provider, provider_cfg, chosen_model = resolve_provider(
        settings.llm, provider, model_id
    )
    prompt = load_prompt(binding.home, prompt_version)
    task_focus_hash = compute_task_focus_hash(task_prompt, output_requirements)
    gen_params_hash = canonical_params_hash(
        temperature=0.0,
        extra={"l3_budget_limit": l3_budget_limit},
    )
    cache_key = compute_l3_cache_key(
        vault=binding.vault,
        sources=sources,
        task_focus_hash=task_focus_hash,
        prompt_version=prompt.version,
        prompt_content_hash=prompt.content_hash,
        provider=chosen_provider,
        model_id=chosen_model,
        generation_params_hash=gen_params_hash,
        output_schema_version=output_schema_version,
        compiler_version=compiler_version,
    )

    cached = get_l3_digest(db, binding, cache_key)
    if cached is not None:
        return cached

    # Cache miss: enforce remote privacy policy BEFORE sending any source content.
    enforce_remote_policy(
        binding,
        chosen_provider,
        provider_cfg,
        chosen_model,
        source_scopes=[m.source_scope for m in ordered_manifests],
        source_paths=[m.relative_path for m in ordered_manifests],
        purpose=f"L3 task-focused digest ({len(ordered_manifests)} docs)",
        confirm=confirm,
    )
    active_client = (
        client if client is not None else OpenAICompatibleClient(settings.llm)
    )

    # MAP phase: deterministic doc_id order, chunked with verified locators
    mapped_findings: list[tuple[int, str, str, SourceRef]] = []
    all_chunk_refs: list[SourceRef] = []
    for m in ordered_manifests:
        _, chunks = extract_chunks(db, binding, m.doc_id)
        for chunk in chunks:
            chunk_ref = SourceRef(
                source_scope=chunk.source_scope,
                path=chunk.relative_path,
                content_hash=chunk.content_hash,
                locator=chunk.locator,
            )
            all_chunk_refs.append(chunk_ref)
            map_user = (
                "STAGE: MAP\n"
                f"Task focus: {task_prompt}\n"
                f"Output requirements: {json.dumps(output_requirements, ensure_ascii=False)}\n"
                f"Document ID: {chunk.doc_id}\n"
                f"Locator: {_format_locator(chunk.locator)}\n\n"
                + wrap_untrusted_material(
                    source_scope=chunk.source_scope,
                    rel_path=chunk.relative_path,
                    content_hash=chunk.content_hash,
                    content=chunk.content,
                )
            )
            resp = active_client.complete(
                provider=chosen_provider,
                model_id=chosen_model,
                system_prompt=prompt.content,
                user_prompt=map_user,
                temperature=0.0,
            )
            try:
                payload = _MapPayload.model_validate(parse_json_response(resp.content))
            except ValidationError as exc:
                raise WorkbenchError(f"Invalid L3 MAP output: {exc}") from exc

            for finding in payload.findings:
                is_uncertain = (not finding.verified) or finding.category == "uncertain"
                rank = 2 if is_uncertain else (0 if finding.priority == "high" else 1)
                cat = "uncertain" if is_uncertain else finding.category
                claim_text = (
                    f"[待核验] {finding.claim}" if is_uncertain else finding.claim
                )
                mapped_findings.append((rank, cat, claim_text, chunk_ref))

    # REDUCE phase: synthesize traceable digest targeting l3_budget_limit
    if not mapped_findings:
        fallback_refs = _dedupe_refs(all_chunk_refs[:1])
        digest_markdown = "未从授权原始文档中提取到与当前任务直接相关的可核验证据。"
        final_refs = fallback_refs
    else:
        structured_items = [
            {
                "priority_rank": rank,
                "category": cat,
                "claim": text,
                "doc_path": ref.path,
                "source_scope": ref.source_scope,
                "locator": ref.locator,
                "content_hash": ref.content_hash,
            }
            for rank, cat, text, ref in sorted(mapped_findings, key=lambda x: x[0])
        ]
        reduce_user = (
            "STAGE: REDUCE\n"
            f"Task focus: {task_prompt}\n"
            f"Target max tokens: {l3_budget_limit}\n"
            "Synthesize the following verified chunk findings into concise Markdown "
            "keeping source path, locator, and content_hash citations intact:\n"
            + json.dumps(structured_items, ensure_ascii=False, indent=2)
        )
        reduce_resp = active_client.complete(
            provider=chosen_provider,
            model_id=chosen_model,
            system_prompt=prompt.content,
            user_prompt=reduce_user,
            temperature=0.0,
        )
        try:
            reduce_payload = _ReducePayload.model_validate(
                parse_json_response(reduce_resp.content)
            )
        except ValidationError as exc:
            raise WorkbenchError(f"Invalid L3 REDUCE output: {exc}") from exc

        candidate_md = reduce_payload.digest_markdown.strip()
        final_refs = _dedupe_refs([item[3] for item in mapped_findings])
        # Ensure traceable source references appear in digest markdown
        if not any(ref.path in candidate_md for ref in final_refs):
            citation_lines = [
                f"- `{ref.path}` ({_format_locator(ref.locator)}, `{ref.content_hash[:19]}...`)"
                for ref in final_refs
            ]
            candidate_md = (
                candidate_md + "\n\n### 来源引用\n" + "\n".join(citation_lines)
            )

        if estimate_tokens(candidate_md, tokenizer_id) <= l3_budget_limit:
            digest_markdown = candidate_md
        else:
            # Priority-ordered compression preserving traceability
            digest_markdown, final_refs = _compress_findings_to_budget(
                mapped_findings,
                budget_limit=l3_budget_limit,
                tokenizer_id=tokenizer_id,
                related_ids=[m.doc_id for m in ordered_manifests],
            )

    digest_tokens = estimate_tokens(digest_markdown, tokenizer_id)
    if digest_tokens > l3_budget_limit:
        raise TokenBudgetError(
            f"L3 digest ({digest_tokens} tokens) exceeds available L3 budget ({l3_budget_limit}).",
            layer="L3",
            required_tokens=digest_tokens,
            available_tokens=l3_budget_limit,
            related_ids=[m.doc_id for m in ordered_manifests],
        )

    result = L3DigestResult(
        vault=binding.vault,  # type: ignore[arg-type]
        cache_key=cache_key,
        cache_hit=False,
        digest_markdown=digest_markdown,
        source_refs=final_refs,
        sources=sources,
        task_focus_hash=task_focus_hash,
        prompt_version=prompt.version,
        prompt_content_hash=prompt.content_hash,
        provider=chosen_provider,
        model_id=chosen_model,
        generation_params_hash=gen_params_hash,
        output_schema_version=output_schema_version,
        compiler_version=compiler_version,
        token_estimate=digest_tokens,
        tokenizer_id=tokenizer_id,
    )
    put_l3_digest(db, result)
    return result


def promote_l3_digest(
    binding: Binding,
    cache_key: str,
    *,
    asset_id: str,
    project: str = "default",
    title: str | None = None,
    scope: BackgroundScope = "overview",
    tags: list[str] | None = None,
) -> PromoteResult:
    """Promote a vault-bound L3 cache entry into a new draft Background asset."""
    if not re.fullmatch(r"[\w.-]+", asset_id):
        raise WorkbenchError(f"Invalid background ID: {asset_id}")
    if not project.strip():
        raise WorkbenchError("--project must be non-empty.")

    rel_out = f"vaults/{binding.vault}/backgrounds/{asset_id}.md"
    target = checked_path(binding.home, rel_out)
    if target.exists():
        raise WorkbenchError(
            f"Refusing to overwrite existing background asset: {rel_out}"
        )

    with database(binding.home) as db:
        row = db.execute(
            "SELECT * FROM l3_digest_cache WHERE vault=? AND cache_key=?",
            (binding.vault, cache_key),
        ).fetchone()
        if not row:
            # Uniform error message prevents cross-vault key existence oracle.
            raise WorkbenchError("缓存不可用")
        _, _, source_refs = _verify_cached_sources(db, binding, row, strict_stale=True)
        digest_md: str = row["digest_markdown"]

    body = (
        f"<!-- Promoted from L3 digest cache key: {cache_key} -->\n\n"
        f"{digest_md.strip()}\n"
    )
    asset = BackgroundAsset(
        id=asset_id,
        type="background",
        title=title or f"Promoted Background ({asset_id})",
        project=project,
        scope=scope,
        status="draft",
        updated_at=date.today(),
        token_estimate=estimate_tokens(body, DEFAULT_TOKENIZER_ID),
        source_refs=source_refs,
        promoted_from_cache_key=cache_key,
        tags=list(tags or ["promoted", "l3-digest"]),
    )
    rendered = dump_asset(asset, body)
    load_asset(Path(rel_out), rendered.encode("utf-8"))
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = rendered.encode("utf-8")
    try:
        with target.open("xb") as stream:
            stream.write(raw)
    except FileExistsError as exc:
        raise WorkbenchError(
            f"Refusing to overwrite existing background asset: {rel_out}"
        ) from exc

    return PromoteResult(
        asset_id=asset_id,
        vault=binding.vault,
        status="draft",
        saved_path=rel_out,
        content_hash=digest(raw),
        promoted_from_cache_key=cache_key,
        source_refs_count=len(source_refs),
    )
