import json
import sqlite3
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from . import distiller, indexer, skill_eval
from .config import bind, initialize, workspace
from .exceptions import WorkbenchError
from .llm import RemoteDisclosure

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


def confirm_remote(disclosure: RemoteDisclosure) -> bool:
    typer.echo("Remote LLM call confirmation required:", err=True)
    typer.echo(f"  Vault:         {disclosure.vault}", err=True)
    typer.echo(f"  Purpose:       {disclosure.purpose}", err=True)
    typer.echo(f"  Provider:      {disclosure.provider}", err=True)
    typer.echo(f"  Model:         {disclosure.model_id}", err=True)
    typer.echo(f"  Endpoint Host: {disclosure.endpoint_host}", err=True)
    typer.echo(f"  Source Scopes: {', '.join(disclosure.source_scopes)}", err=True)
    typer.echo(f"  Documents:     {', '.join(disclosure.source_paths)}", err=True)
    return typer.confirm(
        "Send these materials to the remote LLM provider?", default=False
    )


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


@app.command()
def distill(
    kind: Annotated[
        str, typer.Argument(help="Asset type to distill: skill, background or history")
    ],
    source_path: Annotated[
        str, typer.Argument(help="Relative path under sources/<scope>/")
    ],
    home: Home = None,
    vault: Vault = None,
    asset_id: Annotated[str | None, typer.Option("--id")] = None,
    project: Annotated[str | None, typer.Option("--project")] = None,
    stage: Annotated[
        str, typer.Option("--stage", help="Skill stage: 1, 2 or both")
    ] = "1",
    stage1_file: Annotated[str | None, typer.Option("--stage1-file")] = None,
    course: Annotated[str | None, typer.Option("--course")] = None,
    scope: Annotated[str | None, typer.Option("--scope")] = None,
    tool: Annotated[str, typer.Option("--tool")] = "manual",
    previous: Annotated[str | None, typer.Option("--previous")] = None,
    provider: Annotated[str | None, typer.Option("--provider")] = None,
    model: Annotated[str | None, typer.Option("--model")] = None,
) -> None:
    """Distill an authorized source file into a draft Skill, Background, or History."""
    if kind not in ("skill", "background", "history"):
        raise typer.BadParameter("Expected skill, background or history")
    if kind == "skill" and stage not in ("1", "2", "both"):
        raise typer.BadParameter("Expected --stage 1, 2 or both")
    if scope is not None and scope not in (
        "overview",
        "architecture",
        "constraints",
        "profile",
    ):
        raise typer.BadParameter(
            "Expected --scope overview, architecture, constraints or profile"
        )
    if tool not in ("claude-code", "codex", "gemini", "chatgpt", "manual"):
        raise typer.BadParameter(
            "Expected --tool claude-code, codex, gemini, chatgpt or manual"
        )
    try:
        binding = bind(workspace(home), vault)
        if kind == "skill":
            if stage == "1":
                res = distiller.distill_skill_stage1(
                    binding,
                    source_path,
                    skill_id=asset_id,
                    source_course=course,
                    provider=provider,
                    model_id=model,
                    confirm=confirm_remote,
                )
                typer.echo(json.dumps(res.model_dump(mode="json"), ensure_ascii=False))
            elif stage == "2":
                res = distiller.distill_skill_stage2(
                    binding,
                    source_path,
                    skill_id=asset_id,
                    stage1_path=stage1_file,
                    source_course=course,
                    provider=provider,
                    model_id=model,
                    confirm=confirm_remote,
                )
                typer.echo(json.dumps(res.model_dump(mode="json"), ensure_ascii=False))
            else:
                r1 = distiller.distill_skill_stage1(
                    binding,
                    source_path,
                    skill_id=asset_id,
                    source_course=course,
                    provider=provider,
                    model_id=model,
                    confirm=confirm_remote,
                )
                r2 = distiller.distill_skill_stage2(
                    binding,
                    source_path,
                    skill_id=r1.asset_id,
                    stage1_path=r1.saved_path,
                    source_course=course,
                    provider=provider,
                    model_id=model,
                    confirm=confirm_remote,
                )
                typer.echo(
                    json.dumps(
                        {
                            "stage1": r1.model_dump(mode="json"),
                            "stage2": r2.model_dump(mode="json"),
                        },
                        ensure_ascii=False,
                    )
                )
        elif kind == "background":
            res = distiller.distill_background(
                binding,
                source_path,
                project=project or "",
                asset_id=asset_id,
                scope_override=scope,  # type: ignore[arg-type]
                provider=provider,
                model_id=model,
                confirm=confirm_remote,
            )
            typer.echo(json.dumps(res.model_dump(mode="json"), ensure_ascii=False))
        else:
            res = distiller.distill_history(
                binding,
                source_path,
                project=project or "",
                asset_id=asset_id,
                tool=tool,  # type: ignore[arg-type]
                previous_snapshot_id=previous,
                provider=provider,
                model_id=model,
                confirm=confirm_remote,
            )
            typer.echo(json.dumps(res.model_dump(mode="json"), ensure_ascii=False))
    except (WorkbenchError, OSError, sqlite3.Error) as exc:
        fail(exc)


