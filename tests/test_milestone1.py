"""V1.3 milestone 1 acceptance: the cross-tool flow, then two levels of recovery.

Step 2 imports by hand with a simulated terminal confirmation (the session end
hook was deferred by the 2026-12-27 addition).
"""

import asyncio
import json
import shutil
import subprocess

import pytest
import yaml
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import Implementation
from typer.testing import CliRunner

from cw.cli import app
from cw.config import bind, initialize, load_settings
from cw.content import review
from cw.content.indexer import document_id, index
from cw.content.manifest import read_doc
from cw.context.compiler import compile_context
from cw.context.schema import CompileRequest
from cw.core.exceptions import VaultAccessError, WorkbenchError
from cw.core.models import HEADINGS
from cw.core.tokenizer import estimate_tokens
from cw.llm.providers import LLMResponse, OpenAICompatibleClient
from cw.mcp_server import create_mcp_server
from cw.work import handoff
from cw.work.from_session import handoff_from_session
from cw.work.promote import promote_handoff
from cw.work.sessions import import_session

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git required")

runner = CliRunner()
FIRST, SECOND = "feat/demo-1", "feat/demo-2"
PITFALL = "测试必须使用临时 CW_HOME"
PROPOSAL = "交接单先于其他可选项纳入预算"
PROMPT = "继续完成上次的任务"
REQUIRED = "sources/work/documents/required.md"
REQUIRED_ID = document_id("work", REQUIRED)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    estimate_tokens("warm")
    monkeypatch.setattr(review, "fault", None)
    monkeypatch.setattr(
        OpenAICompatibleClient,
        "complete",
        lambda *a, **kw: pytest.fail("provider called"),
    )


class Terminal:
    """A person who types every requested confirmation correctly."""

    def __init__(self):
        self.shown, self.prompts = [], []

    def interactive(self):
        return True

    def show(self, text):
        self.shown.append(text)

    def ask(self, prompt, expected):
        self.prompts.append(expected)
        return True


class Model:
    def complete(self, **kwargs):
        return LLMResponse(
            json.dumps({"goal": "从原文整理", "next_steps": ["核对原文"]}),
            kwargs["provider"],
            kwargs["model_id"],
            "sha256:0",
        )


def git(repo, *args):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        + ["-c", "commit.gpgsign=false", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
    )


def put(home, relative, data, body=""):
    path = home / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    header = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
    text = header if path.suffix == ".yaml" else f"---\n{header}---\n{body}"
    path.write_bytes(text.encode())


def seed(home):
    put(
        home,
        "vaults/work/backgrounds/bg-demo.md",
        {
            "id": "bg-demo",
            "type": "background",
            "title": "项目背景",
            "project": "demo",
            "scope": "overview",
            "status": "active",
            "updated_at": "2026-12-16",
        },
        "演示项目背景\n",
    )
    put(
        home,
        "vaults/work/histories/h-old.md",
        {
            "id": "h-old",
            "type": "history",
            "title": "初始快照",
            "project": "demo",
            "snapshot_date": "2026-12-16",
            "status": "active",
            "source_sessions": [],
            "decisions": [
                {
                    "id": "d1",
                    "status": "active",
                    "date": "2026-12-15",
                    "summary": "沿用文件作为事实源",
                }
            ],
            "open_tasks": [
                {
                    "id": "t1",
                    "title": "完成恢复验收",
                    "status": "open",
                    "updated_at": "2026-12-15",
                }
            ],
        },
    )
    put(
        home,
        "vaults/work/skills/sk-test.md",
        {
            "id": "sk-test",
            "type": "skill",
            "title": "先写测试",
            "version": "1.0.0",
            "status": "verified",
            "source_course": "course",
            "source_refs": [],
        },
        "\n".join(f"## {h}\n内容" for h in HEADINGS),
    )
    document = home / REQUIRED
    document.write_bytes("# 必需资料\n\n第一行\n".encode())
    put(
        home,
        "vaults/work/recipes/r-demo.yaml",
        {
            "id": "r-demo",
            "type": "recipe",
            "name": "演示配方",
            "description": "",
            "status": "active",
            "default_target": "mcp_agent",
            "token_budget": {
                "total": 8000,
                "l1_max": 4500,
                "l2_manifest_max": 1000,
                "l3_digest_max": 2500,
                "reserve": {
                    "security_notice": 300,
                    "current_task": 800,
                    "xml_overhead": 250,
                },
            },
            "l1_assets": {
                "backgrounds": [{"id": "bg-demo", "required": True}],
                "histories": [{"id": "h-old", "required": True}],
                "skills": [{"id": "sk-test", "required": True}],
            },
            "l2_sources": [{"doc_id": REQUIRED_ID, "required": True}],
            "l3_policy": {
                "mode": "off",
                "provider": "local",
                "model_id": "m",
                "prompt_version": "v1",
            },
            "output_requirements": [],
        },
    )


