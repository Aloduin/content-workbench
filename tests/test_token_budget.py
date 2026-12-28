import pytest
import yaml

from cw.config import bind, initialize, load_settings
from cw.content.indexer import index
from cw.context.compiler import compile_context
from cw.context.schema import CompileRequest
from cw.core.exceptions import TokenBudgetError, VaultAccessError
from cw.core.models import HEADINGS


@pytest.fixture
def home(tmp_path):
    initialize(tmp_path)
    return tmp_path


def _save(home, rel, data, body=""):
    path = home / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    header = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
    path.write_text(
        header if path.suffix == ".yaml" else f"---\n{header}---\n{body}",
        encoding="utf8",
    )
    return path


def _make_skill(home, sid, words_count=20):
    filler = " ".join(f"token{i}" for i in range(words_count))
    body = "\n\n".join(f"## {h}\n{filler}" for h in HEADINGS)
    _save(
        home,
        f"vaults/work/skills/{sid}.md",
        {
            "id": sid,
            "type": "skill",
            "title": sid,
            "version": "1.0.0",
            "status": "verified",
            "priority": "normal",
            "source_course": "course",
            "source_refs": [],
        },
        body,
    )


def _make_bg(home, bid, words_count=20):
    filler = " ".join(f"fact{i}" for i in range(words_count))
    _save(
        home,
        f"vaults/work/backgrounds/{bid}.md",
        {
            "id": bid,
            "type": "background",
            "title": bid,
            "project": "p1",
            "scope": "overview",
            "status": "active",
            "updated_at": "2026-12-16",
            "source_refs": [],
        },
        filler,
    )


def _make_recipe(
    home,
    rid,
    *,
    total=8000,
    l1_max=4500,
    l2_max=1000,
    reserve=(150, 800, 250),
    l1_assets=None,
    l2_sources=None,
):
    _save(
        home,
        f"vaults/work/recipes/{rid}.yaml",
        {
            "id": rid,
            "type": "recipe",
            "name": rid,
            "description": "budget test",
            "status": "active",
            "default_target": "mcp_agent",
            "token_budget": {
                "total": total,
                "l1_max": l1_max,
                "l2_manifest_max": l2_max,
                "l3_digest_max": 2500,
                "reserve": {
                    "security_notice": reserve[0],
                    "current_task": reserve[1],
                    "xml_overhead": reserve[2],
                },
            },
            "l1_assets": l1_assets or {},
            "l2_sources": l2_sources or [],
            "l3_policy": {
                "mode": "off",
                "provider": "local",
                "model_id": "local-model",
                "prompt_version": "v1",
            },
            "output_requirements": ["输出结论"],
        },
    )


def _set_compiler_settings(home, value):
    path = home / "config/settings.yaml"
    data = yaml.safe_load(path.read_text("utf8"))
    data["compiler"] = value
    path.write_text(yaml.safe_dump(data), "utf8")


def test_default_budget_comes_from_settings_and_can_be_overridden(home):
    work = bind(home, "work")
    _make_recipe(home, "rec-own", total=7000)
    index(work)
    _set_compiler_settings(home, {"default_token_budget": 5000})

    def total(**fields):
        request = CompileRequest(task_prompt="预算来源", **fields)
        return compile_context(work, request, save_package=False).debugger.budget_total

    assert total() == 5000
    assert total(recipe_id="rec-own") == 7000
    assert total(token_budget=6000) == 6000
    assert total(recipe_id="rec-own", token_budget=6000) == 6000


def test_init_writes_only_settings_that_are_read(home):
    data = yaml.safe_load((home / "config/settings.yaml").read_text("utf8"))
    assert data["compiler"] == {"default_token_budget": 8000}
    assert "tokenizer" not in data


def test_settings_from_earlier_releases_still_load(home):
    _set_compiler_settings(home, {"version": "1.3.0", "default_token_budget": 4000})
    path = home / "config/settings.yaml"
    data = yaml.safe_load(path.read_text("utf8"))
    data["tokenizer"] = {"default_encoding": "cl100k_base"}
    path.write_text(yaml.safe_dump(data), "utf8")

    assert load_settings(home).compiler.default_token_budget == 4000


@pytest.mark.parametrize(
    "value",
    [
        {"default_token_budget": 0},
        {"default_token_budget": "8000"},
        {"default_token_budget": True},
        {"default_token_budgett": 8000},
    ],
)
def test_unusable_compiler_settings_are_rejected(home, value):
    _set_compiler_settings(home, value)
    with pytest.raises(VaultAccessError):
        load_settings(home)


@pytest.mark.parametrize("value", [None, {"version": 2}, {"version": 1.3}])
def test_sections_that_loaded_before_the_setting_was_read_still_load(home, value):
    _set_compiler_settings(home, value)
    assert load_settings(home).compiler.default_token_budget == 8000


def test_invalid_settings_name_the_field_but_not_the_value(home):
    _set_compiler_settings(home, {"default_token_budget": "do-not-echo"})
    with pytest.raises(VaultAccessError) as caught:
        load_settings(home)
    assert "compiler.default_token_budget" in str(caught.value)
    assert "do-not-echo" not in str(caught.value)


