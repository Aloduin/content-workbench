import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError

from .exceptions import VaultAccessError
from .models import FOLDERS, Scope, parse_yaml
from .vault import Binding, checked_path

VAULTS = ("personal", "work")


class Registration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    root: str
    allowed_source_scopes: list[Scope]
    shared_asset_types: list[Literal["skill"]]


class Settings(BaseModel):
    default_vault: Literal["personal", "work"] | None = None
    vaults: dict[str, Registration]


def workspace(home: Path | None = None) -> Path:
    return (
        (home or Path(os.getenv("CW_HOME") or "~/.context-workbench"))
        .expanduser()
        .resolve()
    )


def initialize(home: Path) -> None:
    from .database import database

    home = home.resolve()
    folders = ["config", "index", "templates", "vaults/shared/skills"]
    for vault in VAULTS:
        folders.extend(f"vaults/{vault}/{folder}" for folder in FOLDERS)
        folders.extend(
            [
                f"vaults/{vault}/histories/drafts",
                f"packages/{vault}",
                f"sources/{vault}/conversations",
            ]
        )
    for scope in (*VAULTS, "shared"):
        folders.extend(f"sources/{scope}/{kind}" for kind in ("documents", "courses"))
    for folder in folders:
        checked_path(home, folder).mkdir(exist_ok=True, parents=True)
    config = checked_path(home, "config/settings.yaml")
    if not config.exists():
        defaults = {
            "default_vault": None,
            "vaults": {
                v: {
                    "root": f"vaults/{v}",
                    "allowed_source_scopes": [v, "shared"],
                    "shared_asset_types": ["skill"],
                }
                for v in VAULTS
            },
            "llm": {
                "default_provider": "local",
                "allow_remote_llm": False,
                "require_confirmation_for_remote": True,
            },
            "tokenizer": {"default_encoding": "cl100k_base"},
            "compiler": {"version": "1.2.0", "default_token_budget": 8000},
        }
        with config.open("x", encoding="utf8") as out:
            yaml.safe_dump(defaults, out, sort_keys=False)
    with database(home):
        pass


def bind(home: Path, vault: str | None) -> Binding:
    home = home.resolve()
    path = checked_path(home, "config/settings.yaml")
    if not path.is_file():
        raise VaultAccessError("Run cw init first")
    try:
        settings = Settings.model_validate(parse_yaml(path.read_text("utf8")))
    except (ValidationError, ValueError, yaml.YAMLError) as exc:
        raise VaultAccessError("Invalid workspace registry") from exc
    name = settings.default_vault if vault is None else vault
    if name not in VAULTS or name not in settings.vaults:
        raise VaultAccessError("Select --vault personal or --vault work")
    rule = settings.vaults[name]
    scopes = frozenset(rule.allowed_source_scopes)
    if rule.root != f"vaults/{name}" or not scopes <= {name, "shared"}:
        raise VaultAccessError("Invalid Vault registration")
    return Binding(home, name, scopes, "skill" in rule.shared_asset_types)
