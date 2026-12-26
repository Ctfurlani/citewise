"""Async HTTP and service tests for the FastAPI layer.

Uses an ephemeral ChromaDB collection with a lightweight deterministic
embedding function and faked Claude calls so the suite runs offline, fast,
and at zero cost.
"""

import json
import os
import re
import uuid
from collections.abc import AsyncIterator
from typing import Any

# Ensure lifespan can build an AsyncAnthropic client if a test runs without overrides.
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

import chromadb
import httpx
import pytest
from chromadb.api.types import Documents, EmbeddingFunction, Embeddings
from fastapi.testclient import TestClient

from app.main import create_app
from app.rag.generate import GenerationResult, StreamUsage, build_citations, estimate_cost_usd
from app.rag.hybrid import Chunk
from app.routes.dependencies import get_health_service, get_ingest_service, get_query_service
from app.services import NO_DOCS, HealthService, IngestService, QueryService

pytestmark = pytest.mark.anyio

CHUNKS = [
    Chunk(
        id="doc_bm25:0",
        source="bm25.md",
        text="BM25 ranks documents by term frequency and document length.",
    ),
    Chunk(
        id="doc_tfidf:0",
        source="tf-idf.md",
        text="TF-IDF weights a term by how rare it is across the corpus.",
    ),
]
ANSWER = "BM25 is a ranking function (source: bm25.md)."


class DeterministicEmbeddingFunction(EmbeddingFunction[Documents]):
    """Offline bag-of-words hash embedder so ChromaDB tests need no model downloads."""

    DIM = 32

    def __init__(self) -> None:
        pass

    @staticmethod
    def name() -> str:
        return "deterministic-test-embedder"

    @staticmethod
    def build_from_config(config: dict[str, Any]) -> "DeterministicEmbeddingFunction":
        return DeterministicEmbeddingFunction()

    def get_config(self) -> dict[str, Any]:
        return {}

    def _embed(self, texts: Documents) -> Embeddings:
        vectors: list[list[float]] = []
        for text in texts:
            vec = [0.0] * self.DIM
            for token in re.findall(r"[a-z0-9]+", text.lower()):
                vec[hash(token) % self.DIM] += 1.0
            norm = sum(v * v for v in vec) ** 0.5 or 1.0
            vectors.append([v / norm for v in vec])
        return vectors

    def __call__(self, input: Documents) -> Embeddings:
        return self._embed(input)

    def embed_documents(self, input: Documents) -> Embeddings:
        return self._embed(input)

    def embed_query(self, input: Documents) -> Embeddings:
        return self._embed(input)


class FakeClaude:
    """Minimal stand-in for anthropic.AsyncAnthropic."""

    def __init__(self, api_key: str | None = "test-key") -> None:
        self.api_key = api_key

    async def close(self) -> None:
        return None


def parse_sse(body: str) -> list[tuple[str, dict[str, Any]]]:
    """Parse raw SSE text into a list of (event_name, json_payload) pairs."""
    events: list[tuple[str, dict[str, Any]]] = []
    for block in body.strip().split("\n\n"):
        if not block.strip():
            continue
        event_name = ""
        data: dict[str, Any] = {}
        for line in block.splitlines():
            if line.startswith("event: "):
                event_name = line.removeprefix("event: ").strip()
            elif line.startswith("data: "):
                data = json.loads(line.removeprefix("data: "))
        events.append((event_name, data))
    return events


async def fake_generator(
    client: Any,
    question: str,
    chunks: list[tuple[str, str]],
    *,
    model: str = "claude-sonnet-5",
) -> GenerationResult:
    return GenerationResult(
        text=ANSWER,
        input_tokens=120,
        output_tokens=24,
        model=model,
    )


async def fake_stream_generator(
    client: Any,
    question: str,
    chunks: list[tuple[str, str]],
    *,
    model: str = "claude-sonnet-5",
    usage: StreamUsage | None = None,
) -> AsyncIterator[str]:
    for piece in ("BM25 is ", "a ranking function (source: bm25.md)."):
        yield piece
    if usage is not None:
        usage.model = model
        usage.input_tokens = 110
        usage.output_tokens = 18


