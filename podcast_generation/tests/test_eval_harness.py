"""The eval harness's own checks and isolation: no model calls and no Opik server."""
from evals.harness import checks, prepare, workspace
from podcast_generation.agents.content_specialists.utils import get_book_path

SOURCE = [
    "# Chapter 1",
    "Titles may shift as the field matures, but the patterns of work remain stable.",
    "",
    "A study of 1,200 firms found a 13% decline.",
]

GOOD_PLAN = """# Plan
## Episode thesis
"Titles may shift as the field matures" [L2]
## Cold open candidates
## Setup
## Main segments
### Segment 1: Families
- Core idea: one.
- Evidence:
  1. A study of 1,200 firms found a 13% decline. [L4]
  2. My own objection (not from the source)
- Host opening question: "Why would anyone believe a word of this?"
- Closing takeaway: two.
## The turn
## Practical close
## Outro takeaways
"""


def scores(plan: str, case: dict | None = None) -> dict[str, float]:
    return {s.name: s.value for s in checks.plan_scores(plan, SOURCE, case or {"min_segments": 1})}


def test_a_sound_plan_passes_every_check():
    result = scores(GOOD_PLAN)
    assert set(result.values()) == {1.0}, result
    assert {"quotes_on_cited_lines", "numbers_on_cited_lines", "evidence_cited"} <= set(result)


def test_wrong_citations_lower_the_scores():
    plan = GOOD_PLAN.replace("[L4]", "[L3]").replace("[L2]", "[L99]")
    result = scores(plan)
    assert result["citations_in_range"] == 0.5
    assert result["citations_non_blank"] == 0.0
    assert result["numbers_on_cited_lines"] == 0.0
    assert result["quotes_on_cited_lines"] == 0.0


def test_missing_parts_and_leftovers_are_reported():
    plan = GOOD_PLAN.replace("## The turn\n", "").replace("  2. My own objection (not from the source)", "  2. Uncited claim")
    result = scores(plan + "<!-- END OF PLAN -->", {"min_segments": 4})
    assert result["sections_present"] < 1
    assert result["segment_count_ok"] == 0.0
    assert result["evidence_cited"] == 0.5
    assert result["no_leftovers"] == 0.0


def test_no_plan_scores_zero():
    result = scores("")
    assert result["plan_written"] == result["no_leftovers"] == result["citations_in_range"] == 0.0


def test_a_failed_run_is_only_marked_incomplete():
    assert [(s.name, s.value) for s in checks.health_scores({"error": "boom"})] == [("completed", 0.0)]


def test_fallbacks_and_skipped_judges_show():
    result = {"expected_model": "a/model", "models_used": ["a/model-2026", "b/other"],
              "warnings": ["[verify_artifact] judge call failed, skipping verification: x"]}
    named = {s.name: s.value for s in checks.health_scores(result)}
    assert named["fallback_model_used"] == 1.0 and named["judge_skipped"] == 1.0


def test_a_worker_stays_in_its_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_STORE", "hf://buckets/someone/real-data")
    env = workspace.worker_env(tmp_path)
    assert env["PODCAST_HOME"] == str(tmp_path)
    assert env["DATA_STORE"] == ""
    assert env["OPIK_PROJECT_NAME"] == workspace.EVAL_PROJECT


def test_slugs_match_the_package():
    for title in ("The Generative AI Career Masterplan", "Contagious: Why Things, Catch On "):
        assert prepare.slug_of(title) == get_book_path(title)


def values(results) -> dict[str, float]:
    return {s.name: s.value for s in results}


def test_a_persona_with_an_identity_or_a_past_is_caught():
    sections = "".join(f"## {name}\ntext\n" for name in checks.PERSONA_SECTIONS)
    sound = "# Expert Persona\nShe is anonymous: never say 'in my practice'.\n" + sections
    named = "# Dr. Jane Doe\nIn my practice I see this weekly.\n" + sections
    good = values(checks.persona_scores(sound, SOURCE, {}))
    assert good["anonymous"] == good["no_experience_claims"] == good["sections_present"] == 1.0
    bad = values(checks.persona_scores(named, SOURCE, {}))
    assert bad["anonymous"] == bad["no_experience_claims"] == 0.0


