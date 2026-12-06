"""Central registry of the OpenRouter model each agent runs on.

Swap a model here rather than in the agent file that uses it.

Also owns the Opik setup: agents call `track(graph)` instead of configuring
Opik themselves, and plain functions call `track_call(name)` or pass
`langchain_callbacks()` to a one-shot model call. Opik is configured through the environment (OPIK_API_KEY and
OPIK_WORKSPACE from `.env`; OPIK_PROJECT_NAME is set in `settings`), so nothing
connects to the network until a trace is actually sent.
"""
from pathlib import Path
from langchain.agents.middleware import before_agent
from opik import opik_context
from opik import track as _opik_track
from opik.integrations.langchain import OpikTracer, track_langgraph
from opik import Prompt

def track(graph, trace=True):
    """Attach Opik tracing to a compiled LangGraph graph and return it.

    Each graph gets its own OpikTracer: track_langgraph stores the graph's
    structure on the tracer, so a shared tracer would show the last-tracked
    agent's graph on every trace.
    """
    if trace:
        return track_langgraph(graph, OpikTracer())
    else:
        return graph


def track_call(name: str, **kwargs):
    """`opik.track` for a plain function — the calls a graph tracer never sees.

    Wrap the raw OpenRouter SDK calls (TTS, STT, embeddings, rerank, images, the
    decision judges) and one-shot calls made outside any graph. Inside a
    `track()`-ed graph the call nests as a span of the graph's trace; outside one
    it starts its own trace. `kwargs` pass through to `opik.track` — use
    `capture_output=False` / `ignore_arguments=[...]` where the payload is too
    big to log (audio bytes, embedding vectors, image base64). Without OPIK
    credentials the decorator is a passthrough.
    """
    return _opik_track(name=name, **kwargs)


def langchain_callbacks() -> list:
    """A fresh OpikTracer as LangChain callbacks, for one-shot model calls outside a tracked graph.

    Inside a `track()`/`track_call()` context the call nests as a span of the
    current trace (both share opik's context storage); standalone it starts its
    own trace with full LLM usage.
    """
    return [OpikTracer()]


def set_span_details(**kwargs) -> None:
    """`opik_context.update_current_span`, but a no-op when no span is active.

    `update_current_span` raises when the context holds no span (e.g. tracing
    disabled, or the call sits outside a `track_call`); span details are
    best-effort and must never break the wrapped call.
    """
    if opik_context.get_current_span_data() is None:
        return
    opik_context.update_current_span(**kwargs)


def versioned_prompt(name: str, path: Path, **kwargs) -> tuple[str, Prompt | None]:
    """Read a prompt file and register it as an Opik prompt version.

    Returns (text, opik_prompt). An unchanged file is a no-op; an edited file
    becomes a new version. Registration is best-effort so a Opik outage never
    blocks the agent from starting.
    """
    prompt_text = path.read_text(encoding="utf-8")
    try:
        return prompt_text, Prompt(name=name, prompt=prompt_text, validate_placeholders=False, **kwargs)
    except Exception:
        return prompt_text, None


def link_prompts(*prompts: Prompt | None) -> None:
    """Attach prompt versions to the current span and trace, so Opik shows which version a run used.

    Skips `None` (a prompt that failed to register) and does nothing when no trace is active.
    Opik dedupes by prompt id + version, so linking the same prompt twice is harmless.
    """
    for prompt in prompts:
        if prompt is None:
            continue
        opik_context.attach_prompt_to_current_span(prompt)
        opik_context.attach_prompt_to_current_trace(prompt)


def prompt_link(*prompts: Prompt | None):
    """Agent middleware: link `prompts` to the trace each time the agent starts. Add it to `create_agent(middleware=...)`."""
    @before_agent
    def _link_prompts(state, runtime):
        link_prompts(*prompts)
        return None

    return _link_prompts


# Content specialists
EXPERT_BUILDER_MODEL = "minimax/minimax-m3.1-flash"
SCRIPT_DRAFTER_MODEL = "minimax/minimax-m3.1-flash"
SCRIPT_PLANNER_MODEL = "minimax/minimax-m3.1-flash"
EVALUATOR_MODEL = "z-ai/glm-5.3-flash"
DIGEST_MODEL = "z-ai/glm-5.3-flash" 
DIRECTOR_MODEL = "deepseek/deepseek-v4-flash-0731"

# Production specialists
AUDIO_ENGINEER_MODEL = "xiaomi/mimo-v2.6-flash"

# Speech-to-text for YouTube sources (OpenRouter /audio/transcriptions)
TRANSCRIPTION_MODEL = "x-ai/grok-stt-2.0"

# Report writings
REPORT_WRITER_MODEL = "minimax/minimax-m3.1-flash"

# Chat (question answering over the selected sources)
CHAT_MODEL = "baidu/ernie-5.5-flash-preview:free"
FALLBACK_MODEL = "z-ai/glm-5.3-flash"

# One-shot call that names a chat after its first message
CHAT_TITLE_MODEL = "z-ai/glm-5.3-flash"

# Compressor Model
COMPRESSOR_MODEL = "inclusionai/ling-3.1-flash"

# Lessons Learned Extractor Model
LL_EXTRACTOR_AGENT = "deepseek/deepseek-v4-flash-0731"

# Successful traces to skill converter model
SKILL_CONVERTER_MODEL = "tencent/hy4-flash"

# Decision model used
DECISION_JUDGE = "respan/span-02"

# STT model
TTS_MODEL = "fish-audio/s3-pro:free"

# Models for infographic generation
IMG_GEN_MODEL = "meta/muse-image"
PROMPT_ENHANCER_MODEL = "tencent/hy4-flash"
IMG_CRITIC_DECISION_MODEL = "respan/span-02"
IMG_CRITIC_MODEL = "minimax/minimax-m3.1-flash"