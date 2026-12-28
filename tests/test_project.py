"""V1.3 §03: repository declaration, logical task and the downgrade matrix (M1.3)."""

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import typer.main
import yaml
from mcp.server.fastmcp.exceptions import ToolError
from typer.testing import CliRunner

from cw.cli import app
from cw.config import bind, initialize
from cw.content.indexer import index
from cw.context.compiler import compile_context
from cw.context.schema import CompileRequest
from cw.core.exceptions import ProjectError
from cw.core.tokenizer import estimate_tokens
from cw.mcp_server import create_mcp_server
from cw.work import project

runner = CliRunner()
needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


@pytest.fixture(autouse=True)
def warm_tokenizer():
    estimate_tokens("warm")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("CW_HOME", str(tmp_path / "home"))
    initialize(tmp_path / "home")
    return tmp_path / "home"


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    return path


def declare(directory: Path, **overrides) -> Path:
    data = {"format_version": 1, "vault": "work", "project": "demo"}
    data.update(overrides)
    data = {k: v for k, v in data.items() if v is not None}
    target = directory / ".cw" / "project.yaml"
    target.parent.mkdir(exist_ok=True)
    target.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf8")
    return target


def git(directory: Path, *args: str) -> None:
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=directory,
        check=True,
        capture_output=True,
    )


def git_repo(directory: Path, branch: str = "feat/demo-1", *, commit: bool = True):
    git(directory, "init", "-q", "-b", branch)
    if commit:
        git(directory, "commit", "-q", "--allow-empty", "-m", "init")


# --- declaration file ---------------------------------------------------------------


def test_valid_declaration(repo):
    declare(repo, default_recipe="recipe-dev")
    found = project.find_declaration_dir(repo)
    assert found == repo.resolve()
    declaration = project.load_declaration(found)
    assert (declaration.vault, declaration.project) == ("work", "demo")
    assert declaration.default_recipe == "recipe-dev"


@pytest.mark.parametrize(
    "overrides",
    [
        {"default_recipe": "work:recipe-dev"},
        {"default_recipe": "personal:recipe-dev"},
        {"default_recipe": "shared:recipe-dev"},
        {"default_recipe": "../recipe"},
        {"vault": "shared"},
        {"vault": None},
        {"project": None},
        {"project": "a/b"},
        {"project": ".."},
        {"project": "bad\x07name"},
        {"project": " demo"},
        {"project": "%2e%2e"},
        {"format_version": None},
        {"format_version": True},
        {"format_version": "1"},
        {"format_version": 0},
        {"format_version": 2},
        {"unknown": 1},
    ],
)
def test_invalid_declarations_are_rejected(repo, overrides):
    declare(repo, **overrides)
    with pytest.raises(ProjectError):
        project.load_declaration(repo)


def test_newer_format_asks_for_upgrade(repo):
    declare(repo, format_version=2)
    with pytest.raises(ProjectError, match="upgrade cw"):
        project.load_declaration(repo)


@pytest.mark.parametrize(
    "content",
    [
        b"- a\n- b\n",
        b"just text",
        b"format_version: 1\nvault: work\nproject: a\nproject: b\n",
        b"\xff\xfe\x00bad",
        b"format_version: 1\nvault: [work\n",
        b"",
    ],
)
def test_malformed_content_is_rejected(repo, content):
    (repo / ".cw").mkdir()
    (repo / ".cw" / "project.yaml").write_bytes(content)
    with pytest.raises(ProjectError):
        project.load_declaration(repo)


def test_size_limit_is_four_kib(repo):
    path = declare(repo)
    base = path.read_text(encoding="utf8")
    path.write_text(
        base + "# " + "x" * (project.MAX_DECLARATION_BYTES - len(base)) + "\n",
        encoding="utf8",
    )
    assert path.stat().st_size > project.MAX_DECLARATION_BYTES
    with pytest.raises(ProjectError, match="exceeds"):
        project.load_declaration(repo)
    path.write_text(base, encoding="utf8")
    project.load_declaration(repo)


def test_directory_in_place_of_file_is_rejected(repo):
    (repo / ".cw" / "project.yaml").mkdir(parents=True)
    with pytest.raises(ProjectError):
        project.load_declaration(repo)


