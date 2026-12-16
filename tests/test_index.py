import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from cw.cli import app
from cw.config import bind, initialize
from cw.database import database
from cw.exceptions import VaultAccessError, WorkbenchError
from cw.indexer import digest, index, search
from cw.models import HEADINGS, dump_asset, load_asset


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("CW_HOME", str(tmp_path))
    initialize(tmp_path)
    return tmp_path


def save(home, rel, data, body=""):
    path = home / rel
    header = yaml.safe_dump(data, allow_unicode=True)
    path.write_text(
        header if path.suffix == ".yaml" else f"---\n{header}---\n{body}",
        encoding="utf8",
    )
    return path


def skill(home, owner, key, status="verified", refs=None):
    return save(
        home,
        f"vaults/{owner}/skills/{key}.md",
        {
            "id": key,
            "type": "skill",
            "title": "系统设计 EEG",
            "version": "1.0.0",
            "status": status,
            "source_course": "unknown",
            "source_refs": refs or [],
            "tags": ["架构"],
        },
        "\n".join("## " + h + "\n质量控制" for h in HEADINGS),
    )


def recipe(home, doc_id, skill_id):
    return save(
        home,
        "vaults/work/recipes/test.yaml",
        {
            "id": "r1",
            "type": "recipe",
            "name": "设计方案",
            "description": "EEG",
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
            "l1_assets": {"skills": [{"id": skill_id, "required": True}]},
            "l2_sources": [{"doc_id": doc_id, "required": True}],
            "l3_policy": {
                "mode": "off",
                "provider": "local",
                "model_id": "local-model",
                "prompt_version": "v1",
            },
            "output_requirements": ["写清约束"],
        },
    )


def ids(binding, query="EEG"):
    return {r["id"] for r in search(binding, query)}


def test_scoped_search_and_rebuild(home):
    work = bind(home, "work")
    personal = bind(home, "personal")
    for owner in ("work", "personal", "shared"):
        skill(home, owner, owner)
        (home / f"sources/{owner}/documents/same.md").write_text("EEG", "utf8")
    skill(home, "shared", "draft", "draft")
    assert index(work) == {"assets": 2, "documents": 2, "updated": 2}
    with database(home) as db:
        before = dict(db.execute("SELECT source_scope,doc_id FROM documents"))
        assert before.keys() == {"work", "shared"}
    index(personal)
    assert index(work)["updated"] == 0
    assert index(work, True)["updated"] == 2
    with database(home) as db:
        after = dict(db.execute("SELECT source_scope,doc_id FROM documents"))
        assert len(set(after.values())) == 3
        assert before.items() <= after.items()
    assert ids(work) == {"work", "shared"}
    assert ids(personal, "质量控制") == {"personal", "shared"}
    assert len(search(work, "架构", limit=1)) == 1
    assert not search(work, "EEG", "history")
    assert ids(work, 'EEG" OR *') == set()


def test_no_reads_of_other_vault(home, monkeypatch):
    skill(home, "personal", "private")
    original = Path.iterdir

    def guarded(path):
        assert "personal" not in path.relative_to(home).parts
        return original(path)

    monkeypatch.setattr(Path, "iterdir", guarded)
    index(bind(home, "work"))


def test_shared_withdrawal(home):
    path = skill(home, "shared", "public")
    work = bind(home, "work")
    index(work)
    assert ids(work) == {"public"}
    skill(home, "shared", "public", "deprecated")
    assert not ids(work)
    index(work)
    assert not ids(work)
    path.unlink()
    index(work)


def test_duplicate_rollback(home):
    skill(home, "personal", "dup")
    work = bind(home, "work")
    skill(home, "work", "original")
    index(bind(home, "personal"))
    index(work)
    skill(home, "work", "dup")
    with pytest.raises(WorkbenchError, match="Duplicate"):
        index(work, True)
    assert ids(work) == {"original"}
    assert ids(bind(home, "personal")) == {"dup"}


def test_source_ref_and_scope_revocation(home):
    ref = {
        "source_scope": "shared",
        "path": "sources/shared/courses/c.md",
        "content_hash": digest(b"x"),
    }
    (home / ref["path"]).write_bytes(b"x")
    skill(home, "work", "w", refs=[ref])
    index(bind(home, "work"))
    config = home / "config/settings.yaml"
    data = yaml.safe_load(config.read_text("utf8"))
    data["default_vault"] = "work"
    data["vaults"]["work"]["allowed_source_scopes"] = ["work"]
    config.write_text(yaml.safe_dump(data), "utf8")
    work = bind(home, None)
    assert not ids(work)
    with pytest.raises(VaultAccessError):
        index(work)


@pytest.mark.parametrize(
    "owner,scope,path",
    [
        ("work", "personal", "sources/personal/documents/a.txt"),
        ("work", "work", "sources/personal/documents/a.txt"),
        ("shared", "work", "sources/work/documents/a.txt"),
        ("work", "work", "sources/work/../personal/a.md"),
    ],
)
def test_bad_refs(home, owner, scope, path):
    skill(
        home,
        owner,
        "test",
        refs=[{"source_scope": scope, "path": path, "content_hash": digest(b"test")}],
    )
    with pytest.raises(VaultAccessError):
        index(bind(home, "work"))


