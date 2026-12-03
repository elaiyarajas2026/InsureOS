"""Resolve short guideline references ("UW-HO §4.1") to the full KB citation ("UW-HO §4.1 Wildfire").

Deterministic engines cite rules by short reference; agents publish the full citation, which the runtime
then verifies against the indexed knowledge base. Unknown references raise, so a typo cannot ship.
"""
from __future__ import annotations

from functools import lru_cache

from app.config import get_settings
from app.knowledge.loader import load_directory


@lru_cache(maxsize=1)
def citation_index() -> dict[str, str]:
    index: dict[str, str] = {}
    for doc in load_directory(get_settings().knowledge_base_dir):
        for ch in doc.chunks:
            index[f"{doc.doc_code} §{ch.section_number}"] = doc.citation(ch)
    return index


def cite(ref: str) -> str:
    try:
        return citation_index()[ref]
    except KeyError:
        raise KeyError(f"unknown guideline reference {ref!r}") from None
