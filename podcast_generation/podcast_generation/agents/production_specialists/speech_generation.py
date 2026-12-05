import logging
import os
import re
from functools import cache
import base64
from typing import Dict

from langchain_core.messages import HumanMessage
from langgraph.store.base import BaseStore
from langchain_core.runnables import RunnableConfig

from podcast_generation.media import get_audio_segment
from podcast_generation import data_store
from podcast_generation.settings import TMP_DIR, project_path

from .voice_tools import VoiceAgentsTools
from .state import VoiceWorkflowState
from .audio_engineer_agent.state import RubricScores, RUBRIC_DIMENSIONS
from .audio_engineer_agent.agent import audio_engineer_agent
from .audio_engineer_agent.tools import kill_sandbox
from .lessons_learned_extractor.tools import LessonsLearnedExtracterAgentTools
from .lessons_learned_extractor.agent import build_lessons_learned_extractor_agent, build_extraction_request
from ..models import track
from .utils import checkpointer
from ..content_specialists.utils import get_book_path

from langgraph.graph import StateGraph, START, END

log = logging.getLogger(__name__)

PASS_AVERAGE_SCORE = 4.0  # the rubric average an episode needs to ship
MAX_REVIEW_ATTEMPTS = 3   # after this many failing passes, the best version ships anyway


def evaluate_rubric(rubric_scores: RubricScores, attempts: int = 0) -> dict:
    """Pass or fail the engineer's rubric record: the episode ships when the average of the
    five dimension scores reaches PASS_AVERAGE_SCORE (or the attempts are exhausted). On a
    fail, the below-threshold dimensions and their per-dimension evidence become the
    feedback for the engineer's next editing pass."""
    update = {"review_attempts": attempts + 1}
    scores = {dim: rubric_scores.get(dim) for dim in RUBRIC_DIMENSIONS}
    numeric = [s for s in scores.values() if isinstance(s, (int, float))]
    average = sum(numeric) / len(numeric) if numeric else 0.0
    if average >= PASS_AVERAGE_SCORE or attempts >= MAX_REVIEW_ATTEMPTS:
        return {**update, "status": "approved"}
    evidence = rubric_scores.get("evidence") or {}
    weak = [(dim, s) for dim, s in scores.items() if isinstance(s, (int, float)) and s < PASS_AVERAGE_SCORE]
    details = "; ".join(f"{dim} {s}/5 — {evidence.get(dim, '')}" for dim, s in weak) or "no single dimension below 4"
    return {
        **update,
        "status": "needs_revision",
        "feedback": (f"Rubric average {average:.2f}/5 is below {PASS_AVERAGE_SCORE}. "
                     f"Below-threshold dimensions with their evidence: {details}. "
                     "Fix these in the next editing pass."),
    }


def parse_turns(script_path: str) -> list[tuple[str, str]]:
    with open(project_path(script_path), encoding="utf-8") as f:
        text = f.read()
    return re.findall(r"\*\*(.+?):\*\*\s*(.+?)(?=\*\*|\Z)", text, re.S)

def build_episode(script_path: str, voice_map: dict[str, str], output_path: str) -> str:
    AudioSegment = get_audio_segment()
    turns = parse_turns(script_path)
    episode = AudioSegment.empty()
    silence = AudioSegment.silent(duration=300)

    TMP_DIR.mkdir(parents=True, exist_ok=True)
    for i, (speaker, line) in enumerate(turns):
        clip_path = str(TMP_DIR / f"turn_{i}.mp3") 
        VoiceAgentsTools.generate_audio(line.strip(), voice=voice_map[speaker], output_path=clip_path)
        episode += AudioSegment.from_mp3(clip_path) + silence

    episode.export(project_path(output_path), format="mp3")
    return output_path

