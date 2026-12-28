import pytest
import yaml

from cw.config import bind, initialize
from cw.content.indexer import index
from cw.core.database import database
from cw.core.exceptions import UnsupportedFormatError, WorkbenchError
from cw.core.formats import check_format_version, effective_version
from cw.core.models import HEADINGS, dump_asset, load_asset


@pytest.fixture
def home(tmp_path):
    initialize(tmp_path)
    return tmp_path


def background(**extra):
    return {
        "id": "bg-1",
        "type": "background",
        "title": "背景",
        "project": "demo",
        "scope": "overview",
        "status": "active",
        "updated_at": "2026-12-16",
        **extra,
    }


def skill(**extra):
    return {
        "id": "sk-1",
        "type": "skill",
        "title": "技能",
        "version": "1.0.0",
        "status": "verified",
        "source_course": "unknown",
        "source_refs": [],
        **extra,
    }


def write(home, rel, data, body=""):
    path = home / rel
    header = yaml.safe_dump(data, allow_unicode=True)
    path.write_text(f"---\n{header}---\n{body}", encoding="utf8")
    return path


SKILL_BODY = "\n".join(f"## {h}\n内容" for h in HEADINGS)


def test_missing_version_is_version_one():
    assert effective_version(None) == 1
    assert check_format_version("skill", None) == 1


@pytest.mark.parametrize("kind", ["background", "history", "skill", "recipe"])
def test_range_is_declared_for_every_asset_kind(kind):
    assert check_format_version(kind, 1) == 1
    with pytest.raises(UnsupportedFormatError, match="newer cw"):
        check_format_version(kind, 2)


@pytest.mark.parametrize("bad", [True, False, 0, -1, 1.5, "1", [1]])
def test_malformed_version_is_rejected(bad):
    with pytest.raises(ValueError, match="positive integer"):
        check_format_version("skill", bad)


@pytest.mark.parametrize("value", ["null", "~", ""])
def test_explicit_null_is_not_an_omitted_version(tmp_path, value):
    raw = (
        "---\nformat_version: "
        + value
        + "\n"
        + yaml.safe_dump(skill())
        + "---\n"
        + SKILL_BODY
    ).encode()
    with pytest.raises(ValueError, match="format_version"):
        load_asset(tmp_path / "s.md", raw)


def test_explicit_version_one_loads_and_round_trips(tmp_path):
    raw = (
        "---\n" + yaml.safe_dump(skill(format_version=1)) + "---\n" + SKILL_BODY
    ).encode()
    asset, body = load_asset(tmp_path / "s.md", raw)
    assert asset.format_version == 1
    assert (
        yaml.safe_load(dump_asset(asset, body).split("---\n")[1])["format_version"] == 1
    )


def test_legacy_asset_without_version_is_not_rewritten(tmp_path):
    raw = ("---\n" + yaml.safe_dump(background()) + "---\n正文").encode()
    asset, body = load_asset(tmp_path / "b.md", raw)
    assert asset.format_version is None
    assert "format_version" not in dump_asset(asset, body)


def test_newer_version_fails_before_schema_validation(tmp_path):
    # A future layout may add fields; the version gate must answer first.
    raw = (
        "---\n"
        + yaml.safe_dump(skill(format_version=2, field_from_the_future=True))
        + "---\n"
        + SKILL_BODY
    ).encode()
    with pytest.raises(UnsupportedFormatError, match="upgrade cw"):
        load_asset(tmp_path / "s.md", raw)


def test_recipe_yaml_is_version_gated(tmp_path):
    raw = yaml.safe_dump({"type": "recipe", "format_version": 3}).encode()
    with pytest.raises(UnsupportedFormatError):
        load_asset(tmp_path / "r.yaml", raw)


def test_index_accepts_legacy_and_rolls_back_on_newer_version(home):
    write(home, "vaults/work/backgrounds/old.md", background(), "旧格式")
    binding = bind(home, "work")
    assert index(binding)["assets"] == 1
    write(
        home,
        "vaults/work/skills/new.md",
        skill(format_version=2),
        SKILL_BODY,
    )
    write(home, "vaults/work/backgrounds/more.md", background(id="bg-2"), "新增")
    with pytest.raises(UnsupportedFormatError, match="new.md.*upgrade cw"):
        index(binding)
    with database(home) as db:
        rows = db.execute("SELECT id FROM assets_meta").fetchall()
    assert [r["id"] for r in rows] == ["bg-1"]


def test_unsupported_format_is_a_workbench_error():
    assert issubclass(UnsupportedFormatError, WorkbenchError)
