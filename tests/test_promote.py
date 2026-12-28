"""V1.3 §04: promoting a handoff note into a History draft (M1.6)."""

import json
import os
from datetime import UTC, datetime

import pytest
import yaml
from typer.testing import CliRunner

from cw.cli import app
from cw.config import bind, initialize
from cw.content import review
from cw.content.indexer import index
from cw.context.compiler import compile_context
from cw.context.schema import CompileRequest
from cw.core import operations
from cw.core.exceptions import (
    OperationPendingError,
    ReviewError,
    UnsupportedFormatError,
    VaultAccessError,
    WorkbenchError,
)
from cw.core.models import load_asset
from cw.core.tokenizer import estimate_tokens
from cw.work import handoff
from cw.work.promote import promote_handoff
from cw.work.sessions import SessionMismatch, import_session

runner = CliRunner()
TASK = "feat/demo-1"
DRAFTS = "vaults/work/histories/drafts"


@pytest.fixture(autouse=True)
def warm_tokenizer():
    estimate_tokens("warm")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("CW_HOME", str(tmp_path / "home"))
    initialize(tmp_path / "home")
    monkeypatch.setattr(review, "fault", None)
    index(bind(tmp_path / "home", "work"))
    index(bind(tmp_path / "home", "personal"))
    return tmp_path / "home"


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    (path / ".cw").mkdir(parents=True)
    (path / ".cw/project.yaml").write_text(
        "format_version: 1\nvault: work\nproject: demo\n", "utf8"
    )
    return path


class Fake:
    def __init__(self, answers=None):
        self.answers = answers
        self.shown: list[str] = []
        self.prompts: list[tuple[str, str]] = []

    def interactive(self):
        return True

    def show(self, text):
        self.shown.append(text)

    def ask(self, prompt, expected):
        self.prompts.append((prompt, expected))
        if self.answers is None:
            return True
        return self.answers[len(self.prompts) - 1]


def record(home, repo, goal="提升交接单", task=TASK, **kwargs):
    previous = kwargs.pop("previous", None)
    return handoff.record_handoff(
        bind(home, "work"),
        {"goal": goal, **kwargs},
        project_dir=repo,
        task=task,
        previous_handoff_id=previous,
        tool="claude-code",
    ).id


def note_path(home, note_id, task=TASK):
    return home / handoff.task_folder("work", "demo", task) / f"{note_id}.md"


def rewrite(path, **changes):
    data = yaml.safe_load(path.read_text("utf8").split("---\n")[1])
    data.update(changes)
    path.write_text(f"---\n{yaml.safe_dump(data, allow_unicode=True)}---\n", "utf8")


def promote(home, note_id, vault="work"):
    return promote_handoff(bind(home, vault), note_id)


def read(home, result):
    path = home / result.path
    return load_asset(path, path.read_bytes())


def put_history(home, rel, key, status, *, previous=None, **fields):
    data = {
        "id": key,
        "type": "history",
        "title": f"快照 {key}",
        "project": "demo",
        "snapshot_date": "2026-12-16",
        "status": status,
        "source_sessions": [],
        "decisions": [],
        "open_tasks": [],
        **fields,
    }
    if previous:
        data["previous_snapshot_id"] = previous
    path = home / "vaults/work/histories" / rel
    header = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
    path.write_text(f"---\n{header}---\n旧正文\n", "utf8")
    return path


def decision(key, summary, status="active"):
    return {"id": key, "status": status, "date": "2026-12-15", "summary": summary}


def task(key, title, status="open"):
    return {"id": key, "title": title, "status": status, "updated_at": "2026-12-15"}


def drafts(home):
    return sorted(p.name for p in (home / DRAFTS).iterdir())


# --- first promotion and field mapping ----------------------------------------------


