"""cw review: the human review of draft assets."""

import json
import sqlite3
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from ..config import bind, workspace
from ..content import review
from ..core.exceptions import WorkbenchError
from .common import Home, TerminalConfirmer, Vault, fail

review_app = typer.Typer(
    no_args_is_help=True, help="Human review of draft assets (interactive only)."
)


Suite = Annotated[
    Path | None,
    typer.Option(
        "--suite", help="Skill test suite; also pins reports to its content hash."
    ),
]


@review_app.command("list")
def review_list(
    home: Home = None,
    vault: Vault = None,
    type_: Annotated[
        str | None, typer.Option("--type", help="background, history or skill")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """List draft assets awaiting review in this Vault."""
    try:
        if type_ not in (None, "background", "history", "skill"):
            raise WorkbenchError("--type must be background, history or skill")
        rows = review.list_drafts(bind(workspace(home), vault))
        if type_:
            rows = [r for r in rows if r["type"] == type_]
    except (WorkbenchError, OSError, sqlite3.Error) as exc:
        fail(exc)
    if as_json:
        typer.echo(json.dumps(rows, ensure_ascii=False))
        return
    table = Table("ID", "Type", "Project", "Date", "Source", "Skill test")
    for row in rows:
        table.add_row(*row.values())
    Console(markup=False, highlight=False).print(table)


@review_app.command("show")
def review_show(
    asset_id: Annotated[str, typer.Argument(metavar="ID")],
    home: Home = None,
    vault: Vault = None,
    suite: Suite = None,
) -> None:
    """Show a draft in full, its checks, hash and diff against the previous version."""
    try:
        binding = bind(workspace(home), vault)
        entries = review.scan_vault(binding)
        draft = review.find_draft(entries, asset_id)
        typer.echo(review.render_draft(binding, draft, entries, suite))
    except (WorkbenchError, OSError, sqlite3.Error) as exc:
        fail(exc)


@review_app.command("approve")
def review_approve(
    asset_id: Annotated[str, typer.Argument(metavar="ID")],
    home: Home = None,
    vault: Vault = None,
    suite: Suite = None,
) -> None:
    """Publish a draft after typed confirmation on a terminal."""
    try:
        outcome = review.approve(
            bind(workspace(home), vault),
            asset_id,
            TerminalConfirmer(),
            suite_path=suite,
        )
    except (WorkbenchError, OSError, sqlite3.Error) as exc:
        fail(exc)
    typer.echo(f"Approved {asset_id} ({outcome.operation_id})")


@review_app.command("reject")
def review_reject(
    asset_id: Annotated[str, typer.Argument(metavar="ID")],
    home: Home = None,
    vault: Vault = None,
) -> None:
    """Mark a draft archived (Background, History) or deprecated (Skill)."""
    try:
        outcome = review.reject(
            bind(workspace(home), vault), asset_id, TerminalConfirmer()
        )
    except (WorkbenchError, OSError, sqlite3.Error) as exc:
        fail(exc)
    typer.echo(f"Rejected {asset_id} ({outcome.operation_id})")
