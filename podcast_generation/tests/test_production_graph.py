"""The real production LangGraph (TTS -> audio engineer -> rubric pass/fail -> lessons), with its model-backed pieces stubbed.

This pins the contract the web app relies on: the production stage no longer interrupts for a human — the
audio engineer's own review step records a 1-5 score per rubric dimension with per-dimension evidence, the
episode ships when the average reaches PASS_AVERAGE_SCORE, a failing average loops back to the engineer with
the weak dimensions' evidence as feedback, and `episode_result` survives from the engineer node to the end.
"""

from types import SimpleNamespace

from langgraph.checkpoint.memory import MemorySaver
from langgraph.store.memory import InMemoryStore

from podcast_generation.agents.production_specialists import speech_generation as sg

EVIDENCE = {
    "loudness_consistency": "host and expert comparably loud throughout",
    "noise_clarity": "no artifacts heard",
    "silence_pacing": "natural pauses only",
    "transitions": "clean joins between turns",
    "technical_compliance": "no clipping or distortion",
}

RUBRIC = {
    "loudness_consistency": 5,
    "noise_clarity": 5,
    "silence_pacing": 4,
    "transitions": 4,
    "technical_compliance": 5,
    "evidence": dict(EVIDENCE),
    "final_audio_path": "data/rubric_book/audio_contents/final.mp3",
}  # average 4.6 -> passes

RUBRIC_FAIL = {
    "loudness_consistency": 3,
    "noise_clarity": 3,
    "silence_pacing": 4,
    "transitions": 3,
    "technical_compliance": 5,
    "evidence": {**EVIDENCE,
                 "loudness_consistency": "expert noticeably louder after ~3:00",
                 "noise_clarity": "[laughing] spoken aloud as a word at ~1:05",
                 "transitions": "hard cut between turns at ~2:10"},
    "final_audio_path": "data/rubric_book/audio_contents/final.mp3",
}  # average 3.6 -> fails

START = {"book_title": "A Book", "expert_name": "Dr. Sam", "script": "s.md", "audio_result": "", "feedback": ""}


def stub_engineer(monkeypatch, rubrics):
    """build_episode and call_audio_engineer_agent as recording stubs; returns one rubric per call, in order."""
    built, calls = [], []
    monkeypatch.setattr(sg, "build_episode", lambda script, voice_map, output_path: built.append(output_path) or output_path)
    remaining = iter(rubrics)

    def fake(**kw):
        calls.append(kw)
        return "done", dict(next(remaining))

    monkeypatch.setattr(sg, "call_audio_engineer_agent", fake)
    return built, calls


def stub_lessons(monkeypatch):
    fake_extractor = SimpleNamespace(invoke=lambda *a, **k: {"messages": [SimpleNamespace(content="lessons saved")]})
    monkeypatch.setattr(sg, "build_lessons_learned_extractor_agent", lambda store: fake_extractor)
    monkeypatch.setattr(sg, "build_extraction_request", lambda traces: "x")
    monkeypatch.setattr(sg.LessonsLearnedExtracterAgentTools, "extract_learnable_traces", staticmethod(lambda **kw: []))


def test_passing_rubric_finishes_the_run_without_interrupting(monkeypatch):
    built, calls = stub_engineer(monkeypatch, [RUBRIC])
    stub_lessons(monkeypatch)

    graph = sg.builder.compile(MemorySaver(), store=InMemoryStore())
    out = graph.invoke(dict(START), {"configurable": {"thread_id": "t1"}})

    assert "__interrupt__" not in out                                  # no human gate
    assert out["episode_result"] == RUBRIC["final_audio_path"]         # state key survived between nodes
    assert out["status"] == "approved" and out["review_attempts"] == 1
    assert out["rubric_scores"]["evidence"]["transitions"] == EVIDENCE["transitions"]
    assert out["lessons_learned"] == "lessons saved"
    assert len(calls) == 1 and calls[0]["user_feedback"] == ""
    assert built[0].endswith("a_book\\audio_contents\\podcast_audio.mp3") or built[0].endswith("a_book/audio_contents/podcast_audio.mp3")


