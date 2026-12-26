"""Shared base models and common types for the HTTP API."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Mode = Literal["vector", "hybrid", "hybrid+rerank"]
HealthStatus = Literal["ok", "degraded", "unhealthy"]
ComponentStatus = Literal["ok", "error"]


class StrictModel(BaseModel):
    """Base model that rejects unknown fields and strips surrounding whitespace."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ComponentHealth(StrictModel):
    """Health status of a single backing dependency."""

    status: ComponentStatus
    detail: str | None = None


class HealthResponse(StrictModel):
    """Overall service liveness and readiness report."""

    status: HealthStatus
    database: ComponentHealth
    api_ready: bool
    indexed_chunks: int = Field(ge=0)