def test_first_promotion_maps_fields_and_stays_draft(home, repo):
    note = record(
        home,
        repo,
        done=["完成解析"],
        in_progress=["接入审批"],
        proposed_decisions=["只生成草稿"],
        pitfalls=["临时目录要唯一"],
        next_steps=["补文档"],
        open_questions=["是否清理过期记录"],
    )
    result = promote(home, note)
    assert result.created and result.status == "draft" and not result.expired
    assert result.draft_id == f"hist-{note}"
    assert result.path == f"{DRAFTS}/hist-{note}.md"
    assert result.previous_snapshot_id is None and result.source == "none"

    asset, body = read(home, result)
    today = datetime.now(UTC).date()
    assert asset.status == "draft" and asset.project == "demo"
    assert asset.source_sessions == []
    [candidate] = asset.decisions
    assert (candidate.summary, candidate.status) == ("只生成草稿", "active")
    assert candidate.date == today and candidate.id.startswith("dec-")
    assert [(t.title, t.status) for t in asset.open_tasks] == [
        ("接入审批", "in_progress"),
        ("补文档", "open"),
    ]
    assert all(t.id.startswith("task-") for t in asset.open_tasks)
    assert asset.open_questions == ["是否清理过期记录"]
    # done and pitfalls neither close tasks nor become assets
    assert "完成解析" not in (home / result.path).read_text("utf8")
    assert "临时目录要唯一" not in (home / result.path).read_text("utf8")
    assert note in body and candidate.id in body
    assert "sha256:" in body


def test_entry_ids_are_stable_per_note_field_and_position(home, repo, tmp_path):
    note = record(home, repo, next_steps=["甲", "乙"], in_progress=["丙"])
    first = promote(home, note)
    ids = [t.id for t in read(home, first)[0].open_tasks]
    (home / first.path).unlink()
    second = promote(home, note)
    assert [t.id for t in read(home, second)[0].open_tasks] == ids
    assert len(set(ids)) == 3


# --- predecessor ---------------------------------------------------------------------


@pytest.fixture
def predecessor(home):
    ref = {
        "source_scope": "work",
        "path": "sources/work/documents/a.md",
        "content_hash": "sha256:" + "1" * 64,
    }
    return put_history(
        home,
        "h-old.md",
        "h-old",
        "active",
        decisions=[
            decision("d1", "沿用决策"),
            decision("d2", "废弃决策", status="superseded"),
        ],
        open_tasks=[
            {**task("t1", "已开任务"), "source_refs": [ref]},
            task("t2", "受阻任务", "blocked"),
            task("t3", "完成任务", "done"),
        ],
        open_questions=["旧问题"],
        source_sessions=[{"tool": "manual", **ref}],
        tags=["demo"],
    )


def test_active_snapshot_is_carried_forward_with_original_ids(home, repo, predecessor):
    before = predecessor.read_bytes()
    note = record(home, repo, next_steps=["新任务"])
    result = promote(home, note)
    asset, _ = read(home, result)
    assert result.previous_snapshot_id == asset.previous_snapshot_id == "h-old"
    assert [d.id for d in asset.decisions] == ["d1"]
    assert [t.id for t in asset.open_tasks][:2] == ["t1", "t2"]
    assert asset.open_tasks[0].source_refs[0].path == "sources/work/documents/a.md"
    assert [t.title for t in asset.open_tasks] == ["已开任务", "受阻任务", "新任务"]
    assert asset.open_questions == ["旧问题"]
    assert [s.tool for s in asset.source_sessions] == ["manual"]
    assert asset.tags == ["demo"]
    assert predecessor.read_bytes() == before


