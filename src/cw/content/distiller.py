"""Distillation pipelines for Skill (2-stage), Background, and History drafts."""

from __future__ import annotations

import hashlib
import re
import secrets
from datetime import date
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..config import load_settings
from ..core.exceptions import VaultAccessError, WorkbenchError
from ..core.hashing import digest
from ..core.models import (
    HEADINGS,
    BackgroundAsset,
    Decision,
    HistoryAsset,
    Priority,
    Session,
    SkillAsset,
    SourceRef,
    Task,
    Text,
    dump_asset,
    load_asset,
)
from ..core.vault import Binding, checked_path
from ..llm.policy import ConfirmCallback, enforce_remote_policy
from ..llm.prompts import load_prompt, wrap_untrusted_material
from ..llm.providers import (
    LLMClient,
    OpenAICompatibleClient,
    parse_json_response,
    resolve_provider,
)
from .indexer import estimate
from .manifest import SUFFIX_TO_PARSER, extract_document_text

TEXT_SUFFIXES = frozenset({".md", ".txt"})
SessionTool = Literal["claude-code", "codex", "gemini", "chatgpt", "manual"]
BackgroundScope = Literal["overview", "architecture", "constraints", "profile"]


class DistillResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    asset_type: Literal["skill_stage1", "skill", "background", "history"]
    asset_id: str
    vault: str
    status: Literal["stage1_draft", "draft"]
    saved_path: str
    content_hash: str
    source_scope: str
    source_path: str
    source_hash: str
    provider: str
    model_id: str
    prompt_version: str
    prompt_content_hash: str
    generation_params_hash: str


class _Stage1Payload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: Text
    principles: list[Text] = Field(default_factory=list)
    applicable_scenarios: list[Text] = Field(default_factory=list)
    non_applicable_boundaries: list[Text] = Field(default_factory=list)
    sop_steps: list[Text] = Field(default_factory=list)
    evaluation_criteria: list[Text] = Field(default_factory=list)
    anti_patterns: list[Text] = Field(default_factory=list)
    source_notes: list[Text] = Field(default_factory=list)


class _SkillStage2Payload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: Text
    version: Text = "0.1.0"
    priority: Priority = "normal"
    triggers: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    applicable_scenarios: Text
    sop: Text
    checklist: Text
    anti_patterns: Text


class _BackgroundPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: Text
    scope: BackgroundScope = "overview"
    tags: list[str] = Field(default_factory=list)
    key_facts: list[Text] = Field(default_factory=list)
    constraints: list[Text] = Field(default_factory=list)
    outline: list[Text] = Field(default_factory=list)
    summary_markdown: Text


class _RawTask(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    title: Text
    status: Literal["open", "in_progress", "blocked", "done"] = "open"
    updated_at: date | None = None


class _HistoryPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: Text
    tags: list[str] = Field(default_factory=list)
    decisions: list[Decision] = Field(default_factory=list)
    open_tasks: list[_RawTask] = Field(default_factory=list)
    open_questions: list[Text] = Field(default_factory=list)
    rejected_paths: list[Text] = Field(default_factory=list)
    summary_markdown: str = ""


def _read_source(binding: Binding, source_path: str) -> tuple[str, Path, str, str]:
    parts = source_path.split("/")
    if (
        len(parts) < 3
        or parts[0] != "sources"
        or parts[1] not in ("personal", "work", "shared")
    ):
        raise VaultAccessError(
            "Source path must be a relative path under sources/<scope>/ using forward slashes."
        )
    scope = parts[1]
    path = binding.source(scope, source_path)
    if not path.is_file():
        raise WorkbenchError(f"Source file not found: {source_path}")
    if path.suffix.lower() not in SUFFIX_TO_PARSER:
        raise WorkbenchError(
            f"Unsupported format '{path.suffix}' for distillation; "
            "supported formats are .md, .txt, .pdf, and .docx."
        )
    raw = path.read_bytes()
    content_hash = digest(raw)
    text = extract_document_text(source_path, raw)
    return scope, path, content_hash, text


def _make_id(prefix: str, seed: str, *, unique_suffix: bool = False) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", seed).strip("-._").lower()
    if not slug:
        slug = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8]
    slug = slug[:40].rstrip("-._")
    if unique_suffix:
        return (
            f"{prefix}-{slug}-{date.today().strftime('%Y%m%d')}-{secrets.token_hex(3)}"
        )
    return f"{prefix}-{slug}"


