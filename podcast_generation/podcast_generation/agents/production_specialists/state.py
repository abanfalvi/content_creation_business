from typing import TypedDict, Literal, Optional

from typing_extensions import NotRequired

from .audio_engineer_agent.state import RubricScores

class VoiceWorkflowState(TypedDict):
    book_title: str
    expert_name: str 
    script: str
    audio_result: str
    episode_result: str
    rubric_scores: RubricScores
    status: Literal["approved", "needs_revision"]
    feedback: Optional[str]
    lessons_learned: str
    review_attempts: NotRequired[int]
