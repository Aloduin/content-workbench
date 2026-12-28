import json
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from cw.cli import app
from cw.cli.common import TerminalConfirmer
from cw.config import bind, initialize
from cw.content.manifest import read_doc
from cw.core.database import database
from cw.core.exceptions import (
    ProjectError,
    UnsupportedFormatError,
    VaultAccessError,
    WorkbenchError,
)
from cw.core.hashing import digest
from cw.doctor import diagnose
from cw.llm.providers import OpenAICompatibleClient
from cw.work import sessions

SECRET = "sk-synthetic123456"
STAMP = "2026-12-21T18:00:00Z"


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("CW_HOME", str(home))
    initialize(home)
    repo = tmp_path / "repo"
    (repo / ".cw").mkdir(parents=True)
    (repo / ".cw/project.yaml").write_text(
        "format_version: 1\nvault: work\nproject: demo\n"
    )
    monkeypatch.setattr(
        OpenAICompatibleClient,
        "complete",
        lambda *a, **kw: pytest.fail("provider called"),
    )
    return bind(home, "work"), repo, tmp_path / "log.txt"


def run(env, tool="manual", allow=True):
    binding, repo, path = env
    return sessions.import_session(
        binding, path, tool, repo, "fix", lambda target: allow
    )


def snapshots(env):
    return list((env[0].home / "sources").rglob("*.md"))


def log(path, repo, tool="codex"):
    prompt = (
        SECRET
        + "\n/home/alice/key\n-----BEGIN PRIVATE KEY-----\nhidden\n-----END PRIVATE KEY-----"
    )
    if tool == "codex":
        rows = [
            {"type": "session_meta", "payload": {"id": "private-id", "cwd": str(repo)}},
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": prompt}],
                },
            },
            {
                "type": "response_item",
                "payload": {"type": "reasoning", "summary": "hidden"},
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "custom_tool_call",
                    "name": "read",
                    "input": "hidden",
                },
            },
            {
                "type": "response_item",
                "payload": {"type": "custom_tool_call_output", "output": "X" * 2001},
            },
        ]
    else:
        rows = [
            {"type": "user", "message": {"role": "user", "content": prompt}},
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "thinking": "hidden"},
                        {
                            "type": "tool_use",
                            "name": "read",
                            "input": {"arg": "hidden"},
                        },
                    ],
                },
            },
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "content": "X" * 2001}],
                },
            },
        ]
        for r in rows:
            r.update(cwd=str(repo), sessionId="private-id")
    path.write_text(
        "\n".join(json.dumps(dict(timestamp=STAMP, **r)) for r in rows), encoding="utf8"
    )


@pytest.mark.parametrize("tool", ["codex", "claude-code"])
def test_structured(env, tool):
    b, repo, path = env
    log(path, repo, tool)
    with pytest.raises(WorkbenchError, match="TTY"):
        run(env, tool, False)
    assert not snapshots(env)
    result = run(env, tool)
    raw = snapshots(env)[0].read_bytes()
    header = yaml.safe_load(raw.decode().split("---\n")[1])
    assert header["redaction_hits"] == {
        "model_key": 1,
        "private_key": 1,
        "home_path": 1,
    }
    for value in (SECRET, "alice", "hidden", "private-id", "XXXX", str(repo), "\r"):
        assert value.encode() not in raw
    assert SECRET.encode() not in (b.home / "index/context.db").read_bytes()
    assert (
        read_doc(b, result["doc_id"], heading="Turn 1").content_hash
        == result["content_hash"]
    )
    with pytest.raises(WorkbenchError):
        read_doc(bind(b.home, "personal"), result["doc_id"], start_line=1, end_line=2)


