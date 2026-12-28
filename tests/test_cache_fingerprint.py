import json

import pytest
import yaml
from typer.testing import CliRunner

from cw.cli import app
from cw.config import bind, initialize
from cw.content import cache
from cw.content.indexer import index
from cw.content.manifest import PARSER_VERSIONS
from cw.context import compiler, delivery
from cw.context.compiler import compile_context
from cw.context.schema import CompileRequest
from cw.core.database import database
from cw.core.exceptions import (
    RemotePolicyError,
    TokenBudgetError,
    VaultAccessError,
    WorkbenchError,
)
from cw.core.models import HEADINGS, load_asset
from cw.llm.providers import LLMResponse, canonical_params_hash


class FakeL3Client:
    def __init__(self, *, reduce_text: str | None = None):
        self.calls: list[dict] = []
        self._reduce_text = reduce_text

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
        self.calls.append(
            {"provider": provider, "model_id": model_id, "user_prompt": user_prompt}
        )
        if user_prompt.startswith("STAGE: MAP"):
            payload = {
                "findings": [
                    {
                        "claim": "必须满足单卡 3090 离线部署且延迟小于 200ms",
                        "category": "constraint",
                        "priority": "high",
                        "verified": True,
                    },
                    {
                        "claim": "可能支持批量吞吐优化",
                        "category": "uncertain",
                        "priority": "normal",
                        "verified": False,
                    },
                ]
            }
        else:
            md = self._reduce_text or (
                "### 核心约束与证据\n"
                "- 单卡 3090 离线部署且延迟 < 200ms (`sources/shared/documents/spec.md`, lines 1-6)\n"
                "- [待核验] 批量吞吐优化待确认"
            )
            payload = {"digest_markdown": md}
        return LLMResponse(
            content=json.dumps(payload, ensure_ascii=False),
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


def _save(home, rel, data, body=""):
    path = home / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    header = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
    path.write_text(
        header if path.suffix == ".yaml" else f"---\n{header}---\n{body}",
        encoding="utf8",
    )
    return path


def _setup_shared_doc_and_skill(home):
    doc = home / "sources/shared/documents/spec.md"
    doc.write_text(
        "# 架构约束\n单卡 3090 离线推理，延迟 < 200ms。\n\n## 扩展说明\n待验证批量吞吐。\n",
        "utf8",
    )
    for vault in ("work", "personal"):
        _save(
            home,
            f"vaults/{vault}/skills/skill-sd.md",
            {
                "id": "skill-sd",
                "type": "skill",
                "title": "系统设计方法",
                "version": "1.0.0",
                "status": "verified",
                "priority": "high",
                "source_course": "sd-course",
                "source_refs": [],
            },
            "\n\n".join(f"## {h}\n{h} 规则" for h in HEADINGS),
        )
    w_rep = index(bind(home, "work"), list_docs=True)
    index(bind(home, "personal"))
    return doc, w_rep["sources"][0]["doc_id"]


def test_l3_web_chat_cache_isolation_and_invalidation(home, monkeypatch):
    # Exercise both Vaults without inheriting the developer's project declaration.
    monkeypatch.chdir(home)
    doc, doc_id = _setup_shared_doc_and_skill(home)
    work = bind(home, "work")
    personal = bind(home, "personal")
    client = FakeL3Client()

    req = CompileRequest(
        task_prompt="评审医疗 AI 架构方案",
        target_mode="web_chat",
        l3_mode="auto",
        add_l1_ids=["skill-sd"],
        add_l2_doc_ids=[doc_id],
    )

    # 1. work first call -> cache miss (MAP + REDUCE)
    r_work_1 = compile_context(work, req, client=client)
    assert r_work_1.debugger.cache["l3_cache_hit"] is False
    work_key = r_work_1.debugger.cache["l3_cache_key"]
    assert (
        '<task_specific_digest trust_level="untrusted_source_digest">'
        in r_work_1.rendered_context
    )
    assert r_work_1.rendered_context.rstrip().endswith("</methodology_skills>")
    calls_after_w1 = len(client.calls)
    assert calls_after_w1 >= 2

    # 2. work second call -> cache hit (0 additional LLM calls!)
    r_work_2 = compile_context(work, req, client=client)
    assert r_work_2.debugger.cache["l3_cache_hit"] is True
    assert r_work_2.debugger.cache["l3_cache_key"] == work_key
    assert len(client.calls) == calls_after_w1

    # 3. personal same shared doc & task -> own cache miss first, then hit (isolated!)
    r_pers_1 = compile_context(personal, req, client=client)
    assert r_pers_1.debugger.cache["l3_cache_hit"] is False
    pers_key = r_pers_1.debugger.cache["l3_cache_key"]
    assert pers_key != work_key
    r_pers_2 = compile_context(personal, req, client=client)
    assert r_pers_2.debugger.cache["l3_cache_hit"] is True

    # 4. Cross-vault promote denied with uniform anti-oracle message
    with pytest.raises(WorkbenchError, match="^缓存不可用$"):
        cache.promote_l3_digest(work, pers_key, asset_id="bg-stolen", project="p")
    with pytest.raises(WorkbenchError, match="^缓存不可用$"):
        cache.promote_l3_digest(work, "0" * 64, asset_id="bg-missing", project="p")

    # 5. Editing Prompt file content without renaming version string invalidates cache
    tpl = home / "templates/l3_digest_v1.md"
    tpl.write_text(tpl.read_text("utf8") + "\nAdditional prompt rule.\n", "utf8")
    r_prompt_edit = compile_context(work, req, client=client)
    assert r_prompt_edit.debugger.cache["l3_cache_hit"] is False

    # 6. Changing parser version invalidates cache
    monkeypatch.setitem(PARSER_VERSIONS, "markdown", "1.1.0")
    r_parser = compile_context(work, req, client=client)
    assert r_parser.debugger.cache["l3_cache_hit"] is False
    monkeypatch.undo()

    # 7. Changing compiler version or token_budget (effective l3 budget) invalidates cache
    monkeypatch.setattr(compiler, "COMPILER_VERSION", "9.9.9")
    r_comp = compile_context(work, req, client=client)
    assert r_comp.debugger.cache["l3_cache_hit"] is False
    monkeypatch.undo()

    r_budget = compile_context(
        work,
        req.model_copy(update={"token_budget": 3000}),
        client=client,
    )
    assert r_budget.debugger.cache["l3_cache_hit"] is False

    # 8. Modifying 1 byte of source doc invalidates cache
    doc.write_text(doc.read_text("utf8") + " ", "utf8")
    index(work)
    r_src_edit = compile_context(work, req, client=client)
    assert r_src_edit.debugger.cache["l3_cache_hit"] is False


def test_promote_workflow_scope_revocation_and_stale_rejection(home):
    doc, doc_id = _setup_shared_doc_and_skill(home)
    work = bind(home, "work")
    client = FakeL3Client()
    req = CompileRequest(
        task_prompt="提取架构约束",
        target_mode="web_chat",
        l3_mode="auto",
        add_l2_doc_ids=[doc_id],
    )
    compiled = compile_context(work, req, client=client)
    cache_key = compiled.debugger.cache["l3_cache_key"]

    # Promote via CLI creates status: draft Background with promoted_from_cache_key & source_refs
    runner = CliRunner()
    cli_res = runner.invoke(
        app,
        [
            "promote",
            cache_key,
            "--vault",
            "work",
            "--as",
            "bg-from-l3",
            "--project",
            "med-ai",
            "--scope",
            "constraints",
            "--json",
        ],
    )
    assert cli_res.exit_code == 0, cli_res.output
    pdata = json.loads(cli_res.output)
    assert pdata["status"] == "draft"
    assert pdata["promoted_from_cache_key"] == cache_key

    bg_path = home / pdata["saved_path"]
    asset, _ = load_asset(bg_path, bg_path.read_bytes())
    assert asset.status == "draft"
    assert asset.promoted_from_cache_key == cache_key
    assert len(asset.source_refs) >= 1
    assert asset.source_refs[0].source_scope == "shared"
    assert asset.source_refs[0].locator is not None

    # Even after cache is cleared, draft remains auditable and indexable
    with database(home) as db:
        db.execute("DELETE FROM l3_digest_cache")
    assert index(work)["assets"] >= 2

    # Re-populate cache, then modify source doc -> promote MUST reject stale source
    compiled2 = compile_context(work, req, client=client)
    key2 = compiled2.debugger.cache["l3_cache_key"]
    doc.write_text(doc.read_text("utf8") + "\n新增一行。\n", "utf8")
    with pytest.raises(WorkbenchError, match="过期或缺失"):
        cache.promote_l3_digest(work, key2, asset_id="bg-stale", project="med-ai")

    # Re-index & re-cache, then revoke shared scope -> promote MUST raise VaultAccessError
    index(work)
    compiled3 = compile_context(work, req, client=client)
    key3 = compiled3.debugger.cache["l3_cache_key"]
    cfg_path = home / "config/settings.yaml"
    cfg = yaml.safe_load(cfg_path.read_text("utf8"))
    cfg["vaults"]["work"]["allowed_source_scopes"] = ["work"]
    cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False), "utf8")
    work_revoked = bind(home, "work")
    with pytest.raises(VaultAccessError):
        cache.promote_l3_digest(
            work_revoked, key3, asset_id="bg-revoked", project="med-ai"
        )


