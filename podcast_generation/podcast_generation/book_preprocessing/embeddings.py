import logging
import os
import time

from langchain_core.embeddings import Embeddings
from openrouter import OpenRouter
from openrouter.errors import TooManyRequestsResponseError

log = logging.getLogger(__name__)

from podcast_generation.agents.models import set_span_details, track_call
from podcast_generation.services import llm_usage


# Passages are CHUNK_SIZE (index_version.py) characters, about 500 tokens, and an embedding model silently ignores
# whatever is past its context: all-minilm-l6-v2 read only the first ~256 tokens, so the back of every passage was
# never searchable. EMBEDDING_MAX_TOKENS is the model's context; tests/test_index_version.py checks a passage fits.
EMBEDDING_MODEL = "baai/bge-m3"
EMBEDDING_MAX_TOKENS = 8192


@track_call(name="openrouter.embeddings.generate", tags=["embeddings"], capture_output=False, ignore_arguments=["client", "texts"])
def _generate_embeddings(client: OpenRouter, texts: list[str], model: str):
    """The raw embeddings call, as its own Opik span — the raw SDK call bypasses LangChain callbacks.

    Neither side of the payload is logged (vectors out, chunk texts in); the span records count and size instead.
    """
    res = client.embeddings.generate(input=texts, model=model)
    llm_usage.charge_usage(res)
    set_span_details(
        input={"n_texts": len(texts), "total_chars": sum(len(t) for t in texts)},
        metadata={"model": model},
    )
    return res


class OpenRouterEmbedding(Embeddings):
    """LangChain Embeddings adapter around OpenRouter's embeddings endpoint."""

    def __init__(self, model: str = EMBEDDING_MODEL, api_key: str | None = None, max_retries: int = 5):
        self.model = model
        self.api_key = api_key or os.getenv("OPENROUTER_API_KEY", "")
        self.max_retries = max_retries

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []

        for attempt in range(self.max_retries):
            try:
                with OpenRouter(api_key=self.api_key) as open_router:
                    res = _generate_embeddings(open_router, texts, self.model)
                break
            except TooManyRequestsResponseError as err:
                if attempt == self.max_retries - 1:
                    raise
                retry_after = err.raw_response.headers.get("Retry-After")
                delay = float(retry_after) if retry_after else 2 ** (attempt + 1)
                log.warning("Embeddings rate limited; retrying in %.0fs (attempt %d/%d)", delay, attempt + 1, self.max_retries)
                time.sleep(delay)

        # `index` maps each embedding back to its position in `texts`,
        # since the API doesn't guarantee `data` preserves input order.
        ordered = sorted(res.data, key=lambda d: d.index)
        return [d.embedding for d in ordered]

    def embed_query(self, text: str) -> list[float]:
        return self.embed_documents([text])[0]
