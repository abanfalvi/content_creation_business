from typing import TypedDict, Literal, Optional, List, get_args

from typing_extensions import NotRequired

from .brief import Brief

# The shapes an infographic can be drawn in, tall portrait first (the default). The API validates against this tuple;
# `img_gen_tools.AspectRatio` must allow every one of them (tests/test_infographics.py checks).
AspectRatio = Literal["9:16", "1:1", "3:2"]
ASPECT_RATIOS: tuple[str, ...] = get_args(AspectRatio)
DEFAULT_ASPECT_RATIO: AspectRatio = "9:16"


class InfographicWorkflowState(TypedDict):
    user_instruction: str
    source_title: List[str]
    image_aspect_ratio: AspectRatio
    title: NotRequired[str]  # a short name for the infographic, written by the prompt writer
    brief: NotRequired[Brief]  # the facts the infographic carries, written before it is designed
    prompt_w_context: NotRequired[str]  # the image prompt, designed from the brief
    img_path: NotRequired[str]

    status: NotRequired[Literal["approved", "needs_revision"]]  # set by the critic after every pass
    feedback: NotRequired[Optional[str]]  # the reviewer's findings, for the prompt writer to rewrite the prompt from
    review_attempts: NotRequired[int]
    rubric_scores: NotRequired[dict[str, float]]  # latest critic scores, 1-5 per RUBRIC_DIMENSIONS
    average_score: NotRequired[float]
    best_img_path: NotRequired[str]  # the highest-scoring attempt so far; ships if the attempts run out
    best_prompt: NotRequired[str]  # the prompt that attempt was drawn from (the prompt is rewritten between attempts)
    best_average: NotRequired[float]
    best_scores: NotRequired[dict[str, float]]