def call_audio_engineer_agent(audio_path: str, script: str, thread_id: str, undesired_steps: Dict[str, str] | None, user_feedback: str = "") -> tuple[str, RubricScores]:
    with open(project_path(audio_path), "rb") as f:
        audio_b64 = base64.b64encode(f.read()).decode()

    with open(project_path(script), "r") as f:
        script_text = f.read()

    model_instruction = f"Analyse this audio clip of a podcast episodes and make sure it has a smooth and natural flow. The following script was used:\n{script_text}"
    if undesired_steps:
        model_instruction += f"\n\n Previously there might have been steps, which did not lead to the most desired or optimal solution, make sure to take them into account:\n {undesired_steps}"
    if user_feedback:
        model_instruction += f"\n\n The episode did not pass the rubric (average score below {PASS_AVERAGE_SCORE}). Review the audio while taking into account the feedback from the last assessment: \n {user_feedback}"

    message = HumanMessage(content=[
        {"type": "text", "text": model_instruction},
        {"type": "audio", "base64": audio_b64, "mime_type": "audio/mp3"},
    ])
    _ = audio_engineer_agent.invoke({"messages": [message], "active_step": "edit_audio"}, config={"configurable": {"thread_id": thread_id}})

    rubric_score = audio_engineer_agent.invoke(
        {
            "messages": [HumanMessage(content="You're done editing this pass — finalize your quality assessment now.")],
            "active_step": "score_final_result",
            "audio_path": str(project_path(audio_path))
        },
        config={"configurable": {"thread_id": thread_id}},
    )
    return rubric_score["messages"][-1].content, rubric_score.get("rubric_scores")


def generate_podcast_audio_node(state: VoiceWorkflowState) -> dict:
    audio_dir = data_store.local_path(f"{get_book_path(state['book_title'])}/audio_contents")
    audio_dir.mkdir(parents=True, exist_ok=True)
    path = build_episode(
        state["script"], 
        voice_map={"Jordan": "536d3a5e000945adb7038665781a4aca", state['expert_name']: "933563129e564b19a115bedd57b7406a"},
        output_path=str(audio_dir / "podcast_audio.mp3")
        )
    return {"audio_result": path}

def call_audio_engineer_agent_node(state: VoiceWorkflowState, *, store: BaseStore | None, config: RunnableConfig) -> dict:
    audio_engineer_thread_id = f"{config['configurable']['thread_id']}:audio_engineer"
    _, rubric_scores = call_audio_engineer_agent(
        audio_path=state["audio_result"], 
        script=state["script"], 
        thread_id=audio_engineer_thread_id, 
        # Memory is unhooked: store is None unless the workflow is compiled with a store again.
        undesired_steps=store.search(("production_traces",), filter={"type": "failure"}) if store else None,
        user_feedback=state["feedback"]
    )
    return {
        "episode_result": rubric_scores["final_audio_path"],
        "rubric_scores": rubric_scores,
        **evaluate_rubric(rubric_scores, state.get("review_attempts", 0)),
    }

def lessons_learned_node(state: VoiceWorkflowState, *, store: BaseStore | None, config: RunnableConfig) -> dict:
    audio_engineer_thread_id = f"{config['configurable']['thread_id']}:audio_engineer"

    try:
        sandbox_id: str = audio_engineer_agent.get_state({"configurable": {"thread_id": audio_engineer_thread_id}}).values.get("sandboxId")
        if sandbox_id:
            kill_sandbox(sandbox_id)
        else:
            log.info("No sandbox was used, none had to be killed")
    except Exception as error:
        log.warning("The sandbox could not be killed, reason: %s", error)

    # Self-evolution is unhooked: without a store only the sandbox cleanup above runs.
    if store is None:
        return {}

    ll_extracter_agent = build_lessons_learned_extractor_agent(store)

    traces = LessonsLearnedExtracterAgentTools.extract_learnable_traces(thread_id=audio_engineer_thread_id, agent=audio_engineer_agent)
    result = ll_extracter_agent.invoke({"messages": [("user", build_extraction_request(traces))]})

    return {"lessons_learned": result["messages"][-1].content}

builder = StateGraph(VoiceWorkflowState)
builder.add_node("generate_podcast_audio", generate_podcast_audio_node)
builder.add_node("call_audio_engineer_agent", call_audio_engineer_agent_node)
builder.add_node("lessons_learned_path", lessons_learned_node)

builder.add_edge(START, "generate_podcast_audio")
builder.add_edge("generate_podcast_audio", "call_audio_engineer_agent")
builder.add_conditional_edges(
    "call_audio_engineer_agent",
    lambda state: "lessons_learned_path" if state["status"] == "approved" else "call_audio_engineer_agent",
)
builder.add_edge("lessons_learned_path", END)

@cache
def get_speech_gen_workflow():
    """Compile the production workflow on first use, not at import time."""
    # UNHOOKED (memory): store=get_shared_store() (lessons-learned traces)
    return track(builder.compile(checkpointer))


def __getattr__(name: str):
    # `from ...speech_generation import speech_gen_workflow` keeps working; it builds the graph on first access.
    if name == "speech_gen_workflow":
        return get_speech_gen_workflow()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

