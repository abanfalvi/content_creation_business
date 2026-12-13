import threading

from e2b import Sandbox

from podcast_generation.settings import E2B_DEMO_TEMPLATE

SANDBOX_CACHE: dict[str, Sandbox] = {}
SANDBOX_CACHE_LOCK = threading.Lock()

def kill_sandbox(sandbox_id: str) -> None:
    """Stop a sandbox. Errors are ignored, because it may already be gone. It also stops by itself at its timeout."""
    if not sandbox_id:
        return
    with SANDBOX_CACHE_LOCK:
        SANDBOX_CACHE.pop(sandbox_id, None)
    try:
        Sandbox.kill(sandbox_id)
    except Exception:  # noqa: BLE001 - nothing useful to do about a sandbox that cannot be stopped
        pass

def create_sandbox(thread_id: str, demo: bool = False) -> Sandbox:
    """Start the sandbox for one run. The caller puts its id in the agent's state as `sandboxId` and kills it afterwards."""
    sandbox = Sandbox.create(
        allow_internet_access=False,
        template=E2B_DEMO_TEMPLATE if demo else None,
        timeout=11*60,
        lifecycle={"on_timeout": "kill"},
        metadata={"episode_thread": thread_id},
    )
    with SANDBOX_CACHE_LOCK:
        SANDBOX_CACHE[sandbox.sandbox_id] = sandbox
    return sandbox