def test_rejected(env, monkeypatch):
    b, repo, path = env
    path.write_text(SECRET)
    args = [
        "import-session",
        str(path),
        "--vault",
        "work",
        "--tool",
        "manual",
        "--project-dir",
        str(repo),
        "--task",
        "fix",
    ]
    result = CliRunner().invoke(app, args, input="demo/fix\n")
    assert result.exit_code and "TTY" in result.output and SECRET not in result.output
    for other in (b.home / "settings.yaml", repo):
        with pytest.raises(WorkbenchError):
            run((b, repo, other))
    with pytest.raises(WorkbenchError):
        run((replace(b, scopes=frozenset({"shared"})), repo, path))
    link = repo / "link.txt"
    os.link(path, link)
    with pytest.raises(WorkbenchError):
        run(env)
    link.unlink()
    log(path, repo.parent)
    with pytest.raises(WorkbenchError):
        run(env, "codex")
    log(path, repo)
    path.write_text(path.read_text().replace("private-id", ""))
    with pytest.raises(WorkbenchError):
        run(env, "codex")
    monkeypatch.setattr(sessions, "MAX_BYTES", 2)
    with pytest.raises(WorkbenchError):
        run(env)
    assert not snapshots(env)


def test_retry_append_and_concurrency(env, monkeypatch):
    env[2].write_bytes(b"first\r\n")
    with monkeypatch.context() as m:
        m.setattr(
            sessions, "refresh", lambda *a: (_ for _ in ()).throw(OSError(SECRET))
        )
        with pytest.raises(WorkbenchError, match="pending") as err:
            run(env)
        assert SECRET not in str(err.value)
    (first,) = snapshots(env)
    raw = first.read_bytes()
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(run, [env, env]))
    assert results[0]["doc_id"] == results[1]["doc_id"]
    assert len(snapshots(env)) == 1
    env[2].write_bytes(b"first\nsecond")
    assert run(env)["doc_id"] != results[0]["doc_id"]
    assert len(snapshots(env)) == 2 and first.read_bytes() == raw


def test_short_key_collision_and_tampering(env, monkeypatch):
    original = sessions.key
    monkeypatch.setattr(
        sessions, "key", lambda *args: "sha256:" + "a" * 12 + original(*args)[19:]
    )
    env[2].write_text("one")
    first = run(env)
    env[2].write_text("two")
    second = run(env)
    assert first != second and run(env) == second
    assert sorted(len(p.stem[11:]) for p in snapshots(env)) == [12, 16]
    longer = max(snapshots(env), key=lambda p: len(p.name))
    longer.write_text("tampered")
    with pytest.raises(WorkbenchError):
        run(env)
    assert longer.read_text() == "tampered"


def test_cli_codex_and_bad_schema(env, monkeypatch):
    b, repo, path = env
    log(path, repo)
    args = [
        "import-session",
        str(path),
        "--vault",
        "work",
        "--tool",
        "codex",
        "--project-dir",
        str(repo),
        "--task",
        "fix",
    ]
    good = path.read_text()
    for bad in (
        good.replace("input_text", "unknown"),
        good + "\n" + SECRET,
        good.replace('"type": "message"', '"type": "message", "type": "message"'),
    ):
        path.write_text(bad)
        result = CliRunner().invoke(app, args)
        assert result.exit_code and SECRET not in result.output
        assert not snapshots(env)
    path.write_text(good)
    result = CliRunner().invoke(app, args, input="demo/fix\n")
    assert result.exit_code and "TTY" in result.output and not snapshots(env)
    monkeypatch.setattr(TerminalConfirmer, "interactive", lambda self: True)
    monkeypatch.setattr(TerminalConfirmer, "ask", lambda self, prompt, expected: True)
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    doc = json.loads(result.output)
    assert (
        read_doc(b, doc["doc_id"], start_line=1, end_line=2).content_hash
        == doc["content_hash"]
    )


def test_offline_retry_and_moved_manual(env, monkeypatch, tmp_path):
    path = env[2]
    path.write_text("notes")
    with monkeypatch.context() as m:
        m.setenv("TIKTOKEN_CACHE_DIR", str(tmp_path / "missing"))
        with pytest.raises(WorkbenchError, match="pending"):
            run(env)
    run(env)
    assert len(snapshots(env)) == 1
    other = path.rename(tmp_path / "moved.md")
    run((*env[:2], other))
    assert len(snapshots(env)) == 2


