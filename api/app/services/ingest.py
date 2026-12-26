"""Asynchronous document ingestion service."""

import hashlib

from chromadb.api.models.Collection import Collection
from chromadb.api.types import Metadata
from starlette.concurrency import run_in_threadpool

from app.rag.simple_rag import chunk
from app.schemas import IngestedDocumentResult, IngestRequest, IngestResponse


def _deterministic_doc_id(source: str, content: str) -> str:
    """Derive a stable document ID from the source name and content."""
    digest = hashlib.sha256(f"{source}\0{content}".encode("utf-8")).hexdigest()[:12]
    return f"doc_{digest}"


class IngestService:
    """Chunks, embeds, and indexes incoming documents into ChromaDB."""

    def __init__(self, collection: Collection) -> None:
        self._collection = collection

    async def ingest(self, request: IngestRequest) -> IngestResponse:
        """Chunk and upsert documents off the asyncio event loop."""
        return await run_in_threadpool(self._ingest_sync, request)

    def _ingest_sync(self, request: IngestRequest) -> IngestResponse:
        ids: list[str] = []
        documents: list[str] = []
        metadatas: list[Metadata] = []
        results: list[IngestedDocumentResult] = []
        replace_doc_ids: list[str] = []

        for doc in request.documents:
            doc_id = doc.doc_id or _deterministic_doc_id(doc.source, doc.content)
            pieces = chunk(
                doc.content,
                size=request.chunk_size,
                overlap=request.chunk_overlap,
            )
            if not pieces:
                results.append(
                    IngestedDocumentResult(
                        doc_id=doc_id,
                        source=doc.source,
                        chunk_count=0,
                        status="skipped",
                    )
                )
                continue

            replace_doc_ids.append(doc_id)
            for idx, piece in enumerate(pieces):
                ids.append(f"{doc_id}:{idx}")
                documents.append(piece)
                metadatas.append(
                    {
                        **doc.metadata,
                        "source": doc.source,
                        "doc_id": doc_id,
                        "chunk_index": idx,
                    }
                )
            results.append(
                IngestedDocumentResult(
                    doc_id=doc_id,
                    source=doc.source,
                    chunk_count=len(pieces),
                    status="indexed",
                )
            )

        for doc_id in replace_doc_ids:
            self._collection.delete(where={"doc_id": doc_id})

        if ids:
            self._collection.upsert(ids=ids, documents=documents, metadatas=metadatas)

        total_chunks = len(ids)
        return IngestResponse(
            status="indexed" if total_chunks > 0 else "skipped",
            total_documents=len(results),
            total_chunks=total_chunks,
            documents=results,
        )
