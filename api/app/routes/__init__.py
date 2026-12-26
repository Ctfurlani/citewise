"""HTTP route modules for the Citewise API."""

from app.routes.health import router as health_router
from app.routes.ingest import router as ingest_router
from app.routes.query import router as query_router

__all__ = ["health_router", "ingest_router", "query_router"]
