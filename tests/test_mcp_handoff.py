"""V1.3 §06: record_handoff / get_work_state over MCP, and client configuration."""

import asyncio
import json
import os
import subprocess
import sys
import tomllib
from datetime import timedelta
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import Implementation
from typer.testing import CliRunner

from cw.cli import app
from cw.config import bind, initialize
from cw.content.indexer import index
from cw.core.tokenizer import estimate_tokens
from cw.mcp_server import create_mcp_server

runner = CliRunner()
TASK = "feat/demo-1"


@pytest.fixture(autouse=True)
def warm_tokenizer():
    estimate_tokens("warm")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("CW_HOME", str(tmp_path / "home"))
    initialize(tmp_path / "home")
    index(bind(tmp_path / "home", "work"))
    return tmp_path / "home"


def declare(path, vault="work"):
    (path / ".cw").mkdir(parents=True, exist_ok=True)
    (path / ".cw/project.yaml").write_text(
        f"format_version: 1\nvault: {vault}\nproject: demo\n", "utf8"
    )
    return path


@pytest.fixture
def repo(tmp_path):
    return declare(tmp_path / "repo")


def call(home, repo, name, args=None, client="claude-code"):
    async def run():
        server = create_mcp_server(bind(home, "work"), repo)
        async with create_connected_server_and_client_session(
            server._mcp_server,
            client_info=Implementation(name=client, version="1"),
        ) as session:
            return await session.call_tool(name, args or {})

    return asyncio.run(run())


def payload(result):
    assert not result.isError, result.content[0].text
    return json.loads(result.content[0].text)


def error(result):
    assert result.isError
    return result.content[0].text


def test_tools_take_no_vault_or_path_and_say_unreviewed(home, repo):
    server = create_mcp_server(bind(home, "work"), repo)
    tools = {t.name: t for t in asyncio.run(server.list_tools())}
    write = set(tools["record_handoff"].inputSchema["properties"])
    assert write == {
        "goal",
        "done",
        "in_progress",
        "proposed_decisions",
        "pitfalls",
        "next_steps",
        "files",
        "open_questions",
        "task",
        "previous_handoff_id",
    }
    assert set(tools["get_work_state"].inputSchema["properties"]) == {"task"}
    for name in ("record_handoff", "get_work_state"):
        assert "unreviewed" in tools[name].description
    assert "get_work_state" in server.instructions


@pytest.mark.parametrize(
    "client, tool",
    [("claude-code", "claude-code"), ("codex-mcp-client", "codex"), ("x", "other")],
)
def test_tool_comes_from_the_handshake(home, repo, client, tool):
    written = payload(
        call(home, repo, "record_handoff", {"goal": "g", "task": TASK}, client)
    )
    state = payload(call(home, repo, "get_work_state", {"task": TASK}))
    assert state["trust_level"] == "unreviewed_work_state"
    assert state["latest_id"] == written["id"]
    assert state["task_key"] == written["task_key"] == f"demo/{TASK}"
    [note] = state["notes"]
    assert note["tool"] == tool and note["goal"] == "g"


def test_redaction_counts_and_conflict_are_reported(home, repo):
    args = {"goal": "g", "task": TASK, "done": ["sk-proj-abcdefgh12345678"]}
    first = payload(call(home, repo, "record_handoff", args))
    assert first["redactions"] == {"model_key": 1}
    message = error(call(home, repo, "record_handoff", args))
    assert "handoff_conflict" in message and first["id"] in message
    second = {**args, "previous_handoff_id": first["id"]}
    payload(call(home, repo, "record_handoff", second))


def test_empty_state_and_damaged_files(home, repo):
    state = payload(call(home, repo, "get_work_state", {"task": TASK}))
    assert state["notes"] == [] and state["latest_id"] is None
    payload(call(home, repo, "record_handoff", {"goal": "g", "task": TASK}))
    [folder] = (home / "state/work").glob("*/*")
    (folder / "junk.md").write_text("broken", "utf8")
    state = payload(call(home, repo, "get_work_state", {"task": TASK}))
    assert len(state["notes"]) == 1 and "junk.md" in state["warnings"][0]


