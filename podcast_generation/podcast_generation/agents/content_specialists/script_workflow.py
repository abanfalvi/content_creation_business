import logging
import os
from functools import cache
from typing import Any, NotRequired, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from openrouter import OpenRouter
from openrouter.components import DecisionsNoulAnswer, DecisionsNoulQuestionTypedDict, DecisionsResponse

from podcast_generation import data_store
from podcast_generation.services import llm_usage
from podcast_generation.services.formats import read_brief

from ..models import DECISION_JUDGE, track, track_call
from ..utils import get_book_path
from .expert_builder_agent.agent import expert_builder_agent
from .script_drafter_agent.agent import script_drafter_agent
from .script_planner_agent.agent import script_planner_agent
from .utils import checkpointer

log = logging.getLogger(__name__)

class MultiAgentState(TypedDict):
    book_title: str
    active_agent: str
    script: NotRequired[str]
    feedback: NotRequired[str]
    status: NotRequired[str]
    approved: NotRequired[bool]

def _with_brief(query: str, slug: str) -> str:
    """The query with the run's episode brief (format and custom instructions) appended, if the run has one.

    Done here, in code, because the director model only paraphrased what it passed on."""
    brief = read_brief(slug)
    return f"{query}\n\n{brief}" if brief else query

REPLAN_THRESHOLD = 0.5
MAX_JUDGE_CHARS = 60_000

REPLAN_NEEDED_CRITERIA = (
    "The feedback aims at the plan's choice of content: the episode covers the wrong ideas, "
    "misses important material from the source, lacks depth, gives too much or too little "
    "space to an idea, or the order of segments is wrong. Addressing it requires choosing "
    "different ideas or evidence, so the plan must be rebuilt before re-drafting."
)

REPLAN_NOT_NEEDED_CRITERIA = (
    "The feedback aims at the execution of the draft, not the plan's choice of content: "
    "prose, tone, pacing, dialogue, the host's questions, how the expert speaks, length, "
    "or how well the script follows the plan it already has. The plan's ideas, segments "
    "and evidence remain the right basis; rebuilding it would not address the feedback."
)

REPLAN_QUESTION: DecisionsNoulQuestionTypedDict = {
    "type": "noul",
    "instructions": (
        "The user rejected the drafted episode script. Judging from their feedback and "
        "the segment plan the draft was written from, does the plan itself need "
        "rebuilding, or can it be kept and only the script re-drafted?"
    ),
    "criteria": {
        "true": REPLAN_NEEDED_CRITERIA,
        "false": REPLAN_NOT_NEEDED_CRITERIA,
    },
}


@track_call(name="script_workflow.judge_replan", tags=["judge"], metadata={"model": DECISION_JUDGE, "threshold": REPLAN_THRESHOLD})
def _judge_replan(judged_state: dict[str, Any]) -> DecisionsResponse:
    """The raw decisions-API call, as its own Opik span: the judge is not a LangChain model, so the graph tracer never sees it."""
    with OpenRouter(api_key=os.environ.get("OPENROUTER_API_KEY")) as client:
        res = client.alpha.decisions.create(
            model=DECISION_JUDGE,
            questions={"replan_needed": REPLAN_QUESTION},
            state=judged_state,
        )
    llm_usage.charge_usage(res)
    return res


def _replan_needed(feedback: str, plan_content: str) -> bool:
    """True when the rejection feedback points at the plan's choice of content, so the plan is rebuilt before re-drafting."""
    judged_state: dict[str, Any] = {"feedback": feedback, "script_plan": plan_content[:MAX_JUDGE_CHARS]}
    if len(plan_content) > MAX_JUDGE_CHARS:
        judged_state["note"] = f"Only the first {MAX_JUDGE_CHARS} of {len(plan_content)} characters of the plan are shown."
    try:
        res = _judge_replan(judged_state)
    except Exception as err:  # a judge outage must not block the revision
        log.warning("[judge_replan] judge call failed, reusing the plan: %s", err)
        return False
    answer = res.answers.get("replan_needed")
    if not isinstance(answer, DecisionsNoulAnswer):
        log.warning("[judge_replan] judge gave no yes/no answer (%s), reusing the plan", type(answer).__name__)
        return False
    return answer.noul >= REPLAN_THRESHOLD



