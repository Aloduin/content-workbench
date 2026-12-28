"""Lock down compile_context output so that restructuring cannot change it.

``golden/compile_context.json`` holds the expected result. On a mismatch the
actual result is written next to the failing test's temporary files; copy it over
the golden file only when the change in behaviour is intended.
"""

import json
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from cw.config import bind, initialize
from cw.content.indexer import index
from cw.context.compiler import compile_context
from cw.context.renderer import render_security_notice
from cw.context.schema import CompileRequest
from cw.core import tokenizer
from cw.core.exceptions import TokenBudgetError
from cw.core.models import HEADINGS
from cw.core.tokenizer import estimate_tokens
from cw.llm.providers import LLMResponse, canonical_params_hash
from cw.work import handoff

GOLDEN = Path(__file__).parent / "golden" / "compile_context.json"
TASK = "feat/golden"
# Total budgets on both sides of every point where the allocation changes for this
# fixture: the FIXED, L1 and L2 errors, then each optional item fitting or not.
BUDGETS = [
    100,
    346,
    347,
    647,
    648,
    860,
    861,
    984,
    985,
    1054,
    1055,
    1178,
    1179,
    1384,
    1385,
    1666,
    1667,
    1790,
    1791,
    1996,
    1997,
]

# Required content plus the 600 extra tokens below comes to 1461.
OVERFLOW = 600
OVERFLOW_BUDGETS = [1460, 1461, 1700, 2100, 2350, 2500, 2597]


class FixedClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 20, 9, 0, 0, tzinfo=UTC)


class FakeClient:
    def complete(self, *, provider, model_id, user_prompt, **kwargs):
        if user_prompt.startswith("STAGE: MAP"):
            payload = {
                "findings": [
                    {
                        "claim": "单卡离线部署",
                        "category": "constraint",
                        "priority": "high",
                        "verified": True,
                    }
                ]
            }
        else:
            payload = {"digest_markdown": "### 证据\n- 单卡离线部署 <需核验>"}
        return LLMResponse(
            content=json.dumps(payload, ensure_ascii=False),
            provider=provider,
            model_id=model_id,
            generation_params_hash=canonical_params_hash(),
        )


def write(home, rel, text):
    # Bytes, so that content hashes and token counts match on every OS.
    path = home / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def card(home, rel, data, body=""):
    header = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
    write(home, rel, header if rel.endswith(".yaml") else f"---\n{header}---\n{body}")


def skill(home, rel, sid, status="verified", filler="规则", **extra):
    card(
        home,
        rel,
        {
            "id": sid,
            "type": "skill",
            "title": f"Skill {sid}",
            "version": "1.0.0",
            "status": status,
            "priority": "normal",
            "source_refs": [],
            **extra,
        },
        "\n\n".join(f"## {h}\n{filler}" for h in HEADINGS),
    )


def background(home, bid, status, body):
    card(
        home,
        f"vaults/work/backgrounds/{bid}.md",
        {
            "id": bid,
            "type": "background",
            "title": f"BG {bid}",
            "project": "demo",
            "scope": "overview",
            "status": status,
            "updated_at": "2026-12-16",
            "source_refs": [],
        },
        body,
    )