def test_hard_linked_declaration_is_rejected(repo, tmp_path):
    path = declare(repo)
    try:
        os.link(path, tmp_path / "alias.yaml")
    except OSError:
        pytest.skip("hard links unavailable")
    with pytest.raises(ProjectError, match="hard link"):
        project.load_declaration(repo)


def test_symlinked_declaration_is_rejected(repo, tmp_path):
    real = tmp_path / "elsewhere.yaml"
    real.write_text("format_version: 1\nvault: work\nproject: demo\n", encoding="utf8")
    (repo / ".cw").mkdir()
    try:
        (repo / ".cw" / "project.yaml").symlink_to(real)
    except OSError:
        pytest.skip("symlinks need privilege on this platform")
    with pytest.raises(ProjectError, match="link"):
        project.resolve("work", repo)


def test_linked_cw_directory_is_rejected(repo, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    declare(elsewhere)
    try:
        (repo / ".cw").symlink_to(elsewhere / ".cw", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks need privilege on this platform")
    with pytest.raises(ProjectError, match="link"):
        project.resolve("work", repo)


@pytest.mark.skipif(os.name != "nt", reason="directory junctions are Windows-only")
def test_junctioned_cw_directory_is_rejected(repo, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    declare(elsewhere)
    made = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(repo / ".cw"), str(elsewhere / ".cw")],
        capture_output=True,
        check=False,
    )
    assert made.returncode == 0, made.stderr
    with pytest.raises(ProjectError, match="link"):
        project.resolve("work", repo)


# --- lookup -----------------------------------------------------------------------


def test_lookup_walks_up_to_git_root_only(tmp_path):
    outer = tmp_path / "outer"
    root = outer / "repo"
    nested = root / "a" / "b"
    nested.mkdir(parents=True)
    (root / ".git").mkdir()
    declare(root)
    assert project.find_declaration_dir(nested) == root.resolve()
    # A declaration above the Git root belongs to another tree and is ignored.
    declare(outer, project="other")
    assert project.find_declaration_dir(nested) == root.resolve()


def test_lookup_stops_at_git_root_without_declaration(tmp_path):
    outer = tmp_path / "outer"
    root = outer / "repo"
    root.mkdir(parents=True)
    (root / ".git").mkdir()
    declare(outer)
    assert project.find_declaration_dir(root) is None


def test_outside_git_only_the_given_directory_is_checked(tmp_path):
    parent = tmp_path / "plain"
    child = parent / "child"
    child.mkdir(parents=True)
    declare(parent)
    assert project.find_declaration_dir(child) is None
    declare(child)
    assert project.find_declaration_dir(child) == child.resolve()


def test_nearest_declaration_wins(repo):
    (repo / ".git").mkdir()
    sub = repo / "pkg"
    sub.mkdir()
    declare(repo, project="outer")
    declare(sub, project="inner")
    assert project.resolve("work", sub).declaration.project == "inner"


def test_missing_project_dir_is_an_error(tmp_path):
    with pytest.raises(ProjectError):
        project.find_declaration_dir(tmp_path / "nope")


# --- task names and slugs -----------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "",
        " ",
        " lead",
        "trail ",
        "/abs",
        "C:/Users/demo",
        "d:/",
        "a//b",
        "a/",
        ".",
        "..",
        "a/./b",
        "a/../b",
        "a\\b",
        "C:\\x",
        "a\x00b",
        "a\nb",
        "a\tb",
        "a\x7fb",
        "a\u202eb",
        "a\u200bb",
        "%2e%2e/x",
        "a%2Fb",
        "a%5cb",
        "x" * 201,
        7,
    ],
)
def test_invalid_explicit_task_is_an_error(repo, name):
    declare(repo)
    with pytest.raises(ProjectError):
        project.resolve("work", repo, name)


@pytest.mark.parametrize(
    "name", ["feat/CW-12-review", "fix login", "分支/任务", "a.b/c_d", "x" * 200]
)
def test_valid_task_names(repo, name):
    declare(repo)
    context = project.resolve("work", repo, name)
    assert context.task.task_key == f"demo/{name}"
    assert context.task.source == "explicit"
    assert context.diagnostics == ()


