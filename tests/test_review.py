import hashlib
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from cw.cli import app
from cw.cli.common import TerminalConfirmer
from cw.config import bind, initialize
from cw.content import review
from cw.content.indexer import index
from cw.content.skill_eval import CaseEvalResult, SkillEvalReport, StaticCheckReport
from cw.context.compiler import compile_context
from cw.context.schema import CompileRequest
from cw.core import operations
from cw.core.database import database
from cw.core.exceptions import OperationBusyError, OperationPendingError, ReviewError
from cw.core.hashing import digest
from cw.core.models import HEADINGS

runner = CliRunner()


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("CW_HOME", str(tmp_path))
    initialize(tmp_path)
    monkeypatch.setattr(review, "fault", None)
    return tmp_path


class Fake:
    """Scriptable confirmer. By default every typed confirmation is answered correctly."""

    def __init__(self, answers=None, *, interactive=True, on_ask=None):
        self.answers = answers
        self.is_interactive = interactive
        self.on_ask = on_ask
        self.shown: list[str] = []
        self.prompts: list[tuple[str, str]] = []

    def interactive(self):
        return self.is_interactive

    def show(self, text):
        self.shown.append(text)

    def ask(self, prompt, expected):
        self.prompts.append((prompt, expected))
        if self.on_ask:
            self.on_ask(len(self.prompts))
        if self.answers is None:
            return True
        return self.answers[len(self.prompts) - 1]


# ------------------------------------------------------------------ fixtures


def put(home, rel, data, body=""):
    path = home / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    header = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
    path.write_text(
        header if path.suffix == ".yaml" else f"---\n{header}---\n{body}",
        encoding="utf8",
    )
    return path


def hist(key, status, *, previous=None, project="demo", decision="决策"):
    data = {
        "id": key,
        "type": "history",
        "title": f"快照 {key}",
        "project": project,
        "snapshot_date": "2026-12-16",
        "status": status,
        "source_sessions": [],
        "decisions": [
            {"id": "d1", "status": "active", "date": "2026-12-15", "summary": decision}
        ],
        "open_tasks": [],
    }
    if previous:
        data["previous_snapshot_id"] = previous
    return data


RECIPE_TEXT = """\
# keep this comment
id: r-hist
type: recipe
name: "配方"
description: "mentions h-old in prose"
status: active
default_target: mcp_agent
token_budget: {total: 8000, l1_max: 4500, l2_manifest_max: 1000, l3_digest_max: 2500, reserve: {security_notice: 150, current_task: 800, xml_overhead: 250}}
l1_assets:
  histories:
    - id: "h-old"   # current snapshot
      required: true
    - {id: h-other, required: false}
l2_sources: []
l3_policy: {mode: "off", provider: local, model_id: m, prompt_version: v1}
output_requirements: []
"""


def recipe_files(home):
    first = home / "vaults/work/recipes/r-hist.yaml"
    first.write_bytes(RECIPE_TEXT.encode())
    second = home / "vaults/work/recipes/r-two.yaml"
    second.write_bytes(
        RECIPE_TEXT.replace("r-hist", "r-two").replace("\n", "\r\n").encode()
    )
    return first, second


@pytest.fixture
def world(home):
    """work Vault: active h-old, draft h-new succeeding it, two Recipes using h-old."""
    put(
        home,
        "vaults/work/histories/h-old.md",
        hist("h-old", "active", decision="旧决策XYZ"),
        "旧正文",
    )
    put(
        home,
        "vaults/work/histories/h-other.md",
        hist("h-other", "active", project="other"),
    )
    put(
        home,
        "vaults/work/histories/drafts/h-new.md",
        hist("h-new", "draft", previous="h-old", decision="新决策ABC"),
        "新正文",
    )
    recipe_files(home)
    binding = bind(home, "work")
    index(binding)
    return binding


def snapshot(home: Path, *folders: str) -> dict[str, str]:
    result = {}
    for folder in folders:
        root = home / folder
        for path in sorted(root.rglob("*")) if root.exists() else []:
            if path.is_file():
                result[path.relative_to(home).as_posix()] = hashlib.sha256(
                    path.read_bytes()
                ).hexdigest()
    return result


STATE = ("vaults", "index", "packages")


def doctor(home, vault="work"):
    result = runner.invoke(
        app, ["doctor", "--vault", vault, "--json", "--home", str(home)]
    )
    return result, json.loads(result.stdout) if result.stdout.strip() else None


def actives(binding):
    with database(binding.home) as db:
        return sorted(
            r["id"]
            for r in db.execute(
                "SELECT id FROM assets_meta WHERE vault=? AND type='history' "
                "AND status='active'",
                (binding.vault,),
            )
        )


