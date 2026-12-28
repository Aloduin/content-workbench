from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from cw.config import bind, initialize
from cw.context.delivery import export_rendered_context
from cw.core.exceptions import VaultAccessError
from cw.core.models import HEADINGS, dump_asset, load_asset
from cw.core.vault import checked_path, is_draft_history_path


@pytest.mark.parametrize(
    "path",
    [
        "../outside",
        "/etc/test",
        "C:/private",
        r"..\private",
        "a/../b",
        "%2e%2e/out",
        "%252e%252e/out",
        "a//b",
        "a:stream",
        "a/.. /b",
    ],
)
def test_invalid_path(tmp_path, path):
    with pytest.raises(VaultAccessError):
        checked_path(tmp_path, path)


def test_registry(tmp_path):
    initialize(tmp_path)
    config = tmp_path / "config/settings.yaml"
    settings = yaml.safe_load(config.read_text("utf8"))
    settings["vaults"]["work"]["allowed_source_scopes"] = ["personal"]
    config.write_text(yaml.safe_dump(settings), "utf8")
    initialize(tmp_path)
    with pytest.raises(VaultAccessError):
        bind(tmp_path, "work")


def test_symlink(tmp_path):
    initialize(tmp_path)
    link = tmp_path / "sources/work/documents/leak"
    try:
        link.symlink_to(tmp_path / "sources/personal", target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        pytest.skip("symlink privilege unavailable")
    with pytest.raises(VaultAccessError):
        checked_path(tmp_path, "sources/work/documents/leak/x")


@pytest.mark.parametrize("name", ["shared", "other", None])
def test_no_implicit_access(tmp_path, name):
    initialize(tmp_path)
    with pytest.raises(VaultAccessError):
        bind(tmp_path, name)


def test_invalid_asset():
    with pytest.raises(ValidationError):
        load_asset(
            Path("bad.md"),
            b"---\nid: a\ntype: skill\ntitle: T\nstatus: verified\nversion: 1.0.0\n---\nmissing headings",
        )


def test_v12_history_and_background_schemas():
    history_raw = (
        "---\n"
        "id: h-draft-1\n"
        "type: history\n"
        "title: 阶段草稿\n"
        "project: alpha\n"
        'snapshot_date: "2026-12-16"\n'
        "status: draft\n"
        "previous_snapshot_id: h-active-0\n"
        "source_sessions: []\n"
        "decisions: []\n"
        "open_tasks: []\n"
        "open_questions:\n"
        "  - 是否保留旧接口\n"
        "---\n"
    ).encode()
    asset, body = load_asset(Path("h-draft-1.md"), history_raw)
    assert asset.status == "draft"
    assert asset.previous_snapshot_id == "h-active-0"
    assert asset.open_questions == ["是否保留旧接口"]
    assert load_asset(Path("h-draft-1.md"), dump_asset(asset, body).encode()) == (
        asset,
        body,
    )

    with pytest.raises(ValidationError):
        load_asset(
            Path("self.md"),
            history_raw.replace(b"h-active-0", b"h-draft-1"),
        )

    bg_raw = (
        "---\n"
        "id: bg-promoted\n"
        "type: background\n"
        "title: 摘要背景\n"
        "project: alpha\n"
        "scope: overview\n"
        "status: draft\n"
        'updated_at: "2026-12-16"\n'
        f"promoted_from_cache_key: {'a' * 64}\n"
        "---\n"
        "摘要正文\n"
    ).encode()
    bg, _ = load_asset(Path("bg.md"), bg_raw)
    assert bg.promoted_from_cache_key == "a" * 64

    with pytest.raises(ValidationError):
        load_asset(Path("bg.md"), bg_raw.replace(b"a" * 64, b"not-a-hash"))


def test_v12_skill_provenance_schemas():
    body = "\n".join(f"## {h}\n内容" for h in HEADINGS)
    pub_id = "e8df9c41-3b90-416c-9bb1-2dffaca2533a"

    private_retained = (
        f"---\nid: s1\ntype: skill\ntitle: T\nversion: '1.0.0'\nstatus: verified\n"
        f"publication_id: '{pub_id}'\nprovenance: private_retained\nsource_refs: []\n---\n{body}"
    ).encode()
    skill, _ = load_asset(Path("s1.md"), private_retained)
    assert skill.source_course is None
    assert skill.publication_id == pub_id

    # private_retained must omit source_course
    with pytest.raises(ValidationError):
        load_asset(
            Path("s1.md"),
            private_retained.replace(
                b"provenance: private_retained\n",
                b"provenance: private_retained\nsource_course: secret-course\n",
            ),
        )

    # private_retained requires publication_id
    with pytest.raises(ValidationError):
        load_asset(
            Path("s1.md"),
            private_retained.replace(f"publication_id: '{pub_id}'\n".encode(), b""),
        )

    # shared_source requires non-empty source_refs
    with pytest.raises(ValidationError):
        load_asset(
            Path("s1.md"),
            (
                f"---\nid: s1\ntype: skill\ntitle: T\nversion: '1.0.0'\nstatus: verified\n"
                f"source_course: open-course\nprovenance: shared_source\nsource_refs: []\n---\n{body}"
            ).encode(),
        )


def test_v12_asset_ref_and_draft_paths(tmp_path):
    initialize(tmp_path)
    work = bind(tmp_path, "work")
    assert work.parse_asset_ref("skill-a", allow_shared=True) == ("work", "skill-a")
    assert work.parse_asset_ref("shared:skill-a", allow_shared=True) == (
        "shared",
        "skill-a",
    )
    for bad in (
        "personal:skill-a",
        "work:skill-a",
        "shared:",
        "shared:a:b",
        "bad/id",
    ):
        with pytest.raises(VaultAccessError):
            work.parse_asset_ref(bad, allow_shared=True)
    with pytest.raises(VaultAccessError):
        work.parse_asset_ref("shared:bg-a", allow_shared=False)

    draft_rel = "vaults/work/histories/drafts/h1.md"
    assert is_draft_history_path(draft_rel)
    assert work.asset_path("work", draft_rel) == tmp_path / draft_rel
    for invalid_rel in (
        "vaults/personal/histories/drafts/h1.md",
        "vaults/work/skills/drafts/s1.md",
        "vaults/shared/skills/drafts/s1.md",
    ):
        with pytest.raises(VaultAccessError):
            work.asset_path("work", invalid_rel)


@pytest.mark.parametrize(
    "target",
    [
        "sources/work/documents/new.md",
        "state/work/new.md",
        "state/personal/new.md",
        "operations/work/new.json",
        "templates/l3_digest_v1.md",
    ],
)
def test_export_cannot_write_into_protected_folders(tmp_path, target):
    initialize(tmp_path)
    # Made on demand by the first approval, so init does not create it.
    (tmp_path / "operations/work").mkdir(parents=True)
    path = tmp_path / target
    before = path.read_bytes() if path.exists() else None

    with pytest.raises(VaultAccessError):
        export_rendered_context(bind(tmp_path, "work"), path, "text", force=True)

    assert (path.read_bytes() if path.exists() else None) == before


@pytest.mark.parametrize("spelling", ["verbatim", "admin_share", "letter_case"])
def test_export_is_not_fooled_by_another_spelling(tmp_path, spelling):
    initialize(tmp_path)
    folder = (tmp_path / "sources/work/documents").resolve()
    alias = {
        "verbatim": Path(f"\\\\?\\{folder}"),
        "admin_share": Path(f"\\\\localhost\\{folder.drive[:1]}${str(folder)[2:]}"),
        "letter_case": folder.parents[2] / "SOURCES/work/documents",
    }[spelling]
    if not alias.is_dir():
        pytest.skip("this system does not reach the folder by that spelling")

    with pytest.raises(VaultAccessError):
        export_rendered_context(bind(tmp_path, "work"), alias / "new.md", "text")

    assert not (folder / "new.md").exists()