def test_script_checks():
    sound = "**Jordan:** [curious] Why?\n\n**Expert:** [calm] A study of 1,200 firms found a 13% decline.\n"
    good = values(checks.script_scores(sound, SOURCE, {}))
    assert {good[name] for name in good if name != "words"} == {1.0}, good
    flawed = "**Jordan:** *Why?*\n**Jordan:** So?\n**Dr. Lee:** I've seen 40% of them [VERIFY: x]\n"
    bad = values(checks.script_scores(flawed, SOURCE, {"min_words": 100}))
    for name in ("speakers_ok", "no_stray_asterisks", "no_verify_flags", "numbers_in_source", "length_ok"):
        assert bad[name] == 0.0, name
    assert bad["turns_alternate"] == 0.5


def test_planted_errors_are_counted_per_evaluator():
    output = {"evaluators": {"fidelity": {"score": 0.5, "findings": [{"location": "It took 90 days", "severity": "high"}]},
                             "structure": {"score": None, "findings": []}}, "decision": "needs_revision"}
    plants = [{"id": "number", "evaluator": "fidelity", "markers": ["90 days"]},
              {"id": "name", "evaluator": "structure", "markers": ["dr. lee"]}]
    result = values(checks.judge_scores(output, {"planted": plants, "expect_revision": True}))
    assert result["fidelity_caught"] == 1.0 and result["structure_caught"] == 0.0
    assert result["planted_caught"] == result["evaluators_ran"] == 0.5
    assert result["decision_correct"] == 1.0
    assert values(checks.judge_scores(output, {}))["no_false_alarms"] == 0.0
    output["evaluators"]["fidelity"] = {"score": None, "findings": []}
    assert "no_false_alarms" not in values(checks.judge_scores(output, {}))


def test_qa_checks_facts_citations_and_refusals():
    output = {"answer": "It used 3,840 GPUs [[a-1]] [[zz]].", "cited": ["a-1", "zz"], "retrieved": ["a-1"]}
    result = values(checks.qa_scores(output, {"facts": [["3840"], ["45 days"]]}))
    assert result["facts_found"] == result["citations_resolve"] == 0.5
    declined = {"answer": "The report does not mention any pricing."}
    assert values(checks.qa_scores(declined, {"answerable": False}))["declines"] == 1.0


def test_infographic_checks_the_brief_against_the_source_and_the_picture_against_the_brief():
    brief = {"title": "Training the Model", "summary": "", "sections": [
        {"label": "Hardware", "value": "3,840 GPUs", "detail": ""},
        {"label": "Duration", "value": "45 days", "detail": "99 racks"}]}
    output = {"image_written": True, "size": [1024, 1024], "brief": brief, "passes": [{}, {}],
              "image_text": "TRAINING THE MODEL\nHardware\n3840\nGPUs\nDuration\n54 days",
              "review": {"reviewed": True, "passed": False, "average": 3.5}}
    case = {"aspect_ratio": "1:1", "facts": [["3840"], ["45 days"]]}
    result = values(checks.infographic_scores(output, ["It used 3,840 GPUs for 45 days."], case))
    assert result["shape_ok"] == result["facts_found"] == 1.0
    assert result["numbers_in_source"] == 2 / 3  # 99 is in the brief but not in the source
    assert result["brief_text_drawn"] == 4 / 5 and result["facts_drawn"] == 0.5
    assert result["drawn_numbers_in_brief"] == 0.5  # 54 was never in the brief
    assert result["critic_passed"] == 0.0 and result["draws"] == 2.0
    unread = values(checks.infographic_scores({**output, "image_text": "", "review": {}}, [], case))
    assert "brief_text_drawn" not in unread and unread["reviewed"] == 0.0


def test_a_frozen_input_does_not_change_the_fixture_fingerprint(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "a.md").write_text("a", encoding="utf-8")
    before = workspace.fingerprint(tmp_path)
    (tmp_path / workspace.EXTRA).mkdir()
    (tmp_path / workspace.EXTRA / "plan.md").write_text("plan", encoding="utf-8")
    assert workspace.fingerprint(tmp_path) == before
