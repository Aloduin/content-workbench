"""V1.1 + V1.2 reusable assets. Paths and Vault ownership are checked outside the schema."""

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
    field_validator,
    model_validator,
)

from .formats import check_format_version

Scope = Literal["personal", "work", "shared"]
AssetType = Literal["skill", "history", "background", "recipe"]
Identifier = Annotated[str, Field(pattern=r"^[\w.-]+$")]
SkillRef = Annotated[str, Field(pattern=r"^(?:shared:)?[\w.-]+$")]
Hash = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
CacheKey = Annotated[str, Field(pattern=r"^(?:sha256:)?[0-9a-f]{64}$")]
UUIDText = Annotated[
    str,
    Field(
        pattern=r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
    ),
]
Provenance = Literal["private_retained", "shared_source"]
Priority = Literal["normal", "high"]
Text = Annotated[str, Field(min_length=1, pattern=r"\S")]
FormatVersion = Annotated[int, Field(strict=True, ge=1)]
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
    content_hash: Hash
    locator: dict[str, int | str] | None = None


class PublicationRecord(Schema):
    publication_id: UUIDText
    version: Text
    shared_content_hash: Hash
    published_at: date | None = None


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
    format_version: FormatVersion | None = None
    id: Identifier
    tags: list[str] = Field(default_factory=list)

    @field_validator("format_version")
    @classmethod
    def version_when_present(cls, value: int | None) -> int:
        # Pydantic skips this validator for an omitted default.
        if value is None:
            raise ValueError("format_version must be a positive integer")
        return value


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
    promoted_from_cache_key: CacheKey | None = None


class HistoryAsset(Card):
    type: Literal["history"]
    snapshot_date: date
    status: Literal["draft", "active", "archived"]
    previous_snapshot_id: Identifier | None = None
    source_sessions: list[Session]
    decisions: list[Decision]
    open_tasks: list[Task]
    open_questions: list[Text] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_previous_snapshot(self) -> "HistoryAsset":
        if self.previous_snapshot_id == self.id:
            raise ValueError("previous_snapshot_id cannot reference self")
        return self


class SkillAsset(Asset):
    type: Literal["skill"]
    title: Text
    version: Text
    status: Literal["draft", "verified", "deprecated"]
    priority: Priority = "normal"
    source_course: Text | None = None
    source_refs: list[SourceRef]
    publications: list[PublicationRecord] = Field(default_factory=list)
    publication_id: UUIDText | None = None
    provenance: Provenance | None = None
    triggers: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_provenance(self) -> "SkillAsset":
        if self.provenance is None:
            if self.source_course is None:
                raise ValueError("source_course is required for non-shared skills")
            if self.publication_id is not None:
                raise ValueError("publication_id requires provenance")
        elif self.provenance == "private_retained":
            if self.publication_id is None:
                raise ValueError("private_retained requires publication_id")
            if self.source_course is not None:
                raise ValueError("private_retained must omit source_course")
            if self.publications:
                raise ValueError("shared skill copy must not include publications")
        elif self.provenance == "shared_source":
            if self.source_course is None:
                raise ValueError("shared_source requires source_course")
            if not self.source_refs:
                raise ValueError("shared_source requires shared source_refs")
            if self.publications:
                raise ValueError("shared skill copy must not include publications")
        return self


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


class SkillChoice(Selection):
    id: SkillRef


class Document(Selection):
    doc_id: Identifier


class LayerOne(Schema):
    backgrounds: list[Choice] = Field(default_factory=list)
    histories: list[Choice] = Field(default_factory=list)
    skills: list[SkillChoice] = Field(default_factory=list)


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
    data = parse_yaml(header)
    if isinstance(data, dict) and "format_version" in data:
        # Gate before schema validation: a newer file may carry fields this build
        # does not know, which extra="forbid" would otherwise report vaguely.
        check_format_version(data.get("type"), data["format_version"])
    asset = adapter.validate_python(data)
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