def test_exact_duplicates_are_dropped_and_conflicts_become_questions(
    home, repo, predecessor
):
    note = record(
        home,
        repo,
        proposed_decisions=["  沿用决策 ", "新决策", "新决策", "废弃决策"],
        in_progress=["已开任务", "重复"],
        next_steps=["受阻任务", "完成任务", "重复", "沿用决策"],
        open_questions=["旧问题", "新问题", "新问题"],
    )
    asset, _ = read(home, promote(home, note))
    # A superseded decision is never revived as a fact.
    assert [d.summary for d in asset.decisions] == ["沿用决策", "新决策"]
    status = {t.title: t.status for t in asset.open_tasks}
    assert status == {
        "已开任务": "open",  # original status kept
        "受阻任务": "blocked",
        "完成任务": "done",
        "重复": "in_progress",
        "沿用决策": "open",  # only entries of the same kind are compared
    }
    assert [t.title for t in asset.open_tasks].count("重复") == 1
    assert next(t for t in asset.open_tasks if t.title == "完成任务").id == "t3"
    questions = asset.open_questions
    assert questions[:2] == ["旧问题", "新问题"]
    conflicts = questions[2:]
    assert len(conflicts) == 5
    for text in ("废弃决策", "已开任务", "受阻任务", "完成任务", "重复"):
        assert sum(text in q for q in conflicts) == 1


def test_multiple_active_snapshots_are_refused(home, repo, predecessor):
    put_history(home, "h-two.md", "h-two", "active")
    note = record(home, repo)
    with pytest.raises(WorkbenchError, match="active"):
        promote(home, note)
    assert drafts(home) == []


def test_other_projects_do_not_count_as_predecessor(home, repo):
    put_history(home, "h-other.md", "h-other", "active", project="other")
    result = promote(home, record(home, repo))
    assert result.previous_snapshot_id is None


def test_unfinished_operation_blocks_promotion(home, repo):
    note = record(home, repo)
    (home / "operations/work").mkdir(parents=True, exist_ok=True)
    (home / "operations/work/op-x.json").write_text("{}", "utf8")
    with pytest.raises(OperationPendingError):
        promote(home, note)
    assert drafts(home) == []


def test_invalid_asset_stops_promotion(home, repo):
    note = record(home, repo)
    (home / "vaults/work/histories/bad.md").write_text("not an asset", "utf8")
    with pytest.raises(ReviewError):
        promote(home, note)
    assert drafts(home) == []


# --- idempotency ---------------------------------------------------------------------


def test_repeat_returns_existing_draft_without_rewriting_edits(home, repo):
    note = record(home, repo, proposed_decisions=["原决策"])
    first = promote(home, note)
    path = home / first.path
    path.write_text(path.read_text("utf8").replace("原决策", "人工改过"), "utf8")
    edited = path.read_bytes()
    second = promote(home, note)
    assert not second.created and second.path == first.path
    assert second.status == "draft" and path.read_bytes() == edited
    assert drafts(home) == [f"hist-{note}.md"]


def test_repeat_after_review_reports_status_and_never_revives(home, repo):
    rejected = record(home, repo, proposed_decisions=["甲"])
    first = promote(home, rejected)
    review.reject(bind(home, "work"), first.draft_id, Fake())
    again = promote(home, rejected)
    assert (again.created, again.status) == (False, "archived")

    approved = record(home, repo, previous=rejected, proposed_decisions=["乙"])
    second = promote(home, approved)
    review.approve(bind(home, "work"), second.draft_id, Fake())
    again = promote(home, approved)
    assert (again.created, again.status) == (False, "active")
    assert again.path == f"vaults/work/histories/{second.draft_id}.md"
    assert drafts(home) == [f"hist-{rejected}.md"]


def test_changed_note_stops_instead_of_overwriting(home, repo):
    note = record(home, repo, next_steps=["甲"])
    first = promote(home, note)
    before = (home / first.path).read_bytes()
    rewrite(note_path(home, note), next_steps=["乙"])
    with pytest.raises(WorkbenchError, match="hash"):
        promote(home, note)
    assert (home / first.path).read_bytes() == before


def test_id_taken_by_an_unrelated_asset_stops(home, repo):
    note = record(home, repo)
    put_history(home, "drafts/x.md", f"hist-{note}", "draft")
    with pytest.raises(WorkbenchError, match="already"):
        promote(home, note)
    assert drafts(home) == ["x.md"]


