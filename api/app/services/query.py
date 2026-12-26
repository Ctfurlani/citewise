"""Query and streaming RAG orchestration service."""

import logging
import time
from collections.abc import AsyncIterator, Callable
from functools import partial
from typing import Any

from anthropic import AsyncAnthropic
from chromadb.api.models.Collection import Collection
from starlette.concurrency import run_in_threadpool

from app.rag.generate import (
    GenerationResult,
    StreamUsage,
    answer_with_usage,
    build_citations,
    estimate_cost_usd,
    sse,
    stream_answer,
)
from app.rag.hybrid import Chunk, build_chroma_where
from app.rag.simple_rag import MODEL, retrieve_chunks
from app.schemas import QueryMetadata, QueryRequest, QueryResponse

log = logging.getLogger(__name__)

NO_DOCS = "I don't know (no documents indexed)."


class QueryService:
    """Executes grounded retrieval and Claude answer generation (JSON and SSE)."""

    def __init__(
        self,
        collection: Collection,
        claude: AsyncAnthropic | None,
        *,
        model: str = MODEL,
        retriever: Callable[..., list[Chunk]] = retrieve_chunks,
        generator: Callable[..., Any] = answer_with_usage,
        stream_generator: Callable[..., AsyncIterator[str]] = stream_answer,
    ) -> None:
        self._collection = collection
        self._claude = claude
        self._model = model
        self._retriever = retriever
        self._generator = generator
        self._stream_generator = stream_generator

    async def _retrieve(self, request: QueryRequest) -> tuple[list[Chunk], float]:
        where = (
            build_chroma_where(
                sources=request.filters.sources,
                metadata=request.filters.metadata,
            )
            if request.filters is not None
            else None
        )
        t0 = time.perf_counter()
        call = partial(
            self._retriever,
            self._collection,
            request.query,
            k=request.top_k,
            mode=request.mode,
            where=where,
        )
        chunks = await run_in_threadpool(call)
        retrieval_ms = round((time.perf_counter() - t0) * 1000, 2)
        return chunks, retrieval_ms

    async def query(self, request: QueryRequest) -> QueryResponse:
        """Run retrieval and generation, returning a grounded JSON response."""
        total_start = time.perf_counter()
        chunks, retrieval_ms = await self._retrieve(request)
        if not chunks:
            total_ms = round((time.perf_counter() - total_start) * 1000, 2)
            return QueryResponse(
                answer=NO_DOCS,
                citations=[],
                metadata=QueryMetadata(
                    mode=request.mode,
                    model=self._model,
                    chunks_retrieved=0,
                    retrieval_ms=retrieval_ms,
                    generation_ms=0.0,
                    total_ms=total_ms,
                ),
            )

        gen_start = time.perf_counter()
        chunk_pairs = [(item.source, item.text) for item in chunks]
        gen: GenerationResult = await self._generator(
            self._claude, request.query, chunk_pairs, model=self._model
        )
        generation_ms = round((time.perf_counter() - gen_start) * 1000, 2)
        total_ms = round((time.perf_counter() - total_start) * 1000, 2)

        citations = build_citations(gen.text, chunks)
        cost = estimate_cost_usd(gen.model, gen.input_tokens, gen.output_tokens)
        return QueryResponse(
            answer=gen.text,
            citations=citations,
            metadata=QueryMetadata(
                mode=request.mode,
                model=gen.model,
                chunks_retrieved=len(chunks),
                retrieval_ms=retrieval_ms,
                generation_ms=generation_ms,
                total_ms=total_ms,
                input_tokens=gen.input_tokens,
                output_tokens=gen.output_tokens,
                estimated_cost_usd=cost,
            ),
        )

    async def stream_query(self, request: QueryRequest) -> AsyncIterator[str]:
        """Stream answer tokens via SSE, followed by `citations`, `metadata`, and `done`."""
        total_start = time.perf_counter()
        chunks, retrieval_ms = await self._retrieve(request)
        if not chunks:
            total_ms = round((time.perf_counter() - total_start) * 1000, 2)
            metadata = QueryMetadata(
                mode=request.mode,
                model=self._model,
                chunks_retrieved=0,
                retrieval_ms=retrieval_ms,
                generation_ms=0.0,
                total_ms=total_ms,
                ttft_ms=0.0,
            )
            yield sse("token", {"text": NO_DOCS})
            yield sse("citations", {"citations": []})
            yield sse("metadata", metadata.model_dump())
            yield sse("done", {})
            return

        gen_start = time.perf_counter()
        ttft_ms: float | None = None
        usage = StreamUsage(model=self._model)
        parts: list[str] = []
        chunk_pairs = [(item.source, item.text) for item in chunks]

        try:
            async for text in self._stream_generator(
                self._claude,
                request.query,
                chunk_pairs,
                model=self._model,
                usage=usage,
            ):
                if ttft_ms is None:
                    ttft_ms = round((time.perf_counter() - gen_start) * 1000, 2)
                parts.append(text)
                yield sse("token", {"text": text})
        except Exception:
            # The 200 status and SSE headers are already sent, so errors travel as an event.
            log.exception("streaming answer failed")
            yield sse("error", {"message": "generation failed"})
            return

        generation_ms = round((time.perf_counter() - gen_start) * 1000, 2)
        total_ms = round((time.perf_counter() - total_start) * 1000, 2)
        full_answer = "".join(parts)
        citations = build_citations(full_answer, chunks)
        metadata = QueryMetadata(
            mode=request.mode,
            model=usage.model,
            chunks_retrieved=len(chunks),
            retrieval_ms=retrieval_ms,
            generation_ms=generation_ms,
            total_ms=total_ms,
            ttft_ms=ttft_ms,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            estimated_cost_usd=estimate_cost_usd(
                usage.model, usage.input_tokens, usage.output_tokens
            ),
        )
        yield sse("citations", {"citations": [c.model_dump() for c in citations]})
        yield sse("metadata", metadata.model_dump())
        yield sse("done", {})
