import hashlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import tempfile
from pathlib import Path

import pytest
import tiktoken.registry
import yaml
from typer.testing import CliRunner

from cw.cli import app
from cw.config import bind, initialize
from cw.content.indexer import index
from cw.core.models import HEADINGS
from cw.core.tokenizer import estimate_tokens

runner = CliRunner()


@pytest.fixture(autouse=True)
def warm_tokenizer():
    estimate_tokens("warm")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("CW_HOME", str(tmp_path))
    initialize(tmp_path)
    return tmp_path


def write(home, rel, data, body=""):
    path = home / rel
    header = yaml.safe_dump(data, allow_unicode=True)
    path.write_text(
        header if path.suffix == ".yaml" else f"---\n{header}---\n{body}",
        encoding="utf8",
    )
    return path


def history(key, status="active", project="demo"):
    return {
        "id": key,
        "type": "history",
        "title": "快照",
        "project": project,
        "snapshot_date": "2026-12-16",
        "status": status,
        "source_sessions": [],
        "decisions": [],
        "open_tasks": [],
    }


def skill(key="sk-1", **extra):
    return {
        "id": key,
        "type": "skill",
        "title": "技能",
        "version": "1.0.0",
        "status": "verified",
        "source_course": "unknown",
        "source_refs": [],
        **extra,
    }


def recipe(doc_id="doc-missing", skill_id="sk-1", **l1):
    return {
        "id": "r1",
        "type": "recipe",
        "name": "配方",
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
        "l1_assets": {"skills": [{"id": skill_id, "required": True}], **l1},
        "l2_sources": [{"doc_id": doc_id, "required": True}] if doc_id else [],
        "l3_policy": {
            "mode": "off",
            "provider": "local",
            "model_id": "m",
            "prompt_version": "v1",
        },
        "output_requirements": [],
    }


SKILL_BODY = "\n".join(f"## {h}\n内容" for h in HEADINGS)


def doctor(vault="work", *extra):
    result = runner.invoke(app, ["doctor", "--vault", vault, "--json", *extra])
    return result, (json.loads(result.stdout) if result.stdout.strip() else None)


def codes(payload, severity=None):
    return {
        f["code"]
        for f in payload["findings"]
        if severity is None or f["severity"] == severity
    }


def snapshot(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): (
            hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "dir"
        )
        for path in sorted(root.rglob("*"))
    }


def test_clean_indexed_workspace_passes(home):
    write(home, "vaults/work/skills/s.md", skill(), SKILL_BODY)
    index(bind(home, "work"))
    result, payload = doctor()
    assert result.exit_code == 0
    assert payload["exit_code"] == 0
    assert not codes(payload, "error")
    assert "format_versions" in codes(payload)


def test_two_active_histories_exit_one(home):
    write(home, "vaults/work/histories/a.md", history("h-a"))
    write(home, "vaults/work/histories/b.md", history("h-b"))
    index(bind(home, "work"))
    result, payload = doctor()
    assert result.exit_code == 1
    assert "multiple_active_history" in codes(payload, "error")


def test_missing_index_exit_one_and_is_not_created(home):
    (home / "index/context.db").unlink()
    result, payload = doctor()
    assert result.exit_code == 1
    assert "index_missing" in codes(payload, "error")
    assert not (home / "index/context.db").exists()


def test_checkpointed_wal_does_not_create_sidecars(home):
    db = sqlite3.connect(home / "index/context.db")
    try:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    finally:
        db.close()
    before = snapshot(home)
    result, payload = doctor()
    assert snapshot(home) == before
    assert result.exit_code == 0, payload


def test_pending_wal_cannot_be_ignored(home):
    db = sqlite3.connect(home / "index/context.db")
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA user_version=999")
        db.commit()
        assert (home / "index/context.db-wal").stat().st_size > 0
        before = snapshot(home)
        result, payload = doctor()
        assert snapshot(home) == before
        assert result.exit_code == 1
        assert "index_unreadable" in codes(payload, "error")
    finally:
        db.close()


@pytest.mark.parametrize("condition", ["missing", "corrupt", "disabled"])
def test_warm_encoding_never_masks_unavailable_disk_cache(home, monkeypatch, condition):
    assert "cl100k_base" in tiktoken.registry.ENCODINGS
    cache = home / "cache"
    cache.mkdir()
    if condition == "corrupt":
        name = hashlib.sha1(
            b"https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken"
        ).hexdigest()
        (cache / name).write_bytes(b"invalid")
    monkeypatch.setenv(
        "TIKTOKEN_CACHE_DIR", "" if condition == "disabled" else str(cache)
    )
    before = snapshot(home)
    result, payload = doctor()
    assert snapshot(home) == before
    assert result.exit_code == 1
    assert "tokenizer_unavailable" in codes(payload, "error")


