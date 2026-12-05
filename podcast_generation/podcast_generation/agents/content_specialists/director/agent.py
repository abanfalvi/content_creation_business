
import logging
from functools import cache
from pathlib import Path

log = logging.getLogger(__name__)

from langchain.agents import create_agent
from langchain.agents.middleware import wrap_model_call, ModelRequest, ModelResponse, FilesystemFileSearchMiddleware
from langchain_openrouter import ChatOpenRouter

from typing import Callable


from .tools import DirectorTools
from .step_prompts import ContentDirectorPrompt
from .state import MultiAgentState
from ..expert_builder_agent.agent import expert_builder_agent
from ..script_drafter_agent.agent import script_drafter_agent
from ...models import DIRECTOR_MODEL, track, versioned_prompt, prompt_link
from podcast_generation.settings import SKILLS_DIR
from ..utils import checkpointer



SYSTEM_PROMPT, SYSTEM_PROMPT_VERSION = versioned_prompt("content_director/system", Path(__file__).parent / "prompt.md")

director_model = ChatOpenRouter(
    model=DIRECTOR_MODEL,
    temperature=.2
)

content_skills_search = FilesystemFileSearchMiddleware(
    root_path=str(SKILLS_DIR / "content_skills"),
    use_ripgrep=True,
)

# Step configuration: maps each step name (the `active_agent` state value) to
#   prompt   - system prompt override for the step; "" keeps the director's base prompt
#   tools    - the only tools the model can see during the step
#   requires - state keys that must be set before the step may run
# Single-tool steps are for forcing one stage (the CLI's --step); the multi-tool
# steps (review_expert_profile, full_flexibility) let the director pick the stage.
STEP_CONFIG = {
    "call_expert_builder_agent": {
        "prompt": "",
        "tools": [DirectorTools.call_expert_builder_agent],
        "requires": [],
    },
    "call_script_drafter_agent": {
        "prompt": "",
        "tools": [DirectorTools.call_script_drafter_agent],
        "requires": [],
    },
    # set current step/ active agent to this, when needed, during invoke method
    "edit_prompts_skills": {
        "prompt": "",
        "tools": [DirectorTools.update_specialist_skills, *content_skills_search.tools],
        "requires": [],
    },
    "review_expert_profile": {
        "prompt": ContentDirectorPrompt.REVIEW_EXPERT_PROFILE,
        "tools": [DirectorTools.call_expert_builder_agent, DirectorTools.call_script_drafter_agent],
        "requires": [],
    },
    "human_review": {
        "prompt": ContentDirectorPrompt.SUBMIT_FOR_REVIEW,
        "tools": [DirectorTools.human_review],
        "requires": [],
    },
    # UNHOOKED (memory / self-evolution): nothing routes here while the lessons step is off.
    "get_lessons_learned": {
        "prompt": "",
        "tools": [DirectorTools.save_learnable_traces],
        "requires": [],
    },
    # Where an approved script lands now: no tools, so the model just confirms and the run ends.
    "approved": {
        "prompt": "The user approved the script. Reply with one short sentence confirming it is done. Do not call any tools.",
        "tools": [],
        "requires": [],
    },
    "full_flexibility": {
        "prompt": "",
        "tools": [DirectorTools.call_expert_builder_agent, DirectorTools.call_script_drafter_agent],
        "requires": [],
    },
}

# Used when no step is set (or an unknown one is), instead of crashing the run.
DEFAULT_STEP = "full_flexibility"

def _extract_message_trace(agent, thread_id: str, tag_key: str, tag_value: str | None = None):
    """Walk one graph's own checkpoint history, diffing `messages` between
    consecutive snapshots, and tag each extracted entry with `tag_key`.

    Pass `tag_value` for a sub-agent's own single-purpose thread, where
    every entry belongs to that one agent. Leave it None for the
    director's own multi-step thread, where the tag (`active_agent`)
    varies snapshot to snapshot and gets read fresh from each one; in
    that mode, snapshots missing `tag_key` entirely are skipped, since
    they'd otherwise be sub-agent checkpoints leaking onto this thread.
    """
    trace = []
    prev_len = 0

    history = list(agent.get_state_history({"configurable": {"thread_id": thread_id}}))
    for snapshot in reversed(history):
        if tag_value is None and tag_key not in snapshot.values:
            continue
        messages = snapshot.values.get("messages", [])
        new_messages = messages[prev_len:]
        prev_len = len(messages)
        tag = tag_value if tag_value is not None else snapshot.values.get(tag_key)

        for msg in new_messages:
            if hasattr(msg, "tool_calls") and msg.tool_calls:
                for call in msg.tool_calls:
                    trace.append({
                        "step": snapshot.metadata["step"],
                        tag_key: tag,
                        "action": "called_tool",
                        "tool": call["name"],
                        "args": call["args"],
                    })
            elif type(msg).__name__ == "ToolMessage":
                trace.append({
                    "step": snapshot.metadata["step"],
                    tag_key: tag,
                    "action": "tool_result",
                    "content": msg.content,
                })
            elif type(msg).__name__ == "AIMessage":
                trace.append({
                    "step": snapshot.metadata["step"],
                    tag_key: tag,
                    "reasoning": "".join(b["reasoning"] for b in msg.content_blocks if b["type"] == "reasoning"),
                    "text": "".join(b["text"] for b in msg.content_blocks if b["type"] == "text"),
                })
    return trace


