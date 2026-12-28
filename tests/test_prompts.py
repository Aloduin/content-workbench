from cw.config import initialize
from cw.llm.prompts import default_templates, load_prompt

NAMES = {
    "distill_background_v1",
    "distill_history_v1",
    "distill_skill_stage1_v1",
    "distill_skill_stage2_v1",
    "handoff_from_session_v1",
    "l3_digest_v1",
    "skill_eval_judge_v1",
    "skill_eval_run_v1",
}


def test_every_shipped_template_is_installed_by_init(tmp_path):
    shipped = default_templates()
    assert set(shipped) == NAMES

    initialize(tmp_path)

    for name, content in shipped.items():
        assert content.strip() and "\r" not in content
        assert load_prompt(tmp_path, name).content == content


def test_init_keeps_an_edited_template(tmp_path):
    initialize(tmp_path)
    edited = "l3_digest_v1"
    path = tmp_path / f"templates/{edited}.md"
    path.write_text("my own instructions\n", "utf-8")

    initialize(tmp_path)

    assert load_prompt(tmp_path, edited).content == "my own instructions\n"