def test_l3_remote_policy_compression_and_clipboard_fallback(home, monkeypatch):
    _, doc_id = _setup_shared_doc_and_skill(home)
    work = bind(home, "work")

    # Recipe using remote L3 provider MUST fail closed when allow_remote_llm=False
    _save(
        home,
        "vaults/work/recipes/rec-remote.yaml",
        {
            "id": "rec-remote",
            "type": "recipe",
            "name": "远程 L3 配方",
            "description": "测试远程策略",
            "status": "active",
            "default_target": "web_chat",
            "token_budget": {
                "total": 8000,
                "l1_max": 4500,
                "l2_manifest_max": 1000,
                "l3_digest_max": 2500,
                "reserve": {
                    "security_notice": 150,
                    "current_task": 800,
                    "xml_overhead": 250,
                },
            },
            "l1_assets": {},
            "l2_sources": [{"doc_id": doc_id, "required": True, "priority": "high"}],
            "l3_policy": {
                "mode": "auto",
                "provider": "remote",
                "model_id": "remote-model",
                "prompt_version": "l3_digest_v1",
            },
            "output_requirements": ["总结要点"],
        },
    )
    index(work)
    with pytest.raises(RemotePolicyError):
        compile_context(
            work,
            CompileRequest(task_prompt="测试远程拦截", recipe_id="rec-remote"),
            client=FakeL3Client(),
        )

    # Oversized LLM reduce output triggers priority compression preserving citations;
    # impossibly tight budget raises TokenBudgetError(layer='L3')
    bloated_client = FakeL3Client(reduce_text=" ".join(f"word{i}" for i in range(600)))
    compressed = compile_context(
        work,
        CompileRequest(
            task_prompt="测试压缩",
            target_mode="web_chat",
            l3_mode="auto",
            add_l2_doc_ids=[doc_id],
            token_budget=1500,
        ),
        client=bloated_client,
    )
    assert "sources/shared/documents/spec.md" in compressed.rendered_context
    assert compressed.debugger.total_tokens <= 1500

    fixed_overhead = compressed.debugger.budget_breakdown["fixed_overhead"]
    with pytest.raises(TokenBudgetError) as exc_info:
        compile_context(
            work,
            CompileRequest(
                task_prompt="测试超限",
                target_mode="web_chat",
                l3_mode="auto",
                add_l2_doc_ids=[doc_id],
                token_budget=fixed_overhead + 5,
            ),
            client=bloated_client,
        )
    assert exc_info.value.layer == "L3"

    # CLI --copy failure preserves saved package and does NOT claim copy succeeded
    monkeypatch.setattr(
        delivery,
        "copy_to_clipboard",
        lambda text: (False, "PyperclipException: headless display unavailable"),
    )
    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "compose",
            "--vault",
            "work",
            "--task",
            "测试剪贴板失败",
            "--target",
            "web_chat",
            "--l3-mode",
            "off",
            "--copy",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    # JSON output goes to stdout; failure notice goes to stderr (mixed in CliRunner output by default)
    assert "Clipboard copy failed" in res.output
    assert (home / "packages/work").is_dir()
    assert any((home / "packages/work").glob("cp-work-*.md"))