def test_oversized_hand_edit_is_not_returned(home, repo):
    written = payload(
        call(home, repo, "record_handoff", {"goal": "SHORT", "task": TASK})
    )
    [path] = (home / "state/work").glob("*/*/*.md")
    path.write_text(
        path.read_text("utf8").replace("goal: SHORT", "goal: " + "长" * 5000), "utf8"
    )
    state = payload(call(home, repo, "get_work_state", {"task": TASK}))
    assert state["notes"] == [] and state["latest_id"] == written["id"]
    assert "max_tokens_per_note" in state["warnings"][0]


def test_vault_mismatch_refuses_only_project_tools(home, repo):
    declare(repo, "personal")
    for name, args in (
        ("record_handoff", {"goal": "g", "task": TASK}),
        ("get_work_state", {"task": TASK}),
        ("compile_context", {"task_prompt": "p", "task": TASK}),
    ):
        assert "personal" in error(call(home, repo, name, args))
    assert not call(home, repo, "search_assets", {"query": "x"}).isError
    assert not any((home / "state").rglob("*.md"))


def test_missing_declaration_or_task_is_refused(home, repo, tmp_path):
    bare = tmp_path / "bare"
    bare.mkdir()
    assert "project.yaml" in error(call(home, bare, "get_work_state"))
    assert "task" in error(call(home, repo, "get_work_state"))  # not a Git repo


def test_handoff_crosses_two_server_processes(home, repo):
    async def session(client, name, args):
        params = StdioServerParameters(
            command=sys.executable,
            args=[
                "-c",
                "from cw.cli import app; app()",
                "serve-mcp",
                "--vault",
                "work",
            ],
            env=dict(os.environ),
            cwd=str(repo),
        )
        async with (
            stdio_client(params) as (read, write),
            ClientSession(
                read,
                write,
                read_timeout_seconds=timedelta(seconds=60),
                client_info=Implementation(name=client, version="1"),
            ) as connected,
        ):
            await connected.initialize()
            return payload(await connected.call_tool(name, args))

    async def run():
        await session(
            "claude-code",
            "record_handoff",
            {"goal": "交接", "task": TASK, "pitfalls": ["必须使用临时 CW_HOME"]},
        )
        state = await session("codex-mcp-client", "get_work_state", {"task": TASK})
        compiled = await session(
            "codex-mcp-client",
            "compile_context",
            {"task_prompt": "继续完成上次的任务", "task": TASK},
        )
        return state, compiled

    state, compiled = asyncio.run(run())
    assert state["notes"][0]["tool"] == "claude-code"
    text = compiled["rendered_context"]
    assert text.index("必须使用临时 CW_HOME") < text.index("<current_task>")
    assert 'tool="claude-code"' in text


# --- client-config ------------------------------------------------------------------


def snapshot(root: Path) -> list[str]:
    return sorted(str(p) for p in root.rglob("*"))


@pytest.mark.parametrize("client", ["claude-code", "codex"])
def test_client_config_prints_portable_snippet_and_writes_nothing(
    home, tmp_path, monkeypatch, client
):
    monkeypatch.chdir(tmp_path)
    # A distinctive home: real user names such as "work" occur in ordinary text.
    fake_home = tmp_path / "zq-user-7f3a"
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    assert Path.home() == fake_home
    before = snapshot(tmp_path)
    result = runner.invoke(app, ["client-config", client, "--vault", "work"])
    assert result.exit_code == 0, result.output
    assert snapshot(tmp_path) == before
    out = result.stdout
    assert "serve-mcp" in out and "work" in out
    assert "get_work_state" in out and "record_handoff" in out
    for private in (str(tmp_path), str(Path.home()), Path.home().name, sys.executable):
        assert private not in out


def test_client_config_snippets_parse(home):
    claude = runner.invoke(app, ["client-config", "claude-code", "--vault", "work"])
    block = claude.stdout.split("```json\n")[1].split("```")[0]
    assert json.loads(block)["mcpServers"]["cw-work"]["command"] == "cw"
    codex = runner.invoke(app, ["client-config", "codex", "--vault", "personal"])
    block = codex.stdout.split("```toml\n")[1].split("```")[0]
    server = tomllib.loads(block)["mcp_servers"]["cw-personal"]
    assert (
        server["env_vars"] == ["CW_HOME", "TIKTOKEN_CACHE_DIR"]
        and server["command"] == "cw"
    )