def test_link_rejected(env, monkeypatch):
    b, repo, path = env
    path.write_text("ok")
    link = repo / "linked.txt"
    try:
        link.symlink_to(path)
    except OSError:
        # Windows without CreateSymbolicLink privilege: simulate reparse attributes.
        import stat
        from types import SimpleNamespace

        real = Path.lstat
        monkeypatch.setattr(
            Path,
            "lstat",
            lambda self: (
                SimpleNamespace(st_mode=stat.S_IFLNK) if self == link else real(self)
            ),
        )
    with pytest.raises(WorkbenchError):
        run((b, repo, link))
    assert not snapshots(env)


def test_publish_isolated_from_operation_recovery(env, monkeypatch):
    from cw.core.operations import pending

    b, _, path = env
    path.write_text("hello")
    sync = os.fsync

    def interrupted(fd):
        sync(fd)
        assert not pending(b)
        assert list((b.home / "sources/work/conversations/manual").glob(".*.tmp"))
        raise OSError("interrupted")

    with monkeypatch.context() as m:
        m.setattr(os, "fsync", interrupted)
        with pytest.raises(OSError, match="interrupted"):
            run(env)
    assert not snapshots(env)
    monkeypatch.setattr(os, "link", lambda *a: pytest.fail("hard link"))
    run(env)
    assert snapshots(env)[0].stat().st_nlink == 1


def codex_message(*texts, role="user"):
    return {
        "type": "response_item",
        "timestamp": STAMP,
        "payload": {
            "type": "message",
            "role": role,
            "content": [{"type": "input_text", "text": text} for text in texts],
        },
    }


def append_events(path, *events):
    with path.open("a", encoding="utf8") as stream:
        for event in events:
            stream.write("\n" + json.dumps(event))


@pytest.mark.parametrize("tool", ["codex", "claude-code"])
def test_unclosed_key_does_not_swallow_later_messages(env, tool):
    _, repo, path = env
    log(path, repo, tool)
    path.write_text(path.read_text().replace("-----END PRIVATE KEY-----", ""))
    if tool == "codex":
        reply = codex_message("later reply", role="assistant")
    else:
        reply = {
            "type": "assistant",
            "sessionId": "private-id",
            "timestamp": STAMP,
            "message": {"role": "assistant", "content": "later reply"},
        }
    append_events(path, reply)
    assert run(env, tool)["redaction_hits"]["private_key"] == 1
    raw = snapshots(env)[0].read_text()
    assert "later reply" in raw and "hidden" not in raw


def test_codex_injected_context_is_not_user_text(env):
    _, repo, path = env
    log(path, repo)
    append_events(
        path,
        codex_message(
            "# AGENTS.md instructions for repo\n\n<INSTRUCTIONS>hidden</INSTRUCTIONS>"
        ),
        codex_message(
            "<environment_context>hidden</environment_context>", "real question"
        ),
        codex_message("Explain <environment_context> please"),
    )
    run(env, "codex")
    raw = snapshots(env)[0].read_text()
    assert "hidden" not in raw and "## Turn 4" not in raw
    assert "real question" in raw and "Explain <environment_context>" in raw


def test_codex_configuration_metadata(env):
    _, repo, path = env
    log(path, repo)
    append_events(
        path, {"type": "configuration_update", "payload": {"value": "hidden"}}
    )
    run(env, "codex")
    assert "hidden" not in snapshots(env)[0].read_text()


def test_nested_cwd(env):
    _, repo, path = env
    (repo / ".git").mkdir()
    child = repo / "src"
    child.mkdir()
    log(path, child)
    run(env, "codex")
    (child / ".git").mkdir()
    with pytest.raises(WorkbenchError, match="mismatch"):
        run(env, "codex")


def test_mixed_context_and_question(env):
    _, repo, path = env
    log(path, repo)
    append_events(
        path,
        codex_message("<environment_context>hidden</environment_context>\nkeep me"),
    )
    run(env, "codex")
    raw = snapshots(env)[0].read_text()
    assert "keep me" in raw and "hidden" not in raw


