"""RAG knowledge base storage. Embeddings are populated by the Phase 2 retriever (pgvector on Postgres)."""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import Date, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, EmbeddingType, JSONType
from app.models.base import IdMixin, enum_col, utcnow
from app.schemas.enums import KBCategory


class KBDocument(IdMixin, Base):
    __tablename__ = "kb_documents"

    doc_code: Mapped[str] = mapped_column(String(20), unique=True, index=True)  # e.g. UW-PA
    title: Mapped[str] = mapped_column(String(200))
    category: Mapped[KBCategory] = mapped_column(enum_col(KBCategory), index=True)
    lines_of_business: Mapped[list[str]] = mapped_column(JSONType, default=list)
    version: Mapped[str] = mapped_column(String(20))
    effective_date: Mapped[date] = mapped_column(Date())
    source_path: Mapped[str] = mapped_column(String(200))
    checksum: Mapped[str] = mapped_column(String(64))
    indexed_at: Mapped[datetime] = mapped_column(DateTime(), default=utcnow)


class KBChunk(IdMixin, Base):
    __tablename__ = "kb_chunks"
    __table_args__ = (UniqueConstraint("document_id", "chunk_index"),)

    document_id: Mapped[str] = mapped_column(ForeignKey("kb_documents.id", ondelete="CASCADE"), index=True)
    chunk_index: Mapped[int] = mapped_column(Integer)
    section_number: Mapped[str] = mapped_column(String(20))  # "3.2"
    heading: Mapped[str] = mapped_column(String(200))
    citation: Mapped[str] = mapped_column(String(260), index=True)  # "UW-PA §3.2 Prior Insurance Lapse"
    content: Mapped[str] = mapped_column(Text)
    token_count: Mapped[int] = mapped_column(Integer)
    embedding: Mapped[list[float] | None] = mapped_column(EmbeddingType)  # pgvector on Postgres
    meta: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
