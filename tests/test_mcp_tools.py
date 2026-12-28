import asyncio
import json
import uuid

import pytest
import yaml
from mcp.server.fastmcp.exceptions import ToolError
from typer.testing import CliRunner

from cw.cli import app
from cw.config import bind, initialize
from cw.content.indexer import index
from cw.core.exceptions import VaultAccessError
from cw.core.hashing import digest
from cw.core.models import HEADINGS, load_asset
from cw.core.vault import Binding
from cw.mcp_server import create_mcp_server


def _run(coro):
    return asyncio.run(coro)


def _extract_json(res):
    # mcp.server.fastmcp.FastMCP.call_tool returns (content_blocks, structured_dict) or content_blocks
    if isinstance(res, tuple):
        blocks, structured = res
        if isinstance(structured, dict) and "result" in structured:
            return structured["result"]
        if isinstance(structured, dict):
            return structured
        items = blocks
    elif hasattr(res, "content"):
        items = res.content
    else:
        items = res
    if len(items) == 1:
        return json.loads(items[0].text)
    return [json.loads(item.text) for item in items]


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


def _setup_dual_vault_workspace(home):
    # Same-named, same-keyword docs and assets in both work and personal, plus shared verified skill
    for vault, secret_tag in (
        ("work", "WORK_ONLY_FACT"),
        ("personal", "PERSONAL_ONLY_FACT"),
    ):
        (home / f"sources/{vault}/documents/spec.md").write_text(
            f"# Architecture\n{secret_tag} EEG design overview.\n\n## Details\nUNIQUE_FULL_TEXT_{vault}\n",
            "utf8",
        )
        _save(
            home,
            f"vaults/{vault}/backgrounds/bg-main.md",
            {
                "id": "bg-main",
                "type": "background",
                "title": f"{vault} EEG 背景",
                "project": "med-ai",
                "scope": "overview",
                "status": "active",
                "updated_at": "2026-12-16",
                "source_refs": [],
            },
            f"{secret_tag} 背景说明。",
        )
        _save(
            home,
            f"vaults/{vault}/histories/hist-v1.md",
            {
                "id": "hist-v1",
                "type": "history",
                "title": f"{vault} 阶段快照",
                "project": "med-ai",
                "snapshot_date": "2026-12-16",
                "status": "active",
                "source_sessions": [],
                "decisions": [
                    {
                        "id": "dec-1",
                        "status": "active",
                        "date": "2026-12-15",
                        "summary": f"{secret_tag} 当前决策",
                    }
                ],
                "open_tasks": [],
            },
        )
        _save(
            home,
            f"vaults/{vault}/skills/skill-local.md",
            {
                "id": "skill-local",
                "type": "skill",
                "title": f"{vault} EEG 技能",
                "version": "1.0.0",
                "status": "verified",
                "priority": "high",
                "source_course": f"{vault}-course",
                "source_refs": [],
            },
            "\n\n".join(f"## {h}\n{secret_tag} {h}" for h in HEADINGS),
        )

    _save(
        home,
        "vaults/shared/skills/skill-shared.md",
        {
            "id": "skill-shared",
            "type": "skill",
            "title": "共享 EEG 架构方法",
            "version": "1.0.0",
            "status": "verified",
            "priority": "high",
            "provenance": "private_retained",
            "publication_id": str(
                uuid.uuid5(uuid.NAMESPACE_DNS, "shared:skill-shared")
            ),
            "source_refs": [],
        },
        "\n\n".join(f"## {h}\n共享方法 {h}" for h in HEADINGS),
    )

    work = bind(home, "work")
    personal = bind(home, "personal")
    work_docs = {
        s["rel_path"]: s["doc_id"] for s in index(work, list_docs=True)["sources"]
    }
    personal_docs = {
        s["rel_path"]: s["doc_id"] for s in index(personal, list_docs=True)["sources"]
    }
    return (
        work,
        personal,
        work_docs["sources/work/documents/spec.md"],
        personal_docs["sources/personal/documents/spec.md"],
    )


def test_mcp_tool_schemas_forbid_vault_param_and_state_trust_boundaries(home):
    work = bind(home, "work")
    server = create_mcp_server(work)

    tools = _run(server.list_tools())
    by_name = {t.name: t for t in tools}
    assert set(by_name) == {
        "compile_context",
        "read_doc",
        "search_assets",
        "propose_history_snapshot",
        "get_work_state",
        "record_handoff",
    }

    # No MCP tool may accept an external 'vault' parameter
    for name, tool in by_name.items():
        props = (tool.inputSchema or {}).get("properties", {})
        assert "vault" not in props, f"Tool '{name}' must not accept 'vault' parameter"

    # Descriptions must mark untrusted data & never claim complete defense against prompt injection
    assert "untrusted" in (by_name["read_doc"].description or "").lower()
    assert "not a guarantee" in (by_name["compile_context"].description or "").lower()

    # Reject binding MCP server directly to 'shared'
    with pytest.raises(VaultAccessError):
        create_mcp_server(Binding(home, "shared", frozenset({"shared"}), True))
    runner = CliRunner()
    assert runner.invoke(app, ["serve-mcp", "--vault", "shared"]).exit_code == 1