def call(home, repo, client, name, args, vault="work"):
    async def run():
        server = create_mcp_server(bind(home, vault), repo)
        info = Implementation(name=client, version="1")
        async with create_connected_server_and_client_session(
            server._mcp_server, client_info=info
        ) as session:
            return await session.call_tool(name, args)

    result = asyncio.run(run())
    assert not result.isError, result.content[0].text
    return json.loads(result.content[0].text)


def claude_log(path, repo):
    rows = [
        {"type": "user", "message": {"role": "user", "content": "实现交接预算"}},
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": PITFALL}],
            },
        },
    ]
    for row in rows:
        row.update(cwd=str(repo), sessionId="s-1", timestamp="2026-12-21T18:00:00Z")
    path.write_text("\n".join(json.dumps(r) for r in rows), "utf-8")
    return path


def compiled(home, repo, **kwargs):
    request = CompileRequest(task_prompt=PROMPT, project_dir=repo, **kwargs)
    return compile_context(bind(home, "work"), request)


def assets(result):
    return {
        (i.layer, i.id): i.content_hash
        for i in result.debugger.included
        if i.layer not in ("TASK", "SYSTEM")
    }


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Steps 1 to 4: record with A, import, continue with B, promote and approve."""
    home, repo = tmp_path / "home", tmp_path / "repo"
    monkeypatch.setenv("CW_HOME", str(home))
    initialize(home)
    seed(home)
    index(bind(home, "work"))
    index(bind(home, "personal"))
    (repo / ".cw").mkdir(parents=True)
    (repo / ".cw/project.yaml").write_text(
        "format_version: 1\nvault: work\nproject: demo\ndefault_recipe: r-demo\n",
        "utf-8",
    )
    git(repo, "init", "-q", "-b", FIRST)
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "init")

    first = call(
        home,
        repo,
        "claude-code",
        "record_handoff",
        {
            "goal": "实现交接预算",
            "pitfalls": [PITFALL],
            "proposed_decisions": [PROPOSAL],
            "next_steps": ["补恢复测试"],
        },
    )
    log = claude_log(tmp_path / "session.jsonl", repo)
    imported = import_session(
        bind(home, "work"), log, "claude-code", repo, None, lambda target: True
    )
    return home, repo, first["id"], imported


def approve(world):
    home, _, note_id, _ = world
    once = promote_handoff(bind(home, "work"), note_id)
    again = promote_handoff(bind(home, "work"), note_id)
    assert once.path == again.path
    assert len(list((home / "vaults/work/histories/drafts").glob("*.md"))) == 1
    draft = yaml.safe_load((home / once.path).read_text("utf-8").split("---\n")[1])
    terminal = Terminal()
    shown = runner.invoke(app, ["review", "show", draft["id"], "--vault", "work"])
    assert shown.exit_code == 0 and PROPOSAL in shown.stdout, shown.output
    review.approve(bind(home, "work"), draft["id"], terminal)
    return draft["id"], terminal


def test_second_tool_continues_without_a_retelling(world, tmp_path):
    home, repo, note_id, imported = world
    package = call(
        home,
        repo,
        "codex-mcp-client",
        "compile_context",
        {"task_prompt": PROMPT},
    )["rendered_context"]
    assert (
        package.index(PITFALL)
        < package.index("<current_task>")
        < package.index("<methodology_skills")
    )
    assert package.rstrip().endswith("</methodology_skills>")
    # The note predates the import, so it must not lead to the transcript.
    state = call(home, repo, "codex-mcp-client", "get_work_state", {})
    assert state["latest_id"] == note_id
    assert imported["doc_id"] not in json.dumps(state) + package
    assert (
        PITFALL
        in read_doc(
            bind(home, "work"), imported["doc_id"], start_line=1, end_line=22
        ).content
    )

    made = handoff_from_session(
        bind(home, "work"),
        imported["doc_id"],
        project_dir=repo,
        task=None,
        client=Model(),
    )
    assert made.session_ref == imported["doc_id"]
    stored = handoff.get_work_state(bind(home, "work"), repo, None)[1].valid[0]
    assert stored.note.id == made.id
    assert stored.note.session_content_hash == imported["content_hash"]
    assert PITFALL in stored.note.pitfalls  # carried over, not left to the model


def test_promoted_decision_reaches_context_only_after_approval(world):
    home, repo, _, _ = world

    def l1():
        return compiled(home, repo, include_work_state=False).rendered_context

    assert PROPOSAL not in l1()
    draft_id, terminal = approve(world)
    assert draft_id in terminal.prompts and "yes" in terminal.prompts
    text = l1()
    assert PROPOSAL in text and "沿用文件作为事实源" in text
    recipe = (home / "vaults/work/recipes/r-demo.yaml").read_text("utf-8")
    assert draft_id in recipe and "h-old" not in recipe
    old = (home / "vaults/work/histories/h-old.md").read_text("utf-8")
    assert "status: archived" in old


def test_other_branch_and_other_vault_do_not_see_the_task(world):
    home, repo, note_id, _ = world
    git(repo, "switch", "-q", "-c", SECOND)
    assert PITFALL not in compiled(home, repo).rendered_context
    assert call(home, repo, "codex-mcp-client", "get_work_state", {})["notes"] == []
    assert PITFALL in compiled(home, repo, task=FIRST).rendered_context

    async def personal():
        server = create_mcp_server(bind(home, "personal"), repo)
        async with create_connected_server_and_client_session(
            server._mcp_server
        ) as session:
            return await session.call_tool("get_work_state", {"task": FIRST})

    refused = asyncio.run(personal())
    assert refused.isError and PITFALL not in refused.content[0].text
    with pytest.raises(WorkbenchError):
        promote_handoff(bind(home, "personal"), note_id)
    git(repo, "switch", "-q", FIRST)
    assert PITFALL in compiled(home, repo).rendered_context


# --- recovery ---------------------------------------------------------------------


def restore(source, target, monkeypatch, *, full):
    """What a new machine receives. The index is rebuilt, never copied."""
    monkeypatch.setenv("CW_HOME", str(target))
    folders = ["config", "vaults/work", "vaults/shared", "state/work"]
    folders += ["sources/work", "sources/shared"] if full else []
    for folder in folders:
        shutil.copytree(source / folder, target / folder, dirs_exist_ok=True)
    if not full:
        (target / REQUIRED).parent.mkdir(parents=True)
        shutil.copy2(source / REQUIRED, target / REQUIRED)
    initialize(target)
    index(bind(target, "work"))
    assert not load_settings(target).llm.allow_remote_llm


def doctor(home):
    result = runner.invoke(
        app, ["doctor", "--vault", "work", "--json", "--home", str(home)]
    )
    findings = json.loads(result.stdout)["findings"]
    return result.exit_code, {f["code"] for f in findings}


@pytest.fixture
def before(world):
    """Approved knowledge plus one note linked to the imported transcript."""
    home, repo, _, imported = world
    approve(world)
    made = handoff_from_session(
        bind(home, "work"),
        imported["doc_id"],
        project_dir=repo,
        task=None,
        client=Model(),
    )
    state = handoff.describe_work_state(bind(home, "work"), repo, None)
    read = read_doc(
        bind(home, "work"), imported["doc_id"], start_line=1, end_line=22
    ).content
    return home, repo, imported, made, state, read, compiled(home, repo)


@pytest.mark.parametrize("full", [False, True], ids=["light", "full"])
def test_recovery(before, tmp_path, monkeypatch, full):
    home, repo, imported, made, state, read, package = before
    restored = tmp_path / "restored"
    restore(home, restored, monkeypatch, full=full)
    binding = bind(restored, "work")

    assert assets(compiled(restored, repo)) == assets(package)
    now = handoff.describe_work_state(binding, repo, None)
    assert now["latest_id"] == state["latest_id"]
    for key in ("goal", "pitfalls", "next_steps", "proposed_decisions"):
        assert now["notes"][0][key] == state["notes"][0][key]

    code, codes = doctor(restored)
    assert code == 0, codes
    assert ("source_unavailable" in codes) is not full
    stored = handoff.get_work_state(binding, repo, None)[1].valid[0].note
    assert stored.session_content_hash == imported["content_hash"]

    if full:
        assert (
            read_doc(binding, imported["doc_id"], start_line=1, end_line=22).content
            == read
        )
        again = handoff_from_session(
            binding,
            imported["doc_id"],
            project_dir=repo,
            task=None,
            client=Model(),
        )
        assert again.session_ref == made.session_ref
    else:
        reasons = compiled(restored, repo).debugger.work_state
        assert "source_unavailable" in json.dumps(reasons)
        with pytest.raises(WorkbenchError):
            read_doc(binding, imported["doc_id"], start_line=1)


def test_light_recovery_does_not_hide_a_missing_required_document(
    before, tmp_path, monkeypatch
):
    home, repo = before[:2]
    restored = tmp_path / "restored"
    restore(home, restored, monkeypatch, full=False)
    (restored / REQUIRED).unlink()
    with pytest.raises(VaultAccessError, match="Recipe document"):
        index(bind(restored, "work"))
    with pytest.raises(WorkbenchError):
        compiled(restored, repo)


def test_revoked_scope_is_refused_not_reported_as_missing(
    before, tmp_path, monkeypatch
):
    home, repo, imported = before[:3]
    restored = tmp_path / "restored"
    restore(home, restored, monkeypatch, full=True)
    path = restored / "config/settings.yaml"
    settings = yaml.safe_load(path.read_text("utf-8"))
    settings["vaults"]["work"]["allowed_source_scopes"] = ["shared"]
    path.write_text(yaml.safe_dump(settings), "utf-8")
    binding = bind(restored, "work")
    for action in (
        lambda: read_doc(binding, imported["doc_id"], start_line=1),
        lambda: compiled(restored, repo),
        lambda: handoff.describe_work_state(binding, repo, None),
    ):
        with pytest.raises(VaultAccessError):
            action()


def test_full_recovery_accepts_crlf_converted_snapshots(before, tmp_path, monkeypatch):
    """A Git checkout with autocrlf rewrites line endings, not content."""
    home, repo, imported, made = before[:4]
    restored = tmp_path / "restored"
    restore(home, restored, monkeypatch, full=True)
    [snapshot] = (restored / "sources/work/conversations").rglob("*.md")
    snapshot.write_bytes(snapshot.read_bytes().replace(b"\n", b"\r\n"))
    binding = bind(restored, "work")
    index(binding)

    code, codes = doctor(restored)
    assert code == 0, codes
    assert "source_unavailable" not in codes
    assert (
        PITFALL
        in read_doc(binding, imported["doc_id"], start_line=1, end_line=22).content
    )
    state = handoff.describe_work_state(binding, repo, None)
    assert state["latest_id"] == made.id
    assert "source_unavailable" not in json.dumps(
        compiled(restored, repo).debugger.work_state
    )
    # Importing the same log again still finds the snapshot and can read it back.
    again = import_session(
        binding, tmp_path / "session.jsonl", "claude-code", repo, None, lambda _: True
    )
    assert again["doc_id"] == imported["doc_id"]
    assert (
        PITFALL in read_doc(binding, again["doc_id"], start_line=1, end_line=22).content
    )
