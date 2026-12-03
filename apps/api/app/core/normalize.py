"""Entity normalization for watchlist matching and network link analysis."""
from __future__ import annotations

import re

from app.schemas.enums import WatchlistEntityType

_ADDR_ABBREV = {
    "STREET": "ST", "AVENUE": "AVE", "ROAD": "RD", "DRIVE": "DR", "BOULEVARD": "BLVD", "LANE": "LN",
    "COURT": "CT", "PLACE": "PL", "SUITE": "STE", "APARTMENT": "APT", "NORTH": "N", "SOUTH": "S",
    "EAST": "E", "WEST": "W", "PARKWAY": "PKWY", "HIGHWAY": "HWY", "CIRCLE": "CIR",
}


def normalize_phone(value: str) -> str:
    digits = re.sub(r"\D", "", value)
    return digits[-10:]


def normalize_address(value: str) -> str:
    words = re.sub(r"[^A-Z0-9 ]", " ", value.upper()).split()
    return " ".join(_ADDR_ABBREV.get(w, w) for w in words)


def normalize_name(value: str) -> str:
    return " ".join(re.sub(r"[^A-Z0-9 ]", " ", value.upper()).split())


def normalize(entity_type: WatchlistEntityType | str, value: str) -> str:
    et = WatchlistEntityType(entity_type)
    if et is WatchlistEntityType.PHONE:
        return normalize_phone(value)
    if et is WatchlistEntityType.EMAIL:
        return value.strip().lower()
    if et is WatchlistEntityType.PROPERTY_ADDRESS:
        return normalize_address(value)
    if et in (WatchlistEntityType.VIN, WatchlistEntityType.TAX_ID):
        return re.sub(r"[^A-Z0-9]", "", value.upper())
    return normalize_name(value)
