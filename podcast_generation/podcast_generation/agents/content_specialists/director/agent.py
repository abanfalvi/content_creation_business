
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

    # Look up step configuration
    stage_config = STEP_CONFIG[active_agent]

    # Validate required state exists
    for key in stage_config["requires"]:
        if request.state.get(key) is None:
            raise ValueError(f"{key} must be set before reaching {active_agent}")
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

# update_specialist_skills is defined in DirectorTools but not registered here.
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
    )
    return track(agent)


def __getattr__(name: str):
    # `from ...director.agent import director_agent` keeps working; it builds the graph on first access.
    if name == "director_agent":
        return get_director_agent()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
