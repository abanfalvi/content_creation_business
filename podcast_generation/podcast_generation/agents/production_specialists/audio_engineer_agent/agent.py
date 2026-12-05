from podcast_generation import data_store
from pathlib import Path
from typing import Callable

from langchain_openrouter import ChatOpenRouter
from langchain.agents import create_agent
from langchain.agents.middleware import FilesystemFileSearchMiddleware, ModelFallbackMiddleware

from langchain.agents.middleware import wrap_model_call, ModelRequest, ModelResponse


from .tools import AudioEngineerTools
from .state import AudioEngineerState
from ...models import AUDIO_ENGINEER_MODEL, track, versioned_prompt, prompt_link, link_prompts
from ..utils import checkpointer



SYSTEM_PROMPT, SYSTEM_PROMPT_VERSION = versioned_prompt("audio_engineer/system", Path(__file__).parent / "prompt.md")

# Appended to the system prompt (not formatted, so braces in it are safe).
REMOTION_PROMPT, REMOTION_PROMPT_VERSION = versioned_prompt("audio_engineer/remotion", Path(__file__).parent / "remotion_prompt.md")
SYSTEM_PROMPT += "\n\n" + REMOTION_PROMPT

REVIEW_PROMPT, REVIEW_PROMPT_VERSION = versioned_prompt("audio_engineer/review", Path(__file__).parent / "review_prompt.md")

audio_engineer_model = ChatOpenRouter(
    model=AUDIO_ENGINEER_MODEL,
    temperature=0.2,
    timeout=180000,  # ms — httpx's 5s client default isn't enough to upload a multi-MB base64 audio payload
)

all_tools = [
    AudioEngineerTools.listen_audio,
    AudioEngineerTools.generate_audio,
    AudioEngineerTools.record_rubric_scores,
    AudioEngineerTools.exec_sbx_command,
    AudioEngineerTools.sbx_read,
    AudioEngineerTools.sbx_write,
    AudioEngineerTools.sbx_upload,
    AudioEngineerTools.sbx_download,
    AudioEngineerTools.load_available_skills,
    AudioEngineerTools.load_skill_content
]

STEP_CONFIG = {
    "edit_audio": {
        "prompt": "",
        "tools": [t for t in all_tools if t is not AudioEngineerTools.record_rubric_scores],
        "requires": [],
    },
    "score_final_result": {
        "prompt": REVIEW_PROMPT,
        "tools": [AudioEngineerTools.record_rubric_scores],
        "requires": [],
    },
    
}

@wrap_model_call
def apply_step_config(
    request: ModelRequest,
    handler: Callable[[ModelRequest], ModelResponse],
) -> ModelResponse:
    """Configure agent behavior based on the current step."""
    active_agent = request.state.get("active_step")
    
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
        link_prompts(REVIEW_PROMPT_VERSION)  # the review step swaps in REVIEW_PROMPT, the only step prompt
        print("System prompt changed")
        request = request.override(
            system_prompt=step_prompt,
            tools=stage_config["tools"],
        )
    else:
        request = request.override(
            tools=stage_config["tools"],
        )

    return handler(request)

audio_engineer = create_agent(
    audio_engineer_model,
    tools=all_tools,
    state_schema=AudioEngineerState,
    system_prompt=SYSTEM_PROMPT,
    middleware=[
        prompt_link(SYSTEM_PROMPT_VERSION, REMOTION_PROMPT_VERSION),
        apply_step_config,
        FilesystemFileSearchMiddleware(
            root_path=str(data_store.local_root()),
            use_ripgrep=True,
        ),
        ModelFallbackMiddleware(
            ChatOpenRouter(model="google/gemini-2.5-flash-lite", temperature=0.2),
            ChatOpenRouter(model="thinkingmachines/inkling-2-small", temperature=0.2)
        )
    ],
    checkpointer=checkpointer,
    # response_format=RubricScores
)

audio_engineer_agent = track(audio_engineer)