def test_slug_is_path_safe_and_collision_resistant():
    values = [
        "feat/CW-12",
        "Feat/CW-12",
        "feat/cw-12",
        "分支/任务",
        "分支/任务2",
        "a b",
    ]
    slugs = [project.slug(v) for v in values]
    assert len(set(slugs)) == len(values)
    for value in slugs:
        assert value.isascii()
        assert not set(value) & set('/\\:*?"<>| %')
        assert not value.startswith(("-", "."))
    assert project.slug("feat/CW-12") == project.slug("feat/CW-12")
    assert project.slug("../../etc").startswith("etc-")
    assert project.slug("con") != "con"


# --- default task from Git ---------------------------------------------------------


@needs_git
def test_default_task_follows_branch_and_explicit_stays_stable(repo):
    git_repo(repo, "feat/demo-1")
    declare(repo)
    first = project.resolve("work", repo)
    assert (first.task.task_key, first.task.source) == ("demo/feat/demo-1", "branch")
    git(repo, "checkout", "-q", "-b", "feat/demo-2")
    second = project.resolve("work", repo)
    assert second.task.task_key == "demo/feat/demo-2"
    assert first.task.task_key != second.task.task_key
    for branch in ("feat/demo-1", "feat/demo-2"):
        git(repo, "checkout", "-q", branch)
        assert (
            project.resolve("work", repo, "release/1.0").task.task_key
            == "demo/release/1.0"
        )


@needs_git
def test_explicit_tasks_on_one_branch_are_distinct(repo):
    git_repo(repo)
    declare(repo)
    keys = {project.resolve("work", repo, t).task.task_key for t in ("a", "b")}
    assert keys == {"demo/a", "demo/b"}


@needs_git
def test_detached_head_has_no_default_but_explicit_works(repo):
    git_repo(repo)
    git(repo, "checkout", "-q", "--detach")
    declare(repo)
    context = project.resolve("work", repo)
    assert context.task.task_key is None
    assert context.diagnostics == (project.NO_TASK_KEY,)
    assert project.resolve("work", repo, "x").task.task_key == "demo/x"


@needs_git
def test_unborn_branch_has_no_default_task(repo):
    git_repo(repo, commit=False)
    declare(repo)
    assert project.resolve("work", repo).diagnostics == (project.NO_TASK_KEY,)


def test_non_git_directory_has_no_default_task(repo):
    declare(repo)
    context = project.resolve("work", repo)
    assert context.diagnostics == (project.NO_TASK_KEY,)
    assert context.declaration.project == "demo"


