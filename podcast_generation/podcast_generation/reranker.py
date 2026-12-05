"""LangChain document compressor backed by OpenRouter's rerank endpoint."""
import logging
import os
import time
from typing import Optional, Sequence

log = logging.getLogger(__name__)

from langchain_core.callbacks import Callbacks
from langchain_core.documents import Document
from langchain_core.documents.compressor import BaseDocumentCompressor
from openrouter import OpenRouter
from openrouter.errors import TooManyRequestsResponseError

from podcast_generation.agents.models import set_span_details, track_call
from podcast_generation.services import llm_usage


RERANK_MODEL = "cohere/rerank-5-fast"


@track_call(name="openrouter.rerank", tags=["rerank"], ignore_arguments=["client", "documents"])
def _rerank(client: OpenRouter, model: str, query: str, documents: list[str], top_n: int):
    """The raw rerank call, as its own Opik span — the raw SDK call bypasses LangChain callbacks.

    The documents are too big to log, so the span keeps the query plus counts; the ranked results
    (index + relevance score) are kept as the output.
    """
    res = client.rerank.rerank(model=model, query=query, documents=documents, top_n=top_n)
    llm_usage.charge_usage(res)
    set_span_details(
        input={"query": query, "n_documents": len(documents), "document_chars": sum(len(d) for d in documents)},
        metadata={"model": model, "top_n": top_n},
    )
    return res


class OpenRouterRerank(BaseDocumentCompressor):
    """Drop-in replacement for CohereRerank that calls OpenRouter's /rerank.

    Works with ContextualCompressionRetriever as `base_compressor`.
    """

    model: str = RERANK_MODEL
    top_n: int = 5
    api_key: str = ""
    max_retries: int = 5

    def compress_documents(
        self,
        documents: Sequence[Document],
        query: str,
        callbacks: Optional[Callbacks] = None,
    ) -> Sequence[Document]:
        if not documents:
            return []

        api_key = self.api_key or os.getenv("OPENROUTER_API_KEY", "")
        texts = [doc.page_content for doc in documents]

        for attempt in range(self.max_retries):
            try:
                with OpenRouter(api_key=api_key) as open_router:
                    res = _rerank(open_router, self.model, query, texts, min(self.top_n, len(texts)))
                break
            except TooManyRequestsResponseError as err:
                if attempt == self.max_retries - 1:
                    raise
                retry_after = err.raw_response.headers.get("Retry-After")
                delay = float(retry_after) if retry_after else 2 ** (attempt + 1)
                log.warning("Rerank rate limited; retrying in %.1fs (attempt %d/%d)", delay, attempt + 1, self.max_retries)
                time.sleep(delay)

        # `index` maps each result back to the input list; results arrive
        # sorted by relevance, so the returned order is already best-first.
        reranked = []
        for result in res.results:
            doc = documents[result.index]
            reranked.append(
                Document(
                    page_content=doc.page_content,
                    metadata={**doc.metadata, "relevance_score": result.relevance_score},
                )
            )
        return reranked