def _ensure_target_available(home: Path, relative: str) -> None:
    target = checked_path(home, relative)
    if target.exists():
        raise WorkbenchError(
            f"Refusing to overwrite existing draft or asset: {relative}"
        )


def _write_exclusive(home: Path, relative: str, content: str) -> tuple[Path, str]:
    target = checked_path(home, relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = content.encode("utf-8")
    try:
        with target.open("xb") as stream:
            stream.write(raw)
    except FileExistsError as exc:
        raise WorkbenchError(
            f"Refusing to overwrite existing draft or asset: {relative}"
        ) from exc
    return target, digest(raw)


def _get_client(
    binding: Binding,
    provider_name: str | None,
    model_override: str | None,
    client: LLMClient | None,
    *,
    source_scopes: list[str],
    source_paths: list[str],
    purpose: str,
    confirm: ConfirmCallback | None,
) -> tuple[LLMClient, str, str]:
    settings = load_settings(binding.home)
    chosen_provider, provider_cfg, model_id = resolve_provider(
        settings.llm, provider_name, model_override
    )
    enforce_remote_policy(
        binding,
        chosen_provider,
        provider_cfg,
        model_id,
        source_scopes=source_scopes,
        source_paths=source_paths,
        purpose=purpose,
        confirm=confirm,
    )
    active_client = (
        client if client is not None else OpenAICompatibleClient(settings.llm)
    )
    return active_client, chosen_provider, model_id


def _verify_previous_snapshot(
    binding: Binding, project: str, previous_snapshot_id: str
) -> None:
    found = False
    for folder in (
        f"vaults/{binding.vault}/histories",
        f"vaults/{binding.vault}/histories/drafts",
    ):
        directory = checked_path(binding.home, folder)
        if not directory.is_dir():
            continue
        for child in sorted(directory.iterdir()):
            if child.suffix.lower() != ".md" or not child.is_file():
                continue
            rel = child.relative_to(binding.home).as_posix()
            path = binding.asset_path(binding.vault, rel)
            asset, _ = load_asset(path, path.read_bytes())
            if isinstance(asset, HistoryAsset) and asset.id == previous_snapshot_id:
                if asset.project != project:
                    raise WorkbenchError(
                        f"previous_snapshot_id '{previous_snapshot_id}' belongs to "
                        f"project '{asset.project}', not '{project}'."
                    )
                found = True
                break
        if found:
            break
    if not found:
        raise WorkbenchError(
            f"previous_snapshot_id '{previous_snapshot_id}' not found in vault '{binding.vault}'."
        )


def _strip_leading_heading(heading: str, content: str) -> str:
    lines = content.strip().splitlines()
    if lines and re.fullmatch(rf"##[ \t]+{re.escape(heading)}[ \t]*", lines[0].strip()):
        return "\n".join(lines[1:]).strip()
    return content.strip()


def _render_bullets(items: list[str]) -> str:
    return "\n".join(f"- {item}" for item in items) if items else "- (待补充)"


def distill_skill_stage1(
    binding: Binding,
    source_path: str,
    *,
    skill_id: str | None = None,
    source_course: str | None = None,
    provider: str | None = None,
    model_id: str | None = None,
    client: LLMClient | None = None,
    confirm: ConfirmCallback | None = None,
) -> DistillResult:
    """Stage 1: extract methodology outline from an authorized course/book source."""
    scope, src_file, src_hash, src_text = _read_source(binding, source_path)
    chosen_id = skill_id or _make_id("skill", src_file.stem)
    if not re.fullmatch(r"[\w.-]+", chosen_id):
        raise WorkbenchError(f"Invalid skill ID: {chosen_id}")
    course_name = source_course or src_file.stem
    rel_out = f"vaults/{binding.vault}/skills/stage1/{chosen_id}.stage1.md"
    _ensure_target_available(binding.home, rel_out)

    active_client, chosen_provider, chosen_model = _get_client(
        binding,
        provider,
        model_id,
        client,
        source_scopes=[scope],
        source_paths=[source_path],
        purpose=f"distill skill stage 1 ({chosen_id})",
        confirm=confirm,
    )
    prompt = load_prompt(binding.home, "distill_skill_stage1_v1")
    user_prompt = (
        f"Target skill_id: {chosen_id}\n"
        f"Source course: {course_name}\n\n"
        + wrap_untrusted_material(
            source_scope=scope,
            rel_path=source_path,
            content_hash=src_hash,
            content=src_text,
        )
    )
    response = active_client.complete(
        provider=chosen_provider,
        model_id=chosen_model,
        system_prompt=prompt.content,
        user_prompt=user_prompt,
        temperature=0.0,
    )
    try:
        payload = _Stage1Payload.model_validate(parse_json_response(response.content))
    except ValidationError as exc:
        raise WorkbenchError(f"Invalid Stage 1 distillation output: {exc}") from exc

    header = yaml.safe_dump(
        {
            "stage": 1,
            "skill_id": chosen_id,
            "title": payload.title,
            "source_course": course_name,
            "source_ref": {
                "source_scope": scope,
                "path": source_path,
                "content_hash": src_hash,
            },
            "prompt_version": prompt.version,
            "prompt_content_hash": prompt.content_hash,
            "provider": response.provider,
            "model_id": response.model_id,
            "generation_params_hash": response.generation_params_hash,
        },
        allow_unicode=True,
        sort_keys=False,
    )
    body = (
        f"# Stage 1 方法论提取草稿：{payload.title}\n\n"
        "<!-- 请人工审阅、补充和修正后再执行 Stage 2 生成正式 Skill 草稿 -->\n\n"
        f"## 核心原则\n{_render_bullets(payload.principles)}\n\n"
        f"## 适用场景\n{_render_bullets(payload.applicable_scenarios)}\n\n"
        f"## 不适用边界\n{_render_bullets(payload.non_applicable_boundaries)}\n\n"
        f"## 执行步骤与决策规则\n{_render_bullets(payload.sop_steps)}\n\n"
        f"## 评估标准\n{_render_bullets(payload.evaluation_criteria)}\n\n"
        f"## 反模式与误区\n{_render_bullets(payload.anti_patterns)}\n\n"
        f"## 原始来源定位\n{_render_bullets(payload.source_notes)}\n"
    )
    rel_out = f"vaults/{binding.vault}/skills/stage1/{chosen_id}.stage1.md"
    _, out_hash = _write_exclusive(binding.home, rel_out, f"---\n{header}---\n{body}")
    return DistillResult(
        asset_type="skill_stage1",
        asset_id=chosen_id,
        vault=binding.vault,
        status="stage1_draft",
        saved_path=rel_out,
        content_hash=out_hash,
        source_scope=scope,
        source_path=source_path,
        source_hash=src_hash,
        provider=response.provider,
        model_id=response.model_id,
        prompt_version=prompt.version,
        prompt_content_hash=prompt.content_hash,
        generation_params_hash=response.generation_params_hash,
    )


def distill_skill_stage2(
    binding: Binding,
    source_path: str,
    *,
    skill_id: str | None = None,
    stage1_path: str | None = None,
    source_course: str | None = None,
    provider: str | None = None,
    model_id: str | None = None,
    client: LLMClient | None = None,
    confirm: ConfirmCallback | None = None,
) -> DistillResult:
    """Stage 2: generate a validated single-file Skill draft from Stage 1 notes."""
    scope, src_file, src_hash, _ = _read_source(binding, source_path)
    chosen_id = skill_id or _make_id("skill", src_file.stem)
    if not re.fullmatch(r"[\w.-]+", chosen_id):
        raise WorkbenchError(f"Invalid skill ID: {chosen_id}")
    course_name = source_course or src_file.stem

    s1_rel = (
        stage1_path or f"vaults/{binding.vault}/skills/stage1/{chosen_id}.stage1.md"
    )
    expected_prefix = f"vaults/{binding.vault}/skills/stage1/"
    if not s1_rel.startswith(expected_prefix):
        raise VaultAccessError(f"Stage 1 file must reside under {expected_prefix}")
    s1_file = checked_path(binding.home, s1_rel)
    if not s1_file.is_file():
        raise WorkbenchError(f"Stage 1 draft not found: {s1_rel}. Run --stage 1 first.")
    s1_raw = s1_file.read_bytes()
    s1_text = s1_raw.decode("utf-8-sig").replace("\r\n", "\n")
    rel_out = f"vaults/{binding.vault}/skills/{chosen_id}.md"
    _ensure_target_available(binding.home, rel_out)

    active_client, chosen_provider, chosen_model = _get_client(
        binding,
        provider,
        model_id,
        client,
        source_scopes=[scope],
        source_paths=[source_path, s1_rel],
        purpose=f"distill skill stage 2 ({chosen_id})",
        confirm=confirm,
    )
    prompt = load_prompt(binding.home, "distill_skill_stage2_v1")
    user_prompt = (
        f"Target skill_id: {chosen_id}\n"
        f"Source course: {course_name}\n\n"
        + wrap_untrusted_material(
            source_scope=scope,
            rel_path=s1_rel,
            content_hash=digest(s1_raw),
            content=s1_text,
        )
    )
    response = active_client.complete(
        provider=chosen_provider,
        model_id=chosen_model,
        system_prompt=prompt.content,
        user_prompt=user_prompt,
        temperature=0.0,
    )
    try:
        payload = _SkillStage2Payload.model_validate(
            parse_json_response(response.content)
        )
    except ValidationError as exc:
        raise WorkbenchError(f"Invalid Stage 2 Skill output: {exc}") from exc

    # Always force status='draft' and attach verified source_refs from local disk.
    asset = SkillAsset(
        id=chosen_id,
        type="skill",
        title=payload.title,
        version=payload.version,
        status="draft",
        priority=payload.priority,
        source_course=course_name,
        source_refs=[
            SourceRef(source_scope=scope, path=source_path, content_hash=src_hash)
        ],
        triggers=payload.triggers,
        tags=payload.tags,
    )
    body = (
        f"## {HEADINGS[0]}\n{_strip_leading_heading(HEADINGS[0], payload.applicable_scenarios)}\n\n"
        f"## {HEADINGS[1]}\n{_strip_leading_heading(HEADINGS[1], payload.sop)}\n\n"
        f"## {HEADINGS[2]}\n{_strip_leading_heading(HEADINGS[2], payload.checklist)}\n\n"
        f"## {HEADINGS[3]}\n{_strip_leading_heading(HEADINGS[3], payload.anti_patterns)}\n"
    )
    rendered = dump_asset(asset, body)
    rel_out = f"vaults/{binding.vault}/skills/{chosen_id}.md"
    # Validate round-trip before writing.
    load_asset(Path(rel_out), rendered.encode("utf-8"))
    _, out_hash = _write_exclusive(binding.home, rel_out, rendered)
    return DistillResult(
        asset_type="skill",
        asset_id=chosen_id,
        vault=binding.vault,
        status="draft",
        saved_path=rel_out,
        content_hash=out_hash,
        source_scope=scope,
        source_path=source_path,
        source_hash=src_hash,
        provider=response.provider,
        model_id=response.model_id,
        prompt_version=prompt.version,
        prompt_content_hash=prompt.content_hash,
        generation_params_hash=response.generation_params_hash,
    )


def distill_background(
    binding: Binding,
    source_path: str,
    *,
    project: str,
    asset_id: str | None = None,
    scope_override: BackgroundScope | None = None,
    provider: str | None = None,
    model_id: str | None = None,
    client: LLMClient | None = None,
    confirm: ConfirmCallback | None = None,
) -> DistillResult:
    """Distill an authorized source document into a Background draft card."""
    if not project.strip():
        raise WorkbenchError("--project is required for Background distillation.")
    src_scope, src_file, src_hash, src_text = _read_source(binding, source_path)
    chosen_id = asset_id or _make_id("bg", f"{project}-{src_file.stem}")
    if not re.fullmatch(r"[\w.-]+", chosen_id):
        raise WorkbenchError(f"Invalid background ID: {chosen_id}")
    rel_out = f"vaults/{binding.vault}/backgrounds/{chosen_id}.md"
    _ensure_target_available(binding.home, rel_out)

    active_client, chosen_provider, chosen_model = _get_client(
        binding,
        provider,
        model_id,
        client,
        source_scopes=[src_scope],
        source_paths=[source_path],
        purpose=f"distill background ({chosen_id})",
        confirm=confirm,
    )
    prompt = load_prompt(binding.home, "distill_background_v1")
    user_prompt = (
        f"Project: {project}\nTarget background_id: {chosen_id}\n\n"
        + wrap_untrusted_material(
            source_scope=src_scope,
            rel_path=source_path,
            content_hash=src_hash,
            content=src_text,
        )
    )
    response = active_client.complete(
        provider=chosen_provider,
        model_id=chosen_model,
        system_prompt=prompt.content,
        user_prompt=user_prompt,
        temperature=0.0,
    )
    try:
        payload = _BackgroundPayload.model_validate(
            parse_json_response(response.content)
        )
    except ValidationError as exc:
        raise WorkbenchError(f"Invalid Background distillation output: {exc}") from exc

    body = (
        f"{payload.summary_markdown.strip()}\n\n"
        f"## 关键事实\n{_render_bullets(payload.key_facts)}\n\n"
        f"## 项目边界与约束\n{_render_bullets(payload.constraints)}\n\n"
        f"## 章节大纲\n{_render_bullets(payload.outline)}\n"
    )
    asset = BackgroundAsset(
        id=chosen_id,
        type="background",
        title=payload.title,
        project=project,
        scope=scope_override or payload.scope,
        status="draft",
        updated_at=date.today(),
        token_estimate=estimate(body),
        source_refs=[
            SourceRef(source_scope=src_scope, path=source_path, content_hash=src_hash)
        ],
        tags=payload.tags,
    )
    rendered = dump_asset(asset, body)
    rel_out = f"vaults/{binding.vault}/backgrounds/{chosen_id}.md"
    load_asset(Path(rel_out), rendered.encode("utf-8"))
    _, out_hash = _write_exclusive(binding.home, rel_out, rendered)
    return DistillResult(
        asset_type="background",
        asset_id=chosen_id,
        vault=binding.vault,
        status="draft",
        saved_path=rel_out,
        content_hash=out_hash,
        source_scope=src_scope,
        source_path=source_path,
        source_hash=src_hash,
        provider=response.provider,
        model_id=response.model_id,
        prompt_version=prompt.version,
        prompt_content_hash=prompt.content_hash,
        generation_params_hash=response.generation_params_hash,
    )


def distill_history(
    binding: Binding,
    source_path: str,
    *,
    project: str,
    asset_id: str | None = None,
    tool: SessionTool = "manual",
    previous_snapshot_id: str | None = None,
    provider: str | None = None,
    model_id: str | None = None,
    client: LLMClient | None = None,
    confirm: ConfirmCallback | None = None,
) -> DistillResult:
    """Distill a conversation log into a new History draft in histories/drafts/."""
    if not project.strip():
        raise WorkbenchError("--project is required for History distillation.")
    src_scope, _, src_hash, src_text = _read_source(binding, source_path)
    chosen_id = asset_id or _make_id("hist", project, unique_suffix=True)
    if not re.fullmatch(r"[\w.-]+", chosen_id):
        raise WorkbenchError(f"Invalid history ID: {chosen_id}")
    if previous_snapshot_id is not None:
        if previous_snapshot_id == chosen_id:
            raise WorkbenchError("previous_snapshot_id cannot reference self.")
        _verify_previous_snapshot(binding, project, previous_snapshot_id)
    rel_out = f"vaults/{binding.vault}/histories/drafts/{chosen_id}.md"
    _ensure_target_available(binding.home, rel_out)

    active_client, chosen_provider, chosen_model = _get_client(
        binding,
        provider,
        model_id,
        client,
        source_scopes=[src_scope],
        source_paths=[source_path],
        purpose=f"distill history ({chosen_id})",
        confirm=confirm,
    )
    prompt = load_prompt(binding.home, "distill_history_v1")
    user_prompt = (
        f"Project: {project}\nTarget history_id: {chosen_id}\n"
        f"Previous snapshot: {previous_snapshot_id or 'none'}\n\n"
        + wrap_untrusted_material(
            source_scope=src_scope,
            rel_path=source_path,
            content_hash=src_hash,
            content=src_text,
        )
    )
    response = active_client.complete(
        provider=chosen_provider,
        model_id=chosen_model,
        system_prompt=prompt.content,
        user_prompt=user_prompt,
        temperature=0.0,
    )
    try:
        payload = _HistoryPayload.model_validate(parse_json_response(response.content))
    except ValidationError as exc:
        raise WorkbenchError(f"Invalid History distillation output: {exc}") from exc

    today = date.today()
    trusted_ref = SourceRef(
        source_scope=src_scope, path=source_path, content_hash=src_hash
    )
    tasks = [
        Task(
            id=item.id,
            title=item.title,
            status=item.status,
            updated_at=item.updated_at or today,
            source_refs=[trusted_ref],
        )
        for item in payload.open_tasks
    ]
    asset = HistoryAsset(
        id=chosen_id,
        type="history",
        title=payload.title,
        project=project,
        snapshot_date=today,
        status="draft",
        previous_snapshot_id=previous_snapshot_id,
        source_sessions=[
            Session(
                tool=tool,
                source_scope=src_scope,
                path=source_path,
                content_hash=src_hash,
            )
        ],
        decisions=payload.decisions,
        open_tasks=tasks,
        open_questions=payload.open_questions,
        tags=payload.tags,
    )
    sections = []
    if payload.summary_markdown.strip():
        sections.append(payload.summary_markdown.strip())
    if payload.rejected_paths:
        sections.append(
            "## 已否决路线与原因\n" + _render_bullets(payload.rejected_paths)
        )
    body = ("\n\n".join(sections) + "\n") if sections else ""
    rendered = dump_asset(asset, body)
    rel_out = f"vaults/{binding.vault}/histories/drafts/{chosen_id}.md"
    load_asset(Path(rel_out), rendered.encode("utf-8"))
    _, out_hash = _write_exclusive(binding.home, rel_out, rendered)
    return DistillResult(
        asset_type="history",
        asset_id=chosen_id,
        vault=binding.vault,
        status="draft",
        saved_path=rel_out,
        content_hash=out_hash,
        source_scope=src_scope,
        source_path=source_path,
        source_hash=src_hash,
        provider=response.provider,
        model_id=response.model_id,
        prompt_version=prompt.version,
        prompt_content_hash=prompt.content_hash,
        generation_params_hash=response.generation_params_hash,
    )


class HistoryProposalResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    asset_id: str
    vault: str
    project: str
    status: Literal["draft"]
    saved_path: str
    content_hash: str
    previous_snapshot_id: str | None = None


def propose_history_snapshot(
    binding: Binding,
    *,
    project: str,
    decisions: list[dict[str, object]],
    open_tasks: list[dict[str, object]],
    summary: str,
    title: str | None = None,
    previous_snapshot_id: str | None = None,
    open_questions: list[str] | None = None,
    tags: list[str] | None = None,
) -> HistoryProposalResult:
    """Create a new History draft in histories/drafts/ without ever modifying active snapshots."""
    if not project.strip():
        raise WorkbenchError("project must be non-empty.")
    chosen_id = _make_id("hist", project, unique_suffix=True)
    if previous_snapshot_id is not None:
        if previous_snapshot_id == chosen_id:
            raise WorkbenchError("previous_snapshot_id cannot reference self.")
        _verify_previous_snapshot(binding, project, previous_snapshot_id)

    today = date.today()
    parsed_decisions: list[Decision] = []
    for raw_dec in decisions:
        item = dict(raw_dec)
        item.setdefault("date", today.isoformat())
        try:
            parsed_decisions.append(Decision.model_validate(item))
        except ValidationError as exc:
            raise WorkbenchError(f"Invalid decision entry: {exc}") from exc

    parsed_tasks: list[Task] = []
    for raw_task in open_tasks:
        item = dict(raw_task)
        item.setdefault("updated_at", today.isoformat())
        try:
            parsed_tasks.append(Task.model_validate(item))
        except ValidationError as exc:
            raise WorkbenchError(f"Invalid open_task entry: {exc}") from exc

    # Always force status='draft' and write exclusively into histories/drafts/.
    asset = HistoryAsset(
        id=chosen_id,
        type="history",
        title=(title or f"{project} 阶段快照草稿").strip(),
        project=project.strip(),
        snapshot_date=today,
        status="draft",
        previous_snapshot_id=previous_snapshot_id,
        source_sessions=[],
        decisions=parsed_decisions,
        open_tasks=parsed_tasks,
        open_questions=list(open_questions or []),
        tags=list(tags or [project.strip()]),
    )
    # Fail-closed check on any source_refs attached to proposed tasks
    binding.validate_refs(binding.vault, asset)

    body = (summary.strip() + "\n") if summary.strip() else ""
    rendered = dump_asset(asset, body)
    rel_out = f"vaults/{binding.vault}/histories/drafts/{chosen_id}.md"
    load_asset(Path(rel_out), rendered.encode("utf-8"))
    _, out_hash = _write_exclusive(binding.home, rel_out, rendered)
    return HistoryProposalResult(
        asset_id=chosen_id,
        vault=binding.vault,
        project=asset.project,
        status="draft",
        saved_path=rel_out,
        content_hash=out_hash,
        previous_snapshot_id=previous_snapshot_id,
    )
