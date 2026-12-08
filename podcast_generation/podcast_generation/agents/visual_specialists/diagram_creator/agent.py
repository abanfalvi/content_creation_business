import logging
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from langchain.agents import create_agent
from langchain.agents.middleware import after_agent, before_model
from langchain_core.messages import HumanMessage
from langchain_openrouter import ChatOpenRouter
from langgraph.runtime import Runtime

from podcast_generation import data_store

from ...models import DIAGRAM_CREATOR_MODEL, track, versioned_prompt, prompt_link
from .render import image_block, svg_to_png
from .tools import DiagramCreatorTools, sha
from .state import DiagramCreatorState

log = logging.getLogger(__name__)

MAX_GATE_ATTEMPTS = 2

_FORBIDDEN_TAGS = {"script", "foreignobject"}
_FORBIDDEN_RAW_RE = re.compile(r"<\s*(script|foreignObject)\b", re.IGNORECASE)
_EXTERNAL_HREF_RE = re.compile(r"(?:xlink:)?href\s*=\s*[\"'](?!#)([^\"']+)[\"']", re.IGNORECASE)


def final_svg_gate(svg_content: str) -> str | None:
    """Return an error string if the SVG breaks a rule, or None if it passes.

    The SVG must be valid XML, with no <script> or <foreignObject>, no event handler attributes such as onload,
    and no href other than internal #id anchors.
    """
    if not svg_content or not svg_content.strip():
        return "The SVG file is empty."

    m = _FORBIDDEN_RAW_RE.search(svg_content)
    if m:
        return f"The SVG contains a forbidden element: <{m.group(1)}>. Remove it."

    try:
        root = ET.fromstring(svg_content)
    except ET.ParseError as e:
        return f"The SVG is not valid XML: {e}"

    for elem in root.iter():
        tag = elem.tag
        if isinstance(tag, str):
            local = tag.rsplit("}", 1)[-1].lower()
            if local in _FORBIDDEN_TAGS:
                return f"The SVG contains a forbidden element: <{local}>. Remove it."
            for attr, value in elem.attrib.items():
                attr_local = attr.rsplit("}", 1)[-1].lower()
                if attr_local.startswith("on"):  # runs script without a <script> element
                    return f"The SVG contains an event handler attribute: {attr_local}. Remove it."
                if attr_local == "href" and not value.startswith("#"):
                    return f'The SVG contains an external href: {attr}="{value}". Only internal #id references are allowed.'

    m = _EXTERNAL_HREF_RE.search(svg_content)
    if m:
        return f'The SVG contains an external href reference to "{m.group(1)}". Only internal #id references are allowed.'

    return None

SYSTEM_PROMPT, SYSTEM_PROMPT_VERSION = versioned_prompt("diagram_creator/system", Path(__file__).parent / "prompt.md")

all_tools = [
    DiagramCreatorTools.write_svg,
    DiagramCreatorTools.edit_svg,
    DiagramCreatorTools.render_svg,
    DiagramCreatorTools.download_file,
]

@before_model(state_schema=DiagramCreatorState)
def show_render(state: DiagramCreatorState, runtime: Runtime) -> dict[str, Any] | None:
    """Show the model the render from the last step. A model accepts a picture only inside a HumanMessage, and that message
    must come after all the step's tool results. A tool cannot place it there, so this middleware does."""
    png = state.get("pending_png")
    if not png:
        return None
    return {
        "pending_png": "",
        "messages": [HumanMessage(content=[
            {"type": "text", "text": "The render of your current SVG:"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + png}},
        ])],
    }


@after_agent(can_jump_to=["model"], state_schema=DiagramCreatorState)
def output_guardrail(state: DiagramCreatorState, runtime: Runtime) -> dict[str, Any] | None:
    """Check the final SVG after the agent finishes.

    The SVG must pass `final_svg_gate`, and the model must have looked at the render of this exact version. The SVG is
    read from the local data store, where `download_file` put it. If the model has not seen this version, the guardrail
    renders it with resvg and sends the image back. A rule violation is sent back without a render. After
    MAX_GATE_ATTEMPTS send-backs, the guardrail adds an error message and stops retrying.
    """
    attempts = state.get("gate_attempts", 0)
    local_svg_path = state.get("local_svg_path")
    svg_path = state.get("svg_path")

    if not local_svg_path and not svg_path:
        return None  # nothing written yet, nothing to validate

    if not local_svg_path:  # written but never downloaded, so there is no file to keep
        if attempts >= MAX_GATE_ATTEMPTS:
            return None
        return {
            "jump_to": "model",
            "gate_attempts": attempts + 1,
            "messages": [HumanMessage("[svg gate] The SVG was never downloaded. Render it to check it, then call download_file.")],
        }

    if attempts >= MAX_GATE_ATTEMPTS:
        log.warning("SVG gate out of attempts (%d); returning readable error", attempts)
        return {
            "messages": [HumanMessage(
                f"[svg gate] No valid, checked SVG after {attempts} correction attempts. "
                "The output must be a valid XML SVG with no <script>, <foreignObject>, event handler or external href, "
                "and you must have looked at its render. There are no more automatic retries."
            )],
        }

    # Read the SVG that download_file saved in the local data store
    svg_content: str | None = None
    if local_svg_path:
        try:
            svg_content = data_store.read_text(local_svg_path)
        except Exception as e:
            log.warning("SVG gate could not read local %s: %s", local_svg_path, e)
    if svg_content is None:
        return None  # the file cannot be read, so accept the turn unchecked

    content_error = final_svg_gate(svg_content)
    rendered_last = state.get("rendered_sha") == sha(svg_content)  # the model looked at exactly this file

    # A rule violation is sent back without a render
    if content_error:
        return {
            "jump_to": "model",
            "gate_attempts": attempts + 1,
            "messages": [HumanMessage(
                f"[svg gate] {content_error} Fix the SVG, call render_svg then download_file."
            )],
        }

    # The SVG is valid but the model has not seen this version, so render it and send the image
    if not rendered_last:
        try:
            png_bytes = svg_to_png(svg_content)
            return {
                "jump_to": "model",
                "gate_attempts": attempts + 1,
                "messages": [HumanMessage(content=[
                    {"type": "text", "text": (
                        "[svg gate] The SVG is valid, but you have not looked at the render of this version. "
                        "The rendered image is below. If something is wrong, fix it, then render and download again. "
                        "If it is right, finish."
                    )},
                    image_block(png_bytes),
                ])],
                "rendered_sha": sha(svg_content),
            }
        except Exception as e:
            log.warning("SVG gate local render failed: %s", e)
            return {
                "jump_to": "model",
                "gate_attempts": attempts + 1,
                "messages": [HumanMessage(
                    "[svg gate] The SVG is valid, but you have not looked at the render of this version. "
                    "Call render_svg and check the image."
                )],
            }
        
    # kill_sandbox(state.get("sandboxId") or "")
    return None 


def build_diagram_creator_model(model_name: str = DIAGRAM_CREATOR_MODEL) -> ChatOpenRouter:
    return ChatOpenRouter(model=model_name, temperature=0.3, timeout=180000, max_tokens=100_000)


def build_diagram_creator_agent(model):
    return track(create_agent(
        model,
        tools=all_tools,
        system_prompt=SYSTEM_PROMPT,
        middleware=[
            prompt_link(SYSTEM_PROMPT_VERSION),
            show_render,
            output_guardrail,
        ],
        state_schema=DiagramCreatorState
    ))
