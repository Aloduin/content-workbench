from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from cw.config import bind, initialize
from cw.exceptions import VaultAccessError
from cw.models import load_asset
from cw.vault import checked_path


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
