"""Strict Pydantic v2 models for querying and grounded citations."""

from pydantic import Field

from app.schemas.common import Mode, StrictModel
from app.schemas.ingest import MetadataValue


class QueryFilters(StrictModel):
    """Optional retrieval filters applied before ranking."""

    sources: list[str] | None = Field(
        default=None,
        min_length=1,
        max_length=50,
        description="Restrict retrieval to these source file names.",
    )
    metadata: dict[str, MetadataValue] | None = Field(
        default=None,
        description="Exact-match metadata filters (e.g. {'category': 'ml'}).",
    )


class QueryRequest(StrictModel):
    """A question about the indexed documents."""

    query: str = Field(
        min_length=1,
        max_length=2000,
        description="User question to answer from indexed documents.",
    )
    mode: Mode = Field(
        default="hybrid+rerank",
        description="Retrieval strategy: vector, hybrid, or hybrid+rerank.",
    )
    top_k: int = Field(
        default=4,
        ge=1,
        le=20,
        description="Maximum number of chunks passed to the generator.",
    )
    filters: QueryFilters | None = Field(
        default=None,
        description="Optional metadata/source filters for retrieval.",
    )


class CitationSpan(StrictModel):
    """Character span of an inline citation within the generated answer."""

    start: int = Field(ge=0)
    end: int = Field(ge=0)
    text: str


class Citation(StrictModel):
    """One grounded source supporting the generated answer."""

    source: str = Field(description="Source file name, e.g. bm25.md.")
    source_id: str = Field(description="Chunk identifier in the vector store, e.g. bm25.md:0.")
    snippet: str = Field(description="Excerpt from the retrieved chunk used for grounding.")
    spans: list[CitationSpan] = Field(
        default_factory=list,
        description="Character ranges in the answer where this source was cited.",
    )


class QueryMetadata(StrictModel):
    """Latency, retrieval, and estimated token-cost telemetry for a query."""

    mode: Mode
    model: str
    chunks_retrieved: int = Field(ge=0)
    retrieval_ms: float = Field(ge=0.0)
    generation_ms: float = Field(ge=0.0)
    total_ms: float = Field(ge=0.0)
    ttft_ms: float | None = Field(
        default=None,
        ge=0.0,
        description="Time to first token in milliseconds (populated on streaming queries).",
    )
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    estimated_cost_usd: float = Field(default=0.0, ge=0.0)


class QueryResponse(StrictModel):
    """Grounded answer with citations and execution metadata."""

    answer: str
    citations: list[Citation]
    metadata: QueryMetadata
