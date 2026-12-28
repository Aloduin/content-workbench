"""Session import, handoff notes and their promotion."""

import json
import sqlite3
from dataclasses import asdict
from pathlib import Path
from typing import Annotated

import typer

from ..config import bind, workspace
from ..core.exceptions import WorkbenchError
from ..work.from_session import handoff_from_session
from ..work.promote import promote_handoff
from ..work.session_logs import Tool
from ..work.sessions import import_session
from .common import Home, ProjectDir, TerminalConfirmer, Vault, confirm_remote, fail


def import_session_cmd(
    file: Path,
    vault: Annotated[str, typer.Option("--vault")],
    tool: Annotated[Tool, typer.Option("--tool")],
    project_dir: ProjectDir = None,
    task: str | None = None,
    home: Home = None,
):
    """Import one redacted local transcript. Review it before syncing."""
    terminal = TerminalConfirmer()

    def confirm(target):
        return terminal.interactive() and terminal.ask(
            f"Import into this task? Type {target} to confirm", target
        )

    def warn(message):
        typer.echo(message, err=True)

    try:
        result = import_session(
            bind(workspace(home), vault),
            file,
            tool,
            project_dir or Path.cwd(),
            task,
            confirm,
            warn,
        )
    except (WorkbenchError, OSError, ValueError, RuntimeError) as exc:
        fail(exc)
    typer.echo(json.dumps(result))


handoff_app = typer.Typer(
    no_args_is_help=True, help="Handoff notes generated from imported sessions."
)


@handoff_app.command("from-session")
def handoff_from_session_command(
    doc_id: Annotated[str, typer.Argument(metavar="DOC_ID")],
    vault: Annotated[str, typer.Option("--vault", help="personal or work")],
    project_dir: ProjectDir = None,
    task: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    home: Home = None,
) -> None:
    """Summarize an imported session into a new unreviewed handoff note."""
    try:
        result = handoff_from_session(
            bind(workspace(home), vault),
            doc_id,
            project_dir=project_dir or Path.cwd(),
            task=task,
            provider=provider,
            model_id=model,
            confirm=confirm_remote,
        )
    except (WorkbenchError, OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        fail(exc)
    if result.truncated:
        unit = "paragraph" if result.tool == "manual" else "message"
        lost = [
            f"{count} {unit}(s) {what}"
            for count, what in (
                (result.omitted_messages, "left out"),
                (result.shortened_messages, "shortened"),
            )
            if count
        ]
        typer.echo(
            f"Note: the session was too long to send whole ({', '.join(lost)}); "
            "check the note against what you remember.",
            err=True,
        )
    typer.echo(json.dumps(asdict(result), ensure_ascii=False))


state_app = typer.Typer(
    no_args_is_help=True, help="Unreviewed work state (handoff notes)."
)


@state_app.command("promote")
def state_promote(
    handoff_id: Annotated[str, typer.Argument(metavar="HANDOFF_ID")],
    home: Home = None,
    vault: Vault = None,
) -> None:
    """Create a History draft from one handoff note. Publishing needs cw review."""
    try:
        result = promote_handoff(bind(workspace(home), vault), handoff_id)
    except (WorkbenchError, OSError, sqlite3.Error) as exc:
        fail(exc)
    if result.expired:
        typer.echo("Note: this handoff has expired; check it is still true.", err=True)
    if result.stale_predecessor:
        typer.echo(
            "Note: this draft follows a snapshot that is no longer active, so it "
            f"cannot be approved. To regenerate it, delete {result.path} (keep a copy "
            "of any manual edits) and promote again.",
            err=True,
        )
    typer.echo(json.dumps(asdict(result), ensure_ascii=False))