def test_task_secret_rejected_before_confirmation(env):
    b, repo, path = env
    path.write_text("ok")
    with pytest.raises(WorkbenchError, match="sensitive"):
        sessions.import_session(
            b, path, "manual", repo, SECRET, lambda _: pytest.fail("prompt")
        )
    assert not snapshots(env)


def test_unterminated_key_in_manual_file_is_announced_before_confirmation(env):
    b, repo, path = env
    path.write_text("intro\n-----BEGIN PRIVATE KEY----- is a marker\nlater\nlast\n")
    seen = []

    def decline(target):
        assert len(seen) == 1
        return False

    with pytest.raises(WorkbenchError, match="TTY"):
        sessions.import_session(b, path, "manual", repo, "fix", decline, seen.append)
    assert "line 2" in seen[0] and "3 lines" in seen[0] and "later" not in seen[0]
    assert not snapshots(env)
    path.write_text("-----BEGIN PRIVATE KEY-----\nx\n-----END PRIVATE KEY-----\n")
    sessions.import_session(b, path, "manual", repo, "fix", lambda _: True, seen.append)
    assert len(seen) == 1


def test_exclusive_rename(tmp_path):
    target = tmp_path / "existing.md"
    temp = tmp_path / "new.tmp"
    target.write_bytes(b"original")
    temp.write_bytes(b"other")
    with pytest.raises(FileExistsError):
        sessions.rename_exclusive(temp, target)
    assert target.read_bytes() == b"original"


def test_abrupt_exit_before_publication_does_not_block_retry(env):
    import subprocess
    import sys

    from cw.core.operations import pending

    binding, repo, path = env
    path.write_text(SECRET)
    child = """
import os, sys
from pathlib import Path
from cw.work import sessions
from cw.config import bind
home, repo, path = map(Path, sys.argv[1:])
sessions.rename_exclusive = lambda *_: os._exit(17)
sessions.import_session(bind(home, "work"), path, "manual", repo, "fix", lambda _: True)
"""
    process = subprocess.run(
        [sys.executable, "-c", child, binding.home, repo, path],
        stdin=subprocess.DEVNULL,
        timeout=30,
        check=False,
    )
    assert process.returncode == 17
    assert not pending(binding) and not snapshots(env)
    (temp,) = (binding.home / "sources/work/conversations/manual").glob(
        ".session-*.tmp"
    )
    assert SECRET.encode() not in temp.read_bytes()
    run(env)
    assert len(snapshots(env)) == 1
    assert not any(f.code.startswith("session_") for f in diagnose(binding))


def claude_row(kind, content=None, **extra):
    row = {"type": kind, "timestamp": STAMP, "sessionId": "private-id", **extra}
    if content is not None:
        row["message"] = {"role": kind, "content": content}
    return row


@pytest.mark.parametrize(
    "event",
    [
        claude_row("brand_new_turn", payload={"text": "dropped"}),
        claude_row("assistant", {}),
        claude_row("assistant", [{"type": "tool_result", "content": {}}]),
    ],
)
def test_unknown_claude_shapes_are_rejected(env, event):
    _, repo, path = env
    log(path, repo, "claude-code")
    append_events(path, event)
    with pytest.raises(WorkbenchError, match="unsupported"):
        run(env, "claude-code")
    assert not snapshots(env)


def test_known_claude_metadata_and_null_result(env):
    _, repo, path = env
    log(path, repo, "claude-code")
    append_events(
        path,
        claude_row("cost-state"),
        claude_row("summary"),
        claude_row("user", [{"type": "tool_result", "content": None}]),
        claude_row(
            "assistant",
            [
                {"type": "text", "text": "explain first"},
                {"type": "tool_use", "name": "later_tool", "input": {}},
            ],
        ),
    )
    run(env, "claude-code")
    raw = snapshots(env)[0].read_text()
    assert raw.index("explain first") < raw.index("later_tool")