def test_missing_vocabulary_exit_one(home, monkeypatch, tmp_path_factory):
    empty = tmp_path_factory.mktemp("empty-cache")
    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(empty))
    monkeypatch.setattr(tiktoken.registry, "ENCODINGS", {})
    index(bind(home, "work"))
    result, payload = doctor()
    assert result.exit_code == 1
    assert "tokenizer_unavailable" in codes(payload, "error")
    assert list(empty.iterdir()) == []


def test_vocabulary_loads_from_local_cache_without_writes(
    home, monkeypatch, tmp_path_factory
):
    real = os.environ.get("TIKTOKEN_CACHE_DIR") or os.path.join(
        tempfile.gettempdir(), "data-gym-cache"
    )
    cache = tmp_path_factory.mktemp("copy") / "cache"
    shutil.copytree(real, cache)
    before = snapshot(cache)
    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(cache))
    monkeypatch.setattr(tiktoken.registry, "ENCODINGS", {})
    index(bind(home, "work"))
    result, payload = doctor()
    assert "tokenizer_unavailable" not in codes(payload)
    assert result.exit_code == 0
    assert snapshot(cache) == before


def test_doctor_is_read_only_and_offline(home, monkeypatch):
    write(home, "vaults/work/skills/s.md", skill(), SKILL_BODY)
    write(home, "sources/work/documents/a.md", {"x": 1})
    index(bind(home, "work"))

    def no_network(*args, **kwargs):
        raise AssertionError("doctor must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    before = snapshot(home)
    result, _ = doctor()
    assert result.exit_code == 0
    assert snapshot(home) == before


def test_doctor_does_not_modify_a_broken_workspace(home):
    write(home, "vaults/work/histories/a.md", history("h-a"))
    write(home, "vaults/work/histories/b.md", history("h-b"))
    (home / "vaults/work/backgrounds/bad.md").write_text("no frontmatter", "utf8")
    before = snapshot(home)
    result, payload = doctor()
    assert result.exit_code == 1
    assert {"asset_invalid", "multiple_active_history"} <= codes(payload, "error")
    assert snapshot(home) == before


def test_newer_format_is_reported_as_upgrade_needed(home):
    write(home, "vaults/work/skills/s.md", skill(format_version=2), SKILL_BODY)
    result, payload = doctor()
    assert result.exit_code == 1
    message = next(
        f["message"] for f in payload["findings"] if f["code"] == "format_unsupported"
    )
    assert "upgrade cw" in message


def test_duplicate_ids_and_invalid_files_are_reported(home):
    write(home, "vaults/work/skills/a.md", skill(), SKILL_BODY)
    write(home, "vaults/work/skills/b.md", skill(), SKILL_BODY)
    result, payload = doctor()
    assert result.exit_code == 1
    assert "duplicate_id" in codes(payload, "error")


def test_recipe_missing_required_source_and_asset(home):
    write(
        home, "vaults/work/recipes/r.yaml", recipe(doc_id="doc-gone", skill_id="sk-x")
    )
    result, payload = doctor()
    assert result.exit_code == 1
    assert {"recipe_source_missing", "recipe_asset_missing"} <= codes(payload, "error")


def test_recipe_with_existing_references_passes(home):
    write(home, "vaults/work/skills/s.md", skill(), SKILL_BODY)
    write(home, "vaults/work/recipes/r.yaml", recipe(doc_id=None))
    index(bind(home, "work"))
    result, payload = doctor()
    assert result.exit_code == 0, payload


def test_recipe_history_in_skill_slot(home):
    write(home, "vaults/work/histories/h.md", history("h"))
    write(home, "vaults/work/recipes/r.yaml", recipe(None, "h"))
    result, payload = doctor()
    assert result.exit_code == 1
    assert "recipe_asset_type_mismatch" in codes(payload, "error")


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("absent", "history_previous_missing"),
        ("skill", "history_previous_invalid_type"),
        ("other", "history_previous_project_mismatch"),
        ("archived", None),
    ],
)
def test_history_previous_reference(home, target, expected):
    write(
        home,
        "vaults/work/histories/h.md",
        {**history("h"), "previous_snapshot_id": "old"},
    )
    if target == "skill":
        write(home, "vaults/work/skills/old.md", skill("old"), SKILL_BODY)
    elif target == "absent":
        write(home, "vaults/personal/histories/old.md", history("old"))
    else:
        write(
            home,
            "vaults/work/histories/old.md",
            history("old", "archived", "other" if target == "other" else "demo"),
        )
    result, payload = doctor()
    if expected:
        assert result.exit_code == 1
        assert expected in codes(payload, "error")
    else:
        assert result.exit_code == 0, payload


