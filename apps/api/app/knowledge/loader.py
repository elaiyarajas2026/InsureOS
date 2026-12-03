"""Parse /data/knowledge_base markdown into citation-addressable chunks and index them.

Each document has simple `key: value` front matter and numbered headings:
  ## 3. Driving Record          -> section "3"
  ### 3.4 Prior Insurance Lapse -> section "3.4"
Every section becomes one chunk with citation "<DOC_CODE> §<section> <heading>".
Each chunk is embedded at index time (see retriever.py; pgvector on PostgreSQL).
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.knowledge import KBChunk, KBDocument
from app.schemas.enums import KBCategory


from app.knowledge.retriever import embed  # noqa: E402

HEADING = re.compile(r"^(#{2,3})\s+(\d+(?:\.\d+)?)\.?\s+(.+?)\s*$")
FRONT_MATTER = re.compile(r"\A---\n(.*?)\n---\n", re.S)


@dataclass
class ParsedChunk:
    section_number: str
    heading: str
    content: str

    @property
    def token_count(self) -> int:
        return max(1, round(len(self.content.split()) * 1.3))


@dataclass
class ParsedDocument:
    doc_code: str
    title: str
    category: KBCategory
    lines_of_business: list[str]
    version: str
    effective_date: date
    source_path: str
    checksum: str
    chunks: list[ParsedChunk] = field(default_factory=list)

    def citation(self, chunk: ParsedChunk) -> str:
        return f"{self.doc_code} §{chunk.section_number} {chunk.heading}"


def parse_markdown(path: Path, root: Path | None = None) -> ParsedDocument:
    text = path.read_text(encoding="utf-8")
    m = FRONT_MATTER.match(text)
    if not m:
        raise ValueError(f"{path.name}: missing front matter")
    meta = {}
    for line in m.group(1).splitlines():
        key, _, value = line.partition(":")
        meta[key.strip()] = value.strip()
    for required in ("doc_code", "title", "category", "version", "effective_date"):
        if required not in meta:
            raise ValueError(f"{path.name}: front matter missing {required!r}")
    body = text[m.end():]

    chunks: list[ParsedChunk] = []
    current: ParsedChunk | None = None
    buf: list[str] = []

    def flush() -> None:
        if current is not None:
            content = "\n".join(buf).strip()
            if content:
                current.content = content
                chunks.append(current)

    for line in body.splitlines():
        h = HEADING.match(line)
        if h:
            flush()
            current = ParsedChunk(section_number=h.group(2), heading=h.group(3), content="")
            buf = []
        elif current is not None:
            buf.append(line)
    flush()
    if not chunks:
        raise ValueError(f"{path.name}: no numbered sections found")

    rel = path.relative_to(root).as_posix() if root else path.name
    lobs = [s.strip() for s in meta.get("lines_of_business", "ALL").split(",") if s.strip()]
    return ParsedDocument(
        doc_code=meta["doc_code"],
        title=meta["title"],
        category=KBCategory(meta["category"]),
        lines_of_business=lobs,
        version=meta["version"],
        effective_date=date.fromisoformat(meta["effective_date"]),
        source_path=rel,
        checksum=hashlib.sha256(text.encode()).hexdigest(),
        chunks=chunks,
    )


def load_directory(kb_dir: Path) -> list[ParsedDocument]:
    docs = [parse_markdown(p, kb_dir.parent) for p in sorted(kb_dir.glob("*.md"))]
    codes = [d.doc_code for d in docs]
    if len(codes) != len(set(codes)):
        raise ValueError(f"duplicate doc_code in knowledge base: {codes}")
    return docs


async def index_knowledge_base(session: AsyncSession, kb_dir: Path, *, id_factory=None) -> dict[str, int]:
    """Idempotently (re)index the knowledge base. Unchanged documents (same checksum) are skipped."""
    stats = {"documents": 0, "chunks": 0, "skipped": 0}
    for doc in load_directory(kb_dir):
        existing = (await session.execute(select(KBDocument).where(KBDocument.doc_code == doc.doc_code))).scalar_one_or_none()
        if existing and existing.checksum == doc.checksum:
            stats["skipped"] += 1
            continue
        if existing:
            await session.execute(delete(KBChunk).where(KBChunk.document_id == existing.id))
            await session.delete(existing)
            await session.flush()
        kw = {"id": id_factory()} if id_factory else {}
        row = KBDocument(
            **kw,
            doc_code=doc.doc_code, title=doc.title, category=doc.category, lines_of_business=doc.lines_of_business,
            version=doc.version, effective_date=doc.effective_date, source_path=doc.source_path, checksum=doc.checksum,
        )
        session.add(row)
        await session.flush()
        for i, ch in enumerate(doc.chunks):
            ckw = {"id": id_factory()} if id_factory else {}
            session.add(KBChunk(
                **ckw,
                document_id=row.id, chunk_index=i, section_number=ch.section_number, heading=ch.heading,
                citation=doc.citation(ch), content=ch.content, token_count=ch.token_count,
                embedding=embed(f"{ch.heading}. {ch.heading}. {ch.content}"),
                meta={"doc_title": doc.title, "category": doc.category.value, "lines_of_business": doc.lines_of_business},
            ))
        stats["documents"] += 1
        stats["chunks"] += len(doc.chunks)
    await session.flush()
    return stats


async def keyword_search(
    session: AsyncSession, query: str, *, category: KBCategory | None = None, doc_code: str | None = None, limit: int = 5
) -> list[tuple[KBChunk, float]]:
    """Simple lexical search (substring + term frequency). Agents use the hybrid `retriever.retrieve`."""
    terms = [t for t in re.findall(r"[a-z0-9]+", query.lower()) if len(t) > 2]
    if not terms:
        return []
    stmt = select(KBChunk).join(KBDocument)
    if category:
        stmt = stmt.where(KBDocument.category == category)
    if doc_code:
        stmt = stmt.where(KBDocument.doc_code == doc_code)
    stmt = stmt.where(or_(*[func.lower(KBChunk.content + " " + KBChunk.heading).contains(t) for t in terms]))
    rows = (await session.execute(stmt)).scalars().all()
    scored = []
    for ch in rows:
        hay = f"{ch.heading} {ch.heading} {ch.content}".lower()
        score = sum(hay.count(t) for t in terms) / (1 + len(hay.split()) / 200)
        scored.append((ch, round(score, 4)))
    scored.sort(key=lambda x: (-x[1], x[0].citation))
    return scored[:limit]
