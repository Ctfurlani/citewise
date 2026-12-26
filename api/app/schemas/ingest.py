"""Strict Pydantic v2 models for document ingestion."""

from typing import Literal

from pydantic import Field, field_validator

from app.schemas.common import StrictModel

MetadataValue = str | int | float | bool
IngestStatus = Literal["indexed", "skipped"]


class IngestDocument(StrictModel):
    """One document submitted for chunking, embedding, and indexing."""

    source: str = Field(
        min_length=1,
        max_length=255,
        description="Document name or source identifier, e.g. bm25.md.",
    )
    content: str = Field(
        min_length=1,
        max_length=500_000,
        description="Raw text content of the document.",
    )
    doc_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="Optional caller-supplied document ID; defaults to a deterministic hash.",
    )
    metadata: dict[str, MetadataValue] = Field(
        default_factory=dict,
        description="Optional flat metadata attributes stored on each chunk.",
    )

    @field_validator("metadata")
    @classmethod
    def reject_reserved_metadata_keys(
        cls, value: dict[str, MetadataValue]
    ) -> dict[str, MetadataValue]:
        reserved = {"source", "doc_id", "chunk_index"} & value.keys()
        if reserved:
            keys = ", ".join(sorted(reserved))
            raise ValueError(f"metadata cannot override reserved keys: {keys}")
        return value


class IngestRequest(StrictModel):
    """Batch document ingestion payload."""

    documents: list[IngestDocument] = Field(
        min_length=1,
        max_length=100,
        description="One or more documents to chunk, embed, and index.",
    )
    chunk_size: int = Field(
        default=500,
        ge=50,
        le=2000,
        description="Target number of words per chunk.",
    )
    chunk_overlap: int = Field(
        default=50,
        ge=0,
        le=500,
        description="Word overlap between consecutive chunks.",
    )

    @field_validator("chunk_overlap")
    @classmethod
    def overlap_must_be_smaller_than_size(cls, value: int, info) -> int:
        chunk_size = info.data.get("chunk_size", 500)
        if value >= chunk_size:
            raise ValueError("chunk_overlap must be smaller than chunk_size")
        return value


class IngestedDocumentResult(StrictModel):
    """Indexing result for a single document."""

    doc_id: str
    source: str
    chunk_count: int = Field(ge=0)
    status: IngestStatus


class IngestResponse(StrictModel):
    """Aggregate result of an ingestion request."""

    status: IngestStatus
    total_documents: int = Field(ge=0)
    total_chunks: int = Field(ge=0)
    documents: list[IngestedDocumentResult]
