"""Document ingestion routes."""

from fastapi import APIRouter, Depends

from app.routes.dependencies import get_ingest_service
from app.schemas import IngestRequest, IngestResponse
from app.services import IngestService

router = APIRouter(tags=["ingest"])


@router.post("/ingest", response_model=IngestResponse)
async def ingest_documents(
    payload: IngestRequest,
    service: IngestService = Depends(get_ingest_service),
) -> IngestResponse:
    """Chunk, embed, and index one or more documents asynchronously."""
    return await service.ingest(payload)