# Maps the agent_name used by save_learnable_traces to (its own compiled
# graph, the thread-id suffix director_tools.py invokes it with).
SUB_AGENTS = {
    "expert_builder_agent": (expert_builder_agent, "expert_builder"),
    "script_drafter_agent": (script_drafter_agent, "script_drafter"),
}


def extract_learnable_traces(thread_id: str, agent):
    trace = _extract_message_trace(agent, thread_id, "active_agent")
    for agent_name, (sub_agent, thread_suffix) in SUB_AGENTS.items():
        trace += _extract_message_trace(sub_agent, f"{thread_id}::{thread_suffix}", "agent_name", agent_name)
    return trace

@wrap_model_call
def apply_step_config(
    request: ModelRequest,
    handler: Callable[[ModelRequest], ModelResponse],
) -> ModelResponse:
    """Configure agent behavior based on the current step."""
    active_agent = request.state.get("active_agent")
    if active_agent not in STEP_CONFIG:
        log.warning("Active agent %r is not a known step, falling back to %r", active_agent, DEFAULT_STEP)
        active_agent = DEFAULT_STEP
    log.info("Active agent is %s", active_agent)
    thread_id = request.runtime.execution_info.thread_id

    # Look up step configuration
    stage_config = STEP_CONFIG[active_agent]

    # Validate required state exists
    for key in stage_config["requires"]:
        if request.state.get(key) is None:
            raise ValueError(f"{key} must be set before reaching {active_agent}")
    if active_agent == "get_lessons_learned":
        traces = extract_learnable_traces(thread_id, get_director_agent())
        step_prompt = f"""
            Analyse the following traces by collecting the steps that were successully
            taken to solve the next part of the question AND should serve as a reinforcing
            example of how this question/issue should be solved.
            In addition, make sure to collect those steps where the agent had troubles/failed
            to successfully, or smoothly, solve the part of the question/issue at hand AND should
            serve as a learning trace of what should be avoided in the future.

            When you call save_learnable_traces, write every trace as a universal
            lesson that generalizes to producing an episode from ANY book, not
            just the one processed in this run. Strip out the specific book
            title, author, character names, or any other content unique to
            this run, and keep only the transferable pattern in how the agent
            reasoned, chose tools, or handled the situation.

            Traces collected for this run: {traces}
        """

    else:
        step_prompt = stage_config["prompt"].format(
            **request.state
            )

    # Inject system prompt and step-specific tools
    if step_prompt:
        request = request.override(
            system_prompt=step_prompt,
            tools=stage_config["tools"],
        )
    else:
        request = request.override(
            tools=stage_config["tools"],
        )

    return handler(request)

# UNHOOKED (memory / self-evolution): update_specialist_skills and
# save_learnable_traces are defined in DirectorTools but not registered here, and no store is passed below.
all_tools = [
    DirectorTools.call_expert_builder_agent,
    DirectorTools.call_script_drafter_agent,
    DirectorTools.human_review,
]

@cache
def get_director_agent():
    """Build the content director on first use, not at import time."""
    agent = create_agent(
        model=director_model,
        tools=all_tools,
        system_prompt=SYSTEM_PROMPT,
        state_schema=MultiAgentState,
        middleware=[
            prompt_link(SYSTEM_PROMPT_VERSION),
            apply_step_config,
            # UNHOOKED (self-evolution): content_skills_search (skill lookup for editing skills)
        ],
        checkpointer=checkpointer,
        # UNHOOKED (memory): store=get_shared_store() (lessons-learned traces)
    )
    return track(agent)


def __getattr__(name: str):
    # `from ...director.agent import director_agent` keeps working; it builds the graph on first access.
    if name == "director_agent":
        return get_director_agent()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
