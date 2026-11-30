"""Central registry of the OpenRouter model each agent runs on.

Swap a model here rather than in the agent file that uses it.

Also owns the Opik setup: agents call `track(graph)` instead of configuring
Opik themselves. Opik is configured through the environment (OPIK_API_KEY and
OPIK_WORKSPACE from `.env`; OPIK_PROJECT_NAME is set in `settings`), so nothing
connects to the network until a trace is actually sent.
"""
from opik.integrations.langchain import OpikTracer, track_langgraph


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
AUDIO_DECISION_JUDGE = "heygen/heygen-decision-1-turbo"