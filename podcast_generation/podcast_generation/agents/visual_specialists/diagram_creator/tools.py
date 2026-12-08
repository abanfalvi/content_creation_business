import base64
import hashlib
import os
import threading
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Callable, TypeVar

from e2b import Sandbox, CommandExitException
from langchain.tools import tool, ToolRuntime
from langgraph.types import Command
from langchain_core.messages import ToolMessage

from podcast_generation import data_store

from .render import DIAGRAM_DIR, svg_to_png
from .state import DiagramCreatorState
from ..utils import SANDBOX_CACHE, SANDBOX_CACHE_LOCK

T = TypeVar("T")

def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]

def _verify_e2b_connection(api_key: str) -> bool:
    e2b_api_key = os.environ.get(api_key)
    if e2b_api_key is None:
        return False
    return True

def _connect_sandbox(sandbox_id: str, *, refresh: bool = False) -> Sandbox:
    """A handle to a running sandbox, cached. `refresh` replaces the cached handle."""
    if not refresh:
        with SANDBOX_CACHE_LOCK:
            cached = SANDBOX_CACHE.get(sandbox_id)
        if cached is not None:
            return cached
    sandbox = Sandbox.connect(sandbox_id=sandbox_id)
    with SANDBOX_CACHE_LOCK:
        SANDBOX_CACHE[sandbox_id] = sandbox
    return sandbox

def _call_sandbox(state: DiagramCreatorState, sandbox: Sandbox, op: Callable[[Sandbox], T]) -> T:
    """Run op(sandbox). If it fails, reconnect once and retry, because the cached handle may be stale.
    A command that exits non-zero is a real result, so it is not retried."""
    try:
        return op(sandbox)
    except CommandExitException:
        raise
    except Exception:
        return op(_connect_sandbox(state["sandboxId"], refresh=True))

def _open_sandbox(runtime: ToolRuntime[None, DiagramCreatorState]) -> Sandbox | str:
    """The sandbox for this run, or an error message the tool can return to the model."""
    if not _verify_e2b_connection("E2B_API_KEY"):
        return "This tool needs the E2B API key, which is missing. Say so in your response."
    sandbox_id = runtime.state.get("sandboxId")
    if not sandbox_id:  # a bug in the caller, not something the model can fix
        raise RuntimeError("The diagram creator needs a sandboxId in its state. Start one with create_sandbox.")
    try:
        return _connect_sandbox(sandbox_id)
    except Exception as error:
        return f"Could not connect to the sandbox: {error}. Say so in your response."

def _sandbox_reply(sandbox: Sandbox, runtime: ToolRuntime[None, DiagramCreatorState], content: str, **state_update) -> Command:
    """A tool's result: the text for the model and the state this step changed, which is the sandbox id and `state_update`.

    Tools do not send pictures. They put one in `pending_png`, and the `show_render` middleware sends it after all the
    step's tool results. If two tool calls of one step each sent a picture, the pictures would sit between the results,
    and providers reject that."""
    return Command(
        update={
            "sandboxId": sandbox.sandbox_id,
            **state_update,
            "messages": [ToolMessage(content=content, tool_call_id=runtime.tool_call_id)],
        }
    )

def _not_an_svg(code: str) -> str | None:
    """Why `code` is not an SVG document, or None. Rendering a broken one may not fail, only look wrong, so check it here."""
    try:
        root = ET.fromstring(code.strip())
    except ET.ParseError as error:
        return f"not well-formed XML ({error})"
    if root.tag.rsplit("}", 1)[-1] != "svg":
        return "the document's root element must be <svg>"
    return None