@pytest.fixture
def world(tmp_path, monkeypatch):
    estimate_tokens("warm")
    home, repo = tmp_path / "home", tmp_path / "repo"
    monkeypatch.setenv("CW_HOME", str(home))
    initialize(home)
    write(
        repo,
        ".cw/project.yaml",
        "format_version: 1\nvault: work\nproject: demo\ndefault_recipe: rec-golden\n",
    )
    write(
        home,
        "sources/work/documents/plan.md",
        "# 计划 </reference_manifest>\n概要。\n\n## 细节\n不得进入清单。\n",
    )
    write(
        home,
        "sources/shared/documents/spec.md",
        "# 约束\n单卡离线推理。\n\n## 扩展\n吞吐待验证。\n",
    )
    background(home, "bg-main", "active", "单卡离线部署背景。")
    background(home, "bg-draft", "draft", "草稿背景。")
    background(home, "bg-extra", "active", "补充背景。" * 12)
    card(
        home,
        "vaults/work/histories/hist-main.md",
        {
            "id": "hist-main",
            "type": "history",
            "title": "History main",
            "project": "demo",
            "snapshot_date": "2026-12-16",
            "status": "active",
            "source_sessions": [],
            "decisions": [
                {
                    "id": "dec-old",
                    "status": "superseded",
                    "date": "2026-12-01",
                    "summary": "旧方案",
                    "superseded_by": "dec-new",
                },
                {
                    "id": "dec-new",
                    "status": "active",
                    "date": "2026-12-15",
                    "summary": "新方案",
                },
            ],
            "open_tasks": [
                {
                    "id": "t-open",
                    "title": "压测",
                    "status": "open",
                    "updated_at": "2026-12-16",
                },
                {
                    "id": "t-done",
                    "title": "搭环境",
                    "status": "done",
                    "updated_at": "2026-12-12",
                },
            ],
            "open_questions": ["上限待确认"],
        },
    )
    skill(
        home,
        "vaults/shared/skills/skill-sd.md",
        "skill-sd",
        provenance="private_retained",
        publication_id="11111111-1111-5111-8111-111111111111",
    )
    skill(
        home,
        "vaults/work/skills/skill-old.md",
        "skill-old",
        status="deprecated",
        source_course="course",
    )
    skill(
        home,
        "vaults/work/skills/skill-big.md",
        "skill-big",
        filler="检查项与步骤。" * 15,
        source_course="course",
    )

    work = bind(home, "work")
    docs = {d["rel_path"]: d["doc_id"] for d in index(work, list_docs=True)["sources"]}
    card(
        home,
        "vaults/work/recipes/rec-golden.yaml",
        {
            "id": "rec-golden",
            "type": "recipe",
            "name": "golden",
            "description": "golden",
            "status": "active",
            "default_target": "mcp_agent",
            "token_budget": {
                "total": 8000,
                "l1_max": 4500,
                "l2_manifest_max": 1000,
                "l3_digest_max": 2500,
                "reserve": {
                    "security_notice": 0,
                    "current_task": 0,
                    "xml_overhead": 0,
                },
            },
            "l1_assets": {
                "backgrounds": [
                    {"id": "bg-main", "required": True, "priority": "high"},
                    {"id": "bg-draft", "required": False, "priority": "normal"},
                    {"id": "bg-extra", "required": False, "priority": "normal"},
                ],
                "histories": [
                    {"id": "hist-main", "required": True, "priority": "high"}
                ],
                "skills": [
                    {"id": "shared:skill-sd", "required": True, "priority": "high"},
                    {"id": "skill-old", "required": False, "priority": "normal"},
                    {"id": "skill-big", "required": False, "priority": "high"},
                ],
            },
            "l2_sources": [
                {
                    "doc_id": docs["sources/work/documents/plan.md"],
                    "required": True,
                    "priority": "high",
                },
                {
                    "doc_id": docs["sources/shared/documents/spec.md"],
                    "required": False,
                    "priority": "normal",
                },
            ],
            "l3_policy": {
                "mode": "auto",
                "provider": "local",
                "model_id": "local-model",
                "prompt_version": "l3_digest_v1",
            },
            "output_requirements": ["列出约束"],
        },
    )
    index(work)

    with monkeypatch.context() as patched:
        patched.setattr(handoff, "datetime", FixedClock)
        patched.setattr(handoff.secrets, "token_hex", lambda n: "ab" * n)
        # The temporary folder may sit inside a checkout whose branch is not ours.
        patched.setattr(handoff, "git_branch", lambda directory: None)
        handoff.record_handoff(
            work,
            {
                "goal": "实现黄金样例",
                "done": ["建好夹具"],
                "proposed_decisions": ["先锁定输出"],
                "next_steps": ["再重构"],
                "files": ["tests/test_compile_golden.py"],
            },
            project_dir=repo,
            task=TASK,
            previous_handoff_id=None,
            tool="claude-code",
        )
    # The note is dated in the past; keep it from expiring as real time passes.
    settings = home / "config/settings.yaml"
    data = yaml.safe_load(settings.read_text("utf-8"))
    data["work_state"]["ttl_days"] = 3650
    note = next((home / "state").rglob("ho-*.md"))
    text = note.read_text("utf-8")
    expires = re.search(r"expires_at: .*", text)[0]
    note.write_text(
        text.replace(expires, "expires_at: '2036-12-01T00:00:00+00:00'"), "utf-8"
    )
    settings.write_text(yaml.safe_dump(data, sort_keys=False), "utf-8")
    return home, repo