# --------------------------------------------------------- history approval


def test_history_approval_switches_snapshot_and_recipes_exactly(world, home):
    before = snapshot(home, *STATE)
    old_recipe = (home / "vaults/work/recipes/r-hist.yaml").read_text("utf8")
    crlf_recipe = (home / "vaults/work/recipes/r-two.yaml").read_bytes()
    draft_text = (home / "vaults/work/histories/drafts/h-new.md").read_text("utf8")
    confirmer = Fake()
    outcome = review.approve(world, "h-new", confirmer)
    assert [q for _, q in confirmer.prompts] == ["h-new", "replace 2"]
    assert operations.pending(world) == []
    assert actives(world) == ["h-new", "h-other"]
    after = snapshot(home, *STATE)
    changed = {p for p in before | after if before.get(p) != after.get(p)}
    assert changed - {"index/context.db"} == {
        "vaults/work/histories/h-old.md",
        "vaults/work/histories/h-new.md",
        "vaults/work/histories/drafts/h-new.md",
        "vaults/work/recipes/r-hist.yaml",
        "vaults/work/recipes/r-two.yaml",
    }
    assert not (home / "vaults/work/histories/drafts/h-new.md").exists()
    assert "status: archived" in (home / "vaults/work/histories/h-old.md").read_text(
        "utf8"
    )
    new_text = (home / "vaults/work/histories/h-new.md").read_text("utf8")
    assert new_text == draft_text.replace("status: draft", "status: active")
    # Only the scalar changed: comment, quotes, flow items, prose and CRLF survive.
    assert (home / "vaults/work/recipes/r-hist.yaml").read_text(
        "utf8"
    ) == old_recipe.replace('- id: "h-old"', '- id: "h-new"')
    assert (
        home / "vaults/work/recipes/r-two.yaml"
    ).read_bytes() == crlf_recipe.replace(b'- id: "h-old"', b'- id: "h-new"')
    assert outcome.operation_id.startswith("op-")


def test_next_compile_uses_the_new_decision(world, home):
    review.approve(world, "h-new", Fake())
    result = compile_context(
        world,
        CompileRequest(task_prompt="继续", recipe_id="r-hist"),
        save_package=False,
    )
    assert "新决策ABC" in result.rendered_context
    assert "旧决策XYZ" not in result.rendered_context


def test_first_snapshot_needs_no_previous(home):
    put(home, "vaults/work/histories/drafts/h-first.md", hist("h-first", "draft"))
    binding = bind(home, "work")
    index(binding)
    confirmer = Fake()
    review.approve(binding, "h-first", confirmer)
    assert [q for _, q in confirmer.prompts] == ["h-first"]
    assert actives(binding) == ["h-first"]


@pytest.mark.parametrize(
    ("setup", "message"),
    [
        ("mismatch", "not the single active"),
        ("first_but_active", "already has an active snapshot"),
        ("two_active", "not the single active"),
        ("target_exists", "Target already exists"),
    ],
)
def test_history_preconditions_abort_without_changes(home, setup, message):
    put(home, "vaults/work/histories/h-old.md", hist("h-old", "active"))
    previous = "h-old"
    if setup == "mismatch":
        put(home, "vaults/work/histories/h-older.md", hist("h-older", "archived"))
        previous = "h-older"
    if setup == "first_but_active":
        previous = None
    if setup == "two_active":
        put(home, "vaults/work/histories/h-b.md", hist("h-b", "active"))
    if setup == "target_exists":
        # A valid asset with another ID already occupies the planned file name.
        put(home, "vaults/work/histories/h-new.md", hist("h-zzz", "archived"))
    put(
        home,
        "vaults/work/histories/drafts/h-new.md",
        hist("h-new", "draft", previous=previous),
    )
    binding = bind(home, "work")
    index_before = snapshot(home, "vaults")
    with pytest.raises(ReviewError, match=message):
        review.approve(binding, "h-new", Fake())
    assert snapshot(home, "vaults") == index_before
    assert operations.pending(binding) == []


# ------------------------------------------------------------ confirmations


def test_non_interactive_use_is_refused(world, home):
    before = snapshot(home, *STATE)
    with pytest.raises(ReviewError, match="interactive terminal"):
        review.approve(world, "h-new", Fake(interactive=False))
    with pytest.raises(ReviewError, match="interactive terminal"):
        review.reject(world, "h-new", Fake(interactive=False))
    assert snapshot(home, *STATE) == before
    assert not operations.pending(world)