class DiagramCreatorTools:

    @tool
    @staticmethod
    def write_svg(code: str, path: str, runtime: ToolRuntime[None, DiagramCreatorState]) -> Command | str:
        "Write the SVG file in an isolated sandbox"
        problem = _not_an_svg(code)
        if problem:
            return f"Not saved: {problem}. Write the complete <svg xmlns=\"http://www.w3.org/2000/svg\" ...>...</svg> document again."
        sbx = _open_sandbox(runtime)
        if isinstance(sbx, str):
            return sbx
        try:
            _call_sandbox(runtime.state, sbx, lambda s: s.files.write(path, code))
            return _sandbox_reply(sbx, runtime, f"Saved {path} in the sandbox. Call render_svg to look at the image.", svg_path=path)
        except Exception as error:
            return _sandbox_reply(sbx, runtime, f"Could not write {path}: {error}")

    @tool
    @staticmethod
    def edit_svg(old_code: str, new_code: str, runtime: ToolRuntime[None, DiagramCreatorState]) -> Command | str:
        "Edit the SVG file in an isolated sandbox"
        svg_path = runtime.state.get("svg_path")
        if svg_path is None:
            return "No SVG has been written yet. Call write_svg first."
        sbx = _open_sandbox(runtime)
        if isinstance(sbx, str):
            return sbx
        svg_content: str = _call_sandbox(runtime.state, sbx, lambda s: s.files.read(svg_path, format="text"))
        n_matches = svg_content.count(old_code) if old_code else 0
        if n_matches == 0:
            return f"No edit was made. This text was not found in the file: {old_code}"
        if n_matches > 1:
            return f"No edit was made. This text occurs more than once, so give a longer snippet that occurs once: {old_code}"
        updated_content = svg_content.replace(old_code, new_code, 1)
        _call_sandbox(runtime.state, sbx, lambda s: s.files.write(svg_path, updated_content))
        return _sandbox_reply(sbx, runtime, f"Saved {svg_path} in the sandbox. Call render_svg to look at the image.")

    @tool
    @staticmethod
    def render_svg(runtime: ToolRuntime[None, DiagramCreatorState]) -> Command | str:
        "Render the SVG file to look at the results of your code"
        svg_path = runtime.state.get("svg_path")
        if svg_path is None:
            return "No SVG has been written yet. Call write_svg first, then call this tool."
        sbx = _open_sandbox(runtime)
        if isinstance(sbx, str):
            return sbx
        try:
            svg_content = _call_sandbox(runtime.state, sbx, lambda s: s.files.read(svg_path, format="text"))
        except Exception:
            entries = sbx.files.list("/home/user")
            return _sandbox_reply(sbx, runtime, f"File not found: {svg_path}. Files in /home/user: {', '.join(entry.name for entry in entries)}")
        try:
            png_bytes = svg_to_png(svg_content)
        except Exception as error:  # return the error to the model as text, so the run does not crash
            return _sandbox_reply(sbx, runtime, f"The SVG could not be rendered: {str(error)[-300:]}. Fix it with write_svg or edit_svg, then render again.")
        return _sandbox_reply(
            sbx, runtime, "Rendered. The picture follows in the next message. Look at it carefully.",
            pending_png=base64.b64encode(png_bytes).decode("ascii"), rendered_sha=sha(svg_content),
        )

    @tool
    @staticmethod
    def download_file(path: str, runtime: ToolRuntime[None, DiagramCreatorState]) -> Command | str:
        """Copy a file from the sandbox into the local data store.

        The output guardrail checks the local copy, so call this after the last edit of the SVG and before finishing.
        """
        sbx = _open_sandbox(runtime)
        if isinstance(sbx, str):
            return sbx
        try:
            file_bytes = _call_sandbox(runtime.state, sbx, lambda s: s.files.read(path, format="bytes"))
            # The model uses the same file name in every run, such as diagram.svg, so name the copy after the thread.
            rel = f"{DIAGRAM_DIR}/{runtime.execution_info.thread_id}{Path(path).suffix or '.svg'}"
            data_store.write_bytes(rel, bytes(file_bytes))
            local = data_store.ensure_local(rel)
            return _sandbox_reply(
                sbx, runtime,
                f"Saved {path} to the local data store as {rel}, at {local}. "
                "The guardrail checks this copy.",
                svg_path=path, local_svg_path=rel,
            )
        except Exception as error:
            return _sandbox_reply(sbx, runtime, f"Could not download {path}: {error}")
