"""Event bus with a transactional outbox (SPEC §5.1 orchestration).

`emit()` only writes a `platform_events` row inside the caller's transaction, so an event exists if
and only if the decision that produced it committed. `dispatch()` runs after commit: it delivers each
event to its subscribed agents, using `"{event_id}:{agent_id}"` as the run idempotency key, so a
re-delivered event never runs the same agent twice. The outcome per subscriber goes into
`dispatch_log`.

Modes: "inline" awaits subscribers (deterministic: the API response includes the downstream chain);
"background" schedules them as asyncio tasks (`drain()` waits for them). Auto-orchestration can be
switched off at runtime; events are then still recorded but left EMITTED for manual replay.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_sessionmaker
from app.models.base import new_id, utcnow
from app.models.governance import PlatformEvent
from app.schemas.enums import EventStatus, EventType

log = logging.getLogger("insureos.events")
MAX_CHAIN_DEPTH = 8
_depth: contextvars.ContextVar[int] = contextvars.ContextVar("event_chain_depth", default=0)

InputBuilder = Callable[[PlatformEvent], dict[str, Any] | None]


@dataclass(frozen=True)
class Subscription:
    event_type: EventType
    agent_id: str
    build_input: InputBuilder
    description: str = ""


class EventBus:
    def __init__(self) -> None:
        self._subs: list[Subscription] = []
        self._tasks: set[asyncio.Task] = set()
        st = get_settings()
        self.auto_orchestration: bool = st.auto_orchestration
        self.mode: str = st.event_dispatch_mode

    # ------------------------------------------------------------ subscriptions
    def subscribe(self, event_type: EventType, agent_id: str, build_input: InputBuilder, description: str = "") -> None:
        if any(s.event_type == event_type and s.agent_id == agent_id for s in self._subs):
            return
        self._subs.append(Subscription(event_type, agent_id, build_input, description))

    def subscriptions(self, event_type: EventType | None = None) -> list[Subscription]:
        return [s for s in self._subs if event_type is None or s.event_type == event_type]

    # ------------------------------------------------------------ emit (inside caller's transaction)
    async def emit(self, session: AsyncSession, event_type: EventType, *, source: str, trace_id: str | None,
                   entity_type: str | None = None, entity_id: str | None = None,
                   payload: dict[str, Any] | None = None) -> PlatformEvent:
        ev = PlatformEvent(id=new_id(), event_type=event_type, trace_id=trace_id, source=source,
                           entity_type=entity_type, entity_id=entity_id, payload=payload or {},
                           status=EventStatus.EMITTED, dispatch_log=[], emitted_at=utcnow())
        session.add(ev)
        await session.flush()
        return ev

    # ------------------------------------------------------------ dispatch (after commit)
    async def dispatch(self, event_ids: list[str], *, force: bool = False) -> None:
        if not event_ids or not (self.auto_orchestration or force):
            return
        if self.mode == "background" and not force:
            task = asyncio.create_task(self._dispatch_all(event_ids))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            return
        await self._dispatch_all(event_ids)

    async def drain(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def _dispatch_all(self, event_ids: list[str]) -> None:
        for eid in event_ids:
            await self.dispatch_one(eid)

    async def dispatch_one(self, event_id: str) -> PlatformEvent | None:
        from app.agents.registry import get_agent  # late import: agents import the bus

        depth = _depth.get()
        sm = get_sessionmaker()
        async with sm() as session:
            ev = await session.get(PlatformEvent, event_id)
            if ev is None:
                return None
            if ev.status == EventStatus.PROCESSED:
                return ev
            ev.status = EventStatus.DISPATCHED
            await session.commit()
            event_type, trace_id, payload = ev.event_type, ev.trace_id, dict(ev.payload or {})

        log_entries: list[dict[str, Any]] = []
        failed = False
        for sub in self.subscriptions(event_type):
            entry: dict[str, Any] = {"agent_id": sub.agent_id, "at": utcnow().isoformat()}
            agent = get_agent(sub.agent_id)
            if agent is None:
                entry |= {"status": "SKIPPED", "detail": "agent not implemented yet"}
                log_entries.append(entry)
                continue
            if depth >= MAX_CHAIN_DEPTH:
                entry |= {"status": "SKIPPED", "detail": f"chain depth limit {MAX_CHAIN_DEPTH} reached"}
                log_entries.append(entry)
                continue
            try:
                data = sub.build_input(ev)
            except Exception as exc:  # builder bug: record, keep delivering to other subscribers
                failed = True
                log_entries.append(entry | {"status": "FAILED", "detail": f"input builder: {exc}"})
                continue
            if data is None:
                log_entries.append(entry | {"status": "SKIPPED", "detail": "not applicable to this event"})
                continue
            token = _depth.set(depth + 1)
            try:
                result = await agent.run(data, trigger=f"event:{event_type}", trace_id=trace_id,
                                         parent_run_id=payload.get("source_run_id"),
                                         idempotency_key=f"{event_id}:{sub.agent_id}")
                entry |= {"status": "DELIVERED", "run_id": result.run_id,
                          "requires_human_approval": result.requires_human_approval}
            except Exception as exc:
                failed = True
                log.exception("event %s delivery to %s failed", event_id, sub.agent_id)
                entry |= {"status": "FAILED", "detail": f"{type(exc).__name__}: {exc}"[:500]}
            finally:
                _depth.reset(token)
            log_entries.append(entry)

        async with sm() as session:
            ev = await session.get(PlatformEvent, event_id)
            ev.dispatch_log = [*(ev.dispatch_log or []), *log_entries]
            ev.status = EventStatus.FAILED if failed else EventStatus.PROCESSED
            ev.error = next((e["detail"] for e in log_entries if e.get("status") == "FAILED"), None)
            ev.processed_at = utcnow()
            await session.commit()
            return ev

    async def trace_for(self, session: AsyncSession, *entity_ids: str | None) -> str | None:
        """Trace id of the most recent event about any of these entities (continues one trace per journey)."""
        ids = [e for e in entity_ids if e]
        if not ids:
            return None
        return (await session.execute(select(PlatformEvent.trace_id).where(
            PlatformEvent.entity_id.in_(ids), PlatformEvent.trace_id.is_not(None))
            .order_by(PlatformEvent.emitted_at.desc()).limit(1))).scalar_one_or_none()

    async def replay_pending(self, limit: int = 100) -> int:
        """Deliver events left EMITTED/FAILED (e.g. while auto-orchestration was off)."""
        async with get_sessionmaker()() as session:
            ids = (await session.execute(select(PlatformEvent.id).where(
                PlatformEvent.status.in_([EventStatus.EMITTED, EventStatus.FAILED]))
                .order_by(PlatformEvent.emitted_at).limit(limit))).scalars().all()
        for eid in ids:
            await self.dispatch_one(eid)
        return len(ids)


bus = EventBus()