def test_task_prompt_exceeding_total_budget_raises_fixed_error(home):
    work = bind(home, "work")
    _make_recipe(home, "rec-small", total=500, reserve=(150, 200, 100))
    index(work)
    huge_task = " ".join(f"requirement_{i}" for i in range(400))
    with pytest.raises(TokenBudgetError) as exc_info:
        compile_context(
            work, CompileRequest(task_prompt=huge_task, recipe_id="rec-small")
        )
    assert exc_info.value.layer == "FIXED"


def test_required_l1_exceeding_l1_max_never_silently_truncates(home):
    work = bind(home, "work")
    _make_bg(home, "bg-big", words_count=120)
    _make_recipe(
        home,
        "rec-tight-l1",
        total=8000,
        l1_max=50,
        l1_assets={
            "backgrounds": [{"id": "bg-big", "required": True, "priority": "high"}]
        },
    )
    index(work)
    with pytest.raises(TokenBudgetError) as exc_info:
        compile_context(
            work, CompileRequest(task_prompt="短任务", recipe_id="rec-tight-l1")
        )
    assert exc_info.value.layer == "L1"
    assert "work:bg-big" in exc_info.value.related_ids


def test_optional_skill_cannot_crowd_out_required_l2_and_never_splits(home):
    work = bind(home, "work")
    (home / "sources/work/documents/ref.md").write_text(
        "# Sec A\nAlpha\n## Sec B\nBeta\n## Sec C\nGamma\n", "utf8"
    )
    doc_id = index(work, list_docs=True)["sources"][0]["doc_id"]
    _make_bg(home, "bg-req", words_count=30)
    _make_skill(home, "skill-opt-big", words_count=150)

    # First compile with generous total to measure exact required tokens
    _make_recipe(
        home,
        "rec-measure",
        total=8000,
        l1_max=4500,
        l2_max=1000,
        reserve=(150, 200, 100),
        l1_assets={
            "backgrounds": [{"id": "bg-req", "required": True, "priority": "high"}],
            "skills": [{"id": "skill-opt-big", "required": False, "priority": "high"}],
        },
        l2_sources=[{"doc_id": doc_id, "required": True, "priority": "high"}],
    )
    index(work)
    full = compile_context(
        work,
        CompileRequest(task_prompt="测试预算", recipe_id="rec-measure"),
        save_package=False,
    )
    bd = full.debugger.budget_breakdown
    req_l1_plus_l2 = bd["fixed_overhead"] + sum(
        i.token_count or 0 for i in full.debugger.included if i.id in ("bg-req", doc_id)
    )

    # Now set total just enough for fixed + required bg-req + required doc_id, NOT enough for skill-opt-big
    tight_total = req_l1_plus_l2 + 10
    res = compile_context(
        work,
        CompileRequest(
            task_prompt="测试预算", recipe_id="rec-measure", token_budget=tight_total
        ),
        save_package=False,
    )
    included_ids = {i.id for i in res.debugger.included}
    excluded_map = {i.id: i.reason for i in res.debugger.excluded}
    assert "bg-req" in included_ids
    assert doc_id in included_ids
    assert "skill-opt-big" not in included_ids
    assert excluded_map["skill-opt-big"] == "budget_exceeded"
    # Skill must be excluded whole, never partially present
    assert "skill-opt-big" not in res.rendered_context
    assert res.debugger.estimated is True
    assert res.debugger.tokenizer_id == "cl100k_base"
    assert res.debugger.total_tokens <= tight_total


def test_exact_budget_boundary_and_one_token_over(home):
    work = bind(home, "work")
    _make_bg(home, "bg-req", words_count=40)
    _make_recipe(
        home,
        "rec-exact",
        total=8000,
        l1_max=4500,
        l2_max=1000,
        reserve=(0, 0, 0),
        l1_assets={
            "backgrounds": [{"id": "bg-req", "required": True, "priority": "high"}]
        },
    )
    index(work)
    baseline = compile_context(
        work,
        CompileRequest(task_prompt="精确边界测试", recipe_id="rec-exact"),
        save_package=False,
    )
    exact_tokens = baseline.debugger.total_tokens
    # Exact budget boundary succeeds (may need fixed overhead <= total; reserve=0 so F = actual_fixed)
    fixed_plus_l1 = (
        baseline.debugger.budget_breakdown["fixed_overhead"]
        + baseline.debugger.budget_breakdown["l1_tokens"]
    )
    exact_cap = max(exact_tokens, fixed_plus_l1)
    ok = compile_context(
        work,
        CompileRequest(
            task_prompt="精确边界测试", recipe_id="rec-exact", token_budget=exact_cap
        ),
        save_package=False,
    )
    assert ok.debugger.total_tokens <= exact_cap

    # 1 token below minimum required fails with TokenBudgetError
    with pytest.raises(TokenBudgetError):
        compile_context(
            work,
            CompileRequest(
                task_prompt="精确边界测试",
                recipe_id="rec-exact",
                token_budget=exact_tokens - 1,
            ),
            save_package=False,
        )
