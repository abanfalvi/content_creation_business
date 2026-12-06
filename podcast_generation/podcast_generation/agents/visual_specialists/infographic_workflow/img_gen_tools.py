import base64
from openrouter import OpenRouter

from podcast_generation.agents.models import track_call, IMG_GEN_MODEL
from podcast_generation.services import llm_usage
from podcast_generation.settings import project_path
import os
from typing import Literal

# Values accepted by openrouter.images.generate (openrouter SDK 1.3.x). Providers may clamp or ignore some.
AspectRatio = Literal[
    "1:1", "3:2", "9:16"
]
Quality = Literal["auto", "medium", "high", "xhigh", "max"]
Resolution = Literal["1K", "1.5K", "2K", "4K"]


@track_call(name="openrouter.images.generate", tags=["img_generation"], metadata={"model": IMG_GEN_MODEL})
def generate_image(gen_prompt: str, aspect_ratio: AspectRatio, output_path: str, reference_image_path: str | None = None) -> str:
    """Generate one image (PNG) from a prompt and save it to output_path. Tracked as its own Opik span: the raw SDK call is invisible to the graph tracers."""
    refs = None
    if reference_image_path:
        b64 = base64.b64encode(project_path(reference_image_path).read_bytes()).decode()
        refs = [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}]
    with OpenRouter(
        api_key=os.getenv("OPENROUTER_API_KEY", ""),
    ) as open_router:

        res = open_router.images.generate(
            model=IMG_GEN_MODEL, 
            prompt=gen_prompt,
            aspect_ratio=aspect_ratio,
            output_format="png",
            quality="high",
            resolution="2K",
            timeout_ms=60000,
            input_references=refs
        )

        llm_usage.charge_usage(res)  # what the image cost, in the run's total
        if not res.data:
            raise RuntimeError("The image model returned no image.")

        out = project_path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        with open(out, "wb") as f:
            f.write(base64.b64decode(res.data[0].b64_json))
    return output_path