def test_cli_refuses_without_a_terminal_and_has_no_yes_flag(world, home):
    before = snapshot(home, *STATE)
    result = runner.invoke(
        app,
        ["review", "approve", "h-new", "--vault", "work", "--home", str(home)],
        input="h-new\nreplace 2\n",
    )
    assert result.exit_code == 1
    assert "interactive terminal" in result.stderr
    assert snapshot(home, *STATE) == before
    result = runner.invoke(
        app,
        ["review", "approve", "h-new", "--vault", "work", "--home", str(home), "--yes"],
    )
    assert result.exit_code == 2


def test_cli_approves_on_a_terminal_and_rejects_a_wrong_id(world, home, monkeypatch):
    monkeypatch.setattr(TerminalConfirmer, "interactive", lambda self: True)
    args = ["review", "approve", "h-new", "--vault", "work", "--home", str(home)]
    before = snapshot(home, *STATE)
    result = runner.invoke(app, args, input="wrong\n")
    assert result.exit_code == 1
    assert snapshot(home, *STATE) == before
    result = runner.invoke(app, args, input="h-new\nreplace 2\n")
    assert result.exit_code == 0, result.output
    assert actives(world) == ["h-new", "h-other"]


@pytest.mark.parametrize("decline_at", [0, 1])
def test_declined_confirmation_changes_nothing(world, home, decline_at):
    answers = [True, True]
    answers[decline_at] = False
    before = snapshot(home, *STATE)
    with pytest.raises(ReviewError, match="declined"):
        review.approve(world, "h-new", Fake(answers))
    assert snapshot(home, *STATE) == before
    assert operations.pending(world) == []


@pytest.mark.parametrize("target", ["draft", "recipe", "previous"])
def test_changes_during_review_abort_before_any_write(world, home, target):
    paths = {
        "draft": home / "vaults/work/histories/drafts/h-new.md",
        "recipe": home / "vaults/work/recipes/r-two.yaml",
        "previous": home / "vaults/work/histories/h-old.md",
    }

    def tamper(count):
        if count == 2:
            path = paths[target]
            path.write_bytes(path.read_bytes() + b"\n# edited meanwhile\n")

    before = snapshot(home, "packages")
    with pytest.raises(
        ReviewError, match="changed during review|Fix invalid|not the single"
    ):
        review.approve(world, "h-new", Fake(on_ask=tamper))
    assert operations.pending(world) == []
    assert snapshot(home, "packages") == before
    assert (home / "vaults/work/histories/drafts/h-new.md").exists()


def test_recipe_added_during_review_is_noticed(world, home):
    def add_recipe(count):
        if count == 2:
            text = RECIPE_TEXT.replace("r-hist", "r-late")
            (home / "vaults/work/recipes/r-late.yaml").write_text(text, "utf8")

    with pytest.raises(ReviewError, match="changed during review"):
        review.approve(world, "h-new", Fake(on_ask=add_recipe))
    assert (home / "vaults/work/histories/drafts/h-new.md").exists()


# ------------------------------------------------------------ concurrency


HOLDER = """
import sys
from pathlib import Path
from cw.core import operations
from cw.config import bind
with operations.vault_lock(bind(Path(sys.argv[1]), "work")):
    print("ready", flush=True)
    sys.stdin.read()
"""

APPROVER = """
import sys
from pathlib import Path
from cw.content import review
from cw.config import bind
class C:
    def interactive(self): return True
    def show(self, text): pass
    def ask(self, prompt, expected): return True
try:
    review.approve(bind(Path(sys.argv[1]), "work"), sys.argv[2], C())
except Exception as exc:
    print("FAIL", type(exc).__name__)
    sys.exit(3)
print("OK")
"""


def test_lock_is_exclusive_across_processes_and_blocks_index(world, home):
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(home)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "ready"
        with pytest.raises(OperationBusyError):
            review.approve(world, "h-new", Fake())
        with pytest.raises(OperationBusyError):
            index(world)
        assert (home / "vaults/work/histories/drafts/h-new.md").exists()
    finally:
        holder.stdin.close()
        holder.wait(timeout=20)
    index(world)  # released with the process, no stale lock