def test_git_unavailable_falls_back_to_explicit_task(repo, monkeypatch):
    declare(repo)

    def missing(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(project.subprocess, "run", missing)
    assert project.resolve("work", repo).diagnostics == (project.NO_TASK_KEY,)
    assert project.resolve("work", repo, "x").task.task_key == "demo/x"


@needs_git
def test_branch_unusable_as_task_is_not_a_default(repo):
    git_repo(repo, "feat/100%25")
    declare(repo)
    context = project.resolve("work", repo)
    assert context.task.task_key is None
    assert "unusable" in context.task.detail


def test_git_is_called_without_a_shell(repo, monkeypatch):
    declare(repo)
    calls = []

    def record(args, **kwargs):
        calls.append((args, kwargs))
        raise FileNotFoundError

    monkeypatch.setattr(project.subprocess, "run", record)
    project.resolve("work", repo)
    ((args, kwargs),) = calls
    assert args == ["git", "rev-parse", "--abbrev-ref", "HEAD"]
    assert not kwargs.get("shell")
    assert kwargs["timeout"] > 0


# --- the downgrade matrix ----------------------------------------------------------


def test_no_declaration_reports_no_project(repo):
    context = project.resolve("work", repo)
    assert context.declaration is None
    assert context.diagnostics == (project.NO_PROJECT,)
    assert context.default_recipe is None


def test_no_declaration_still_validates_explicit_task(repo):
    with pytest.raises(ProjectError):
        project.resolve("work", repo, "../x")
    with pytest.raises(ProjectError):
        project.resolve("work", repo, "")


def test_empty_explicit_task_never_falls_back_to_branch(repo):
    declare(repo)
    with pytest.raises(ProjectError):
        project.resolve("work", repo, "")


@pytest.mark.parametrize("bound", ["personal", "work"])
def test_vault_mismatch_is_rejected(repo, bound):
    declare(repo, vault="personal" if bound == "work" else "work")
    with pytest.raises(ProjectError, match="is bound to"):
        project.resolve(bound, repo)


# --- compile integration ---------------------------------------------------------------


def asset(home, rel, data, body=""):
    path = home / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    header = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
    path.write_text(
        header if path.suffix == ".yaml" else f"---\n{header}---\n{body}",
        encoding="utf8",
    )


def background(home, bid, text, vault="work"):
    asset(
        home,
        f"vaults/{vault}/backgrounds/{bid}.md",
        {
            "id": bid,
            "type": "background",
            "title": bid,
            "project": "demo",
            "scope": "overview",
            "status": "active",
            "updated_at": "2026-12-16",
        },
        text,
    )


def recipe(home, rid, bg_id):
    asset(
        home,
        f"vaults/work/recipes/{rid}.yaml",
        {
            "id": rid,
            "type": "recipe",
            "name": rid,
            "description": "d",
            "status": "active",
            "default_target": "mcp_agent",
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
            "l1_assets": {"backgrounds": [{"id": bg_id, "required": True}]},
            "l2_sources": [],
            "l3_policy": {
                "mode": "off",
                "provider": "local",
                "model_id": "m",
                "prompt_version": "v1",
            },
            "output_requirements": [],
        },
    )


@pytest.fixture
def workspace(home):
    background(home, "bg-default", "DEFAULT_RECIPE_FACT")
    background(home, "bg-other", "OTHER_RECIPE_FACT")
    recipe(home, "r-default", "bg-default")
    recipe(home, "r-other", "bg-other")
    index(bind(home, "work"))
    return home


def compile_in(home, repo, **fields):
    request = CompileRequest(task_prompt="继续上次的任务", project_dir=repo, **fields)
    return compile_context(bind(home, "work"), request, save_package=False)


def test_default_recipe_applies_when_none_given(workspace, repo):
    declare(repo, default_recipe="r-default")
    result = compile_in(workspace, repo)
    assert "DEFAULT_RECIPE_FACT" in result.rendered_context
    assert result.debugger.project["default_recipe_applied"] is True
    assert result.debugger.project["project"] == "demo"


def test_explicit_recipe_overrides_default(workspace, repo):
    declare(repo, default_recipe="r-default")
    result = compile_in(workspace, repo, recipe_id="r-other")
    assert "OTHER_RECIPE_FACT" in result.rendered_context
    assert "DEFAULT_RECIPE_FACT" not in result.rendered_context
    assert result.debugger.project["default_recipe_applied"] is False


def test_declaration_without_default_recipe_keeps_old_behaviour(workspace, repo):
    declare(repo)
    result = compile_in(workspace, repo)
    assert "DEFAULT_RECIPE_FACT" not in result.rendered_context
    assert result.debugger.project["diagnostics"] == ["no_task_key"]


def test_no_declaration_compiles_unchanged_and_records_no_project(
    workspace, repo, monkeypatch
):
    monkeypatch.chdir(repo)
    result = compile_in(workspace, repo)
    assert result.debugger.project["declared"] is False
    assert result.debugger.project["diagnostics"] == ["no_project"]
    plain = compile_context(
        bind(workspace, "work"),
        CompileRequest(task_prompt="继续上次的任务"),
        save_package=False,
    )
    assert plain.rendered_context == result.rendered_context
    assert plain.debugger.project == result.debugger.project


def test_task_does_not_change_the_package_in_m1_3(workspace, repo):
    declare(repo, default_recipe="r-default")
    one = compile_in(workspace, repo, task="a")
    two = compile_in(workspace, repo, task="b")
    assert one.rendered_context == two.rendered_context
    assert one.debugger.project["task_key"] == "demo/a"
    assert two.debugger.project["task_key"] == "demo/b"


def test_report_contains_no_filesystem_path(workspace, repo):
    declare(repo)
    dumped = json.dumps(compile_in(workspace, repo).debugger.project)
    assert str(repo) not in dumped and "\\" not in dumped


@pytest.mark.parametrize(
    "bad",
    [
        {"vault": "personal"},
        {"default_recipe": "work:r-default"},
        {"project": "a/b"},
        {"format_version": 9},
    ],
)
def test_invalid_declaration_rejects_compile(workspace, repo, bad):
    declare(repo, **bad)
    with pytest.raises(ProjectError):
        compile_in(workspace, repo)
    assert not any((workspace / "packages" / "work").glob("cp-*"))


def test_invalid_task_rejects_compile_even_without_project_dir(workspace):
    with pytest.raises(ProjectError):
        compile_context(
            bind(workspace, "work"),
            CompileRequest(task_prompt="x", task=""),
            save_package=False,
        )


def test_missing_default_recipe_fails_closed(workspace, repo):
    declare(repo, default_recipe="r-absent")
    with pytest.raises(Exception, match="r-absent"):
        compile_in(workspace, repo)


def test_cli_compose_uses_declaration(workspace, repo):
    declare(repo, default_recipe="r-default")
    result = runner.invoke(
        app,
        [
            "compose",
            "--task",
            "继续",
            "--vault",
            "work",
            "--project-dir",
            str(repo),
            "--task-name",
            "feat/x",
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert "DEFAULT_RECIPE_FACT" in payload["rendered_context"]
    assert payload["debugger"]["project"]["task_key"] == "demo/feat/x"


def test_cli_compose_reports_project_line(workspace, repo):
    declare(repo)
    result = runner.invoke(
        app,
        ["compose", "--task", "t", "--vault", "work", "--project-dir", str(repo)],
    )
    assert result.exit_code == 0, result.output
    assert "Project: project=demo" in result.output
    assert "no_task_key" in result.output


def test_cli_compose_rejects_mismatch_and_bad_task(workspace, repo):
    declare(repo, vault="personal")
    base = ["compose", "--task", "t", "--vault", "work", "--project-dir", str(repo)]
    result = runner.invoke(app, base)
    assert result.exit_code == 1
    assert "ProjectError" in result.output
    declare(repo)
    result = runner.invoke(app, [*base, "--task-name", ""])
    assert result.exit_code == 1


def test_cli_compose_without_project_dir_uses_working_directory(
    workspace, repo, monkeypatch
):
    declare(repo, default_recipe="r-default")
    monkeypatch.chdir(repo)
    result = runner.invoke(app, ["compose", "--task", "t", "--vault", "work", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["debugger"]["project"]["project"] == "demo"


# --- MCP ----------------------------------------------------------------------------


def run(coro):
    return asyncio.run(coro)


def payload(res):
    blocks = res[0] if isinstance(res, tuple) else res
    return json.loads(blocks[0].text)


def test_mcp_compile_uses_project_directory(workspace, repo):
    declare(repo, default_recipe="r-default")
    server = create_mcp_server(bind(workspace, "work"), repo)
    result = payload(
        run(
            server.call_tool(
                "compile_context", {"task_prompt": "继续", "task": "feat/x"}
            )
        )
    )
    assert "DEFAULT_RECIPE_FACT" in result["rendered_context"]
    assert result["debugger"]["project"]["task_key"] == "demo/feat/x"


def test_mcp_rereads_declaration_on_every_request(workspace, repo):
    declare(repo, default_recipe="r-default")
    server = create_mcp_server(bind(workspace, "work"), repo)

    def call():
        return run(server.call_tool("compile_context", {"task_prompt": "x"}))

    assert "DEFAULT_RECIPE_FACT" in payload(call())["rendered_context"]
    declare(repo, default_recipe="r-other")
    assert "OTHER_RECIPE_FACT" in payload(call())["rendered_context"]
    declare(repo, vault="personal")
    with pytest.raises(ToolError, match="is bound to"):
        call()


def test_mcp_mismatch_blocks_compile_but_not_search_read_or_draft(workspace, repo):
    declare(repo, vault="personal")
    source = workspace / "sources/work/documents/example.md"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("# Details\nWORK_EXCERPT", encoding="utf8")
    binding = bind(workspace, "work")
    doc_id = index(binding, list_docs=True)["sources"][0]["doc_id"]
    server = create_mcp_server(binding, repo)
    with pytest.raises(ToolError):
        run(server.call_tool("compile_context", {"task_prompt": "x"}))
    blocks = run(server.call_tool("search_assets", {"query": "DEFAULT"}))
    blocks = blocks[0] if isinstance(blocks, tuple) else blocks
    hit = json.loads(blocks[0].text)
    assert hit["id"] == "bg-default" and hit["vault"] == "work"

    excerpt = payload(
        run(server.call_tool("read_doc", {"doc_id": doc_id, "heading": "Details"}))
    )
    assert "WORK_EXCERPT" in excerpt["content"]
    draft = payload(
        run(
            server.call_tool(
                "propose_history_snapshot",
                {
                    "project": "demo",
                    "decisions": [],
                    "open_tasks": [],
                    "summary": "test",
                },
            )
        )
    )
    assert draft["status"] == "draft"
    assert draft["saved_path"].startswith("vaults/work/histories/drafts/")


def test_mcp_task_cannot_choose_another_project_or_vault(workspace, repo):
    declare(repo)
    server = create_mcp_server(bind(workspace, "work"), repo)
    tools = {t.name: t for t in run(server.list_tools())}
    schema = tools["compile_context"].inputSchema["properties"]
    assert "task" in schema
    assert not {"vault", "project", "project_dir", "path"} & set(schema)
    with pytest.raises(ToolError):
        run(server.call_tool("compile_context", {"task_prompt": "x", "task": "../p"}))
    with pytest.raises(ToolError):
        run(server.call_tool("compile_context", {"task_prompt": "x", "task": ""}))


def test_serve_mcp_command_accepts_project_dir():
    # Inspect the parameter definitions: rendered help carries ANSI codes on CI.
    command = typer.main.get_command(app).commands["serve-mcp"]
    options = {opt for param in command.params for opt in param.opts}
    assert "--project-dir" in options
    assert not {"--task", "--path", "--directory"} & options


# --- doctor -------------------------------------------------------------------------


def snapshot(*roots: Path) -> dict[str, str]:
    seen = {}
    for root in roots:
        for path in sorted(root.rglob("*")):
            seen[str(path)] = (
                hashlib.sha256(path.read_bytes()).hexdigest()
                if path.is_file()
                else "dir"
            )
    return seen


def doctor(repo, vault="work"):
    result = runner.invoke(
        app, ["doctor", "--vault", vault, "--project-dir", str(repo), "--json"]
    )
    return result, json.loads(result.stdout)


def codes(body, severity=None):
    return {
        f["code"]
        for f in body["findings"]
        if severity is None or f["severity"] == severity
    }


def test_doctor_valid_declaration(workspace, repo):
    declare(repo, default_recipe="r-default")
    result, body = doctor(repo)
    assert result.exit_code == 0, body
    assert "project_declaration" in codes(body, "info")
    assert not codes(body, "error") | codes(body, "warning")


def test_doctor_without_declaration_is_informational(workspace, repo):
    result, body = doctor(repo)
    assert result.exit_code == 0
    assert "project_declaration" in codes(body, "info")


@pytest.mark.parametrize(
    "overrides, code",
    [
        ({"vault": "personal"}, "project_vault_mismatch"),
        ({"default_recipe": "personal:r"}, "project_declaration_invalid"),
        ({"format_version": 3}, "format_unsupported"),
        ({"a is bound to b": 1}, "project_declaration_invalid"),
        ({"default_recipe": "r-absent"}, "default_recipe_unusable"),
    ],
)
def test_doctor_reports_declaration_errors(workspace, repo, overrides, code):
    declare(repo, **overrides)
    result, body = doctor(repo)
    assert result.exit_code == 1
    assert code in codes(body, "error")


def test_doctor_warns_when_project_has_no_active_assets(workspace, repo):
    declare(repo, project="unknown-project")
    result, body = doctor(repo)
    assert result.exit_code == 0
    assert "project_no_active_assets" in codes(body, "warning")


def test_doctor_with_project_dir_has_no_side_effects(workspace, repo):
    declare(repo, default_recipe="r-default")
    before = snapshot(workspace, repo)
    doctor(repo)
    assert snapshot(workspace, repo) == before


def test_doctor_does_not_read_other_vault(workspace, repo):
    background(workspace, "bg-personal", "PERSONAL_ONLY", vault="personal")
    declare(repo, project="demo")
    _, body = doctor(repo)
    assert "PERSONAL_ONLY" not in json.dumps(body)


@pytest.mark.parametrize("suffix", [".", "sub"])
def test_reject_link_in_project_path(tmp_path, repo, suffix):
    (repo / "sub").mkdir()
    declare(repo)
    alias = tmp_path / "alias"
    if os.name == "nt":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(alias), str(repo)],
            capture_output=True,
            check=True,
        )
    else:
        alias.symlink_to(repo, target_is_directory=True)
    with pytest.raises(ProjectError, match="link"):
        project.resolve("work", alias / suffix, "x")


def test_empty_cw_directory_does_not_shadow(repo, workspace):
    (repo / ".git").mkdir()
    sub = repo / "sub"
    (sub / ".cw").mkdir(parents=True)
    assert project.resolve("work", sub).diagnostics == ("no_project",)
    assert doctor(sub)[0].exit_code == 0
    declare(repo, default_recipe="r-default")
    assert "DEFAULT_RECIPE_FACT" in compile_in(workspace, sub).rendered_context


def test_default_api_directory_and_mcp_binding(workspace, repo, monkeypatch):
    monkeypatch.chdir(repo)
    binding = bind(workspace, "work")
    server = create_mcp_server(binding)
    request = CompileRequest(task_prompt="x", task="feat/x")

    def compile_here():
        return compile_context(binding, request, save_package=False).debugger.project

    assert compile_here()["diagnostics"] == ["no_project"]
    declare(repo)
    assert compile_here()["task_key"] == "demo/feat/x"
    declare(repo, vault="personal")
    with pytest.raises(ProjectError):
        compile_here()
    monkeypatch.chdir(workspace)
    with pytest.raises(ToolError, match="is bound to"):
        run(server.call_tool("compile_context", {"task_prompt": "x"}))


@needs_git
def test_git_environment_cannot_select_other_repository(repo, tmp_path, monkeypatch):
    other = tmp_path / "other"
    other.mkdir()
    git_repo(repo, "local")
    git_repo(other, "other")
    declare(repo)
    for key, path in {
        "GIT_DIR": other / ".git",
        "GIT_WORK_TREE": other,
        "GIT_COMMON_DIR": other / ".git",
        "GIT_INDEX_FILE": other / ".git/index",
    }.items():
        monkeypatch.setenv(key, str(path))
    assert project.resolve("work", repo).task.task_key == "demo/local"
    assert project.resolve("work", repo, "fixed").task.task_key == "demo/fixed"


@pytest.mark.parametrize("is_file", [True, False])
def test_doctor_directory_usage_error(workspace, repo, is_file):
    path = repo / "invalid"
    if is_file:
        path.touch()
    result, body = doctor(path)
    assert result.exit_code == body["exit_code"] == 2
    assert "project_directory_invalid" in codes(body, "error")


def test_declaration_replaced_during_open(repo, monkeypatch):
    path = declare(repo)
    original = os.open

    def swapped(file, *args, **kwargs):
        if Path(file) == path:
            path.rename(path.with_suffix(".old"))
            declare(repo, project="another")
        return original(file, *args, **kwargs)

    monkeypatch.setattr(os, "open", swapped)
    with pytest.raises(ProjectError, match="changed"):
        project.load_declaration(repo)


def test_directory_resolution_loop(repo, monkeypatch):
    def loop(*args, **kwargs):
        raise RuntimeError("Symlink loop")

    monkeypatch.setattr(Path, "resolve", loop)
    with pytest.raises(ProjectError):
        project.find_declaration_dir(repo)


def test_doctor_unreadable_directory_is_incomplete(workspace, repo, monkeypatch):
    original = Path.lstat

    def denied(path):
        if path == repo:
            raise PermissionError
        return original(path)

    monkeypatch.setattr(Path, "lstat", denied)
    result, body = doctor(repo)
    assert result.exit_code == body["exit_code"] == 1
    assert "project_directory_unavailable" in codes(body, "error")


def test_unusable_cw_entry_cannot_shadow_declaration(repo):
    (repo / ".git").mkdir()
    declare(repo)
    sub = repo / "sub"
    sub.mkdir()
    (sub / ".cw").touch()
    with pytest.raises(ProjectError):
        project.resolve("work", sub)


def test_deeply_nested_declaration_is_rejected_not_a_crash(repo):
    target = declare(repo)
    target.write_text("a: " + "[" * 2000 + "]" * 2000, encoding="utf8")
    with pytest.raises(ProjectError):
        project.load_declaration(repo)
