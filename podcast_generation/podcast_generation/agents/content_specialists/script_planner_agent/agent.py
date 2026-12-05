import logging
import os
from pathlib import Path
from typing import Any

from podcast_generation import data_store

from langchain_openrouter import ChatOpenRouter
from langchain.agents import create_agent, AgentState
from langgraph.runtime import Runtime
from langchain_core.messages import HumanMessage

from langchain.agents.middleware import ModelFallbackMiddleware, AgentMiddleware, after_agent
from deepagents import FilesystemMiddleware
from deepagents.backends import FilesystemBackend

from openrouter import OpenRouter
from openrouter.components import (
    # request side
    DecisionsRequest, Questions, State,
    DecisionsNoulQuestion, DecisionsNoulQuestionTypedDict,
    # response side
    DecisionsResponse,
    DecisionsNoulAnswer,
)

from .state import ScriptPlannerState
from ...models import SCRIPT_PLANNER_MODEL, track, track_call, DECISION_JUDGE, versioned_prompt, prompt_link
from ..utils import checkpointer, get_book_path
from podcast_generation.services import llm_usage
from podcast_generation.services.formats import plan_criteria


SYSTEM_PROMPT, SYSTEM_PROMPT_VERSION = versioned_prompt("script_planner/system", Path(__file__).parent / "prompt.md")

log = logging.getLogger(__name__)

script_planner_model = ChatOpenRouter(
    model=SCRIPT_PLANNER_MODEL,
    temperature=0.3,
)

file_manager_middleware = FilesystemMiddleware(
    backend=FilesystemBackend(str(data_store.local_root())),
    tools=["edit_file", "ls", "read_file", "write_file", "glob", "grep"],
    tool_token_limit_before_evict=30_000
)

ARTIFACT_FILENAME = "script_plan.md"   # the planner's output, under data/<source slug>/
BOOK_FILENAME = "book_content.md"      # the source the plan's line citations point into
MAX_VERIFY_ATTEMPTS = 3
READY_THRESHOLD = 0.6
MAX_JUDGE_CHARS = 60_000

READY_CRITERIA = (
    "The artifact is a complete podcast segment plan: an episode thesis, cold open "
    "candidates, setup, several main segments, a turn (counterargument), a practical "
    "close and outro takeaways. Each main segment states one core idea and lists "
    "supporting evidence in its own words, specific and self-contained (the names, "
    "numbers, findings and, for stories, the steps), so a writer could draft from it "
    "without opening the source. Every evidence item, and every source-derived "
    "fact in the other sections, ends with a line citation such as [L120] or [L120-135] "
    "(several allowed: [L45, L120-135]). Citations are narrow ranges (a few lines, rarely "
    "more than about thirty, never a whole chapter), have a start no greater than their "
    "end, and fall between line 1 and book_total_lines. Nothing is uncited unless it is "
    "explicitly marked '(not from the source)'. The plan contains no dialogue script, "
    "placeholders, TODOs, a leftover '<!-- END OF PLAN -->' marker, truncated or "
    "cut-off sections, tool error messages, or assistant chatter."
)

READY_NOT_CRITERIA = (
    "The artifact is empty, unfinished or cut off, is missing required sections or has "
    "segments without a clear single core idea, has vague evidence that only points at a "
    "topic ('the source discusses X') without the actual content, has evidence items or facts with no line "
    "citation, uses citations in the wrong form (page or chapter numbers, a whole chapter "
    "as one range, ranges that run backwards), cites line numbers beyond book_total_lines, "
    "is written as dialogue instead of a plan, or contains placeholders, TODOs, the "
    "'<!-- END OF PLAN -->' marker, error messages or assistant chatter."
)

ARTIFACT_READY_QUESTION: DecisionsNoulQuestionTypedDict = {
    "type": "noul",
    "instructions": (
        "Is this segment plan finished and good for the Script Drafter to follow "
        "as-is, with every piece of source evidence backed by a line-number citation?"
    ),
    "criteria": {
        "true": READY_CRITERIA,
        "false": READY_NOT_CRITERIA,
    },
}