def test_two_processes_approving_the_same_predecessor_succeed_once(home):
    put(home, "vaults/work/histories/h-old.md", hist("h-old", "active"))
    for name in ("h-a", "h-b"):
        put(
            home,
            f"vaults/work/histories/drafts/{name}.md",
            hist(name, "draft", previous="h-old"),
        )
    binding = bind(home, "work")
    index(binding)
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", APPROVER, str(home), name],
            stdout=subprocess.PIPE,
            text=True,
        )
        for name in ("h-a", "h-b")
    ]
    outputs = [p.communicate(timeout=60)[0].strip() for p in procs]
    assert sorted(o.split()[0] for o in outputs) == ["FAIL", "OK"]
    assert len(actives(binding)) == 1
    assert operations.pending(binding) == []
    result, payload = doctor(home)
    assert result.exit_code == 0, payload


def test_reentrant_inside_one_process(world):
    with operations.vault_lock(world), operations.vault_lock(world):
        pass


# ------------------------------------------------------ crash and recovery

POINTS = (
    ["after_record"]
    + [
        f"{kind}_{n}"
        for n in range(5)
        for kind in ("before_step", "after_write", "after_step")
    ]
    + ["before_index", "after_index", "before_clear"]
)


def roll(home, forward: bool):
    folder = home / "operations/work"
    for record_path in sorted(folder.glob("op-*.json")):
        record = json.loads(record_path.read_text("utf8"))
        for step in record["steps"]:
            target = home / step["path"]
            text = step["after_text"] if forward else step["before_text"]
            if text is None:
                target.unlink(missing_ok=True)
            else:
                target.write_bytes(text.encode("utf-8"))
        record_path.unlink()


@pytest.mark.parametrize("point", POINTS)
@pytest.mark.parametrize("forward", [True, False], ids=["forward", "back"])
def test_interruption_is_blocking_diagnosable_and_recoverable(
    world, home, monkeypatch, point, forward
):
    original = snapshot(home, "vaults")

    def crash(name):
        if name == point:
            raise RuntimeError("injected crash")

    monkeypatch.setattr(review, "fault", crash)
    with pytest.raises(ReviewError, match="did not finish"):
        review.approve(world, "h-new", Fake())
    monkeypatch.setattr(review, "fault", None)

    assert len(operations.pending(world)) == 1
    with pytest.raises(OperationPendingError):
        compile_context(world, CompileRequest(task_prompt="x"), save_package=False)
    with pytest.raises(OperationPendingError):
        review.approve(world, "h-new", Fake())

    before = snapshot(home, *STATE, "operations")
    result, payload = doctor(home)
    assert result.exit_code == 1
    message = next(
        f["message"] for f in payload["findings"] if f["code"] == "operation_incomplete"
    )
    assert "step 1" in message and ("original" in message or "planned" in message)
    assert snapshot(home, *STATE, "operations") == before

    # Maintainer recovery: finish or undo from the record, rebuild, verify, clear.
    roll(home, forward)
    index(world, rebuild=True)
    assert operations.pending(world) == []
    result, payload = doctor(home)
    assert result.exit_code == 0, payload
    if forward:
        assert actives(world) == ["h-new", "h-other"]
        assert not (home / "vaults/work/histories/drafts/h-new.md").exists()
    else:
        assert actives(world) == ["h-old", "h-other"]
        assert snapshot(home, "vaults") == original


def test_doctor_classifies_each_step(world, home, monkeypatch):
    def crash(name):
        if name == "after_write_1":
            raise RuntimeError("boom")

    monkeypatch.setattr(review, "fault", crash)
    with pytest.raises(ReviewError):
        review.approve(world, "h-new", Fake())
    (home / "vaults/work/recipes/r-two.yaml").write_text("tampered", "utf8")
    lines = operations.describe_pending(world)
    states = [line.split(": ")[-1] for line in lines if line.startswith("  step")]
    assert states == ["planned", "planned", "original", "original", "unexpected"]


def test_unreadable_record_is_reported_and_still_blocks(world, home):
    folder = home / "operations/work"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "op-bad.json").write_text("{not json", "utf8")
    assert "unreadable" in operations.describe_pending(world)[0]
    with pytest.raises(OperationPendingError):
        review.approve(world, "h-new", Fake())
    result, _ = doctor(home)
    assert result.exit_code == 1


# ----------------------------------------------------- background and skill


def background(key="bg-1", status="draft"):
    return {
        "id": key,
        "type": "background",
        "title": "背景",
        "project": "demo",
        "scope": "overview",
        "status": status,
        "updated_at": "2026-12-16",
    }


def skill_data(key="sk-1", status="draft", version="1.0.0"):
    return {
        "id": key,
        "type": "skill",
        "title": "技能",
        "version": version,
        "status": status,
        "source_course": "course",
        "source_refs": [],
    }


SKILL_BODY = "\n".join(f"## {h}\n内容" for h in HEADINGS)