# --- location and permissions --------------------------------------------------------


@pytest.mark.parametrize(
    "bad", ["../x", "ho-20261222T000000Z-0000/..", "*", "hist-x", ""]
)
def test_only_a_handoff_id_is_accepted(home, bad):
    with pytest.raises(WorkbenchError, match="ID"):
        promote(home, bad)


def test_unknown_and_foreign_vault_notes_are_not_found(home, repo):
    with pytest.raises(WorkbenchError, match="not found"):
        promote(home, "ho-20261222T000000Z-0000")
    note = record(home, repo)
    with pytest.raises(WorkbenchError, match="not found"):
        promote(home, note, vault="personal")
    assert list((home / "vaults/personal/histories/drafts").iterdir()) == []


def test_ambiguous_id_is_refused(home, repo):
    note = record(home, repo)
    other = home / handoff.task_folder("work", "demo", "feat/other")
    other.mkdir(parents=True)
    (other / f"{note}.md").write_bytes(note_path(home, note).read_bytes())
    with pytest.raises(WorkbenchError, match="more than one"):
        promote(home, note)


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"project": "intruder"}, WorkbenchError),
        ({"task_key": "demo/feat/other"}, WorkbenchError),
        ({"surprise": 1}, WorkbenchError),
        ({"format_version": 2}, UnsupportedFormatError),
        ({"session_ref": "../x"}, VaultAccessError),
    ],
)
def test_note_that_fails_validation_is_refused(home, repo, changes, error):
    note = record(home, repo)
    rewrite(note_path(home, note), **changes)
    with pytest.raises(error):
        promote(home, note)
    assert drafts(home) == []


def test_linked_note_is_refused(home, repo, tmp_path):
    note = record(home, repo)
    os.link(note_path(home, note), tmp_path / "alias.md")
    with pytest.raises(VaultAccessError):
        promote(home, note)


def test_expired_note_can_be_promoted_and_is_flagged(home, repo):
    note = record(home, repo)
    rewrite(
        note_path(home, note),
        created_at="2020-01-01T00:00:00Z",
        expires_at="2020-01-15T00:00:00Z",
    )
    result = promote(home, note)
    assert result.created and result.expired
    asset, _ = read(home, result)
    assert asset.status == "draft"


def test_secrets_added_after_writing_never_reach_the_draft(home, repo):
    note = record(home, repo)
    secret = "sk-abcdefghijklmnop1234"
    rewrite(note_path(home, note), proposed_decisions=[f"使用 {secret}"])
    result = promote(home, note)
    text = (home / result.path).read_text("utf8")
    assert secret not in text and "[REDACTED:model_key]" in text


# --- session reference ---------------------------------------------------------------


@pytest.fixture
def linked(home, repo, tmp_path):
    source = tmp_path / "session.md"
    source.write_text("原始会话", "utf8")
    doc = import_session(
        bind(home, "work"), source, "manual", repo, TASK, lambda _: True
    )
    note = record(home, repo, proposed_decisions=["有原文"])
    rewrite(
        note_path(home, note),
        session_ref=doc["doc_id"],
        session_content_hash=doc["content_hash"],
    )
    (snapshot,) = (home / "sources/work/conversations/manual").glob("*.md")
    return note, doc, snapshot


def test_verified_session_is_recorded_as_source(home, linked):
    note, doc, snapshot = linked
    before = snapshot.read_bytes()
    result = promote(home, note)
    asset, body = read(home, result)
    assert result.source == "verified"
    [session] = asset.source_sessions
    assert session.tool == "manual" and session.source_scope == "work"
    assert session.path == snapshot.relative_to(home).as_posix()
    assert session.content_hash == doc["content_hash"]
    assert doc["doc_id"] in body and "原始会话" not in body
    assert snapshot.read_bytes() == before


