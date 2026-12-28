"""The request a compile takes and what it returns."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ..core.models import (
    Identifier,
    Text,
)


class CompileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_prompt: Text
    recipe_id: Identifier | None = None
    target_mode: Literal["mcp_agent", "web_chat"] | None = None
    add_l1_ids: list[str] = Field(default_factory=list)
    add_l2_doc_ids: list[Identifier] = Field(default_factory=list)
    l3_mode: Literal["off", "auto", "force"] | None = None
    token_budget: int | None = Field(default=None, gt=0)
    # Omitted directories use the working directory at compile time.
    project_dir: Path | None = None
    task: str | None = None
    include_work_state: bool = True


class DebuggerItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    vault: str | None = None
    title: str | None = None
    layer: Literal["L1", "L2", "L3", "WORK_STATE", "TASK", "SYSTEM"]
    included: bool
    reason: str
    token_count: int | None = None
    content_hash: str | None = None
    provenance: str | None = None
    publication_id: str | None = None


class DebuggerReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    estimated: bool = True
    tokenizer_id: str
    total_tokens: int
    budget_total: int
    budget_used_ratio: float
    budget_breakdown: dict[str, object] = Field(default_factory=dict)
    included: list[DebuggerItem]
    excluded: list[DebuggerItem]
    references: list[dict[str, object]]
    cache: dict[str, object]
    versions: dict[str, object]
    warnings: list[str]
    project: dict[str, object] = Field(default_factory=dict)
    work_state: dict[str, object] = Field(default_factory=dict)


class CompileResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    package_id: str
    rendered_context: str
    debugger: DebuggerReport
    saved_path: str | None = None
