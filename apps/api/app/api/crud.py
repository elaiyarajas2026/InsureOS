"""Generic, strictly-typed CRUD router factory for core entities.

Note: no `from __future__ import annotations` here - FastAPI must see the real payload classes.
"""

import inspect
from collections.abc import Awaitable, Callable, Sequence
from datetime import date, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.schemas.core import Page

BeforeCreate = Callable[[AsyncSession, dict[str, Any]], Awaitable[dict[str, Any]]]
BeforeUpdate = Callable[[AsyncSession, Any, dict[str, Any]], Awaitable[dict[str, Any]]]
# Runs inside the create transaction; returns ids of outbox events to dispatch after commit.
AfterCreate = Callable[[AsyncSession, Any], Awaitable[list[str]]]


def _coerce(model, field: str, raw: str) -> Any:
    col = model.__table__.c[field]
    try:
        enum_cls = getattr(col.type, "enum_class", None)
        if enum_cls is not None:
            return enum_cls(raw)
        py = col.type.python_type
        if py is bool:
            if raw.lower() in ("true", "1", "yes"):
                return True
            if raw.lower() in ("false", "0", "no"):
                return False
            raise ValueError(raw)
        if py is date:
            return date.fromisoformat(raw)
        if py is datetime:
            return datetime.fromisoformat(raw)
        if py in (int, float):
            return py(raw)
    except (ValueError, NotImplementedError) as exc:
        if isinstance(exc, NotImplementedError):
            return raw
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"invalid value for filter {field!r}: {raw!r}") from exc
    return raw


def _filter_dependency(model, fields: Sequence[str]):
    """Build a dependency whose signature exposes each filter as an optional query param (OpenAPI-documented)."""

    def dep(**kwargs: str | None) -> dict[str, Any]:
        return {k: _coerce(model, k, v) for k, v in kwargs.items() if v is not None}

    dep.__signature__ = inspect.Signature(  # type: ignore[attr-defined]
        [inspect.Parameter(f, inspect.Parameter.KEYWORD_ONLY, default=Query(None), annotation=str | None) for f in fields]
    )
    return dep


def _integrity_error(exc: IntegrityError) -> HTTPException:
    msg = str(exc.orig).split("\n")[0]
    return HTTPException(status.HTTP_409_CONFLICT, f"integrity constraint violated: {msg}")


def crud_router(
    *,
    model,
    read: type[BaseModel],
    prefix: str,
    tag: str,
    create: type[BaseModel] | None = None,
    update: type[BaseModel] | None = None,
    filters: Sequence[str] = (),
    search_fields: Sequence[str] = (),
    before_create: BeforeCreate | None = None,
    before_update: BeforeUpdate | None = None,
    after_create: AfterCreate | None = None,
    allow_delete: bool = False,
    order_by: str = "created_at",
    lookup_field: str | None = None,
) -> APIRouter:
    router = APIRouter(prefix=prefix, tags=[tag])
    filter_dep = _filter_dependency(model, filters)
    order_col = getattr(model, order_by)

    @router.get("", response_model=Page[read], summary=f"List {tag}")
    async def list_items(
        limit: int = Query(50, ge=1, le=500),
        offset: int = Query(0, ge=0),
        q: str | None = Query(None, description=f"Case-insensitive search over {', '.join(search_fields) or 'n/a'}"),
        flt: dict[str, Any] = Depends(filter_dep),
        session: AsyncSession = Depends(get_session),
    ):
        stmt = select(model)
        for k, v in flt.items():
            stmt = stmt.where(getattr(model, k) == v)
        if q and search_fields:
            stmt = stmt.where(or_(*[func.lower(getattr(model, f)).contains(q.lower()) for f in search_fields]))
        total = (await session.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
        rows = (await session.execute(stmt.order_by(order_col.desc(), model.id).limit(limit).offset(offset))).scalars().all()
        return Page[read](items=[read.model_validate(r) for r in rows], total=total, limit=limit, offset=offset)

    async def _get(session: AsyncSession, item_id: str):
        obj = await session.get(model, item_id)
        if obj is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"{tag} {item_id} not found")
        return obj

    if lookup_field:

        @router.get(f"/by-{lookup_field.replace('_', '-')}/{{value}}", response_model=read, summary=f"Get {tag} by {lookup_field}")
        async def get_by_lookup(value: str, session: AsyncSession = Depends(get_session)):
            obj = (await session.execute(select(model).where(getattr(model, lookup_field) == value))).scalar_one_or_none()
            if obj is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, f"{tag} with {lookup_field}={value} not found")
            return read.model_validate(obj)

    @router.get("/{item_id}", response_model=read, summary=f"Get {tag}")
    async def get_item(item_id: str, session: AsyncSession = Depends(get_session)):
        return read.model_validate(await _get(session, item_id))

    if create is not None:

        @router.post("", response_model=read, status_code=status.HTTP_201_CREATED, summary=f"Create {tag}")
        async def create_item(payload: create, session: AsyncSession = Depends(get_session)):  # type: ignore[valid-type]
            data = payload.model_dump()
            try:
                if before_create:
                    data = await before_create(session, data)
                obj = model(**data)
                session.add(obj)
                await session.flush()
                event_ids = await after_create(session, obj) if after_create else []
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise _integrity_error(exc) from exc
            if event_ids:
                from app.agents.runtime.events import bus  # late import: keeps the CRUD layer agent-agnostic

                await bus.dispatch(event_ids)
            await session.refresh(obj)
            return read.model_validate(obj)

    if update is not None:

        @router.patch("/{item_id}", response_model=read, summary=f"Update {tag}")
        async def update_item(item_id: str, payload: update, session: AsyncSession = Depends(get_session)):  # type: ignore[valid-type]
            obj = await _get(session, item_id)
            data = payload.model_dump(exclude_unset=True)
            try:
                if before_update:
                    data = await before_update(session, obj, data)
                for k, v in data.items():
                    setattr(obj, k, v)
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise _integrity_error(exc) from exc
            except StatementError as exc:  # e.g. invalid enum string on a partial model
                await session.rollback()
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc.orig)) from exc
            await session.refresh(obj)
            return read.model_validate(obj)

    if allow_delete:

        @router.delete("/{item_id}", status_code=status.HTTP_204_NO_CONTENT, summary=f"Delete {tag}")
        async def delete_item(item_id: str, session: AsyncSession = Depends(get_session)):
            obj = await _get(session, item_id)
            try:
                await session.delete(obj)
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise _integrity_error(exc) from exc
            return Response(status_code=status.HTTP_204_NO_CONTENT)

    return router
