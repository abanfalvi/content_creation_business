import hashlib
import json
import os
import shlex
from typing import Callable, TypeVar

import html5lib

from e2b import Sandbox, CommandExitException
from langchain.tools import tool, ToolRuntime
from langgraph.types import Command
from langchain_core.messages import ToolMessage

from .demo_launch_script import DEMO_CHECK, DEMO_POLICY
from .state import DemoCreatorState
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

def _call_sandbox(state: DemoCreatorState, sandbox: Sandbox, op: Callable[[Sandbox], T]) -> T:
    """Run op(sandbox). If it fails, reconnect once and retry, because the cached handle may be stale.
    A command that exits non-zero is a real result, so it is not retried."""
    try:
        return op(sandbox)
    except CommandExitException:
        raise
    except Exception:
        return op(_connect_sandbox(state["sandboxId"], refresh=True))

def _open_sandbox(runtime: ToolRuntime[None, DemoCreatorState]) -> Sandbox | str:
    """The sandbox for this run, or an error message the tool can return to the model."""
    if not _verify_e2b_connection("E2B_API_KEY"):
        return "This tool needs the E2B API key, which is missing. Say so in your response."
    sandbox_id = runtime.state.get("sandboxId")
    if not sandbox_id:  # a bug in the caller, not something the model can fix
        raise RuntimeError("The demo creator needs a sandboxId in its state. Start one with create_sandbox.")
    try:
        return _connect_sandbox(sandbox_id)
    except Exception as error:
        return f"Could not connect to the sandbox: {error}. Say so in your response."

def _sandbox_reply(sandbox: Sandbox, runtime: ToolRuntime[None, DemoCreatorState], content: str, **state_update) -> Command:
    """A tool's result: the text for the model and the state this step changed, which is the sandbox id and `state_update`."""
    return Command(
        update={
            "sandboxId": sandbox.sandbox_id,
            **state_update,
            "messages": [ToolMessage(content=content, tool_call_id=runtime.tool_call_id)],
        }
    )

def _not_an_html(code: str) -> str | None:
    parser = html5lib.HTMLParser(strict=True)
    try:
        parser.parse(code)
    except html5lib.html5parser.ParseError as error:
        return f"Invalid HTML: {error}"
    return None

def read_demo(sandbox: Sandbox, html_path: str) -> str:
    return sandbox.files.read(html_path, format="text")


def run_demo_check(sandbox: Sandbox, html_path: str) -> tuple[bool, str]:
    """The fixed render check, shared by the run_demo tool and the output guardrail: load the demo in headless Chromium,
    under the policy the app serves it with, and report console and uncaught errors. Returns (passed, report)."""
    sandbox.files.write("/home/user/_demo_check.py", DEMO_CHECK)
    command = f"python /home/user/_demo_check.py {shlex.quote(html_path)} {shlex.quote(DEMO_POLICY)}"
    result = sandbox.commands.run(command, timeout=45)
    report = json.loads(result.stdout.split("===DEMO_CHECK===")[1].strip().splitlines()[-1])
    lines = [f"title: {report['title']!r}"] if report.get("title") else []
    if report.get("console_errors"):
        lines.append("console errors: " + "; ".join(report["console_errors"]))
    if report.get("page_errors"):
        lines.append("uncaught errors: " + "; ".join(report["page_errors"]))
    if report.get("blocked_external_requests"):
        lines.append(f"blocked external requests (there is no network): {report['blocked_external_requests']}")
    return report["passed"], ("\n".join(lines) or "no errors")


def check_demo(state: DemoCreatorState) -> tuple[bool, str, str] | None:
    """Check the demo this run has written: (passed, report, hash of the checked HTML), or None if there is none.
    A version that has already passed (`passed_sha`) is not run again."""
    html_path = state.get("html_path")
    sandbox_id = state.get("sandboxId")
    if not html_path or not sandbox_id:
        return None

    def check(sandbox: Sandbox) -> tuple[bool, str, str]:
        digest = sha(read_demo(sandbox, html_path))
        if digest == state.get("passed_sha"):
            return True, "already checked", digest
        return (*run_demo_check(sandbox, html_path), digest)

    return _call_sandbox(state, _connect_sandbox(sandbox_id), check)


class DemoCreatorTools:

    @tool
    @staticmethod
    def write_demo(code: str, path: str, runtime: ToolRuntime[None, DemoCreatorState]) -> Command | str:
        "Write the demo content into the file"
        problem = _not_an_html(code)
        if problem:
            return f"Not saved: {problem}. Write complete HTML content again."
        sbx = _open_sandbox(runtime)
        if isinstance(sbx, str):
            return sbx
        try:
            _call_sandbox(runtime.state, sbx, lambda s: s.files.write(path, code))
            return _sandbox_reply(sbx, runtime, f"Saved {path} in the sandbox. Call run_demo to test it.", html_path=path)
        except Exception as error:
            return _sandbox_reply(sbx, runtime, f"Could not write {path}: {error}")

    @tool
    @staticmethod
    def run_demo(runtime: ToolRuntime[None, DemoCreatorState]) -> Command | str:
        """Load the demo in headless Chromium and check that it renders cleanly. Returns PASSED or FAILED with the errors."""
        html_path = runtime.state.get("html_path")
        if html_path is None:
            return "No HTML has been written yet. Call write_demo first, then run_demo."
        sbx = _open_sandbox(runtime)
        if isinstance(sbx, str):
            return sbx
        try:
            passed, report = _call_sandbox(runtime.state, sbx, lambda s: run_demo_check(s, html_path))
            digest = sha(_call_sandbox(runtime.state, sbx, lambda s: read_demo(s, html_path))) if passed else ""
        except Exception as error:
            return _sandbox_reply(sbx, runtime, f"Could not run the demo check: {str(error)[-300:]}")
        verdict = "PASSED" if passed else "FAILED"
        hint = "" if passed else "\nFix the HTML with write_demo, then call run_demo again."
        return _sandbox_reply(sbx, runtime, f"{verdict}\n{report}{hint}", passed_sha=digest)


    # @tool
    # @staticmethod
    # def interact_demo(actions: str, runtime: ToolRuntime[None, DemoCreatorState]) -> Command | str:
    #     """Click, fill, or check the demo. `actions` is a JSON list, e.g.
    #     [{"action":"click","target":"Submit"}, {"action":"fill","target":"Email","value":"a@b.c"},
    #      {"action":"expect_text","contains":"Success"}].
    #     Actions accumulate: each call replays all actions from a fresh page load and reports the transcript."""
    #     html_path = runtime.state.get("html_path")
    #     if html_path is None:
    #         return "No HTML has been written yet. Call write_demo first."
    #     try:
    #         new_actions = json.loads(actions)
    #         assert isinstance(new_actions, list)
    #     except Exception:
    #         return 'actions must be a JSON list, e.g. [{"action":"click","target":"Submit"}]'
    #     sbx = _open_sandbox(runtime)
    #     if isinstance(sbx, str):
    #         return sbx
    #     all_actions = (runtime.state.get("demo_actions") or []) + new_actions
    #     try:
    #         result = _call_sandbox(runtime.state, sbx, lambda s: s.commands.run(
    #             f"python /home/user/_driver.py {html_path} {json.dumps(all_actions)!r}", timeout=60))
    #         steps = json.loads(result.stdout.split("===DEMO===")[1])
    #         return _sandbox_reply(sbx, runtime, _format_transcript(steps), demo_actions=new_actions)
    #     except Exception as error:
    #         return _sandbox_reply(sbx, runtime, f"Interaction failed: {str(error)[-300:]}", demo_actions=new_actions)