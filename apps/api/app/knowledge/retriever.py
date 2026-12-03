"""Hybrid RAG retriever over the knowledge base (SPEC §6): BM25 lexical score + dense vector similarity.

Embeddings come from a deterministic, dependency-free hashed embedder (token and bigram features, light
stemming, an insurance synonym map, signed feature hashing, L2-normalised), so retrieval works offline
and is reproducible. On PostgreSQL the vectors live in a pgvector `vector(384)` column and cosine
similarity is computed by the database (`<=>`); on SQLite the identical math runs in Python.
To use a hosted embedding model, replace `embed()` and re-index; the storage and scoring stay the same.

score = 0.55 * BM25 / max(BM25) + 0.45 * max(cosine, 0)
"""
from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from dataclasses import dataclass

from pydantic import BaseModel
from pgvector.sqlalchemy import Vector
from sqlalchemy import Float, bindparam, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import EMBEDDING_DIM
from app.models.knowledge import KBChunk, KBDocument
from app.schemas.enums import KBCategory

BM25_WEIGHT, VECTOR_WEIGHT = 0.55, 0.45
K1, B = 1.4, 0.75

STOPWORDS = set("""a an and are as at be been by can for from has have if in into is it its may must no not of on or
our shall should such than that the their then there these this those to was were will with within without any all
each per who what when where which while do does did""".split())

# canonical forms: maps a stemmed token to the concept other phrasings share
SYNONYMS = {
    "windshield": "glass", "windscreen": "glass", "glass": "glass",
    "car": "auto", "vehicle": "auto", "automobile": "auto", "auto": "auto",
    "house": "dwell", "home": "dwell", "dwell": "dwell", "residence": "dwell",
    "vacant": "vacanc", "vacanc": "vacanc", "unoccupi": "vacanc", "empti": "vacanc",
    "waive": "waiv", "waiv": "waiv", "forgiv": "waiv", "forgive": "waiv",
    "fraud": "fraud", "suspici": "fraud", "scam": "fraud",
    "cancel": "cancel", "cancell": "cancel", "terminat": "cancel",
    "deduct": "deductibl", "deductibl": "deductibl",
    "teen": "youth", "teenag": "youth", "young": "youth", "youth": "youth",
    "dui": "dui", "dwi": "dui", "intoxicat": "dui",
    "flood": "water", "water": "water", "leak": "water",
    "lapse": "laps", "laps": "laps",
    "price": "premium", "premium": "premium", "cost": "premium",
    "late": "late", "overdu": "late", "past-due": "late",
    "wildfire": "wildfir", "wildfir": "wildfir", "brush": "wildfir",
    "roof": "roof", "shingl": "roof",
}

_TOKEN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)?")


def _stem(tok: str) -> str:
    for suf in ("ations", "ation", "ingly", "ing", "edly", "ed", "ies", "es", "s", "y"):
        if tok.endswith(suf) and len(tok) - len(suf) >= 3:
            return tok[: -len(suf)] + ("i" if suf == "ies" else "")
    return tok


def tokenize(text: str) -> list[str]:
    out = []
    for raw in _TOKEN.findall(text.lower()):
        if raw in STOPWORDS or len(raw) < 2:
            continue
        st = _stem(raw)
        out.append(SYNONYMS.get(raw, SYNONYMS.get(st, st)))
    return out


def _hash(feature: str) -> tuple[int, float]:
    h = int.from_bytes(hashlib.blake2b(feature.encode(), digest_size=8).digest(), "big")
    return h % EMBEDDING_DIM, (1.0 if (h >> 63) & 1 else -1.0)


def embed(text: str) -> list[float]:
    toks = tokenize(text)
    vec = [0.0] * EMBEDDING_DIM
    feats = Counter(toks)
    feats.update({f"{a}_{b}": 0.7 for a, b in zip(toks, toks[1:])})
    for feat, weight in feats.items():
        idx, sign = _hash(feat)
        vec[idx] += sign * (1 + math.log(weight)) if weight >= 1 else sign * weight
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [round(v / norm, 6) for v in vec]


