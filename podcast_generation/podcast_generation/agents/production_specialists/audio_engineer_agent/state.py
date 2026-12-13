from typing import Literal, TypedDict

from langchain.agents import AgentState
from typing_extensions import NotRequired

RUBRIC_DIMENSIONS = (
    "loudness_consistency",
    "noise_clarity",
    "silence_pacing",
    "transitions",
    "technical_compliance",
)


class RubricScores(TypedDict):
    loudness_consistency: int
    noise_clarity: int
    silence_pacing: int
    transitions: int
    technical_compliance: int
    evidence: dict[str, str]  # per dimension: what was heard, keyed by dimension name
    final_audio_path: str

class AudioEngineerState(AgentState):
    active_step: NotRequired[Literal["edit_audio", "score_final_result"]]
    rubric_scores: RubricScores
    sandboxId: NotRequired[str]
    audio_path: NotRequired[str]