@pytest.mark.parametrize("tool", ["codex", "claude-code"])
def test_output_type_checked_before_length(env, tool):
    _, repo, path = env
    log(path, repo, tool)
    huge = {str(n): n for n in range(2001)}
    if tool == "codex":
        payload = {"type": "function_call_output", "output": huge}
        event = {"type": "response_item", "timestamp": STAMP, "payload": payload}
    else:
        event = claude_row("user", [{"type": "tool_result", "content": huge}])
    append_events(path, event)
    with pytest.raises(WorkbenchError, match="unsupported"):
        run(env, tool)


def test_unterminated_context_tag_is_kept(env):
    _, repo, path = env
    log(path, repo)
    append_events(path, codex_message("<environment_context> is the tag I mean"))
    run(env, "codex")
    assert "the tag I mean" in snapshots(env)[0].read_text()


def test_newer_snapshot_format_asks_for_upgrade(env):
    b, _, path = env
    path.write_text("notes")
    run(env)
    (snapshot,) = snapshots(env)
    data = snapshot.read_bytes()
    snapshot.write_bytes(
        data.replace(b"format_version: 1", b"format_version: 2\nfuture: x")
    )
    with pytest.raises(UnsupportedFormatError, match="upgrade"):
        sessions.validate(b, snapshot)
    assert "format_unsupported" in {f.code for f in diagnose(b)}


def test_tool_folder_replaced_by_file(env):
    b = env[0]
    base = b.home / "sources/work/conversations"
    base.mkdir(parents=True, exist_ok=True)
    (base / "codex").write_text("not a directory")
    (finding,) = [f for f in diagnose(b) if f.code == "session_invalid"]
    assert "conversations/codex" in finding.message


def test_link_during_check_is_an_access_error(env, monkeypatch):
    def linked(path):
        raise ProjectError("link")

    monkeypatch.setattr(sessions, "_plain_stat", linked)
    with pytest.raises(VaultAccessError):
        sessions.inspect_file(env[2], 10)


def test_doctor_names_the_broken_snapshot(env):
    b, _, path = env
    path.write_text("notes")
    run(env)
    (snapshot,) = snapshots(env)
    snapshot.write_text("tampered")
    (finding,) = [f for f in diagnose(b) if f.code == "session_invalid"]
    assert snapshot.name in finding.message and "tampered" not in finding.message


def test_parent_relative_input(env, monkeypatch):
    _, repo, path = env
    path.write_text("notes")
    monkeypatch.chdir(repo)
    run((env[0], repo, Path("../log.txt")))
    assert len(snapshots(env)) == 1


def test_index_uses_the_bytes_that_were_verified(env, monkeypatch):
    """A change right after verification must not reach the index."""
    env[2].write_text("hello\n", "utf8")
    original, seen = sessions.read_checked, []

    def read(path, limit):
        data = original(path, limit)
        if path.parent.name == "manual":
            seen.append(data)
            path.write_bytes(data + b"## injected\n")
        return data

    monkeypatch.setattr(sessions, "read_checked", read)
    result = run(env)
    with database(env[0].home) as db:
        [row] = db.execute(
            "SELECT content_hash FROM documents WHERE doc_id=?", (result["doc_id"],)
        ).fetchall()
    assert row["content_hash"] == digest(seen[0])
    assert result["content_hash"] == digest(seen[0])


@pytest.mark.parametrize("kind", ["function_call_output", "custom_tool_call_output"])
def test_codex_tool_output_blocks_are_kept(env, kind):
    """Codex sends tool output as input_text blocks."""
    env = (env[0], env[1], env[2].with_suffix(".jsonl"))
    log(env[2], env[1])
    blocks = [
        {"type": "input_text", "text": "exit code 0"},
        {"type": "input_text", "text": f"token {SECRET}"},
    ]
    append_events(
        env[2],
        {
            "timestamp": STAMP,
            "type": "response_item",
            "payload": {"type": kind, "output": blocks},
        },
    )
    run(env, "codex")
    text = snapshots(env)[0].read_text("utf8")
    assert "> exit code 0" in text and SECRET not in text