def call_expert_builder_agent(book_title: str, thread_id: str):
    "Create an expert persona for the book"
    title = get_book_path(book_title)
    query = _with_brief(f"Build the expert persona for the source: {book_title}", title)
    _ = expert_builder_agent.invoke({"messages": [{"role": "user", "content": query}], "book_title": book_title}, config={"configurable": {"thread_id": f"{thread_id}::expert_builder"}})

    return "Expert persona has been written"

def call_script_drafter_agent(book_title: str, thread_id: str, feedback: str = ""):
    "Draft the script for the next podcast episode from the Script Planner's cited plan. The planner runs automatically when no plan exists yet. On a rejected draft, the replan judge decides from the feedback and the plan whether the plan itself needs rebuilding (wrong ideas, missing material, lacking depth) or only the writing (prose, structure, pacing), which reuses the plan and keeps the revision cheap."
    title = get_book_path(book_title)
    plan_rel = f"{title}/script_plan.md"
    query = _with_brief(f"Draft the episode script for the source: {book_title}", title)
    if feedback:
        query = f"{query}\n\nThe user rejected the previous draft. Their feedback:\n{feedback}"
    replan = not data_store.exists(plan_rel)
    if not replan and feedback:
        replan = _replan_needed(feedback, data_store.ensure_local(plan_rel).read_text(encoding="utf-8"))
    if replan:
        plan_request = f"Plan the script for the next book: {book_title}"
        if feedback:
            plan_request += f"\n\nA plan may already exist and it needs rework. Reason and instructions:\n{feedback}"
        _ = script_planner_agent.invoke({"messages": [{"role": "user", "content": _with_brief(plan_request, title)}], "book_title": book_title}, config={"configurable": {"thread_id": f"{thread_id}::script_planner"}})
        data_store.sync_up()  # the planner's file backend writes to the local root; push it to the store
    result = script_drafter_agent.invoke({"messages": [{"role": "user", "content": query}], "book_title": book_title}, config={"configurable": {"thread_id": f"{thread_id}::script_drafter"}})
    return result["messages"][-1].content

def human_review_node(state: MultiAgentState, config: RunnableConfig) -> dict[str, str]:
    "Pause the workflow for the user's approve/reject decision on the drafted script"
    book_title = state.get("book_title", "")
    title = get_book_path(book_title)
    # The file, not the drafter's last message: the drafter writes the script through its file tools
    script_content = data_store.read_text(f"{title}/script.md")

    decision = interrupt({
        "action_requests": [{
            "name": "human_review",
            "args": {},
            "description": (
                f"Review the drafted script for '{book_title}'. Resume with "
                "{'approved': True} to accept, or "
                "{'approved': False, 'feedback': '<what needs to change>'} to send it back.\n\n"
                f"---\n{script_content}"
            ),
        }],
    })

    if decision.get("approved"):
        return {"status": "approved"}

    feedback = decision.get("feedback") or "No specific feedback was given."

    return {"feedback": feedback, "status": "needs revision", "active_agent": "call_script_drafter_agent"}

def call_expert_builder_agent_node(state: MultiAgentState, config: RunnableConfig) -> dict[str, str]:
    thread_id = config.get("configurable", {}).get("thread_id")
    book_title = state.get("book_title", "")
    _ = call_expert_builder_agent(book_title, thread_id)
    return {"active_agent": "call_script_drafter_agent"}

def call_script_drafter_agent_node(state: MultiAgentState, config: RunnableConfig) -> dict[str, str]:
    thread_id = config.get("configurable", {}).get("thread_id")
    book_title = state.get("book_title", "")
    feedback = state.get("feedback", "")
    script = call_script_drafter_agent(book_title, thread_id, feedback=feedback)
    return {"script": script, "active_agent": "human_review"}


script_workflow = StateGraph(MultiAgentState)
script_workflow.add_node("call_expert_builder_agent_node", call_expert_builder_agent_node)
script_workflow.add_node("call_script_drafter_agent", call_script_drafter_agent_node)
script_workflow.add_node("human_review", human_review_node)

script_workflow.add_edge(START, "call_expert_builder_agent_node")
script_workflow.add_edge("call_expert_builder_agent_node", "call_script_drafter_agent")
script_workflow.add_edge("call_script_drafter_agent", "human_review")
script_workflow.add_conditional_edges(
    "human_review",
    lambda state: END if state["status"] == "approved" else "call_script_drafter_agent"
)

@cache
def get_script_gen_workflow():
    """Compile the production workflow on first use, not at import time."""
    return track(script_workflow.compile(checkpointer))

def __getattr__(name: str):
    if name == "script_gen_workflow":
        return get_script_gen_workflow()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
