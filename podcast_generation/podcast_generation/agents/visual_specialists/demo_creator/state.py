from typing import Annotated, Optional

from langchain.agents import AgentState


def _latest(old, new):
    """Reducer for fields that two tool calls of one step may both set. The later value wins, and the step does not fail."""
    return new if new is not None else old


class DemoCreatorState(AgentState):
    html_path: Annotated[Optional[str], _latest]   # the HTML's path in the sandbox
    sandboxId: Annotated[Optional[str], _latest]
    passed_sha: Annotated[Optional[str], _latest]  # hash of the HTML that last passed the render check ("" after a fail)
    gate_attempts: int
