"""Setting up, indexing, checking and reading the workspace."""

import json
import sqlite3
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from .. import doctor as diagnostics
from ..config import bind, initialize, workspace
from ..content import indexer, manifest
from ..core.exceptions import WorkbenchError
from .common import Home, ProjectDir, TerminalConfirmer, Vault, fail


def init(home: Home = None) -> None:
    """Create the workspace, preserving existing settings and assets."""
    try:
        root = workspace(home)
        initialize(root)
        typer.echo(f"Initialized {root}")
    except (WorkbenchError, OSError, sqlite3.Error) as exc:
        fail(exc)


def index(
    home: Home = None,
    vault: Vault = None,
    *,
    rebuild: bool = False,
    recover: Annotated[
        bool,
        typer.Option(
            "--recover", help="Confirm a recovery rebuild after manual repair."
        ),
    ] = False,
    list_docs: Annotated[
        bool,
        typer.Option(
            "--list-docs", help="Include authorized document IDs, paths and hashes."
        ),
    ] = False,
) -> None:
    """Refresh allowed assets and original document fingerprints."""
    try:
        binding = bind(workspace(home), vault)
        if recover:
            if not rebuild or list_docs:
                raise WorkbenchError(
                    "Use --recover with --rebuild and without --list-docs"
                )
            terminal = TerminalConfirmer()
            result = indexer.recovery_rebuild(
                binding,
                lambda name: (
                    terminal.interactive()
                    and terminal.ask(
                        f"After manual repair, type '{name}' to rebuild its index: ",
                        name,
                    )
                ),
            )
        else:
            result = indexer.index(binding, rebuild, list_docs=list_docs)
        typer.echo(json.dumps(result, ensure_ascii=False))
    except (WorkbenchError, OSError, sqlite3.Error) as exc:
        fail(exc)


def doctor(
    home: Home = None,
    vault: Vault = None,
    project_dir: ProjectDir = None,
    *,
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON.")] = False,
) -> None:
    """Read-only health check. Exit 0 pass/warnings, 1 data errors, 2 usage."""
    try:
        binding = bind(workspace(home), vault)
    except (WorkbenchError, OSError) as exc:
        typer.echo(f"{type(exc).__name__}: {exc}", err=True)
        raise typer.Exit(2) from exc
    try:
        findings = diagnostics.diagnose(binding, project_dir or Path.cwd())
    except (WorkbenchError, OSError, sqlite3.Error) as exc:
        # Unauthorized or unreadable data stops the run; it is never a warning.
        fail(exc)
    if as_json:
        typer.echo(diagnostics.render(findings))
    else:
        for item in findings:
            typer.echo(f"[{item.severity.upper()}] {item.code}: {item.message}")
    raise typer.Exit(diagnostics.exit_code(findings))


def search(
    query: str,
    home: Home = None,
    vault: Vault = None,
    asset_type: Annotated[str | None, typer.Option("--type")] = None,
    limit: int = 5,
    *,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Search indexed assets by keyword."""
    if asset_type and asset_type not in ("skill", "recipe", "background", "history"):
        raise typer.BadParameter("Expected skill, recipe, background or history")
    try:
        rows = indexer.search(bind(workspace(home), vault), query, asset_type, limit)
    except (WorkbenchError, OSError, sqlite3.Error) as exc:
        fail(exc)
    if as_json:
        typer.echo(json.dumps(rows, ensure_ascii=False))
        return
    table = Table("ID", "Vault", "Type", "Status", "Title", "Tokens (est.)")
    for row in rows:
        table.add_row(
            *(
                str(row[k])
                for k in ("id", "vault", "type", "status", "title", "token_estimate")
            )
        )
    Console(markup=False, highlight=False).print(table)


def read_doc_cmd(
    doc_id: Annotated[str, typer.Argument(help="Indexed document ID")],
    home: Home = None,
    vault: Vault = None,
    heading: Annotated[str | None, typer.Option("--heading")] = None,
    start_line: Annotated[int | None, typer.Option("--start-line")] = None,
    end_line: Annotated[int | None, typer.Option("--end-line")] = None,
    start_page: Annotated[int | None, typer.Option("--start-page")] = None,
    end_page: Annotated[int | None, typer.Option("--end-page")] = None,
    start_paragraph: Annotated[int | None, typer.Option("--start-paragraph")] = None,
    end_paragraph: Annotated[int | None, typer.Option("--end-paragraph")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Read an authorized, localized excerpt from an indexed document."""
    try:
        binding = bind(workspace(home), vault)
        res = manifest.read_doc(
            binding,
            doc_id,
            heading=heading,
            start_line=start_line,
            end_line=end_line,
            start_page=start_page,
            end_page=end_page,
            start_paragraph=start_paragraph,
            end_paragraph=end_paragraph,
        )
    except (WorkbenchError, OSError, sqlite3.Error) as exc:
        fail(exc)
    if as_json:
        typer.echo(json.dumps(res.model_dump(mode="json"), ensure_ascii=False))
        return
    typer.echo(
        f"[{res.trust_level}] {res.doc_id} ({res.relative_path}) "
        f"locator={res.locator} hash={res.content_hash}"
    )
    typer.echo(res.notice)
    typer.echo("---")
    typer.echo(res.content)
