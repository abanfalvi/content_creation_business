import logging
from pathlib import Path
from typing import Any

from langchain.agents import create_agent
from langchain.agents.middleware import after_agent
from langchain_core.messages import HumanMessage
from langchain_openrouter import ChatOpenRouter
from langgraph.runtime import Runtime

from ...models import DEMO_CREATOR_MODEL, prompt_link, track, versioned_prompt
from .state import DemoCreatorState
from .tools import DemoCreatorTools, check_demo

log = logging.getLogger(__name__)

MAX_GATE_ATTEMPTS = 2

SYSTEM_PROMPT, SYSTEM_PROMPT_VERSION = versioned_prompt("demo_creator/system", Path(__file__).parent / "prompt.md")

all_tools = [
    DemoCreatorTools.run_demo,
    DemoCreatorTools.write_demo
]

@after_agent(can_jump_to=["model"], state_schema=DemoCreatorState)
def output_guardrail(state: DemoCreatorState, runtime: Runtime) -> dict[str, Any] | None:
    """Make sure the final HTML passes the fixed render check. The model's claim of success is not trusted: unless this
    exact version has already passed, it is checked here, and a failure goes back to the model, up to MAX_GATE_ATTEMPTS
    times."""
    try:
        result = check_demo(state)
    except Exception:
        log.exception("output_guardrail could not run the demo check")
        return None
    if result is None:
        return None
    passed, report, digest = result
    if passed:
        return {"passed_sha": digest}
    attempts = state.get("gate_attempts") or 0
    if attempts >= MAX_GATE_ATTEMPTS:
        return {"messages": [HumanMessage(content=(
            f"The demo still FAILS the automated render check after {attempts} gate attempts; giving up.\nFAILED\n{report}"))]}
    return {
        "jump_to": "model",
        "gate_attempts": attempts + 1,
        "messages": [HumanMessage(content=(
            "The final demo FAILED the automated render check; a claim of success is not trusted. "
            "Fix the HTML with write_demo and call run_demo until it returns PASSED.\nFAILED\n" + report))],
    }

def build_demo_creator_model(model_name: str = DEMO_CREATOR_MODEL) -> ChatOpenRouter:
    return ChatOpenRouter(model=model_name, temperature=0.3, timeout=180000, max_tokens=100_000)


def build_demo_creator_agent(model):
    return track(create_agent(
        model,
        tools=all_tools,
        system_prompt=SYSTEM_PROMPT,
        middleware=[
            prompt_link(SYSTEM_PROMPT_VERSION),
            output_guardrail,
        ],
        state_schema=DemoCreatorState
    ))
