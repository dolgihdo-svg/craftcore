import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.event_bus import EventBus


class EventBusTest(unittest.TestCase):
    def setUp(self) -> None:
        self.bus = EventBus()

    def test_publish_creates_event_with_expected_fields(self) -> None:
        event = self.bus.publish(
            subject_type="runtime_session",
            subject_id="session-1",
            event_type="session_created",
        )

        self.assertTrue(event.event_id)
        self.assertEqual(event.subject_type, "runtime_session")
        self.assertEqual(event.subject_id, "session-1")
        self.assertEqual(event.event_type, "session_created")
        self.assertTrue(event.occurred_at)
        self.assertIsNone(event.payload)

    def test_publish_assigns_unique_event_ids(self) -> None:
        first = self.bus.publish(subject_type="runtime_session", subject_id="session-1", event_type="session_created")
        second = self.bus.publish(subject_type="runtime_session", subject_id="session-1", event_type="session_started")

        self.assertNotEqual(first.event_id, second.event_id)

    def test_payload_is_preserved(self) -> None:
        payload = {"exit_code": 0, "duration_ms": 42, "nested": {"key": "value"}}

        event = self.bus.publish(
            subject_type="chat_run",
            subject_id="run-1",
            event_type="run_completed",
            payload=payload,
        )

        self.assertEqual(event.payload, payload)
        # Confirm it round-trips through list_events() unchanged, not just
        # on the object returned directly by publish().
        [listed] = self.bus.list_events(subject_id="run-1")
        self.assertEqual(listed.payload, payload)

    def test_payload_defaults_to_none_when_not_provided(self) -> None:
        event = self.bus.publish(subject_type="agent", subject_id="codex", event_type="status_changed")

        self.assertIsNone(event.payload)

    def test_list_events_returns_all_events_in_publish_order(self) -> None:
        self.bus.publish(subject_type="runtime_session", subject_id="session-1", event_type="session_created")
        self.bus.publish(subject_type="chat_run", subject_id="run-1", event_type="run_started")
        self.bus.publish(subject_type="runtime_session", subject_id="session-1", event_type="session_terminated")

        events = self.bus.list_events()

        self.assertEqual(
            [event.event_type for event in events],
            ["session_created", "run_started", "session_terminated"],
        )

    def test_list_events_filters_by_subject_type(self) -> None:
        self.bus.publish(subject_type="runtime_session", subject_id="session-1", event_type="session_created")
        self.bus.publish(subject_type="chat_run", subject_id="run-1", event_type="run_started")
        self.bus.publish(subject_type="runtime_session", subject_id="session-2", event_type="session_created")

        events = self.bus.list_events(subject_type="runtime_session")

        self.assertEqual(len(events), 2)
        self.assertTrue(all(event.subject_type == "runtime_session" for event in events))

    def test_list_events_filters_by_subject_id(self) -> None:
        self.bus.publish(subject_type="runtime_session", subject_id="session-1", event_type="session_created")
        self.bus.publish(subject_type="runtime_session", subject_id="session-1", event_type="session_terminated")
        self.bus.publish(subject_type="runtime_session", subject_id="session-2", event_type="session_created")

        events = self.bus.list_events(subject_id="session-1")

        self.assertEqual(
            [event.event_type for event in events],
            ["session_created", "session_terminated"],
        )

    def test_list_events_filters_by_subject_type_and_subject_id_together(self) -> None:
        # Same subject_id reused across two different subject_type values —
        # filtering on both together must not conflate them.
        self.bus.publish(subject_type="runtime_session", subject_id="shared-id", event_type="session_created")
        self.bus.publish(subject_type="chat_run", subject_id="shared-id", event_type="run_started")

        events = self.bus.list_events(subject_type="chat_run", subject_id="shared-id")

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_type, "run_started")

    def test_list_events_with_unmatched_filter_returns_empty_list(self) -> None:
        self.bus.publish(subject_type="runtime_session", subject_id="session-1", event_type="session_created")

        self.assertEqual(self.bus.list_events(subject_type="chat_run"), [])
        self.assertEqual(self.bus.list_events(subject_id="missing-id"), [])

    def test_events_are_isolated_between_different_subjects(self) -> None:
        self.bus.publish(subject_type="runtime_session", subject_id="session-1", event_type="session_created")
        self.bus.publish(subject_type="agent", subject_id="codex", event_type="status_changed")

        self.assertEqual(len(self.bus.list_events(subject_id="session-1")), 1)
        self.assertEqual(len(self.bus.list_events(subject_id="codex")), 1)

    def test_clear_removes_all_events(self) -> None:
        self.bus.publish(subject_type="runtime_session", subject_id="session-1", event_type="session_created")
        self.bus.publish(subject_type="chat_run", subject_id="run-1", event_type="run_started")

        self.bus.clear()

        self.assertEqual(self.bus.list_events(), [])

    def test_list_events_returns_a_copy_not_the_live_internal_list(self) -> None:
        self.bus.publish(subject_type="runtime_session", subject_id="session-1", event_type="session_created")

        events = self.bus.list_events()
        events.append("not-a-real-event")  # type: ignore[arg-type]

        self.assertEqual(len(self.bus.list_events()), 1)


if __name__ == "__main__":
    unittest.main()
