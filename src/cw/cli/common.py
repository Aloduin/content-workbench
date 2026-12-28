"""Options and helpers shared by the command modules."""

import sys
from pathlib import Path
from typing import Annotated

import typer

from ..core.exceptions import WorkbenchError
from ..llm.policy import RemoteDisclosure

Home = Annotated[Path | None, typer.Option("--home", envvar="CW_HOME")]
Vault = Annotated[str | None, typer.Option("--vault", help="personal or work")]
ProjectDir = Annotated[
    Path | None,
    typer.Option(
        "--project-dir",
        help="Directory to search for .cw/project.yaml (default: current directory).",
    ),
]


def fail(exc: Exception) -> None:
    message = (
        str(exc)
        if isinstance(exc, WorkbenchError)
        else "Workspace I/O or SQLite error. Check paths and permissions."
    )
    typer.echo(f"{type(exc).__name__}: {message}", err=True)
    raise typer.Exit(1) from exc


def confirm_remote(disclosure: RemoteDisclosure) -> bool:
    typer.echo("Remote LLM call confirmation required:", err=True)
    typer.echo(f"  Vault:         {disclosure.vault}", err=True)
    typer.echo(f"  Purpose:       {disclosure.purpose}", err=True)
    typer.echo(f"  Provider:      {disclosure.provider}", err=True)
    typer.echo(f"  Model:         {disclosure.model_id}", err=True)
    typer.echo(f"  Endpoint Host: {disclosure.endpoint_host}", err=True)
    typer.echo(f"  Source Scopes: {', '.join(disclosure.source_scopes)}", err=True)
    typer.echo(f"  Documents:     {', '.join(disclosure.source_paths)}", err=True)
    # On stderr with the disclosure: stdout carries only the command's result.
    return typer.confirm(
        "Send these materials to the remote LLM provider?", default=False, err=True
    )


class TerminalConfirmer:
    """Typed confirmations on a real terminal. No --yes, no scripted answers."""

    def interactive(self) -> bool:
        return sys.stdin.isatty() and sys.stdout.isatty()

    def show(self, text: str) -> None:
        typer.echo(text)
        typer.echo("")

    def ask(self, prompt: str, expected: str) -> bool:
        return typer.prompt(prompt, default="", show_default=False).strip() == expected