def test_full_cli(home):
    runner = CliRunner()

    def run(*args):
        response = runner.invoke(app, list(args))
        assert response.exit_code == 0, (response.output, response.exception)
        return response.output

    run("init", "--home", str(home))
    doc = home / "sources/work/documents/项目.md"
    doc.write_bytes(b"untouched")
    report = json.loads(run("index", "--vault", "work", "--list-docs"))
    doc_id = report["sources"][0]["doc_id"]
    assert report["sources"][0]["content_hash"] == digest(doc.read_bytes())
    files = [
        skill(home, "work", "s1"),
        recipe(home, doc_id, "s1"),
        save(
            home,
            "vaults/work/backgrounds/a.md",
            {
                "id": "a",
                "title": "背景",
                "type": "background",
                "project": "project",
                "updated_at": "2026-12-16",
                "scope": "overview",
                "status": "active",
            },
            "EEG",
        ),
        save(
            home,
            "vaults/work/histories/h.md",
            {
                "id": "h",
                "title": "项目记录",
                "type": "history",
                "project": "project",
                "snapshot_date": "2026-12-16",
                "status": "active",
                "source_sessions": [],
                "decisions": [
                    {
                        "id": "d1",
                        "date": "2026-12-01",
                        "summary": "EEG",
                        "status": "active",
                    }
                ],
                "open_tasks": [],
            },
        ),
    ]
    original = [f.read_bytes() for f in files]
    for f in files:
        pair = load_asset(f, f.read_bytes())
        assert load_asset(f, dump_asset(*pair).encode()) == pair
    assert json.loads(run("index", "--vault", "work", "--rebuild"))["assets"] == 4
    result = json.loads(run("search", "EEG", "--vault", "work", "--json"))
    assert {r["id"] for r in result} == {"a", "s1", "r1", "h"}
    assert all(r["estimated"] and r["token_estimate"] > 0 for r in result)
    assert "s1" in run("search", "EEG", "--vault", "work", "--type", "skill")
    assert original == [f.read_bytes() for f in files]
    assert doc.read_bytes() == b"untouched"
    assert runner.invoke(app, ["search", "EEG", "--vault", "shared"]).exit_code == 1


def test_cross_vault_recipe(home):
    skill(home, "personal", "s1")
    (home / "sources/personal/documents/x.txt").write_text("x", "utf8")
    index(bind(home, "personal"))
    with database(home) as db:
        private = db.execute("SELECT doc_id FROM documents").fetchone()[0]
    recipe(home, private, "s1")
    with pytest.raises(VaultAccessError, match="asset"):
        index(bind(home, "work"))
    skill(home, "work", "s2")
    recipe(home, private, "s2")
    with pytest.raises(VaultAccessError, match="document"):
        index(bind(home, "work"))


def test_hard_link(home):
    target = skill(home, "personal", "private")
    (home / "vaults/work/skills/test.md").hardlink_to(target)
    with pytest.raises(VaultAccessError):
        index(bind(home, "work"))


def test_incremental_change_delete_and_recreate(home):
    work = bind(home, "work")
    path = skill(home, "work", "one")
    index(work)
    path.write_text(path.read_text("utf8").replace("EEG", "ECG"), "utf8")
    assert not ids(work)
    assert index(work)["updated"] == 1
    assert ids(work, "ECG") == {"one"}
    assert not ids(work)
    (home / "index/context.db").unlink()
    assert index(work, True)["updated"] == 1
    path.unlink()
    assert index(work)["assets"] == 0
    assert not ids(work, "ECG")


def test_deny_shared_and_list_docs(home):
    for owner in ("personal", "work", "shared"):
        skill(home, owner, owner)
        (home / f"sources/{owner}/documents/x.txt").write_bytes(b"same")
    for owner in ("personal", "work"):
        index(bind(home, owner))
        assert ids(bind(home, owner)) == {owner, "shared"}
    config = home / "config/settings.yaml"
    data = yaml.safe_load(config.read_text("utf8"))
    data["vaults"]["work"].update(allowed_source_scopes=["work"], shared_asset_types=[])
    config.write_text(yaml.safe_dump(data), "utf8")
    work = bind(home, "work")
    assert ids(work) == {"work"}
    assert [
        r["source_scope"] for r in index(work, True, list_docs=True)["sources"]
    ] == ["work"]
    assert ids(bind(home, "personal")) == {"personal", "shared"}


@pytest.mark.parametrize("change", ["headings", "status", "duplicate", "vault"])
def test_invalid_skill(home, change):
    path = skill(home, "work", "s1")
    text = path.read_text("utf8")
    old, new = {
        "headings": ("## 适用场景", "## Other"),
        "status": ("verified", "active"),
        "duplicate": ("id: s1", "id: s1\nid: s2"),
        "vault": ("id: s1", "id: s1\nvault: personal"),
    }[change]
    path.write_text(text.replace(old, new), "utf8")
    with pytest.raises(WorkbenchError, match="s1.md"):
        index(bind(home, "work"))


@pytest.mark.skipif(os.name != "nt", reason="NTFS junction")
def test_junction(home):
    link = home / "sources/work/documents/junction"
    subprocess.run(
        [
            "cmd.exe",
            "/d",
            "/c",
            "mklink",
            "/J",
            str(link),
            str(home / "sources/personal"),
        ],
        check=True,
    )
    with pytest.raises(VaultAccessError):
        index(bind(home, "work"))