def test_recipe_cannot_reference_other_vault(home):
    write(home, "vaults/personal/skills/s.md", skill("sk-p"), SKILL_BODY)
    write(
        home,
        "vaults/work/recipes/r.yaml",
        recipe(doc_id=None, skill_id="personal:sk-p"),
    )
    result, payload = doctor()
    assert result.exit_code == 1
    assert "asset_invalid" in codes(payload, "error")


def test_recipe_shared_reference_denied_by_vault_policy(home):
    write(home, "vaults/work/recipes/r.yaml", recipe(doc_id=None, skill_id="shared:sk"))
    settings = home / "config/settings.yaml"
    data = yaml.safe_load(settings.read_text("utf8"))
    data["vaults"]["work"]["shared_asset_types"] = []
    settings.write_text(yaml.safe_dump(data), "utf8")
    result, payload = doctor()
    assert result.exit_code == 1
    assert "recipe_reference_denied" in codes(payload, "error")


def test_unfinished_operation_record_is_an_error(home):
    folder = home / "operations/work"
    folder.mkdir(parents=True)
    (folder / "op-1.json").write_text("{}", "utf8")
    result, payload = doctor()
    assert result.exit_code == 1
    assert "operation_incomplete" in codes(payload, "error")
    # Other Vault's pending operations are not even looked at.
    shutil.rmtree(folder)
    other = home / "operations/personal"
    other.mkdir(parents=True)
    (other / "op-2.json").write_text("{}", "utf8")
    _, payload = doctor()
    assert "operation_incomplete" not in codes(payload)
    assert "op-2" not in json.dumps(payload)


def test_stale_index_is_only_a_warning(home):
    write(home, "vaults/work/skills/s.md", skill(), SKILL_BODY)
    index(bind(home, "work"))
    write(home, "vaults/work/skills/s2.md", skill("sk-2"), SKILL_BODY)
    result, payload = doctor()
    assert result.exit_code == 0
    assert "index_stale" in codes(payload, "warning")


def test_output_never_mentions_other_vault(home):
    write(home, "vaults/personal/skills/s.md", skill("secret-personal-id"), SKILL_BODY)
    write(home, "vaults/personal/histories/a.md", history("pa", project="p-secret"))
    write(home, "vaults/personal/histories/b.md", history("pb", project="p-secret"))
    index(bind(home, "work"))
    result, _ = doctor()
    assert result.exit_code == 0
    text = result.stdout
    assert "secret-personal-id" not in text and "p-secret" not in text


def test_linked_asset_aborts_immediately(home):
    target = write(home, "vaults/work/skills/s.md", skill(), SKILL_BODY)
    os.link(target, home / "vaults/work/skills/linked.md")
    result = runner.invoke(app, ["doctor", "--vault", "work"])
    assert result.exit_code == 1
    assert "VaultAccessError" in result.stderr


def test_usage_and_configuration_errors_exit_two(home, tmp_path_factory):
    assert runner.invoke(app, ["doctor", "--vault", "nope"]).exit_code == 2
    bare = tmp_path_factory.mktemp("bare")
    result = runner.invoke(app, ["doctor", "--vault", "work", "--home", str(bare)])
    assert result.exit_code == 2
    assert not any(bare.iterdir())


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
def test_git_hygiene_warns_without_changing_config(home):
    def git(*args):
        subprocess.run(["git", "-C", str(home), *args], check=True, capture_output=True)

    git("init", "-q")
    index(bind(home, "work"))
    ignore = home / ".gitignore"
    result, payload = doctor()
    assert result.exit_code == 0
    assert "git_not_ignored" in codes(payload, "warning")
    assert not ignore.exists()

    ignore.write_text(
        "/sources/*/conversations/\n/operations/\n/index/\n/packages/\n", "utf8"
    )
    _, payload = doctor()
    assert not codes(payload, "warning") & {"git_not_ignored", "git_tracked"}

    convo = home / "sources/work/conversations/c.md"
    convo.write_text("x", "utf8")
    git("add", "-f", "sources/work/conversations/c.md")
    _, payload = doctor()
    assert "git_tracked" in codes(payload, "warning")