@app.command("skill-test")
def skill_test(
    skill_ref: Annotated[
        str, typer.Argument(help="Local skill ID or shared:<skill_id>")
    ],
    home: Home = None,
    vault: Vault = None,
    suite: Annotated[Path | None, typer.Option("--suite")] = None,
    static_only: Annotated[
        bool, typer.Option("--static-only", help="Run Layer 1 static checks only.")
    ] = False,
    judge: Annotated[
        bool, typer.Option("--judge", help="Run Layer 3 LLM Judge scoring.")
    ] = False,
    provider: Annotated[str | None, typer.Option("--provider")] = None,
    model: Annotated[str | None, typer.Option("--model")] = None,
    judge_provider: Annotated[str | None, typer.Option("--judge-provider")] = None,
    judge_model: Annotated[str | None, typer.Option("--judge-model")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Run three-layer Skill Testing and persist an immutable audit report."""
    try:
        binding = bind(workspace(home), vault)
        _, bare_id = binding.parse_asset_ref(skill_ref, allow_shared=True)
        suite_path = (
            suite
            if suite is not None
            else Path("tests/skill_evals") / f"{bare_id}.yaml"
        )
        report = skill_eval.evaluate_skill(
            binding,
            skill_ref,
            suite_path,
            static_only=static_only,
            run_judge=judge,
            provider=provider,
            model_id=model,
            judge_provider=judge_provider,
            judge_model_id=judge_model,
            confirm=confirm_remote,
        )
    except (WorkbenchError, OSError, sqlite3.Error) as exc:
        fail(exc)
    if as_json:
        typer.echo(json.dumps(report.model_dump(mode="json"), ensure_ascii=False))
        return
    console = Console(markup=False, highlight=False)
    static_state = "PASS" if report.static_checks.passed else "FAIL"
    console.print(
        f"Skill: {report.skill_vault}:{report.skill_id} v{report.skill_version} "
        f"(status={report.skill_status}) | Static: {static_state}"
    )
    if report.cases:
        table = Table("Case", "Type", "Auto", "Missing", "Forbidden", "Judge")
        for case in report.cases:
            judge_col = (
                json.dumps(case.judge.scores, ensure_ascii=False) if case.judge else "-"
            )
            table.add_row(
                case.name,
                case.type,
                "PASS" if case.auto_passed else "FAIL",
                ", ".join(case.missing_required) or "-",
                ", ".join(case.forbidden_found) or "-",
                judge_col,
            )
        console.print(table)
    console.print(f"Report saved: {report.saved_report_path}")
    console.print(
        "Human review: pending (LLM Judge alone cannot publish a Skill to verified)."
    )