def write_report(
    home,
    skill_path,
    *,
    skill_id="sk-1",
    passed=True,
    static_only=False,
    version="1.0.0",
    content_hash=None,
    suite_hash="sha256:" + "a" * 64,
    when="2026-12-20T10:00:00+00:00",
    rejected=False,
    suffix="aaaaaa",
):
    stamp = datetime.fromisoformat(when).astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    rel = f"packages/work/skill_evals/{skill_id}-{stamp}-{suffix}.json"
    report = SkillEvalReport(
        skill_id=skill_id,
        skill_vault="work",
        skill_path=skill_path,
        skill_version=version,
        skill_status="draft",
        skill_content_hash=content_hash or digest((home / skill_path).read_bytes()),
        suite_path="suite.yaml",
        suite_hash=suite_hash,
        executed_at=when,
        static_only=static_only,
        static_checks=StaticCheckReport(
            schema_valid=True,
            required_headings_present=True,
            empty_headings=[],
            source_policy_valid=True,
            version_matches_suite=True,
            case_types_covered=["applicable", "boundary", "non_applicable"],
            missing_case_types=[],
            passed=True,
        ),
        cases=[]
        if static_only
        else [
            CaseEvalResult(
                name="c",
                type="applicable",
                output="o",
                missing_required=[],
                forbidden_found=[] if passed else ["bad"],
                auto_passed=passed,
            )
        ],
        saved_report_path=rel,
    )
    if rejected:
        report.human_review.status = "rejected"
    path = home / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(report.model_dump_json(), "utf8")
    return rel


SKILL_REL = "vaults/work/skills/sk-1.md"


@pytest.fixture
def skill_world(home):
    put(home, SKILL_REL, skill_data(), SKILL_BODY)
    binding = bind(home, "work")
    index(binding)
    return binding


def prompts(confirmer):
    return [q for _, q in confirmer.prompts]


def test_background_approval_edits_only_the_status_line(home):
    path = home / "vaults/work/backgrounds/bg-1.md"
    path.write_bytes(
        (
            "---\r\n# note\r\nid: bg-1\r\ntype: background\r\ntitle: 背景\r\n"
            "project: demo\r\nscope: overview\r\nstatus: 'draft'  # review me\r\n"
            "updated_at: '2026-12-16'\r\n---\r\n正文 status: draft\r\n"
        ).encode()
    )
    binding = bind(home, "work")
    index(binding)
    review.approve(binding, "bg-1", Fake())
    assert path.read_bytes() == path.read_bytes().replace(b"'active'", b"'active'")
    expected = (
        "---\r\n# note\r\nid: bg-1\r\ntype: background\r\ntitle: 背景\r\n"
        "project: demo\r\nscope: overview\r\nstatus: 'active'  # review me\r\n"
        "updated_at: '2026-12-16'\r\n---\r\n正文 status: draft\r\n"
    ).encode()
    assert path.read_bytes() == expected


@pytest.mark.parametrize(
    ("state", "extra_prompts"),
    [("passed", 1), ("missing", 2), ("stale", 2), ("static_only", 2)],
)
def test_skill_prompts_follow_the_test_state(skill_world, home, state, extra_prompts):
    if state == "passed":
        write_report(home, SKILL_REL)
    elif state == "stale":
        write_report(home, SKILL_REL, content_hash="sha256:" + "b" * 64)
    elif state == "static_only":
        write_report(home, SKILL_REL, static_only=True)
    confirmer = Fake()
    review.approve(skill_world, "sk-1", confirmer)
    assert len(confirmer.prompts) == extra_prompts
    assert "verified" in (home / SKILL_REL).read_text("utf8")
    if extra_prompts == 2:
        assert "without one" in confirmer.prompts[1][0]


def test_failed_skill_test_blocks_even_with_an_older_pass(skill_world, home):
    write_report(home, SKILL_REL, when="2026-12-19T10:00:00+00:00", suffix="aaaaaa")
    write_report(
        home, SKILL_REL, passed=False, when="2026-12-20T10:00:00+00:00", suffix="bbbbbb"
    )
    before = snapshot(home, "vaults")
    with pytest.raises(ReviewError, match="test failed"):
        review.approve(skill_world, "sk-1", Fake())
    assert snapshot(home, "vaults") == before


def test_human_rejection_in_report_counts_as_failed(skill_world, home):
    write_report(home, SKILL_REL, rejected=True)
    with pytest.raises(ReviewError, match="test failed"):
        review.approve(skill_world, "sk-1", Fake())