@pytest.fixture
def ephemeral_collection():
    """Return a fresh ChromaDB client and collection per test."""
    chroma = chromadb.EphemeralClient()
    collection = chroma.create_collection(
        name=f"test_{uuid.uuid4().hex}",
        embedding_function=DeterministicEmbeddingFunction(),
    )
    return chroma, collection


@pytest.fixture
async def api_client(ephemeral_collection):
    """Async HTTP client wired with real ChromaDB ingest and faked LLM generation."""
    chroma, collection = ephemeral_collection
    claude = FakeClaude()
    app = create_app(chroma_client=chroma, claude_client=claude)
    query_service = QueryService(
        collection,
        claude,  # type: ignore[arg-type]
        retriever=lambda *args, **kwargs: CHUNKS,
        generator=fake_generator,
        stream_generator=fake_stream_generator,
    )
    app.dependency_overrides[get_health_service] = lambda: HealthService(
        chroma, collection, claude  # type: ignore[arg-type]
    )
    app.dependency_overrides[get_ingest_service] = lambda: IngestService(collection)
    app.dependency_overrides[get_query_service] = lambda: query_service

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, collection, app


async def test_health_reports_ok_with_chunk_count(api_client) -> None:
    client, _, _ = api_client

    response = await client.get("/health")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "database": {"status": "ok", "detail": None},
        "api_ready": True,
        "indexed_chunks": 0,
    }


async def test_health_returns_503_when_database_fails(api_client) -> None:
    client, _, app = api_client

    class BrokenChroma:
        def heartbeat(self) -> int:
            raise ConnectionError("chroma unreachable")

    app.dependency_overrides[get_health_service] = lambda: HealthService(
        BrokenChroma(), None, FakeClaude()  # type: ignore[arg-type]
    )

    response = await client.get("/health")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "unhealthy"
    assert body["database"]["status"] == "error"
    assert "not initialized" in body["database"]["detail"]
    assert body["api_ready"] is False


