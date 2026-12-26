"""FastAPI application entrypoint and lifecycle wiring for Citewise."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anthropic
import chromadb
from dotenv import load_dotenv
from fastapi import FastAPI

from app.rag.simple_rag import API_DIR, CHROMA_DIR, COLLECTION
from app.routes import health_router, ingest_router, query_router
from app.services import HealthService, IngestService, QueryService

log = logging.getLogger(__name__)


def create_app(
    *,
    chroma_client: Any | None = None,
    chroma_path: Path | None = None,
    collection_name: str = COLLECTION,
    claude_client: anthropic.AsyncAnthropic | None = None,
) -> FastAPI:
    """Build and configure the Citewise FastAPI application."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        """Initialize ChromaDB, the Anthropic client, and service instances."""
        load_dotenv(API_DIR.parent / ".env")

        client = chroma_client or chromadb.PersistentClient(
            path=str(chroma_path or CHROMA_DIR)
        )
        collection = client.get_or_create_collection(collection_name)

        owns_claude = claude_client is None
        claude = claude_client
        if claude is None:
            try:
                claude = anthropic.AsyncAnthropic()
            except anthropic.AnthropicError:
                log.warning("Anthropic client unavailable at startup; API marked degraded.")
                claude = None

        app.state.chroma_client = client
        app.state.collection = collection
        app.state.claude = claude
        app.state.health_service = HealthService(client, collection, claude)
        app.state.ingest_service = IngestService(collection)
        app.state.query_service = QueryService(collection, claude)

        try:
            yield
        finally:
            if owns_claude and claude is not None:
                await claude.close()

    application = FastAPI(
        title="Citewise",
        description="Grounded RAG API with hybrid retrieval, reranking, and citations.",
        version="0.2.0",
        lifespan=lifespan,
    )
    application.include_router(health_router)
    application.include_router(ingest_router)
    application.include_router(query_router)
    return application


app = create_app()