def test_report_for_changed_content_or_version_is_stale_not_valid(skill_world, home):
    write_report(home, SKILL_REL)
    path = home / SKILL_REL
    path.write_text(path.read_text("utf8") + "\n追加内容\n", "utf8")
    entries = review.scan_vault(skill_world)
    assert (
        review.skill_test(skill_world, review.find_draft(entries, "sk-1")).status
        == "stale"
    )
    write_report(home, SKILL_REL, version="2.0.0", suffix="cccccc")
    assert (
        review.skill_test(skill_world, review.find_draft(entries, "sk-1")).status
        == "stale"
    )


def test_suite_hash_pins_the_report(skill_world, home, tmp_path):
    write_report(home, SKILL_REL, suite_hash="sha256:" + "a" * 64)
    entries = review.scan_vault(skill_world)
    draft = review.find_draft(entries, "sk-1")
    assert (
        review.skill_test(skill_world, draft, "sha256:" + "a" * 64).status == "passed"
    )
    assert review.skill_test(skill_world, draft, "sha256:" + "c" * 64).status == "stale"


def test_corrupt_report_is_an_error_not_missing(skill_world, home):
    folder = home / "packages/work/skill_evals"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "sk-1-20261220T100000Z-aaaaaa.json").write_text("{broken", "utf8")
    with pytest.raises(ReviewError, match="corrupt"):
        review.approve(skill_world, "sk-1", Fake())
    (folder / "unrelated.json").write_text("{broken", "utf8")  # other names ignored


def test_static_failure_refuses_approval(home):
    put(home, SKILL_REL, skill_data(), SKILL_BODY.replace("内容", "", 1))
    binding = bind(home, "work")
    with pytest.raises(ReviewError, match="Static checks failed"):
        review.approve(binding, "sk-1", Fake())


def test_reject_marks_status_and_hides_from_list(home, world):
    put(home, "vaults/work/backgrounds/bg-1.md", background(), "正文")
    put(home, SKILL_REL, skill_data(), SKILL_BODY)
    index(world)
    for key in ("bg-1", "sk-1", "h-new"):
        review.reject(world, key, Fake())
    assert "status: archived" in (home / "vaults/work/backgrounds/bg-1.md").read_text(
        "utf8"
    )
    assert "status: deprecated" in (home / SKILL_REL).read_text("utf8")
    # History drafts stay in drafts/ and are marked archived.
    assert "status: archived" in (
        home / "vaults/work/histories/drafts/h-new.md"
    ).read_text("utf8")
    assert review.list_drafts(world) == []
    for key in ("bg-1", "sk-1", "h-new"):
        with pytest.raises(ReviewError, match="not a reviewable draft"):
            review.reject(world, key, Fake())
    with pytest.raises(ReviewError, match="not a reviewable draft"):
        review.approve(world, "h-old", Fake())


def test_other_vault_drafts_are_invisible(home):
    put(home, "vaults/personal/backgrounds/bg-p.md", background("bg-p"), "私有")
    work = bind(home, "work")
    with pytest.raises(ReviewError, match="not found"):
        review.approve(work, "bg-p", Fake())
    assert review.list_drafts(work) == []


# --------------------------------------------------------------- list, show


def test_list_and_show_are_read_only_and_need_no_terminal(world, home):
    put(home, "vaults/work/backgrounds/bg-1.md", background(), "正文")
    put(home, SKILL_REL, skill_data(), SKILL_BODY)
    index(world)
    write_report(home, SKILL_REL)
    before = snapshot(home, *STATE)
    base = ["--vault", "work", "--home", str(home)]
    result = runner.invoke(app, ["review", "list", *base, "--json"])
    rows = {r["id"]: r for r in json.loads(result.stdout)}
    assert set(rows) == {"bg-1", "sk-1", "h-new"}
    assert rows["sk-1"]["skill_test"] == "passed"
    assert rows["h-new"]["project"] == "demo"
    only = runner.invoke(app, ["review", "list", *base, "--type", "skill", "--json"])
    assert [r["id"] for r in json.loads(only.stdout)] == ["sk-1"]
    assert (
        runner.invoke(app, ["review", "list", *base, "--type", "nope"]).exit_code == 1
    )
    table = runner.invoke(app, ["review", "list", *base])
    assert table.exit_code == 0 and "sk-1" in table.stdout
    shown = runner.invoke(app, ["review", "show", "h-new", *base])
    assert shown.exit_code == 0
    assert "Diff against vaults/work/histories/h-old.md" in shown.stdout
    assert "+id: h-new" in shown.stdout
    assert (
        digest((home / "vaults/work/histories/drafts/h-new.md").read_bytes())
        in shown.stdout
    )
    skill = runner.invoke(app, ["review", "show", "sk-1", *base])
    assert "Skill test: passed" in skill.stdout and "Static:  passed" in skill.stdout
    assert runner.invoke(app, ["review", "show", "h-old", *base]).exit_code == 1
    assert snapshot(home, *STATE) == before


