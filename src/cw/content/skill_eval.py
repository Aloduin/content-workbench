"""Three-layer Skill Testing: static checks, automated output checks, and judge/human audit."""

from __future__ import annotations

import json
import re
import secrets
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..config import load_settings
from ..core.escaping import escape_xml_text
from ..core.exceptions import VaultAccessError, WorkbenchError
from ..core.hashing import digest
from ..core.models import HEADINGS, Identifier, SkillAsset, Text, load_asset, parse_yaml
from ..core.vault import Binding, checked_path
from ..llm.policy import ConfirmCallback, enforce_remote_policy
from ..llm.prompts import load_prompt
from ..llm.providers import (
    LLMClient,
    OpenAICompatibleClient,
    parse_json_response,
    resolve_provider,
)

REQUIRED_CASE_TYPES = ("applicable", "boundary", "non_applicable")


class SkillEvalCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Text
    type: Literal["applicable", "boundary", "non_applicable"]
    prompt: Text
    must_include: list[Text] = Field(default_factory=list)
    must_not_include: list[Text] = Field(default_factory=list)
    rubric: dict[str, int] = Field(default_factory=dict)


class SkillEvalSuite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    skill_id: Identifier
    skill_version: Text
    cases: list[SkillEvalCase] = Field(min_length=1)


class StaticCheckReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_valid: bool
    required_headings_present: bool
    empty_headings: list[str]
    source_policy_valid: bool
    version_matches_suite: bool
    case_types_covered: list[str]
    missing_case_types: list[str]
    passed: bool