def test_unavailable_session_is_not_invented(home, linked):
    note, doc, snapshot = linked
    snapshot.unlink()
    result = promote(home, note)
    asset, body = read(home, result)
    assert result.source == "unavailable"
    assert asset.source_sessions == [] and doc["doc_id"] not in body


def test_mismatched_session_is_refused(home, linked):
    note, _, _ = linked
    rewrite(note_path(home, note), session_content_hash="sha256:" + "0" * 64)
    with pytest.raises(SessionMismatch):
        promote(home, note)
    assert drafts(home) == []


# --- review and compile --------------------------------------------------------------


def compile_with(home, repo, asset_id):
    request = CompileRequest(
        task_prompt="继续",
        project_dir=repo,
        task=TASK,
        add_l1_ids=[asset_id],
        include_work_state=False,
    )
    return compile_context(bind(home, "work"), request).rendered_context


def test_context_is_unchanged_until_each_candidate_is_confirmed(
    home, repo, predecessor
):
    put_history(
        home,
        predecessor.name,
        "h-old",
        "active",
        decisions=[decision("d1", "沿用决策")],
    )
    index(bind(home, "work"))
    before = compile_with(home, repo, "h-old")
    note = record(home, repo, proposed_decisions=["候选甲", "候选乙\x1b[2J"])
    result = promote(home, note)
    index(bind(home, "work"))
    assert compile_with(home, repo, "h-old") == before

    declined = Fake([True, True, False])
    draft = (home / result.path).read_bytes()
    with pytest.raises(ReviewError, match="declined"):
        review.approve(bind(home, "work"), result.draft_id, declined)
    assert (home / result.path).read_bytes() == draft
    assert compile_with(home, repo, "h-old") == before

    confirmer = Fake()
    review.approve(bind(home, "work"), result.draft_id, confirmer)
    expected = [result.draft_id, "yes", "yes"]
    assert [e for _, e in confirmer.prompts] == expected
    prompts = " ".join(p for p, _ in confirmer.prompts[1:])
    assert "候选甲" in prompts and "候选乙" in prompts
    assert "\x1b" not in prompts and "沿用决策" not in prompts
    after = compile_with(home, repo, result.draft_id)
    assert "候选甲" in after and "沿用决策" in after


def test_review_show_lists_candidates_separately(home, repo, predecessor):
    note = record(home, repo, proposed_decisions=["候选甲"])
    result = promote(home, note)
    binding = bind(home, "work")
    entries = review.scan_vault(binding)
    draft = review.find_draft(entries, result.draft_id)
    text = review.render_draft(binding, draft, entries, None)
    section = text.split("Candidate decisions")[1].split("\n\n")[0]
    assert "候选甲" in section and "沿用决策" not in section


# --- review findings on PR #18 -------------------------------------------------------


def test_superseded_decision_stays_retired_across_generations(home, repo):
    put_history(
        home,
        "h-old.md",
        "h-old",
        "active",
        decisions=[decision("d2", "废弃决策", status="superseded")],
    )
    first = record(home, repo, proposed_decisions=["别的决策"])
    review.approve(bind(home, "work"), promote(home, first).draft_id, Fake())
    second = record(home, repo, previous=first, proposed_decisions=["废弃决策"])
    asset, _ = read(home, promote(home, second))
    assert [d.summary for d in asset.decisions] == ["别的决策"]
    assert any("废弃决策" in q for q in asset.open_questions)


def test_cyclic_predecessor_chain_terminates(home, repo):
    put_history(home, "h-loop.md", "h-loop", "active", previous="h-back")
    put_history(home, "h-back.md", "h-back", "archived", previous="h-loop")
    assert promote(home, record(home, repo)).previous_snapshot_id == "h-loop"