@pytest.mark.parametrize(
    "args",
    [
        ["cursor", "--vault", "work"],
        ["codex"],
        ["codex", "--vault", "shared"],
        ["claude-code", "--vault", "work", "--with-hooks"],
    ],
)
def test_client_config_usage_errors(args):
    assert runner.invoke(app, ["client-config", *args]).exit_code == 2


def test_git_never_inherits_the_protocol_stdin(home, repo, monkeypatch):
    # Under `serve-mcp` stdin is the JSON-RPC pipe that the server is blocked
    # reading; a child that inherits it can hang on Windows.
    calls = []

    def fake_run(command, **kwargs):
        calls.append(kwargs.get("stdin"))
        return subprocess.CompletedProcess(command, 1, b"", b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    payload(call(home, repo, "record_handoff", {"goal": "g", "task": TASK}))
    runner.invoke(app, ["doctor", "--vault", "work"])
    assert len(calls) >= 2 and set(calls) == {subprocess.DEVNULL}


def test_personal_server_cannot_see_work_notes(home, repo, tmp_path):
    index(bind(home, "personal"))
    payload(call(home, repo, "record_handoff", {"goal": "WORK_GOAL", "task": TASK}))
    mine = declare(tmp_path / "mine", "personal")

    async def run():
        server = create_mcp_server(bind(home, "personal"), mine)
        async with create_connected_server_and_client_session(
            server._mcp_server
        ) as session:
            return [
                await session.call_tool("get_work_state", {"task": TASK}),
                await session.call_tool(
                    "compile_context", {"task_prompt": "继续", "task": TASK}
                ),
            ]

    state, compiled = map(payload, asyncio.run(run()))
    assert state["notes"] == [] and state["latest_id"] is None
    assert "WORK_GOAL" not in compiled["rendered_context"]


def test_newer_format_note_is_flagged_and_blocks_writes(home, repo):
    args = {"goal": "g", "task": TASK}
    first = payload(call(home, repo, "record_handoff", args))
    state = payload(call(home, repo, "get_work_state", {"task": TASK}))
    assert state["write_blocked"] is False
    [path] = (home / "state/work").glob("*/*/*.md")
    newer = path.with_name("ho-20990101T000000Z-abcd.md")
    newer.write_text("---\nformat_version: 2\n---\n", "utf8")
    state = payload(call(home, repo, "get_work_state", {"task": TASK}))
    assert state["write_blocked"] is True and state["latest_id"] == first["id"]
    assert any("writing is blocked" in w for w in state["warnings"])
    successor = {**args, "previous_handoff_id": first["id"]}
    assert "upgrade cw" in error(call(home, repo, "record_handoff", successor))


@pytest.mark.parametrize(
    "extra",
    [
        {"files": ["/srv/SECRET_VALUE"]},
        {"done": ["SECRET_VALUE" + "x" * 500]},
        {"goal": {"nested": "SECRET_VALUE"}},
        {"done": "SECRET_VALUE"},
    ],
)
def test_write_errors_do_not_echo_input(home, repo, extra):
    args = {"goal": "g", "task": TASK, **extra}
    assert "SECRET_VALUE" not in error(call(home, repo, "record_handoff", args))
    assert not any((home / "state").rglob("*.md"))


@pytest.mark.parametrize("name", ["record_handoff", "get_work_state"])
def test_unknown_arguments_are_refused_not_dropped(home, repo, name):
    args = {"task": TASK, "next_step": ["would be lost"]}
    if name == "record_handoff":
        args["goal"] = "g"
    assert "next_step" in error(call(home, repo, name, args))
    assert not any((home / "state").rglob("*.md"))


def test_lowered_limit_omits_older_note_with_accurate_advice(home, repo):
    args = {"goal": "长" * 200, "task": TASK}
    payload(call(home, repo, "record_handoff", args))
    path = home / "config/settings.yaml"
    path.write_text(
        path.read_text("utf8").replace(
            "max_tokens_per_note: 1000", "max_tokens_per_note: 100"
        ),
        "utf8",
    )
    state = payload(call(home, repo, "get_work_state", {"task": TASK}))
    assert state["notes"] == []
    assert "raise work_state.max_tokens_per_note" in state["warnings"][0]
