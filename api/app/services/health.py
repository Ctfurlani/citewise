"""Health and readiness checks for the database and API service."""

import os
from typing import Any

from anthropic import AsyncAnthropic
from chromadb.api.models.Collection import Collection
from starlette.concurrency import run_in_threadpool

from app.schemas import ComponentHealth, HealthResponse


class HealthService:
    """Checks backing database connectivity and API readiness."""

    def __init__(
        self,
        chroma_client: Any,
        collection: Collection | None,
        claude: AsyncAnthropic | None,
    ) -> None:
        self._chroma_client = chroma_client
        self._collection = collection
        self._claude = claude

    def _check_database_sync(self) -> int:
        if self._chroma_client is None or self._collection is None:
            raise RuntimeError("vector store is not initialized")
        if hasattr(self._chroma_client, "heartbeat"):
            self._chroma_client.heartbeat()
        return int(self._collection.count())

    async def check(self) -> HealthResponse:
        """Verify database reachability and Anthropic client readiness."""
        try:
            indexed_chunks = await run_in_threadpool(self._check_database_sync)
            db_health = ComponentHealth(status="ok")
        except Exception as exc:
            return HealthResponse(
                status="unhealthy",
                database=ComponentHealth(status="error", detail=str(exc)),
                api_ready=False,
                indexed_chunks=0,
            )

        has_api_key = bool(
            getattr(self._claude, "api_key", None) or os.environ.get("ANTHROPIC_API_KEY")
        )
        api_ready = self._claude is not None and has_api_key
        status = "ok" if api_ready else "degraded"
        return HealthResponse(
            status=status,
            database=db_health,
            api_ready=api_ready,
            indexed_chunks=indexed_chunks,
        )