@pytest.mark.parametrize("real_active", [False, True])
def test_active_file_in_drafts_is_never_the_predecessor(home, repo, real_active):
    if real_active:
        put_history(home, "h-real.md", "h-real", "active")
    put_history(
        home,
        "drafts/stray.md",
        "h-stray",
        "active",
        decisions=[decision("d9", "未经审批的决策")],
    )
    result = promote(home, record(home, repo))
    assert result.previous_snapshot_id == ("h-real" if real_active else None)
    assert read(home, result)[0].decisions == []


def test_repeat_reports_a_predecessor_that_is_no_longer_active(home, repo):
    first = record(home, repo, proposed_decisions=["甲"])
    second = record(home, repo, previous=first, proposed_decisions=["乙"])
    draft_a, draft_b = promote(home, first), promote(home, second)
    assert not draft_b.stale_predecessor
    assert not promote(home, second).stale_predecessor

    review.approve(bind(home, "work"), draft_a.draft_id, Fake())
    assert not promote(home, first).stale_predecessor  # published, not stale
    again = promote(home, second)
    assert again.stale_predecessor and not again.created

    args = ["state", "promote", second, "--vault", "work", "--home", str(home)]
    done = runner.invoke(app, args)
    assert json.loads(done.stdout)["stale_predecessor"] is True
    assert "delete" in done.stderr.lower() and draft_b.path in done.stderr

    review.reject(bind(home, "work"), draft_b.draft_id, Fake())
    assert promote(home, second).stale_predecessor
    (home / draft_b.path).unlink()
    fresh = promote(home, second)
    assert fresh.created and not fresh.stale_predecessor
    assert fresh.previous_snapshot_id == draft_a.draft_id


def test_repeat_reports_the_source_the_draft_recorded(home, linked):
    note, _, snapshot = linked
    content = snapshot.read_bytes()
    snapshot.unlink()
    assert promote(home, note).source == "unavailable"
    snapshot.write_bytes(content)  # synced after the first promotion
    again = promote(home, note)
    assert again.source == "unavailable" and not again.created


def test_repeat_keeps_the_verified_source_of_the_draft(home, linked):
    note, _, snapshot = linked
    assert promote(home, note).source == "verified"
    snapshot.unlink()
    assert promote(home, note).source == "verified"


def test_line_ending_conversion_is_not_a_content_change(home, repo):
    note = record(home, repo, next_steps=["甲"])
    first = promote(home, note)
    for path in (note_path(home, note), home / first.path):
        path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n"))
        path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    again = promote(home, note)
    assert not again.created and again.path == first.path


def test_prompts_keep_ordinary_spaces_and_escape_controls(home, repo):
    summary = "全角\u3000空格\u00a0与\U0001f468\u200d\U0001f4bb，\u202e反向\x07"
    result = promote(home, record(home, repo, proposed_decisions=[summary]))
    confirmer = Fake()
    review.approve(bind(home, "work"), result.draft_id, confirmer)
    prompt = confirmer.prompts[1][0]
    assert "全角\u3000空格\u00a0与\U0001f468\u200d\U0001f4bb" in prompt
    assert "\u202e" not in prompt and "\\u202e" in prompt
    assert "\x07" not in prompt and "\\x07" in prompt


# --- CLI -----------------------------------------------------------------------------


def test_cli_prints_json_and_hides_content_on_errors(home, repo):
    note = record(home, repo, proposed_decisions=["不应出现在输出"])
    args = ["state", "promote", note, "--vault", "work", "--home", str(home)]
    done = runner.invoke(app, args)
    assert done.exit_code == 0, done.output
    payload = json.loads(done.stdout)
    assert payload["draft_id"] == f"hist-{note}" and payload["created"] is True
    assert payload["status"] == "draft" and "不应出现在输出" not in done.output

    rewrite(note_path(home, note), surprise="不应出现在输出")
    failed = runner.invoke(app, args)
    assert failed.exit_code == 1
    assert "不应出现在输出" not in failed.output
    assert operations.pending(bind(home, "work")) == []