def test_list_shows_brackets_in_a_draft_as_plain_text(home):
    data = background() | {"project": "demo [/] [red]x"}
    put(home, "vaults/work/backgrounds/bg-1.md", data, "正文")

    result = runner.invoke(
        app,
        ["review", "list", "--vault", "work", "--home", str(home)],
        env={"COLUMNS": "200"},
    )

    assert result.exit_code == 0, result.exception
    assert "demo [/] [red]x" in result.stdout


def test_review_is_not_exposed_through_mcp(world):
    from cw import mcp_server

    assert not hasattr(mcp_server, "review")
    assert not hasattr(mcp_server, "operations")


# ------------------------------------------------------------ yaml editing


def test_yaml_edit_refuses_ambiguous_references():
    from cw.content.yamledit import replace_history_refs

    anchored = "l1_assets:\n  histories:\n    - id: &a h-old\n    - id: *a\n"
    with pytest.raises(ReviewError, match="unambiguously"):
        replace_history_refs(anchored, "h-old", "h-new")
    block = "l1_assets:\n  histories:\n    - id: |-\n        h-old\n"
    with pytest.raises(ReviewError, match="unambiguously"):
        replace_history_refs(block, "h-old", "h-new")


def test_yaml_edit_quotes_ids_that_would_change_type():
    from cw.content.yamledit import replace_history_refs

    text, edits = replace_history_refs(
        "l1_assets:\n  histories:\n    - id: h-old\n", "h-old", "123"
    )
    assert yaml.safe_load(text)["l1_assets"]["histories"][0]["id"] == "123"
    assert edits[0].line == 3


def test_yaml_edit_preserves_bom_and_other_references():
    from cw.content.yamledit import replace_history_refs

    text = (
        "\ufeffl1_assets:\n  histories:\n    - id: h-old\n    - id: h-old2\n"
        "  skills:\n    - id: h-old\n"
    )
    new, edits = replace_history_refs(text, "h-old", "h-new")
    assert new == text.replace(
        "- id: h-old\n    - id: h-old2", "- id: h-new\n    - id: h-old2"
    )
    assert len(edits) == 1


def test_operation_lock_file_is_local_and_reusable(world, home):
    review.approve(world, "h-new", Fake())
    assert (home / "operations/work.lock").exists()
    with operations.vault_lock(world):
        pass


@pytest.mark.parametrize(
    ("owner", "path"),
    [
        ("personal", "vaults/work/backgrounds/a.md"),
        ("work", "vaults/personal/backgrounds/private.md"),
        ("work", "vaults/shared/skills/shared.md"),
        ("work", "sources/work/documents/a.md"),
        ("work", "config/settings.yaml"),
    ],
)
def test_record_cannot_read_foreign_files(world, home, owner, path, monkeypatch):
    from cw.core.exceptions import VaultAccessError

    log = operations.OperationLog.begin(world, "approve", "x", [])
    raw = log.record.model_dump()
    raw.update(
        vault=owner,
        steps=[
            {
                "path": path,
                "action": "replace",
                "before_hash": None,
                "after_hash": None,
                "before_text": None,
                "after_text": None,
            }
        ],
    )
    log.path.write_text(json.dumps(raw), "utf8")
    read = Path.read_bytes

    def guarded(p):
        assert p != home / path
        return read(p)

    monkeypatch.setattr(Path, "read_bytes", guarded)
    with pytest.raises(VaultAccessError):
        operations.describe_pending(world)


def test_threads_cannot_borrow_lock(world):
    from concurrent.futures import ThreadPoolExecutor

    with (
        operations.vault_lock(world),
        ThreadPoolExecutor(1) as pool,
        pytest.raises(OperationBusyError),
    ):
        pool.submit(index, world).result(timeout=5)


