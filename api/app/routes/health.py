"""Health and readiness routes."""

from fastapi import APIRouter, Depends, status
from fastapi.responses import JSONResponse

from app.routes.dependencies import get_health_service
from app.schemas import HealthResponse
from app.services import HealthService

router = APIRouter(tags=["health"])


@router.get(
    "/health",
    response_model=HealthResponse,
    responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"model": HealthResponse}},
)
async def health(
    service: HealthService = Depends(get_health_service),
) -> HealthResponse | JSONResponse:
    """Check vector store connectivity and API readiness."""
    report = await service.check()
    if report.status != "ok":
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=report.model_dump(),
        )
    return report
