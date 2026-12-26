"""Query and SSE streaming routes."""

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse

from app.routes.dependencies import get_query_service
from app.schemas import QueryRequest, QueryResponse
from app.services import QueryService

# Browsers and proxies buffer by default, which holds back the stream.
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}

router = APIRouter(tags=["query"])


@router.post("/query", response_model=QueryResponse)
async def query_documents(
    payload: QueryRequest,
    service: QueryService = Depends(get_query_service),
) -> QueryResponse:
    """Answer a question from indexed documents with grounded citations and metadata."""
    return await service.query(payload)


@router.post("/query/stream")
async def stream_query_documents(
    payload: QueryRequest,
    service: QueryService = Depends(get_query_service),
) -> StreamingResponse:
    """Stream a grounded answer as Server-Sent Events (token, citations, metadata, done)."""
    return StreamingResponse(
        service.stream_query(payload),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )
