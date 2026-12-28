"""The ``cw`` command line: every command is registered here and written in one module."""

import typer

from . import compose, distill, integrations, maintenance, review, work

app = typer.Typer(no_args_is_help=True, help="Local-first context asset management.")

# Registration order is the order in which `cw --help` lists the commands.
app.command()(maintenance.init)
app.command()(maintenance.index)
app.command("import-session")(work.import_session_cmd)
app.command()(maintenance.doctor)
app.command()(maintenance.search)
app.command()(distill.distill)
app.command("skill-test")(distill.skill_test)
app.command()(compose.compose)
app.command()(compose.promote)
app.command("read-doc")(maintenance.read_doc_cmd)
app.command("client-config")(integrations.client_config_cmd)
app.command("serve-mcp")(integrations.serve_mcp_cmd)
app.add_typer(review.review_app, name="review")
app.add_typer(work.handoff_app, name="handoff")
app.add_typer(work.state_app, name="state")