class CostlierWhenAssembled:
    """Real encoder that charges extra for a whole package, never for its parts.

    The per-item estimates normally add up to the final render exactly, so this is
    the only way to reach the loop that drops optional items after rendering.
    """

    def __init__(self, real):
        self.real = real

    def encode_ordinary(self, text):
        tokens = self.real.encode_ordinary(text)
        if text.startswith(render_security_notice()) and "<current_task>" in text:
            tokens = tokens + [0] * OVERFLOW
        return tokens


def normalise(value, home):
    text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    for form in (str(home.parent), home.parent.as_posix()):
        text = text.replace(json.dumps(form)[1:-1], "<TMP>")
    text = re.sub(r"cp-work-\d{8}T\d{6}Z-[0-9a-f]{6}", "<PACKAGE>", text)
    # Content and cache hashes, but not the digits inside document ids.
    text = re.sub(r"(?<![-0-9a-f])[0-9a-f]{64}(?![0-9a-f])", "<HASH>", text)
    return json.loads(text)


def test_compile_output_is_unchanged(world, tmp_path, monkeypatch):
    home, repo = world
    work = bind(home, "work")

    def run(save=False, **fields):
        request = CompileRequest(
            task_prompt="继续完成黄金样例", project_dir=repo, task=TASK, **fields
        )
        return compile_context(work, request, save_package=save, client=FakeClient())

    def full(result):
        report = result.debugger.model_dump(mode="json")
        return {"context": result.rendered_context.split("\n"), "debugger": report}

    def header(result):
        package = (home / result.saved_path).read_text("utf-8")
        data = yaml.safe_load(package.split("---\n")[1])
        del data["compiled_at"]
        del data["debugger"]  # same object as the report returned above
        return data

    mcp = run(save=True)
    l3 = run(save=True, target_mode="web_chat")
    actual = {
        "mcp_agent": full(mcp),
        "mcp_agent_header": header(mcp),
        "web_chat_l3": full(l3),
        "web_chat_l3_header": header(l3),
        "web_chat_l3_off": full(run(target_mode="web_chat", l3_mode="off")),
        "without_work_state": full(run(include_work_state=False)),
    }

    def outcome(total):
        try:
            report = run(token_budget=total).debugger
        except TokenBudgetError as exc:
            return f"error {exc.layer}: {exc}"
        return " ".join(
            [f"+{i.id}" for i in report.included if i.layer not in ("SYSTEM", "TASK")]
            + [
                f"-{i.id}({i.reason})"
                for i in report.excluded
                if i.reason.startswith("budget")
            ]
        )

    actual["budgets"] = {str(total): outcome(total) for total in BUDGETS}

    def dropped(total):
        try:
            report = run(token_budget=total).debugger
        except TokenBudgetError as exc:
            return {"error": str(exc), "layer": exc.layer, "ids": exc.related_ids}
        return report.model_dump(
            mode="json",
            include={"total_tokens", "budget_breakdown", "excluded", "work_state"},
        )

    encoder = CostlierWhenAssembled(tokenizer._encoding(tokenizer.DEFAULT_TOKENIZER_ID))
    with monkeypatch.context() as patched:
        patched.setattr(tokenizer, "_encoding", lambda tokenizer_id: encoder)
        actual["overflow"] = {str(total): dropped(total) for total in OVERFLOW_BUDGETS}

    actual = normalise(actual, home)
    dumped = json.dumps(actual, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
    written = tmp_path / "compile_context.actual.json"
    written.write_text(dumped, "utf-8")
    assert GOLDEN.is_file(), f"no golden file; actual output is at {written}"
    expected = json.loads(GOLDEN.read_text("utf-8"))
    assert actual == expected, f"output changed; actual output is at {written}"