class JudgeScore(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str
    model_id: str
    prompt_version: str
    prompt_content_hash: str
    scores: dict[str, int]
    rationale: str
    sufficient_for_publish: Literal[False] = False


class CaseEvalResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    type: Literal["applicable", "boundary", "non_applicable"]
    output: str
    missing_required: list[str]
    forbidden_found: list[str]
    auto_passed: bool
    judge: JudgeScore | None = None


class HumanReviewRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["pending", "approved", "rejected"] = "pending"
    approved: bool = False
    reviewer: str | None = None
    notes: str = "Requires manual review before changing Skill status to verified."


class SkillEvalReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    skill_id: str
    skill_vault: str
    skill_path: str
    skill_version: str
    skill_status: str
    skill_content_hash: str
    suite_path: str
    suite_hash: str
    executed_at: str
    static_only: bool
    provider: str | None = None
    model_id: str | None = None
    prompt_version: str | None = None
    prompt_content_hash: str | None = None
    generation_params_hash: str | None = None
    static_checks: StaticCheckReport
    cases: list[CaseEvalResult] = Field(default_factory=list)
    human_review: HumanReviewRecord = Field(default_factory=HumanReviewRecord)
    saved_report_path: str


class _JudgePayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    scores: dict[str, int] = Field(default_factory=dict)
    rationale: Text


def default_suite_path(skill_id: str) -> Path:
    return Path("tests/skill_evals") / f"{skill_id}.yaml"


def load_eval_suite(suite_path: Path) -> tuple[SkillEvalSuite, str]:
    if not suite_path.is_file():
        raise WorkbenchError(f"Skill evaluation suite not found: {suite_path}")
    raw = suite_path.read_bytes()
    try:
        parsed = parse_yaml(raw.decode("utf-8-sig"))
        suite = SkillEvalSuite.model_validate(parsed)
    except (ValidationError, ValueError, yaml.YAMLError) as exc:
        raise WorkbenchError(
            f"Invalid Skill evaluation suite '{suite_path.name}': {exc}"
        ) from exc
    return suite, digest(raw)


def _locate_skill(
    binding: Binding, skill_ref: str
) -> tuple[str, str, Path, bytes, SkillAsset, str]:
    target_vault, target_id = binding.parse_asset_ref(skill_ref, allow_shared=True)
    directory = checked_path(binding.home, f"vaults/{target_vault}/skills")
    if not directory.is_dir():
        raise VaultAccessError(f"Skill directory missing for vault '{target_vault}'")
    matches: list[tuple[str, Path, bytes, SkillAsset, str]] = []
    for child in sorted(directory.iterdir()):
        if child.suffix.lower() != ".md":
            continue
        rel = child.relative_to(binding.home).as_posix()
        path = binding.asset_path(target_vault, rel)
        if not path.is_file():
            continue
        raw = path.read_bytes()
        try:
            asset, body = load_asset(path, raw)
        except (ValidationError, ValueError, yaml.YAMLError):
            continue
        if isinstance(asset, SkillAsset) and asset.id == target_id:
            matches.append((rel, path, raw, asset, body))
    if not matches:
        raise VaultAccessError(f"Skill '{skill_ref}' not found in authorized scope")
    if len(matches) > 1:
        paths = " and ".join(m[0] for m in matches)
        raise WorkbenchError(f"Duplicate Skill ID '{target_id}': {paths}")
    rel, path, raw, asset, body = matches[0]
    return target_vault, rel, path, raw, asset, body


def _heading_sections(body: str) -> dict[str, str]:
    pattern = re.compile(r"^##[ \t]+(.+)$", re.MULTILINE)
    matches = list(pattern.finditer(body))
    sections: dict[str, str] = {}
    for idx, match in enumerate(matches):
        name = match.group(1).strip()
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(body)
        sections[name] = body[start:end].strip()
    return sections


def _run_static_checks(
    binding: Binding,
    target_vault: str,
    asset: SkillAsset,
    body: str,
    suite: SkillEvalSuite,
) -> StaticCheckReport:
    sections = _heading_sections(body)
    present = set(sections).issuperset(HEADINGS)
    empty = [h for h in HEADINGS if not sections.get(h, "").strip()]
    source_policy_valid = True
    try:
        binding.validate_asset_policy(target_vault, asset)
        binding.validate_refs(target_vault, asset)
    except WorkbenchError:
        source_policy_valid = False
    covered = sorted({case.type for case in suite.cases})
    missing_types = [t for t in REQUIRED_CASE_TYPES if t not in covered]
    version_match = asset.version == suite.skill_version
    passed = (
        present
        and not empty
        and source_policy_valid
        and version_match
        and not missing_types
    )
    return StaticCheckReport(
        schema_valid=True,
        required_headings_present=present,
        empty_headings=empty,
        source_policy_valid=source_policy_valid,
        version_matches_suite=version_match,
        case_types_covered=covered,
        missing_case_types=missing_types,
        passed=passed,
    )


def _save_report(binding: Binding, skill_id: str, report_data: dict) -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    rel = f"packages/{binding.vault}/skill_evals/{skill_id}-{stamp}-{secrets.token_hex(3)}.json"
    path = checked_path(binding.home, rel)
    path.parent.mkdir(parents=True, exist_ok=True)
    report_data["saved_report_path"] = rel
    with path.open("x", encoding="utf-8") as stream:
        json.dump(report_data, stream, ensure_ascii=False, indent=2)
    return rel


def evaluate_skill(
    binding: Binding,
    skill_ref: str,
    suite_path: Path,
    *,
    static_only: bool = False,
    run_judge: bool = False,
    provider: str | None = None,
    model_id: str | None = None,
    judge_provider: str | None = None,
    judge_model_id: str | None = None,
    client: LLMClient | None = None,
    judge_client: LLMClient | None = None,
    confirm: ConfirmCallback | None = None,
) -> SkillEvalReport:
    """Execute three-layer Skill evaluation and save an immutable audit report."""
    target_vault, rel_path, _, raw, asset, body = _locate_skill(binding, skill_ref)
    suite, suite_hash = load_eval_suite(suite_path)
    if suite.skill_id != asset.id:
        raise WorkbenchError(
            f"Suite skill_id '{suite.skill_id}' does not match target skill '{asset.id}'."
        )

    static_checks = _run_static_checks(binding, target_vault, asset, body, suite)
    if not static_checks.source_policy_valid:
        raise VaultAccessError(
            f"Skill '{skill_ref}' failed Vault/Source Scope policy validation."
        )

    executed_at = datetime.now(UTC).isoformat()
    case_results: list[CaseEvalResult] = []
    chosen_provider: str | None = None
    chosen_model: str | None = None
    run_prompt_ver: str | None = None
    run_prompt_hash: str | None = None
    gen_params_hash: str | None = None

    if not static_only:
        settings = load_settings(binding.home)
        chosen_provider, provider_cfg, chosen_model = resolve_provider(
            settings.llm, provider, model_id
        )
        scopes = sorted(
            {ref.source_scope for ref in asset.source_refs} | {target_vault}
        )
        enforce_remote_policy(
            binding,
            chosen_provider,
            provider_cfg,
            chosen_model,
            source_scopes=scopes,
            source_paths=[rel_path],
            purpose=f"skill-test execution ({asset.id})",
            confirm=confirm,
        )
        active_client = (
            client if client is not None else OpenAICompatibleClient(settings.llm)
        )
        run_prompt = load_prompt(binding.home, "skill_eval_run_v1")
        run_prompt_ver = run_prompt.version
        run_prompt_hash = run_prompt.content_hash

        active_judge_client: LLMClient | None = None
        judge_prov_name: str | None = None
        judge_mod_name: str | None = None
        judge_prompt = None
        if run_judge:
            judge_prov_name, judge_cfg, judge_mod_name = resolve_provider(
                settings.llm, judge_provider or chosen_provider, judge_model_id
            )
            enforce_remote_policy(
                binding,
                judge_prov_name,
                judge_cfg,
                judge_mod_name,
                source_scopes=scopes,
                source_paths=[rel_path],
                purpose=f"skill-test LLM judge ({asset.id})",
                confirm=confirm,
            )
            active_judge_client = (
                judge_client
                if judge_client is not None
                else (
                    client
                    if client is not None
                    else OpenAICompatibleClient(settings.llm)
                )
            )
            judge_prompt = load_prompt(binding.home, "skill_eval_judge_v1")

        for case in suite.cases:
            user_prompt = (
                f"<current_task>\n{escape_xml_text(case.prompt)}\n</current_task>\n\n"
                f'<methodology_skills priority="strict_follow" id="{escape_xml_text(asset.id)}">\n'
                f"{escape_xml_text(body)}\n"
                "</methodology_skills>"
            )
            resp = active_client.complete(
                provider=chosen_provider,
                model_id=chosen_model,
                system_prompt=run_prompt.content,
                user_prompt=user_prompt,
                temperature=0.0,
            )
            gen_params_hash = resp.generation_params_hash
            output_lower = resp.content.lower()
            missing_req = [
                item for item in case.must_include if item.lower() not in output_lower
            ]
            forbidden = [
                item for item in case.must_not_include if item.lower() in output_lower
            ]
            auto_passed = (
                bool(resp.content.strip()) and not missing_req and not forbidden
            )

            judge_result: JudgeScore | None = None
            if (
                run_judge
                and active_judge_client is not None
                and judge_prompt is not None
                and judge_prov_name is not None
                and judge_mod_name is not None
            ):
                rubric_json = json.dumps(
                    case.rubric, ensure_ascii=False, sort_keys=True
                )
                judge_user = (
                    f"Case name: {case.name} ({case.type})\n"
                    f"Rubric: {rubric_json}\n"
                    f"<task>{escape_xml_text(case.prompt)}</task>\n"
                    f"<skill>{escape_xml_text(body)}</skill>\n"
                    f"<candidate_output>{escape_xml_text(resp.content)}</candidate_output>"
                )
                j_resp = active_judge_client.complete(
                    provider=judge_prov_name,
                    model_id=judge_mod_name,
                    system_prompt=judge_prompt.content,
                    user_prompt=judge_user,
                    temperature=0.0,
                )
                try:
                    parsed_judge = _JudgePayload.model_validate(
                        parse_json_response(j_resp.content)
                    )
                except ValidationError as exc:
                    raise WorkbenchError(f"Invalid LLM judge output: {exc}") from exc
                judge_result = JudgeScore(
                    provider=j_resp.provider,
                    model_id=j_resp.model_id,
                    prompt_version=judge_prompt.version,
                    prompt_content_hash=judge_prompt.content_hash,
                    scores=parsed_judge.scores,
                    rationale=parsed_judge.rationale,
                )

            case_results.append(
                CaseEvalResult(
                    name=case.name,
                    type=case.type,
                    output=resp.content,
                    missing_required=missing_req,
                    forbidden_found=forbidden,
                    auto_passed=auto_passed,
                    judge=judge_result,
                )
            )

    draft_report = SkillEvalReport(
        skill_id=asset.id,
        skill_vault=target_vault,
        skill_path=rel_path,
        skill_version=asset.version,
        skill_status=asset.status,
        skill_content_hash=digest(raw),
        suite_path=str(suite_path),
        suite_hash=suite_hash,
        executed_at=executed_at,
        static_only=static_only,
        provider=chosen_provider,
        model_id=chosen_model,
        prompt_version=run_prompt_ver,
        prompt_content_hash=run_prompt_hash,
        generation_params_hash=gen_params_hash,
        static_checks=static_checks,
        cases=case_results,
        saved_report_path="pending",
    )
    payload = draft_report.model_dump(mode="json")
    saved_rel = _save_report(binding, asset.id, payload)
    return SkillEvalReport.model_validate({**payload, "saved_report_path": saved_rel})
