"""Repository project declaration and logical task resolution (V1.3 §03).

``.cw/project.yaml`` lives in a (possibly untrusted) repository, so it is treated as
hostile input: a small regular file, never a link, validated strictly. It grants no
access. ``vault`` is only compared with the Vault the process is bound to, and a
mismatch rejects project-related behaviour instead of switching Vaults.

Everything here is read-only. The only subprocess is ``git rev-parse --abbrev-ref
HEAD`` (argument list, no shell) to derive a default task from the branch.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .exceptions import ProjectError, UnsupportedFormatError
from .formats import check_format_version
from .models import Identifier, parse_yaml

DECLARATION_DIR = ".cw"
DECLARATION_FILE = "project.yaml"
MAX_DECLARATION_BYTES = 4096
MAX_NAME_CHARS = 200
GIT_TIMEOUT_SECONDS = 5

NO_PROJECT = "no_project"
NO_TASK_KEY = "no_task_key"

_PERCENT_ESCAPE = re.compile(r"%[0-9a-fA-F]{2}")


def _check_text(value: str, label: str) -> str:
    """Shared character rules for the project name and task names."""
    if not value or value != value.strip():
        raise ValueError(f"{label} must be non-empty without surrounding whitespace")
    if len(value) > MAX_NAME_CHARS:
        raise ValueError(f"{label} is longer than {MAX_NAME_CHARS} characters")
    if "\\" in value:
        raise ValueError(f"{label} must not contain a backslash")
    if any(unicodedata.category(ch).startswith("C") for ch in value):
        raise ValueError(f"{label} must not contain control or invisible characters")
    if _PERCENT_ESCAPE.search(value):
        raise ValueError(f"{label} must not contain percent-encoded sequences")
    return value


def validate_project_name(value: str) -> str:
    _check_text(value, "project")
    if "/" in value or value in (".", ".."):
        raise ValueError("project must be a single path-free segment")
    return value


def validate_task_name(value: object) -> str:
    """Return a safe logical task name or raise ProjectError. Never falls back."""
    if not isinstance(value, str):
        raise ProjectError("task must be a string")
    try:
        _check_text(value, "task")
    except ValueError as exc:
        raise ProjectError(f"Invalid task: {exc}") from exc
    for segment in value.split("/"):
        if segment in ("", ".", ".."):
            raise ProjectError(
                "Invalid task: segments must not be empty, '.' or '..' "
                "(no absolute paths, empty segments or dot segments)"
            )
    return value


class ProjectDeclaration(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    format_version: int = Field(ge=1)
    vault: Literal["personal", "work"]
    project: str
    default_recipe: Identifier | None = None

    @field_validator("project")
    @classmethod
    def _project(cls, value: str) -> str:
        return validate_project_name(value)


@dataclass(frozen=True)
class TaskResolution:
    """Outcome of choosing a logical task. ``task`` is None when none is available."""

    task: str | None
    task_key: str | None
    source: Literal["explicit", "branch", "none"]
    detail: str | None = None


@dataclass(frozen=True)
class ProjectContext:
    declaration: ProjectDeclaration | None
    task: TaskResolution | None
    diagnostics: tuple[str, ...]

    @property
    def default_recipe(self) -> str | None:
        return self.declaration.default_recipe if self.declaration else None

    def report(self, *, recipe_applied: bool = False) -> dict[str, object]:
        """Path-free summary for the Debugger."""
        return {
            "declared": self.declaration is not None,
            "project": self.declaration.project if self.declaration else None,
            "task_key": self.task.task_key if self.task else None,
            "task_source": self.task.source if self.task else "none",
            "default_recipe_applied": recipe_applied,
            "diagnostics": list(self.diagnostics),
        }


def slug(value: str) -> str:
    """Directory-safe name: readable ASCII prefix plus a hash of the exact original.

    The hash keeps case-insensitive or lossy-ASCII collisions apart; the original
    value is stored inside the file and must be re-checked when it is read.
    """
    ascii_text = (
        unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    )
    base = re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")[:40].strip("-")
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:10]
    return f"{base or 'x'}-{digest}"


def find_declaration_dir(start: Path) -> Path | None:
    """Directory holding ``.cw/project.yaml``, searching up to the Git root.

    Outside a Git repository only ``start`` itself is checked. A link at either
    path component is found here and rejected by :func:`load_declaration`.
    """
    try:
        start = start.resolve(strict=True)
    except OSError as exc:
        raise ProjectError(f"Project directory is not accessible: {start}") from exc
    if not start.is_dir():
        raise ProjectError("Project directory must be a directory")
    chain = [start, *start.parents]
    in_repo = next(
        (i for i, directory in enumerate(chain) if (directory / ".git").exists()), None
    )
    for directory in chain[: 1 if in_repo is None else in_repo + 1]:
        if os.path.lexists(directory / DECLARATION_DIR / DECLARATION_FILE):
            return directory
        if os.path.lexists(directory / DECLARATION_DIR):
            # A dangling or linked ".cw" must not be silently skipped.
            return directory
    return None


def load_declaration(directory: Path) -> ProjectDeclaration:
    cw_dir = directory / DECLARATION_DIR
    path = cw_dir / DECLARATION_FILE
    try:
        if (
            cw_dir.is_symlink()
            or cw_dir.resolve() != directory.resolve() / DECLARATION_DIR
        ):
            raise ProjectError(".cw must be a plain directory, not a link")
        if path.is_symlink() or path.resolve() != cw_dir.resolve() / DECLARATION_FILE:
            raise ProjectError(".cw/project.yaml must not be a link")
        with path.open("rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ProjectError(".cw/project.yaml must be a regular file")
            if info.st_nlink > 1:
                raise ProjectError(".cw/project.yaml must not be a hard link")
            raw = handle.read(MAX_DECLARATION_BYTES + 1)
    except FileNotFoundError as exc:
        raise ProjectError(".cw/project.yaml does not exist") from exc
    except OSError as exc:
        raise ProjectError(
            f".cw/project.yaml cannot be read: {type(exc).__name__}"
        ) from exc
    if len(raw) > MAX_DECLARATION_BYTES:
        raise ProjectError(f".cw/project.yaml exceeds {MAX_DECLARATION_BYTES} bytes")
    try:
        data = parse_yaml(raw.decode("utf-8-sig"))
    except (ValueError, yaml.YAMLError) as exc:
        raise ProjectError(f".cw/project.yaml is not valid UTF-8 YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise ProjectError(".cw/project.yaml must be a mapping")
    if "format_version" in data:
        try:
            check_format_version("project", data["format_version"])
        except (UnsupportedFormatError, ValueError) as exc:
            raise ProjectError(f".cw/project.yaml: {exc}") from exc
    try:
        return ProjectDeclaration.model_validate(data)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or 'file'}: {e['msg']}"
            for e in exc.errors()
        )
        raise ProjectError(f".cw/project.yaml is invalid: {problems}") from exc


def git_branch(directory: Path) -> str | None:
    """Current branch name, or None (detached, unborn, not a repo, git missing)."""
    try:
        done = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=directory,
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    try:
        name = done.stdout.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    return None if name in ("", "HEAD") else name


def resolve_task(
    declaration: ProjectDeclaration, directory: Path, explicit: str | None
) -> TaskResolution:
    """Explicit task first; otherwise the Git branch. Invalid explicit values raise."""
    if explicit is not None:
        task = validate_task_name(explicit)
        return TaskResolution(task, f"{declaration.project}/{task}", "explicit")
    branch = git_branch(directory)
    if branch is None:
        return TaskResolution(
            None, None, "none", "no default task (detached HEAD, no commit or no Git)"
        )
    try:
        task = validate_task_name(branch)
    except ProjectError as exc:
        return TaskResolution(
            None, None, "none", f"branch name unusable as task: {exc}"
        )
    return TaskResolution(task, f"{declaration.project}/{task}", "branch")


def resolve(
    vault: str, project_dir: Path, explicit_task: str | None = None
) -> ProjectContext:
    """The shared downgrade matrix for compile, compose and the MCP tools.

    * no declaration: ``no_project`` (callers decide whether that is acceptable);
    * invalid declaration or Vault mismatch: ProjectError, no downgrade;
    * valid declaration without a task: ``no_task_key``.
    """
    explicit = None if explicit_task is None else validate_task_name(explicit_task)
    directory = find_declaration_dir(project_dir)
    if directory is None:
        return ProjectContext(None, None, (NO_PROJECT,))
    declaration = load_declaration(directory)
    if declaration.vault != vault:
        raise ProjectError(
            f".cw/project.yaml declares vault '{declaration.vault}' but this session "
            f"is bound to '{vault}'; project features are refused"
        )
    task = resolve_task(declaration, project_dir, explicit)
    diagnostics = () if task.task_key else (NO_TASK_KEY,)
    return ProjectContext(declaration, task, diagnostics)
