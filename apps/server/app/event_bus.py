from datetime import UTC, datetime
from uuid import uuid4

from .models import DiagnosticsEvent


class EventBus:
    """Records subject-agnostic diagnostics events, in memory.

    Diagnostics Foundation Phase 1: this is an inert primitive. It only
    records events explicitly handed to it by a caller via publish() — it
    never observes, starts, stops, or otherwise controls Runtime, Chat, or
    Agent systems, exactly like TerminalSessionEventLog does today for
    Runtime sessions specifically. This class generalizes that same
    pattern to any subject (a Runtime session, a chat run, an agent, or
    anything future callers name), so those existing mechanisms can later
    be unified onto it without a rewrite.

    Runtime lifecycle/audit events, Chat run lifecycle events, and the
    diagnostics REST endpoint all use this same in-memory bus. It remains
    an event recorder only: it does not enforce approval, block actions, or
    control any Runtime or Chat process.
    """

    def __init__(self) -> None:
        self._events: list[DiagnosticsEvent] = []

    def publish(
        self,
        *,
        subject_type: str,
        subject_id: str,
        event_type: str,
        payload: dict[str, object] | None = None,
    ) -> DiagnosticsEvent:
        event = DiagnosticsEvent(
            event_id=str(uuid4()),
            subject_type=subject_type,
            subject_id=subject_id,
            event_type=event_type,
            occurred_at=_utc_now(),
            payload=payload,
        )
        self._events.append(event)
        return event

    def list_events(
        self,
        *,
        subject_type: str | None = None,
        subject_id: str | None = None,
    ) -> list[DiagnosticsEvent]:
        """Return events in publish order, optionally filtered.

        subject_type and subject_id can be supplied independently or
        together; omitting both returns every recorded event.
        """
        events = self._events
        if subject_type is not None:
            events = [event for event in events if event.subject_type == subject_type]
        if subject_id is not None:
            events = [event for event in events if event.subject_id == subject_id]
        return list(events)

    def clear(self) -> None:
        self._events.clear()


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


default_event_bus = EventBus()
