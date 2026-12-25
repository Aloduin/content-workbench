import json
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from . import (
    cache,
    clients,
    compiler,
    distiller,
    indexer,
    manifest,
    mcp_server,
    review,
    skill_eval,
)
from . import doctor as diagnostics
from .config import bind, initialize, workspace
from .exceptions import WorkbenchError
from .from_session import handoff_from_session
from .llm import RemoteDisclosure
from .promote import promote_handoff
from .session_logs import Tool
from .sessions import import_session

app = typer.Typer(no_args_is_help=True, help="Local-first context asset management.")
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


review_app = typer.Typer(
    no_args_is_help=True, help="Human review of draft assets (interactive only)."
)
app.add_typer(review_app, name="review")
Suite = Annotated[
    Path | None,
    typer.Option(
        "--suite", help="Skill test suite; also pins reports to its content hash."
    ),
]


class TerminalConfirmer:
    """Typed confirmations on a real terminal. No --yes, no scripted answers."""

    def interactive(self) -> bool:
        return sys.stdin.isatty() and sys.stdout.isatty()

    def show(self, text: str) -> None:
        typer.echo(text)
        typer.echo("")

    def ask(self, prompt: str, expected: str) -> bool:
        return typer.prompt(prompt, default="", show_default=False).strip() == expected


@app.command("import-session")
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
    Console().print(table)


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


handoff_app = typer.Typer(
    no_args_is_help=True, help="Handoff notes generated from imported sessions."
)
app.add_typer(handoff_app, name="handoff")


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
app.add_typer(state_app, name="state")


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


@app.command()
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
        suite_path = suite or skill_eval.default_suite_path(bare_id)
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


@app.command()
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
        req = compiler.CompileRequest(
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
        result = compiler.compile_context(binding, req, confirm=confirm_remote)
        export_info: dict[str, object] | None = None
        if export is not None:
            export_info = compiler.export_rendered_context(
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
            ok, err = compiler.copy_to_clipboard(result.rendered_context)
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


@app.command()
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


@app.command("read-doc")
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


@app.command("client-config")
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


@app.command("serve-mcp")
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