def _ready_question(slug: str) -> tuple[str, DecisionsNoulQuestionTypedDict]:
    """The judge's question for this run: a non-default format brings its own idea of a finished plan."""
    criteria = plan_criteria(slug) or READY_CRITERIA
    return criteria, {**ARTIFACT_READY_QUESTION, "criteria": {"true": criteria, "false": READY_NOT_CRITERIA}}


def _send_back(attempts: int, message: str) -> dict[str, Any]:
    """Jump back to the model with feedback, and count the attempt."""
    return {
        "jump_to": "model",
        "verify_attempts": attempts + 1,
        "messages": [HumanMessage(message)],
    }


@track_call(name="script_planner.verify_artifact", tags=["judge"], metadata={"model": DECISION_JUDGE, "threshold": READY_THRESHOLD})
def _judge_artifact(judged_state: dict[str, Any], question: DecisionsNoulQuestionTypedDict) -> DecisionsResponse:
    """The raw decisions-API call, as its own Opik span: the judge is not a LangChain model, so the graph tracer never sees it."""
    with OpenRouter(api_key=os.environ.get("OPENROUTER_API_KEY")) as client:
        res = client.alpha.decisions.create(
            model=DECISION_JUDGE,
            questions={"artifact_ready": question},
            state=judged_state,
        )
    llm_usage.charge_usage(res)
    return res


@after_agent(can_jump_to=["model"], state_schema=ScriptPlannerState)
def verify_artifact(state: ScriptPlannerState, runtime: Runtime) -> dict[str, Any] | None:
    attempts = state.get("verify_attempts", 0)
    book_title = state.get("book_title")
    if attempts >= MAX_VERIFY_ATTEMPTS or not book_title:
        return None  # out of retries, or nothing to locate the artifact by

    slug = get_book_path(book_title)
    # Read the local view: the planner's file backend writes to the local root, and sync_up() pushes it to the store
    path = data_store.ensure_local(f"{slug}/{ARTIFACT_FILENAME}")
    criteria, question = _ready_question(slug)
    if not path.exists():
        return _send_back(attempts, f"Required file {path} doesn't exist yet. Create it before finishing.")

    content = path.read_text(encoding="utf-8")
    if not content.strip():
        return _send_back(attempts, f"{path} exists but is empty. Write its content before finishing.")

    judged_state: dict[str, Any] = {"artifact_path": path, "artifact": content[:MAX_JUDGE_CHARS]}
    # Some sources are stored as <name>_book_content.md, so match on the suffix
    book_files = data_store.glob(f"{slug}/*{BOOK_FILENAME}")
    if book_files:  # lets the judge flag citations pointing past the end of the source
        book_local = data_store.ensure_local(data_store.relpath(book_files[0]))
        judged_state["book_total_lines"] = len(book_local.read_text(encoding="utf-8").splitlines())
    if len(content) > MAX_JUDGE_CHARS:
        judged_state["note"] = f"Only the first {MAX_JUDGE_CHARS} of {len(content)} characters are shown."

    try:
        res = _judge_artifact(judged_state, question)
    except Exception as err:  # judge outage must not block or loop the agent
        log.warning("[verify_artifact] judge call failed, skipping verification: %s", err)
        return None

    answer = res.answers.get("artifact_ready")
    if not isinstance(answer, DecisionsNoulAnswer):
        log.warning("[verify_artifact] judge gave no yes/no answer (%s), skipping verification", type(answer).__name__)
        return None

    if answer.noul >= READY_THRESHOLD:
        return None  # good to go

    return _send_back(
        attempts,
        f"A reviewer judged {path} not ready (P(ready)={answer.noul:.2f}, need >= {READY_THRESHOLD}). "
        f"Re-read it and fix: {criteria} "
        "Then finish again.",
    )


middleware: list[AgentMiddleware[Any, Any, Any]] = [
    prompt_link(SYSTEM_PROMPT_VERSION),
    file_manager_middleware,
    verify_artifact,
    ModelFallbackMiddleware(
        ChatOpenRouter(model="upstage/solar-pro4", temperature=0.3),
        ChatOpenRouter(model="deepseek/deepseek-v4-flash", temperature=0.3),
    ),
]

script_planner_agent = create_agent(
    script_planner_model,
    state_schema=ScriptPlannerState,
    system_prompt=SYSTEM_PROMPT,
    middleware=middleware,
    checkpointer=checkpointer,
)

script_planner_agent = track(script_planner_agent)