from typing import Annotated, Optional

from langchain.agents import AgentState


def _latest(old, new):
    """Reducer for fields that two tool calls of one step may both set. The later value wins, and the step does not fail."""
    return new if new is not None else old


class DiagramCreatorState(AgentState):
    svg_path: Annotated[Optional[str], _latest]        # the SVG's path in the sandbox
    local_svg_path: Annotated[Optional[str], _latest]  # where it was downloaded to, in the data store
    sandboxId: Annotated[Optional[str], _latest]
    rendered_sha: Annotated[Optional[str], _latest]    # hash of the SVG the model last looked at
    pending_png: Annotated[Optional[str], _latest]     # a base64 render the model has not been shown yet
    gate_attempts: int