def chunk_text(chunk: KBChunk) -> str:
    return f"{chunk.heading}. {chunk.heading}. {chunk.content}"


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


class RetrievalHit(BaseModel):
    citation: str
    doc_code: str
    doc_title: str
    section_number: str
    heading: str
    content: str
    score: float
    bm25_score: float
    vector_score: float


@dataclass
class _Cand:
    chunk: KBChunk
    doc: KBDocument
    tokens: list[str]
    vec_sim: float = 0.0


async def ensure_embeddings(session: AsyncSession) -> int:
    """Backfill embeddings for chunks indexed without one. Returns the number updated."""
    rows = (await session.execute(select(KBChunk).where(KBChunk.embedding.is_(None)))).scalars().all()
    for ch in rows:
        ch.embedding = embed(chunk_text(ch))
    if rows:
        await session.flush()
    return len(rows)


async def retrieve(
    session: AsyncSession, query: str, *, k: int = 5, category: KBCategory | str | None = None,
    line_of_business: str | None = None, doc_codes: list[str] | None = None, min_score: float = 0.05,
) -> list[RetrievalHit]:
    q_tokens = tokenize(query)
    if not q_tokens:
        return []
    q_vec = embed(query)
    is_pg = session.bind.dialect.name == "postgresql"

    cols = [KBChunk, KBDocument]
    if is_pg:
        # the column is a JSON/vector variant, so spell the pgvector cosine-distance operator explicitly
        dist = KBChunk.embedding.op("<=>", return_type=Float)(bindparam("q_vec", q_vec, type_=Vector(EMBEDDING_DIM)))
        cols.append((1 - dist).label("sim"))
    stmt = select(*cols).join(KBDocument, KBDocument.id == KBChunk.document_id)
    if category:
        stmt = stmt.where(KBDocument.category == category)
    if doc_codes:
        stmt = stmt.where(KBDocument.doc_code.in_(doc_codes))
    rows = (await session.execute(stmt)).all()

    cands: list[_Cand] = []
    for row in rows:
        chunk, doc = row[0], row[1]
        if line_of_business and not ({"ALL", str(line_of_business)} & set(doc.lines_of_business or [])):
            continue
        if is_pg:
            sim = float(row[2]) if row[2] is not None else 0.0
        else:
            sim = cosine(q_vec, chunk.embedding) if chunk.embedding else 0.0
        cands.append(_Cand(chunk, doc, tokenize(chunk_text(chunk)), sim))
    if not cands:
        return []

    # BM25 over the filtered candidate set
    n = len(cands)
    avgdl = sum(len(c.tokens) for c in cands) / n
    df = Counter(t for c in cands for t in set(c.tokens))
    q_terms = Counter(q_tokens)
    bm25 = []
    for c in cands:
        tf = Counter(c.tokens)
        dl = len(c.tokens)
        s = 0.0
        for term, qtf in q_terms.items():
            if term not in tf:
                continue
            idf = math.log(1 + (n - df[term] + 0.5) / (df[term] + 0.5))
            s += qtf * idf * tf[term] * (K1 + 1) / (tf[term] + K1 * (1 - B + B * dl / avgdl))
        bm25.append(s)
    top = max(bm25) or 1.0

    hits = []
    for c, b in zip(cands, bm25):
        score = BM25_WEIGHT * (b / top) + VECTOR_WEIGHT * max(c.vec_sim, 0.0)
        if score < min_score:
            continue
        hits.append(RetrievalHit(
            citation=c.chunk.citation, doc_code=c.doc.doc_code, doc_title=c.doc.title,
            section_number=c.chunk.section_number, heading=c.chunk.heading, content=c.chunk.content,
            score=round(score, 4), bm25_score=round(b, 4), vector_score=round(c.vec_sim, 4)))
    hits.sort(key=lambda h: (-h.score, h.citation))
    return hits[:k]
