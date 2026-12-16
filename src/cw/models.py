"""V1.1 reusable assets. Paths and Vault ownership are checked outside the schema."""

import re
from datetime import date
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    TypeAdapter,
    model_validator,
)

Scope = Literal["personal", "work", "shared"]
AssetType = Literal["skill", "history", "background", "recipe"]
Identifier = Annotated[str, Field(pattern=r"^[\w.-]+$")]
Priority = Literal["normal", "high"]
Text = Annotated[str, Field(min_length=1, pattern=r"\S")]
FOLDERS = {
    "skills": "skill",
    "histories": "history",
    "backgrounds": "background",
    "recipes": "recipe",
}
HEADINGS = (
    "适用场景",
    "执行流程 (SOP)",
    "质量检查清单 (Checklist)",
    "反模式 (Anti-patterns)",
)


class Schema(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SourceRef(Schema):
    source_scope: Scope
    path: Text
    content_hash: Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
    locator: dict[str, int | str] | None = None


class Session(SourceRef):
    tool: Literal["claude-code", "codex", "gemini", "chatgpt", "manual"]


class Decision(Schema):
    id: Identifier
    status: Literal["active", "superseded"]
    date: date
    summary: Text
    superseded_by: Identifier | None = None


class Task(Schema):
    id: Identifier
    title: Text
    status: Literal["open", "in_progress", "blocked", "done"]
    updated_at: date
    source_refs: list[SourceRef] = Field(default_factory=list)


class Asset(Schema):
    id: Identifier
    tags: list[str] = Field(default_factory=list)


class Card(Asset):
    title: Text
    project: Text


class BackgroundAsset(Card):
    type: Literal["background"]
    scope: Literal["overview", "architecture", "constraints", "profile"]
    status: Literal["draft", "active", "archived"]
    updated_at: date
    token_estimate: int = Field(default=0, ge=0)
    source_refs: list[SourceRef] = Field(default_factory=list)


class HistoryAsset(Card):
    type: Literal["history"]
    snapshot_date: date
    status: Literal["active", "archived"]
    source_sessions: list[Session]
    decisions: list[Decision]
    open_tasks: list[Task]


class SkillAsset(Asset):
    type: Literal["skill"]
    title: Text
    version: Text
    status: Literal["draft", "verified", "deprecated"]
    priority: Priority = "normal"
    source_course: Text
    source_refs: list[SourceRef]
    triggers: list[str] = Field(default_factory=list)


class Reserve(Schema):
    security_notice: int = Field(ge=0)
    current_task: int = Field(ge=0)
    xml_overhead: int = Field(ge=0)


class Budget(Schema):
    total: int = Field(gt=0)
    l1_max: int = Field(ge=0)
    l2_manifest_max: int = Field(ge=0)
    l3_digest_max: int = Field(ge=0)
    reserve: Reserve


class Selection(Schema):
    required: StrictBool
    priority: Priority = "normal"


class Choice(Selection):
    id: Identifier


class Document(Selection):
    doc_id: Identifier


class LayerOne(Schema):
    backgrounds: list[Choice] = Field(default_factory=list)
    histories: list[Choice] = Field(default_factory=list)
    skills: list[Choice] = Field(default_factory=list)


class Policy(Schema):
    mode: Literal["off", "auto", "force"]
    provider: Text
    model_id: Text
    prompt_version: Text


class RecipeAsset(Asset):
    type: Literal["recipe"]
    name: Text
    description: str
    status: Literal["draft", "active", "archived"]
    default_target: Literal["mcp_agent", "web_chat"]
    token_budget: Budget
    l1_assets: LayerOne
    l2_sources: list[Document]
    l3_policy: Policy
    output_requirements: list[str]

    @model_validator(mode="after")
    def unique_refs(self) -> "RecipeAsset":
        ids = [
            item.id
            for group in LayerOne.model_fields
            for item in getattr(self.l1_assets, group)
        ]
        docs = [item.doc_id for item in self.l2_sources]
        if len(set(ids)) != len(ids) or len(set(docs)) != len(docs):
            raise ValueError("Duplicate recipe reference")
        return self


Reusable = BackgroundAsset | HistoryAsset | SkillAsset | RecipeAsset
adapter = TypeAdapter(Annotated[Reusable, Field(discriminator="type")])


class Loader(yaml.SafeLoader):
    """Keep YAML 1.2 strings such as L3 mode 'off' and reject duplicate keys."""

    def construct_mapping(self, node, deep=False):
        data = super().construct_mapping(node, deep)
        if len(data) != len(node.value):
            raise ValueError("Duplicate YAML key")
        return data


Loader.yaml_implicit_resolvers = {
    k: [r for r in rules if r[0] != "tag:yaml.org,2002:bool"]
    for k, rules in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
Loader.add_implicit_resolver(
    "tag:yaml.org,2002:bool", re.compile("^(true|false)$", re.IGNORECASE), list("tTfF")
)


def parse_yaml(text: str) -> object:
    return yaml.load(text, Loader=Loader)


def load_asset(path: Path, raw: bytes) -> tuple[Reusable, str]:
    text = raw.decode("utf-8-sig").replace("\r\n", "\n")
    if path.suffix.lower() == ".md":
        match = re.fullmatch(
            r"---[ \t]*\n(.*?)^---[ \t]*(?:\n|\Z)(.*)", text, re.MULTILINE | re.DOTALL
        )
        if not match:
            raise ValueError("Missing YAML frontmatter")
        header, body = match.groups()
    else:
        header, body = text, ""
    asset = adapter.validate_python(parse_yaml(header))
    if isinstance(asset, SkillAsset):
        headings = {
            s.strip() for s in re.findall(r"^##[ \t]+(.+)$", body, re.MULTILINE)
        }
        if not headings.issuperset(HEADINGS):
            raise ValueError("Missing required Skill headings")
    return asset, body


def dump_asset(asset: Reusable, body: str = "") -> str:
    header = yaml.safe_dump(
        asset.model_dump(mode="json", exclude_none=True),
        allow_unicode=True,
        sort_keys=False,
    )
    if isinstance(asset, RecipeAsset):
        return header
    return f"---\n{header}---\n{body}"
