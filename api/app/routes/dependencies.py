"""FastAPI dependency providers for the service layer."""

from fastapi import Request

from app.services import HealthService, IngestService, QueryService


def get_health_service(request: Request) -> HealthService:
    """Return the process-scoped HealthService."""
    return request.app.state.health_service


def get_ingest_service(request: Request) -> IngestService:
    """Return the process-scoped IngestService."""
    return request.app.state.ingest_service


def get_query_service(request: Request) -> QueryService:
    """Return the process-scoped QueryService."""
    return request.app.state.query_service