def test_mcp_bidirectional_vault_isolation_and_l2_read_doc(home):
    work, personal, work_doc_id, personal_doc_id = _setup_dual_vault_workspace(home)
    work_server = create_mcp_server(work)
    personal_server = create_mcp_server(personal)

    async def exercise_work():
        # 1. search_assets sees work + shared only, never personal
        hits = _extract_json(
            await work_server.call_tool("search_assets", {"query": "EEG"})
        )
        vaults = {h["vault"] for h in hits}
        assert "work" in vaults and "shared" in vaults
        assert "personal" not in vaults

        # 2. compile_context uses fixed mcp_agent (L1 + L2 Manifest, no raw full text)
        compiled = _extract_json(
            await work_server.call_tool(
                "compile_context",
                {
                    "task_prompt": "评审 EEG 服务架构",
                    "add_l1_ids": ["bg-main", "hist-v1", "shared:skill-shared"],
                    "add_l2_doc_ids": [work_doc_id],
                },
            )
        )
        ctx = compiled["rendered_context"]
        assert "WORK_ONLY_FACT" in ctx
        assert "PERSONAL_ONLY_FACT" not in ctx
        assert '<reference_manifest trust_level="untrusted_source_index">' in ctx
        assert "UNIQUE_FULL_TEXT_work" not in ctx
        assert ctx.rstrip().endswith("</methodology_skills>")

        # 3. read_doc reads authorized work section on demand
        excerpt = _extract_json(
            await work_server.call_tool(
                "read_doc", {"doc_id": work_doc_id, "heading": "Details"}
            )
        )
        assert excerpt["trust_level"] == "untrusted_source_excerpt"
        assert "UNIQUE_FULL_TEXT_work" in excerpt["content"]

        # 4. Cross-vault read_doc and arbitrary path MUST fail
        with pytest.raises(ToolError, match="authorized|not found"):
            await work_server.call_tool(
                "read_doc", {"doc_id": personal_doc_id, "start_line": 1, "end_line": 2}
            )
        with pytest.raises(ToolError, match="doc_id|path"):
            await work_server.call_tool(
                "read_doc",
                {
                    "doc_id": "sources/personal/documents/spec.md",
                    "start_line": 1,
                    "end_line": 2,
                },
            )
        with pytest.raises(ToolError, match="authorized|not found"):
            await work_server.call_tool(
                "compile_context",
                {"task_prompt": "越权测试", "add_l2_doc_ids": [personal_doc_id]},
            )

    async def exercise_personal():
        hits = _extract_json(
            await personal_server.call_tool("search_assets", {"query": "EEG"})
        )
        vaults = {h["vault"] for h in hits}
        assert "personal" in vaults and "shared" in vaults
        assert "work" not in vaults

        excerpt = _extract_json(
            await personal_server.call_tool(
                "read_doc", {"doc_id": personal_doc_id, "heading": "Details"}
            )
        )
        assert "UNIQUE_FULL_TEXT_personal" in excerpt["content"]

        with pytest.raises(ToolError, match="authorized|not found"):
            await personal_server.call_tool(
                "read_doc", {"doc_id": work_doc_id, "start_line": 1, "end_line": 2}
            )

    _run(exercise_work())
    _run(exercise_personal())


def test_mcp_propose_history_snapshot_draft_only_and_immutable_active(home):
    work, _, _, _ = _setup_dual_vault_workspace(home)
    active_file = home / "vaults/work/histories/hist-v1.md"
    active_hash_before = digest(active_file.read_bytes())
    server = create_mcp_server(work)

    async def exercise_proposals():
        args = {
            "project": "med-ai",
            "decisions": [
                {"id": "dec-2", "status": "active", "summary": "采用本地推理"}
            ],
            "open_tasks": [{"id": "task-1", "title": "压测单卡吞吐", "status": "open"}],
            "summary": "评审后拟议的新历史快照。",
            "previous_snapshot_id": "hist-v1",
            "open_questions": ["是否开启量化"],
        }
        p1 = _extract_json(await server.call_tool("propose_history_snapshot", args))
        p2 = _extract_json(await server.call_tool("propose_history_snapshot", args))
        assert p1["status"] == "draft"
        assert p2["status"] == "draft"
        assert p1["asset_id"] != p2["asset_id"]
        assert p1["saved_path"].startswith("vaults/work/histories/drafts/")
        assert p2["saved_path"].startswith("vaults/work/histories/drafts/")

        # Re-index and confirm proposed draft cannot be loaded into L1 via add_l1_ids
        index(work)
        compiled = _extract_json(
            await server.call_tool(
                "compile_context",
                {"task_prompt": "尝试加载草稿", "add_l1_ids": [p1["asset_id"]]},
            )
        )
        assert "采用本地推理" not in compiled["rendered_context"]
        excl = {i["id"]: i["reason"] for i in compiled["debugger"]["excluded"]}
        assert excl[p1["asset_id"]] == "draft_directory"

        # Cross-scope source_ref inside open_tasks MUST fail closed
        bad_args = {
            **args,
            "open_tasks": [
                {
                    "id": "task-leak",
                    "title": "越权引用",
                    "status": "open",
                    "source_refs": [
                        {
                            "source_scope": "personal",
                            "path": "sources/personal/documents/spec.md",
                            "content_hash": "sha256:" + "a" * 64,
                        }
                    ],
                }
            ],
        }
        with pytest.raises(ToolError, match="Scope|Vault"):
            await server.call_tool("propose_history_snapshot", bad_args)
        return p1

    p1 = _run(exercise_proposals())
    # Existing active snapshot MUST remain byte-for-byte untouched
    assert digest(active_file.read_bytes()) == active_hash_before
    draft_path = home / p1["saved_path"]
    asset, _ = load_asset(draft_path, draft_path.read_bytes())
    assert asset.status == "draft"
    assert asset.previous_snapshot_id == "hist-v1"
