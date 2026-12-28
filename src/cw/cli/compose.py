"""Compiling Context Packages and promoting L3 digests."""

import json
import sqlite3
from pathlib import Path
from typing import Annotated

import typer
from pydantic import ValidationError
from rich.console import Console
from rich.table import Table

from ..config import bind, workspace
from ..content import cache
from ..context import compiler, delivery, schema
from ..core.exceptions import WorkbenchError
from .common import Home, ProjectDir, Vault, confirm_remote, fail

# The command line option behind each request field that can fail validation.
REQUEST_OPTIONS = {
    "task_prompt": "--task",
    "recipe_id": "--recipe",
    "add_l2_doc_ids": "--add-l2",
    "token_budget": "--token-budget",
}


def compose(
    task: Annotated[str, typer.Option("--task", help="Current task description")],
    home: Home = None,
    vault: Vault = None,
    recipe: Annotated[str | None, typer.Option("--recipe")] = None,
    target: Annotated[
        str | None, typer.Option("--target", help="mcp_agent or web_chat")
    ] = None,
    l3_mode: Annotated[
        str | None, typer.Option("--l3-mode", help="off, auto or force")
    ] = None,
    add_l1: Annotated[list[str] | None, typer.Option("--add-l1")] = None,
    add_l2: Annotated[list[str] | None, typer.Option("--add-l2")] = None,
    token_budget: Annotated[int | None, typer.Option("--token-budget")] = None,
    project_dir: ProjectDir = None,
    task_name: Annotated[
        str | None,
        typer.Option(
            "--task-name",
            help="Logical task within the declared project (default: Git branch).",
        ),
    ] = None,
    export: Annotated[Path | None, typer.Option("--export")] = None,
    work_state: Annotated[
        str,
        typer.Option(
            "--work-state", help="on or off: add the task's unreviewed handoff note."
        ),
    ] = "on",
    copy: Annotated[
        bool,
        typer.Option("--copy", help="Copy rendered_context to system clipboard."),
    ] = False,
    force: Annotated[
        bool, typer.Option("--force", help="Allow overwriting an existing export file.")
    ] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Compile a Context Package (L1 + L2/L3) with budget accounting and Debugger."""
    if target is not None and target not in ("mcp_agent", "web_chat"):
        raise typer.BadParameter("Expected mcp_agent or web_chat")
    if l3_mode is not None and l3_mode not in ("off", "auto", "force"):
        raise typer.BadParameter("Expected off, auto or force")
    if work_state not in ("on", "off"):
        raise typer.BadParameter("Expected --work-state on or off")
    try:
        binding = bind(workspace(home), vault)
        try:
            req = schema.CompileRequest(
                task_prompt=task,
                recipe_id=recipe,
                target_mode=target,  # type: ignore[arg-type]
                add_l1_ids=list(add_l1 or []),
                add_l2_doc_ids=list(add_l2 or []),
                l3_mode=l3_mode,  # type: ignore[arg-type]
                token_budget=token_budget,
                project_dir=project_dir or Path.cwd(),
                task=task_name,
                include_work_state=work_state == "on",
            )
        except ValidationError as exc:
            error = exc.errors()[0]
            field = str(error["loc"][0])
            raise typer.BadParameter(
                error["msg"], param_hint=f"'{REQUEST_OPTIONS.get(field, field)}'"
            ) from None
        result = compiler.compile_context(binding, req, confirm=confirm_remote)
        export_info: dict[str, object] | None = None
        if export is not None:
            export_info = delivery.export_rendered_context(
                binding, export, result.rendered_context, force=force
            )
            if export_info["overwritten"]:
                prev = export_info["previous_file"]
                typer.echo(
                    f"Overwrote existing file: {prev}",
                    err=True,
                )
        clipboard_info: dict[str, object] | None = None
        if copy:
            ok, err = delivery.copy_to_clipboard(result.rendered_context)
            clipboard_info = {"copied": ok, "error": err}
            if not ok:
                typer.echo(
                    f"Clipboard copy failed ({err}). Context package remains saved at {result.saved_path}.",
                    err=True,
                )
    except (WorkbenchError, OSError, sqlite3.Error) as exc:
        fail(exc)

    if as_json:
        payload = result.model_dump(mode="json")
        if export_info is not None:
            payload["export"] = export_info
        if clipboard_info is not None:
            payload["clipboard"] = clipboard_info
        typer.echo(json.dumps(payload, ensure_ascii=False))
        return

    console = Console(markup=False, highlight=False)
    dbg = result.debugger
    console.print(
        f"Package: {result.package_id} | Saved: {result.saved_path} | "
        f"Tokens (est. {dbg.tokenizer_id}): {dbg.total_tokens}/{dbg.budget_total} "
        f"({dbg.budget_used_ratio:.1%})"
    )
    table = Table("Layer", "Vault", "ID", "Status", "Tokens", "Reason")
    for item in dbg.included:
        table.add_row(
            item.layer,
            item.vault or "-",
            item.id,
            "INCLUDED",
            str(item.token_count) if item.token_count is not None else "-",
            item.reason,
        )
    for item in dbg.excluded:
        table.add_row(
            item.layer,
            item.vault or "-",
            item.id,
            "EXCLUDED",
            str(item.token_count) if item.token_count is not None else "-",
            item.reason,
        )
    console.print(table)
    for warning in dbg.warnings:
        console.print(f"WARNING: {warning}")
    if dbg.project:
        parts = [
            f"project={dbg.project['project'] or '-'}",
            f"task_key={dbg.project['task_key'] or '-'} ({dbg.project['task_source']})",
        ]
        if dbg.project["default_recipe_applied"]:
            parts.append("default_recipe applied")
        if dbg.project["diagnostics"]:
            parts.append("diagnostics=" + ",".join(dbg.project["diagnostics"]))  # type: ignore[arg-type]
        console.print("Project: " + " | ".join(parts))
    included = len(dbg.work_state.get("included", []))  # type: ignore[arg-type]
    state = [f"{included} included"] if included else []
    if dbg.work_state.get("diagnostics"):
        state.append(",".join(dbg.work_state["diagnostics"]))  # type: ignore[arg-type]
    if state:
        console.print("Work state: " + "; ".join(state))
    if export_info is not None:
        console.print(f"Exported: {export_info['exported_path']}")
    if clipboard_info is not None:
        if clipboard_info["copied"]:
            console.print("Clipboard: copied rendered_context")
        else:
            console.print(
                f"Clipboard: FAILED ({clipboard_info['error']}); use saved package or --export."
            )


def promote(
    cache_key: Annotated[str, typer.Argument(help="L3 digest cache key")],
    asset_id: Annotated[str, typer.Option("--as", help="New draft Background ID")],
    home: Home = None,
    vault: Vault = None,
    project: Annotated[str, typer.Option("--project")] = "default",
    title: Annotated[str | None, typer.Option("--title")] = None,
    scope: Annotated[str, typer.Option("--scope")] = "overview",
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Promote a vault-bound L3 cache digest into a new draft Background asset."""
    if scope not in ("overview", "architecture", "constraints", "profile"):
        raise typer.BadParameter(
            "Expected --scope overview, architecture, constraints or profile"
        )
    try:
        binding = bind(workspace(home), vault)
        res = cache.promote_l3_digest(
            binding,
            cache_key,
            asset_id=asset_id,
            project=project,
            title=title,
            scope=scope,  # type: ignore[arg-type]
        )
    except (WorkbenchError, OSError, sqlite3.Error) as exc:
        fail(exc)
    if as_json:
        typer.echo(json.dumps(res.model_dump(mode="json"), ensure_ascii=False))
        return
    typer.echo(
        f"Promoted {res.promoted_from_cache_key[:12]}... -> {res.saved_path} "
        f"(status={res.status}, refs={res.source_refs_count})"
    )
