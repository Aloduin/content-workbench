"""Connecting MCP clients."""

import sqlite3
from pathlib import Path
from typing import Annotated

import typer

from .. import clients, mcp_server
from ..config import bind, workspace
from ..core.exceptions import WorkbenchError
from .common import Home, ProjectDir, Vault, fail


def client_config_cmd(
    client: Annotated[str, typer.Argument(help="claude-code or codex")],
    vault: Vault = None,
) -> None:
    """Print an MCP configuration snippet and agent guidance. Writes nothing."""
    if client not in ("claude-code", "codex"):
        raise typer.BadParameter("Expected claude-code or codex")
    if vault not in ("personal", "work"):
        raise typer.BadParameter("Select --vault personal or --vault work")
    typer.echo(clients.render_client_config(client, vault))  # type: ignore[arg-type]


def serve_mcp_cmd(
    home: Home = None,
    vault: Vault = None,
    project_dir: ProjectDir = None,
) -> None:
    """Start a FastMCP stdio server permanently bound to a single Vault."""
    try:
        binding = bind(workspace(home), vault)
        mcp_server.serve_mcp(binding, project_dir or Path.cwd())
    except (WorkbenchError, OSError, sqlite3.Error) as exc:
        fail(exc)
