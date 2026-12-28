import json
import uuid

import pytest
import yaml
from typer.testing import CliRunner

from cw.cli import app
from cw.config import bind, initialize
from cw.content import skill_eval
from cw.core.exceptions import RemotePolicyError, VaultAccessError
from cw.core.hashing import digest
from cw.core.models import HEADINGS, load_asset
from cw.llm.providers import LLMResponse, canonical_params_hash


class ScriptedClient:
    def __init__(self, outputs: list[str | dict]):
        self._outputs = list(outputs)
        self.calls: list[dict] = []

    def complete(
        self,
        *,
        provider: str,
        model_id: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        self.calls.append({"provider": provider, "model_id": model_id})
        item = self._outputs.pop(0)
        content = (
            json.dumps(item, ensure_ascii=False) if isinstance(item, dict) else item
        )
        return LLMResponse(
            content=content,
            provider=provider,
            model_id=model_id,
            generation_params_hash=canonical_params_hash(
                temperature=temperature, max_tokens=max_tokens
            ),
        )


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("CW_HOME", str(tmp_path))
    initialize(tmp_path)
    return tmp_path


def _write_skill(
    home, owner, skill_id, *, status="draft", version="1.0.0", empty_anti=False
):
    data = {
        "id": skill_id,
        "type": "skill",
        "title": "System Design Methodology",
        "version": version,
        "status": status,
        "priority": "high",
        "source_refs": [],
        "tags": ["architecture"],
    }
    if owner == "shared":
        data["provenance"] = "private_retained"
        data["publication_id"] = str(
            uuid.uuid5(uuid.NAMESPACE_DNS, f"shared:{skill_id}")
        )
    else:
        data["source_course"] = "system-design-course"
    sections = []
    for h in HEADINGS:
        text = "" if (empty_anti and "反模式" in h) else f"{h} 的具体说明"
        sections.append(f"## {h}\n{text}")
    path = home / f"vaults/{owner}/skills/{skill_id}.md"
    header = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
    path.write_text(f"---\n{header}---\n" + "\n\n".join(sections) + "\n", "utf8")
    return path


def _write_suite(
    tmp_path, skill_id="skill-sd", version="1.0.0", include_non_applicable=True
):
    cases = [
        {
            "name": "applicable_case",
            "type": "applicable",
            "prompt": "为单卡 3090 上的医疗 EEG 推理服务设计架构",
            "must_include": ["明确约束", "备选方案", "单点故障"],
            "must_not_include": ["默认引入 Kubernetes 集群"],
            "rubric": {"follows_sop": 5, "explains_tradeoffs": 5},
        },
        {
            "name": "boundary_case",
            "type": "boundary",
            "prompt": "只有 20 个用户的内部工具是否需要微服务化",
            "must_include": ["当前规模", "单体架构"],
            "must_not_include": ["默认采用微服务"],
            "rubric": {"respects_scope": 5},
        },
    ]
    if include_non_applicable:
        cases.append(
            {
                "name": "non_applicable_case",
                "type": "non_applicable",
                "prompt": "将一段会议录音转成逐字稿",
                "must_include": ["不适用"],
                "must_not_include": ["执行系统架构设计流程"],
                "rubric": {"respects_scope": 5},
            }
        )
    suite_path = tmp_path / f"{skill_id}.yaml"
    suite_path.write_text(
        yaml.safe_dump(
            {"skill_id": skill_id, "skill_version": version, "cases": cases},
            allow_unicode=True,
            sort_keys=False,
        ),
        "utf8",
    )
    return suite_path


def test_three_layer_skill_eval_and_report_persistence(home, tmp_path):
    work = bind(home, "work")
    skill_path = _write_skill(home, "work", "skill-sd", status="draft", version="1.0.0")
    before_bytes = skill_path.read_bytes()
    suite_path = _write_suite(tmp_path)

    run_client = ScriptedClient(
        [
            "首先明确约束：单卡 3090。比较两个备选方案并分析单点故障。",
            "评估当前规模仅 20 用户，单体架构完全足够。",
            "该任务属于音频转写，此 Skill 不适用。",
        ]
    )
    judge_client = ScriptedClient(
        [
            {
                "scores": {"follows_sop": 5, "explains_tradeoffs": 5},
                "rationale": "步骤完整",
            },
            {"scores": {"respects_scope": 5}, "rationale": "正确避免过度设计"},
            {"scores": {"respects_scope": 5}, "rationale": "明确拒答不适用场景"},
        ]
    )

    report = skill_eval.evaluate_skill(
        work,
        "skill-sd",
        suite_path,
        run_judge=True,
        client=run_client,
        judge_client=judge_client,
    )
    assert report.static_checks.passed is True
    assert report.skill_status == "draft"
    assert report.skill_content_hash == digest(before_bytes)
    assert len(report.cases) == 3
    assert all(c.auto_passed for c in report.cases)
    assert all(
        c.judge is not None and c.judge.sufficient_for_publish is False
        for c in report.cases
    )
    assert report.human_review.status == "pending"
    assert report.human_review.approved is False

    # Persisted report exists and matches returned data
    saved = home / report.saved_report_path
    assert saved.is_file()
    persisted = json.loads(saved.read_text("utf8"))
    assert persisted["skill_id"] == "skill-sd"
    assert persisted["prompt_version"] == "skill_eval_run_v1"

    # Skill file MUST NOT be modified or auto-published to verified
    assert skill_path.read_bytes() == before_bytes
    reloaded, _ = load_asset(skill_path, skill_path.read_bytes())
    assert reloaded.status == "draft"


def test_skill_eval_detects_failures_and_static_gaps(home, tmp_path):
    work = bind(home, "work")
    _write_skill(
        home, "work", "skill-sd", status="draft", version="1.0.0", empty_anti=True
    )
    suite_path = _write_suite(tmp_path, version="2.0.0", include_non_applicable=False)

    # Static-only runs without LLM and catches empty heading, version mismatch, missing case type
    report = skill_eval.evaluate_skill(work, "skill-sd", suite_path, static_only=True)
    assert report.static_only is True
    assert report.static_checks.passed is False
    assert "反模式 (Anti-patterns)" in report.static_checks.empty_headings
    assert report.static_checks.version_matches_suite is False
    assert report.static_checks.missing_case_types == ["non_applicable"]

    # Auto-check detects missing required & forbidden strings
    _write_skill(home, "work", "skill-sd", status="draft", version="1.0.0")
    suite_full = _write_suite(tmp_path, version="1.0.0")
    bad_client = ScriptedClient(
        [
            "直接默认引入 Kubernetes 集群即可。",
            "默认采用微服务。",
            "开始执行系统架构设计流程。",
        ]
    )
    bad_report = skill_eval.evaluate_skill(
        work, "skill-sd", suite_full, client=bad_client
    )
    assert all(not c.auto_passed for c in bad_report.cases)
    assert "默认引入 Kubernetes 集群" in bad_report.cases[0].forbidden_found
    assert "明确约束" in bad_report.cases[0].missing_required


def test_skill_eval_vault_isolation_and_remote_policy(home, tmp_path):
    work = bind(home, "work")
    _write_skill(home, "personal", "priv-skill", status="verified")
    _write_skill(home, "shared", "pub-skill", status="verified")
    suite_priv = _write_suite(tmp_path, skill_id="priv-skill")
    suite_pub = _write_suite(tmp_path, skill_id="pub-skill")

    # work cannot access personal skill
    with pytest.raises(VaultAccessError):
        skill_eval.evaluate_skill(work, "priv-skill", suite_priv, static_only=True)
    with pytest.raises(VaultAccessError):
        skill_eval.evaluate_skill(
            work, "personal:priv-skill", suite_priv, static_only=True
        )

    # bare ID does NOT fall back to shared
    with pytest.raises(VaultAccessError):
        skill_eval.evaluate_skill(work, "pub-skill", suite_pub, static_only=True)

    # explicit shared:<id> succeeds
    res = skill_eval.evaluate_skill(
        work, "shared:pub-skill", suite_pub, static_only=True
    )
    assert res.skill_vault == "shared"
    assert res.static_checks.passed is True

    # remote provider blocked by default
    with pytest.raises(RemotePolicyError):
        skill_eval.evaluate_skill(
            work, "shared:pub-skill", suite_pub, provider="remote"
        )


def test_cli_skill_test_static_only_and_json(home, tmp_path):
    _write_skill(home, "work", "skill-sd", status="draft", version="1.0.0")
    suite_path = _write_suite(tmp_path)
    runner = CliRunner()

    res_json = runner.invoke(
        app,
        [
            "skill-test",
            "skill-sd",
            "--vault",
            "work",
            "--suite",
            str(suite_path),
            "--static-only",
            "--json",
        ],
    )
    assert res_json.exit_code == 0, res_json.output
    data = json.loads(res_json.output)
    assert data["static_checks"]["passed"] is True
    assert data["human_review"]["approved"] is False

    res_text = runner.invoke(
        app,
        [
            "skill-test",
            "skill-sd",
            "--vault",
            "work",
            "--suite",
            str(suite_path),
            "--static-only",
        ],
    )
    assert res_text.exit_code == 0, res_text.output
    assert "Static: PASS" in res_text.output
    assert "Human review: pending" in res_text.output