async def test_health_returns_503_degraded_without_claude_client(
    api_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, collection, app = api_client
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    chroma = chromadb.EphemeralClient()
    app.dependency_overrides[get_health_service] = lambda: HealthService(
        chroma, collection, None
    )

    response = await client.get("/health")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "degraded"
    assert body["database"]["status"] == "ok"
    assert body["api_ready"] is False


async def test_ingest_chunks_and_indexes_documents(api_client) -> None:
    client, collection, _ = api_client
    long_text = " ".join(f"word{i}" for i in range(120))

    response = await client.post(
        "/ingest",
        json={
            "chunk_size": 100,
            "chunk_overlap": 10,
            "documents": [
                {
                    "source": "bm25.md",
                    "content": long_text,
                    "metadata": {"category": "ir"},
                },
                {
                    "source": "rag.md",
                    "content": "RAG combines retrieval with generation.",
                    "doc_id": "custom-rag-doc",
                },
            ],
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "indexed"
    assert body["total_documents"] == 2
    assert body["total_chunks"] == 3
    assert body["documents"][0]["source"] == "bm25.md"
    assert body["documents"][0]["doc_id"].startswith("doc_")
    assert body["documents"][0]["chunk_count"] == 2
    assert body["documents"][1] == {
        "doc_id": "custom-rag-doc",
        "source": "rag.md",
        "chunk_count": 1,
        "status": "indexed",
    }
    assert collection.count() == 3


async def test_ingest_replaces_stale_chunks_for_same_doc_id(api_client) -> None:
    client, collection, _ = api_client
    long_text = " ".join(f"token{i}" for i in range(150))

    first = await client.post(
        "/ingest",
        json={
            "chunk_size": 100,
            "chunk_overlap": 10,
            "documents": [{"doc_id": "doc-1", "source": "notes.md", "content": long_text}],
        },
    )
    assert first.status_code == 200
    assert collection.count() == 2

    second = await client.post(
        "/ingest",
        json={
            "chunk_size": 100,
            "chunk_overlap": 10,
            "documents": [{"doc_id": "doc-1", "source": "notes.md", "content": "Short replacement."}],
        },
    )
    assert second.status_code == 200
    assert second.json()["total_chunks"] == 1
    assert collection.count() == 1


@pytest.mark.parametrize(
    "payload",
    [
        {"documents": []},
        {"documents": [{"source": "a.md", "content": "   "}]},
        {"documents": [{"source": "a.md", "content": "ok", "extra_field": 1}]},
        {"documents": [{"source": "a.md", "content": "ok", "metadata": {"source": "override"}}]},
        {
            "chunk_size": 100,
            "chunk_overlap": 100,
            "documents": [{"source": "a.md", "content": "valid content"}],
        },
    ],
)
async def test_ingest_rejects_invalid_payloads(api_client, payload: dict[str, Any]) -> None:
    client, _, _ = api_client

    response = await client.post("/ingest", json=payload)

    assert response.status_code == 422


async def test_query_returns_grounded_citations_and_metadata(api_client) -> None:
    client, _, _ = api_client

    response = await client.post(
        "/query",
        json={"query": "What is BM25?", "mode": "hybrid", "top_k": 3},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["answer"] == ANSWER
    assert len(body["citations"]) == 1
    citation = body["citations"][0]
    assert citation["source"] == "bm25.md"
    assert citation["source_id"] == "doc_bm25:0"
    assert citation["snippet"].startswith("BM25 ranks documents")
    assert len(citation["spans"]) == 1
    span = citation["spans"][0]
    assert ANSWER[span["start"] : span["end"]] == "(source: bm25.md)"
    assert span["text"] == "(source: bm25.md)"

    meta = body["metadata"]
    assert meta["mode"] == "hybrid"
    assert meta["chunks_retrieved"] == 2
    assert meta["input_tokens"] == 120
    assert meta["output_tokens"] == 24
    assert meta["estimated_cost_usd"] == estimate_cost_usd(meta["model"], 120, 24)
    assert meta["retrieval_ms"] >= 0.0
    assert meta["generation_ms"] >= 0.0
    assert meta["total_ms"] >= 0.0


async def test_query_forwards_filters_and_runs_end_to_end_retrieval(ephemeral_collection) -> None:
    """Ingest real docs into ChromaDB, then query with source and metadata filters."""
    chroma, collection = ephemeral_collection
    claude = FakeClaude()
    app = create_app(chroma_client=chroma, claude_client=claude)

    seen_chunks: list[list[tuple[str, str]]] = []

    async def recording_generator(
        client: Any,
        question: str,
        chunks: list[tuple[str, str]],
        *,
        model: str = "claude-sonnet-5",
    ) -> GenerationResult:
        seen_chunks.append(chunks)
        first_source = chunks[0][0]
        return GenerationResult(
            text=f"Answer from {first_source} (source: {first_source}).",
            input_tokens=50,
            output_tokens=10,
            model=model,
        )

    app.dependency_overrides[get_ingest_service] = lambda: IngestService(collection)
    app.dependency_overrides[get_query_service] = lambda: QueryService(
        collection,
        claude,  # type: ignore[arg-type]
        generator=recording_generator,
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        ingest_resp = await client.post(
            "/ingest",
            json={
                "documents": [
                    {
                        "source": "bm25.md",
                        "content": "BM25 is a lexical ranking function for search engines.",
                        "metadata": {"category": "ir"},
                    },
                    {
                        "source": "docker.md",
                        "content": "Docker packages applications into portable containers.",
                        "metadata": {"category": "infra"},
                    },
                ]
            },
        )
        assert ingest_resp.status_code == 200

        query_resp = await client.post(
            "/query",
            json={
                "query": "What is a ranking function?",
                "mode": "hybrid",
                "top_k": 4,
                "filters": {"sources": ["docker.md"], "metadata": {"category": "infra"}},
            },
        )

    assert query_resp.status_code == 200
    body = query_resp.json()
    assert len(seen_chunks) == 1
    assert [source for source, _ in seen_chunks[0]] == ["docker.md"]
    assert [c["source"] for c in body["citations"]] == ["docker.md"]


async def test_query_returns_no_docs_when_corpus_is_empty(api_client) -> None:
    client, collection, app = api_client
    app.dependency_overrides[get_query_service] = lambda: QueryService(
        collection,
        FakeClaude(),  # type: ignore[arg-type]
        retriever=lambda *args, **kwargs: [],
        generator=fake_generator,
    )

    response = await client.post("/query", json={"query": "Anything indexed?"})

    assert response.status_code == 200
    body = response.json()
    assert body["answer"] == NO_DOCS
    assert body["citations"] == []
    assert body["metadata"]["chunks_retrieved"] == 0
    assert body["metadata"]["generation_ms"] == 0.0


@pytest.mark.parametrize(
    "payload",
    [
        {"query": ""},
        {"query": "   "},
        {"query": "What is BM25?", "mode": "invalid"},
        {"query": "What is BM25?", "top_k": 0},
        {"query": "What is BM25?", "top_k": 21},
        {"query": "What is BM25?", "unknown_field": True},
    ],
)
async def test_query_rejects_invalid_payloads(api_client, payload: dict[str, Any]) -> None:
    client, _, _ = api_client

    response = await client.post("/query", json=payload)

    assert response.status_code == 422


async def test_query_stream_sends_tokens_citations_metadata_done(api_client) -> None:
    client, _, _ = api_client

    response = await client.post(
        "/query/stream",
        json={"query": "What is BM25?", "mode": "vector", "top_k": 2},
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-accel-buffering"] == "no"

    events = parse_sse(response.text)
    names = [name for name, _ in events]
    assert names == ["token", "token", "citations", "metadata", "done"]
    assert events[0][1] == {"text": "BM25 is "}
    assert events[1][1] == {"text": "a ranking function (source: bm25.md)."}
    assert [c["source"] for c in events[2][1]["citations"]] == ["bm25.md"]
    assert events[2][1]["citations"][0]["source_id"] == "doc_bm25:0"

    meta = events[3][1]
    assert meta["mode"] == "vector"
    assert meta["input_tokens"] == 110
    assert meta["output_tokens"] == 18
    assert meta["ttft_ms"] is not None
    assert meta["ttft_ms"] >= 0.0
    assert meta["estimated_cost_usd"] > 0.0


async def test_query_stream_emits_error_event_on_failure(api_client) -> None:
    client, collection, app = api_client

    async def failing_stream(*args: Any, **kwargs: Any) -> AsyncIterator[str]:
        raise RuntimeError("upstream boom")
        yield ""  # pragma: no cover

    app.dependency_overrides[get_query_service] = lambda: QueryService(
        collection,
        FakeClaude(),  # type: ignore[arg-type]
        retriever=lambda *args, **kwargs: CHUNKS,
        stream_generator=failing_stream,
    )

    response = await client.post("/query/stream", json={"query": "What is BM25?"})

    assert response.status_code == 200
    events = parse_sse(response.text)
    assert events == [("error", {"message": "generation failed"})]


def test_build_citations_returns_empty_on_refusal() -> None:
    assert build_citations("I don't know", CHUNKS) == []


def test_lifespan_wires_services_and_serves_health() -> None:
    chroma = chromadb.EphemeralClient()
    app = create_app(
        chroma_client=chroma,
        collection_name=f"lifespan_{uuid.uuid4().hex}",
        claude_client=FakeClaude(),  # type: ignore[arg-type]
    )
    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["api_ready"] is True
    assert response.json()["indexed_chunks"] == 0
