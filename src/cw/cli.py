import json
import sqlite3
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from . import indexer
from .config import bind, initialize, workspace
from .exceptions import WorkbenchError

app = typer.Typer(no_args_is_help=True, help="Local-first context asset management.")
Home = Annotated[Path | None, typer.Option("--home", envvar="CW_HOME")]
Vault = Annotated[str | None, typer.Option("--vault", help="personal or work")]


def fail(exc: Exception) -> None:
    message = (
        str(exc)
        if isinstance(exc, WorkbenchError)
        else "Workspace I/O or SQLite error. Check paths and permissions."
    )
    typer.echo(f"{type(exc).__name__}: {message}", err=True)
    raise typer.Exit(1) from exc


@app.command()
def init(home: Home = None) -> None:
    """Create the workspace, preserving existing settings and assets."""
    try:
        root = workspace(home)
        initialize(root)
        typer.echo(f"Initialized {root}")
    except (WorkbenchError, OSError, sqlite3.Error) as exc:
        fail(exc)


@app.command()
def index(
    home: Home = None,
    vault: Vault = None,
    *,
    rebuild: bool = False,
    list_docs: Annotated[
        bool,
        typer.Option(
            "--list-docs", help="Include authorized document IDs, paths and hashes."
        ),
    ] = False,
) -> None:
    """Refresh allowed assets and original document fingerprints."""
    try:
        result = indexer.index(
            bind(workspace(home), vault), rebuild, list_docs=list_docs
        )
        typer.echo(json.dumps(result, ensure_ascii=False))
    except (WorkbenchError, OSError, sqlite3.Error) as exc:
        fail(exc)


@app.command()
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
