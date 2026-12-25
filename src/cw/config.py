import os
import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
)

from .exceptions import VaultAccessError
from .llm import DEFAULT_TEMPLATES, LLMSettings
from .models import FOLDERS, Scope, parse_yaml
from .vault import Binding, checked_path

VAULTS = ("personal", "work")


class Registration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    root: str
    allowed_source_scopes: list[Scope]
    shared_asset_types: list[Literal["skill"]]
    allow_remote_llm: bool | None = None
    require_confirmation_for_remote: bool | None = None


class WorkState(BaseModel):
    """Limits for unreviewed handoff notes (V1.3 §04)."""

    model_config = ConfigDict(extra="forbid")

    ttl_days: int = Field(default=14, strict=True, gt=0, le=3650)
    max_notes: int = Field(default=1, strict=True, ge=1, le=3)
    max_tokens_per_note: int = Field(default=1000, strict=True, gt=0)
    max_tokens_total: int = Field(default=1000, strict=True, gt=0)
    # Estimated size of everything from-session sends to the model (V1.3 §05).
    from_session_max_input_tokens: int = Field(default=16000, strict=True, gt=0)


class Redaction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    extra_patterns: list[str] = Field(default_factory=list)

    @field_validator("extra_patterns")
    @classmethod
    def _usable(cls, values: list[str]) -> list[str]:
        for value in values:
            try:
                pattern = re.compile(value)
            except re.error as exc:
                raise ValueError("invalid redaction pattern") from exc
            if pattern.search("") is not None:
                raise ValueError("redaction patterns must not match empty text")
        return values


class Settings(BaseModel):
    default_vault: Literal["personal", "work"] | None = None
    vaults: dict[str, Registration]
    llm: LLMSettings = Field(default_factory=LLMSettings)
    work_state: WorkState = Field(default_factory=WorkState)
    redaction: Redaction = Field(default_factory=Redaction)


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
                f"vaults/{vault}/skills/stage1",
                f"packages/{vault}",
                f"packages/{vault}/skill_evals",
                f"sources/{vault}/conversations",
                f"state/{vault}",
            ]
        )
    for scope in (*VAULTS, "shared"):
        folders.extend(f"sources/{scope}/{kind}" for kind in ("documents", "courses"))
    for folder in folders:
        checked_path(home, folder).mkdir(exist_ok=True, parents=True)
    for name, content in DEFAULT_TEMPLATES.items():
        tpl = checked_path(home, f"templates/{name}.md")
        if not tpl.exists():
            with tpl.open("x", encoding="utf8") as out:
                out.write(content)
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
                "providers": {
                    "local": {
                        "kind": "openai_compatible",
                        "base_url": "http://127.0.0.1:8000/v1",
                        "api_key_env": "CW_LOCAL_API_KEY",
                        "default_model": "local-model",
                        "remote": False,
                    },
                    "remote": {
                        "kind": "openai_compatible",
                        "base_url_env": "CW_REMOTE_BASE_URL",
                        "api_key_env": "CW_REMOTE_API_KEY",
                        "default_model": "remote-model",
                        "remote": True,
                    },
                },
            },
            "tokenizer": {"default_encoding": "cl100k_base"},
            "compiler": {"version": "1.3.0", "default_token_budget": 8000},
            "work_state": WorkState().model_dump(),
        }
        with config.open("x", encoding="utf8") as out:
            yaml.safe_dump(defaults, out, sort_keys=False)
    with database(home):
        pass


def load_settings(home: Path) -> Settings:
    home = home.resolve()
    path = checked_path(home, "config/settings.yaml")
    if not path.is_file():
        raise VaultAccessError("Run cw init first")
    try:
        return Settings.model_validate(parse_yaml(path.read_text("utf8")))
    except (ValidationError, ValueError, yaml.YAMLError) as exc:
        raise VaultAccessError("Invalid workspace registry") from exc


def bind(home: Path, vault: str | None) -> Binding:
    home = home.resolve()
    settings = load_settings(home)
    name = settings.default_vault if vault is None else vault
    if name not in VAULTS or name not in settings.vaults:
        raise VaultAccessError("Select --vault personal or --vault work")
    rule = settings.vaults[name]
    scopes = frozenset(rule.allowed_source_scopes)
    if rule.root != f"vaults/{name}" or not scopes <= {name, "shared"}:
        raise VaultAccessError("Invalid Vault registration")
    allow_remote = (
        rule.allow_remote_llm
        if rule.allow_remote_llm is not None
        else settings.llm.allow_remote_llm
    )
    require_confirm = (
        rule.require_confirmation_for_remote
        if rule.require_confirmation_for_remote is not None
        else settings.llm.require_confirmation_for_remote
    )
    return Binding(
        home,
        name,
        scopes,
        "skill" in rule.shared_asset_types,
        allow_remote_llm=allow_remote,
        require_confirmation_for_remote=require_confirm,
    )