def test_compile_holds_lock_during_snapshot(world, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from cw.context import loading

    original = loading._load_asset_from_db
    checked = []

    def during_read(*args, **kwargs):
        if not checked:
            with ThreadPoolExecutor(1) as pool, pytest.raises(OperationBusyError):
                pool.submit(review.approve, world, "h-new", Fake()).result(timeout=8)
            checked.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(loading, "_load_asset_from_db", during_read)
    result = compile_context(
        world, CompileRequest(task_prompt="x", recipe_id="r-hist"), save_package=False
    )
    assert checked and "旧决策XYZ" in result.rendered_context


@pytest.mark.parametrize(
    "target", ["histories/h-new.md", "recipes/r-hist.yaml", "index"]
)
def test_final_hash_mismatch_keeps_record(world, home, monkeypatch, target):
    def change(point):
        if point == "before_clear":
            if target == "index":
                with database(home) as db:
                    db.execute(
                        "UPDATE assets_meta SET content_hash='bad' WHERE id='h-new'"
                    )
            else:
                with (home / "vaults/work" / target).open("ab") as stream:
                    stream.write(b"\n# changed\n")

    monkeypatch.setattr(review, "fault", change)
    with pytest.raises(ReviewError, match="did not finish"):
        review.approve(world, "h-new", Fake())
    assert operations.pending(world)


def make_suite(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(
            {
                "skill_id": "sk-1",
                "skill_version": "1.0.0",
                "cases": [
                    {"name": k, "type": k, "prompt": "initial"}
                    for k in ("applicable", "boundary", "non_applicable")
                ],
            }
        ),
        "utf8",
    )


def test_suite_changed_during_confirmation(skill_world, home):
    suite = home / "suite.yaml"
    make_suite(suite)

    def mutate(n):
        if n == 1:
            suite.write_text(
                suite.read_text("utf8").replace("initial", "changed"), "utf8"
            )

    with pytest.raises(ReviewError, match="Inputs changed"):
        review.approve(skill_world, "sk-1", Fake(on_ask=mutate), suite_path=suite)
    assert not operations.pending(skill_world)


def test_default_suite_invalidates_old_report(skill_world, home, monkeypatch):
    monkeypatch.chdir(home)
    make_suite(home / "tests/skill_evals/sk-1.yaml")
    write_report(home, SKILL_REL)
    assert review.list_drafts(skill_world)[0]["skill_test"] == "stale"
    with pytest.raises(ReviewError, match="declined"):
        review.approve(skill_world, "sk-1", Fake(answers=[True, False]))


def test_pending_only_allows_confirmed_rebuild(world, monkeypatch):
    operations.OperationLog.begin(world, "approve", "x", [])
    for rebuild in (False, True):
        with pytest.raises(OperationPendingError):
            index(world, rebuild)
    args = ["index", "--vault", "work", "--rebuild", "--recover"]
    assert runner.invoke(app, args, input="work\n").exit_code != 0
    monkeypatch.setattr(TerminalConfirmer, "interactive", lambda self: True)
    assert runner.invoke(app, args, input="personal\n").exit_code != 0
    assert runner.invoke(app, args, input="work\n").exit_code == 0
    assert operations.pending(world)


@pytest.mark.parametrize("problem", ["recipe", "previous", "duplicate", "doc"])
def test_preflight_before_confirmation(world, home, problem):
    if problem == "recipe":
        path = home / "vaults/work/recipes/r-hist.yaml"
        path.write_text(RECIPE_TEXT.replace("h-other", "missing"), "utf8")
    elif problem == "doc":
        path = home / "vaults/work/recipes/r-hist.yaml"
        path.write_text(
            RECIPE_TEXT.replace(
                "l2_sources: []", "l2_sources: [{doc_id: missing, required: true}]"
            ),
            "utf8",
        )
    elif problem == "previous":
        put(
            home,
            "vaults/work/histories/bad.md",
            hist("bad", "archived", previous="missing"),
        )
    else:
        put(home, "vaults/work/backgrounds/dup.md", background("h-other"))
    before = snapshot(home, *STATE)
    confirmer = Fake()
    with pytest.raises(ReviewError):
        review.approve(world, "h-new", confirmer)
    assert not confirmer.prompts
    assert snapshot(home, *STATE) == before
    assert not operations.pending(world)


def test_show_includes_whole_history_and_diff(world, home):
    entries = review.scan_vault(world)
    draft = review.find_draft(entries, "h-new")
    shown = review.render_draft(world, draft, entries, None)
    assert draft.text in shown and "Diff against" in shown


def test_keyboard_interrupt_preserves_recovery_hint(world, monkeypatch):
    def interrupt(point):
        if point == "after_write_0":
            raise KeyboardInterrupt

    monkeypatch.setattr(review, "fault", interrupt)
    confirmer = Fake()
    with pytest.raises((ReviewError, KeyboardInterrupt)) as caught:
        review.approve(world, "h-new", confirmer)
    op = Path(operations.pending(world)[0]).stem
    assert op in str(caught.value) and "cw doctor" in str(caught.value)
    assert op in "\n".join(confirmer.shown)