def test_failing_average_loops_back_to_the_engineer_with_per_dimension_evidence(monkeypatch):
    _, calls = stub_engineer(monkeypatch, [RUBRIC_FAIL, RUBRIC])
    stub_lessons(monkeypatch)

    graph = sg.builder.compile(MemorySaver(), store=InMemoryStore())
    out = graph.invoke(dict(START), {"configurable": {"thread_id": "t2"}})

    assert "__interrupt__" not in out
    assert len(calls) == 2
    feedback = calls[1]["user_feedback"]
    assert "3.60/5" in feedback                                        # the failing average is reported
    assert "transitions 3/5" in feedback and "hard cut between turns at ~2:10" in feedback
    assert "noise_clarity 3/5" in feedback and "[laughing] spoken aloud" in feedback
    assert out["status"] == "approved" and out["review_attempts"] == 2
    assert out["episode_result"] == RUBRIC["final_audio_path"] and out["lessons_learned"] == "lessons saved"


def test_after_max_review_attempts_the_best_version_ships_anyway(monkeypatch):
    _, calls = stub_engineer(monkeypatch, [RUBRIC_FAIL] * 10)  # more rubrics than passes needed
    stub_lessons(monkeypatch)

    graph = sg.builder.compile(MemorySaver(), store=InMemoryStore())
    out = graph.invoke(dict(START), {"configurable": {"thread_id": "t3"}})

    assert "__interrupt__" not in out
    assert len(calls) == sg.MAX_REVIEW_ATTEMPTS + 1                    # gives up on the last allowed attempt
    assert out["status"] == "approved" and out["review_attempts"] == sg.MAX_REVIEW_ATTEMPTS + 1
    assert out["lessons_learned"] == "lessons saved"


def test_without_a_store_the_workflow_skips_lessons_but_still_cleans_up_and_ends(monkeypatch):
    """Memory / self-evolution is unhooked: no store means no stored failure traces fed in and no lessons extractor."""
    seen = {}
    monkeypatch.setattr(sg, "build_episode", lambda script, voice_map, output_path: output_path)
    monkeypatch.setattr(sg, "call_audio_engineer_agent",
                        lambda **kw: (seen.update(undesired=kw["undesired_steps"]) or ("done", dict(RUBRIC))))
    monkeypatch.setattr(sg, "build_lessons_learned_extractor_agent", lambda store: (_ for _ in ()).throw(AssertionError("extractor must not run")))
    monkeypatch.setattr(sg.audio_engineer_agent, "get_state", lambda cfg: SimpleNamespace(values={"sandboxId": "sbx-1"}))
    killed = []
    monkeypatch.setattr(sg, "kill_sandbox", killed.append)

    graph = sg.builder.compile(MemorySaver())
    out = graph.invoke(dict(START), {"configurable": {"thread_id": "t4"}})

    assert seen["undesired"] is None
    assert killed == ["sbx-1"]
    assert "__interrupt__" not in out and out["episode_result"] == RUBRIC["final_audio_path"]
    assert out["status"] == "approved" and out["review_attempts"] == 1
    assert "lessons_learned" not in out


# --- the pass/fail rule itself -------------------------------------------------------------


def test_average_at_the_threshold_passes():
    rubric = {dim: 4 for dim in sg.RUBRIC_DIMENSIONS} | {"evidence": {}, "final_audio_path": "x"}
    out = sg.evaluate_rubric(rubric)
    assert out["status"] == "approved" and out["review_attempts"] == 1


def test_average_below_the_threshold_fails_with_the_weak_dimensions_evidence():
    out = sg.evaluate_rubric(dict(RUBRIC_FAIL))
    assert out["status"] == "needs_revision" and out["review_attempts"] == 1
    assert f"{sg.PASS_AVERAGE_SCORE}" in out["feedback"] and "3.60/5" in out["feedback"]
    assert "loudness_consistency 3/5 — expert noticeably louder after ~3:00" in out["feedback"]
    assert "silence_pacing" not in out["feedback"]                    # 4/5 is not below the threshold


def test_missing_scores_are_left_out_of_the_average():
    rubric = {**RUBRIC, "transitions": None}                           # (5+5+4+5)/4 = 4.75
    assert sg.evaluate_rubric(rubric)["status"] == "approved"


def test_attempts_exhausted_approves_even_a_failing_average():
    out = sg.evaluate_rubric(dict(RUBRIC_FAIL), attempts=sg.MAX_REVIEW_ATTEMPTS)
    assert out["status"] == "approved" and out["review_attempts"] == sg.MAX_REVIEW_ATTEMPTS + 1
