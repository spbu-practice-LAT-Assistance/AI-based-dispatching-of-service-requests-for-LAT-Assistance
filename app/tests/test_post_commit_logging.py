import logging
import uuid
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock, call, create_autospec

from _isolated_settings import isolated_settings

with isolated_settings():
    from schemas.selection_contracts import AssignmentConfirmedEvent, EscalationEvent, OfferNotification
    from services.assignment_service import AssignmentService, _PostCommitAction
    from services.selection_contracts import Module5Client


LOG_NAME = "services.assignment_service"
ERROR_MARKER = "synthetic-ms5-private-detail-a97f"
CAUSE_MARKER = "synthetic-ms5-private-cause-41bd"
PAYLOAD_MARKER = "synthetic-ms5-private-payload-ec12"


async def fail_notification(event):
    try:
        raise ValueError(CAUSE_MARKER)
    except ValueError as cause:
        raise RuntimeError(ERROR_MARKER) from cause


class PostCommitLoggingTest(IsolatedAsyncioTestCase):
    def setUp(self):
        self.module5 = create_autospec(Module5Client, instance=True)
        self.service = AssignmentService(Mock(), ranking_client=Mock(), module5_client=self.module5)
        self.action = _PostCommitAction(
            offer=Mock(spec=OfferNotification, assignment_id=uuid.uuid4(), location_address=PAYLOAD_MARKER),
            confirmed=Mock(spec=AssignmentConfirmedEvent, assignment_id=uuid.uuid4()),
            escalation=Mock(spec=EscalationEvent, assignment_id=uuid.uuid4(), details={"sample": PAYLOAD_MARKER}),
        )
        self.events = (
            ("offer", "send_offer", self.action.offer),
            ("confirmed", "notify_assigned", self.action.confirmed),
            ("escalation", "notify_escalation", self.action.escalation),
        )

    def expected_calls(self, count):
        return [getattr(call, method)(event) for _, method, event in self.events[:count]]

    async def test_errors_log_only_safe_context_and_stop_later_notifications(self):
        for count, (event_type, method, event) in enumerate(self.events, 1):
            with self.subTest(event_type=event_type):
                mock_method = getattr(self.module5, method)
                mock_method.side_effect = fail_notification
                try:
                    with self.assertLogs(LOG_NAME, "ERROR") as captured:
                        self.assertIsNone(await self.service._execute_post_commit(self.action))
                finally:
                    mock_method.side_effect = None

                self.assertEqual(self.module5.mock_calls, self.expected_calls(count))
                mock_method.assert_awaited_once_with(event)
                self.module5.reset_mock()
                self.assertEqual(len(captured.records), 1)
                record = captured.records[0]
                self.assertEqual(record.levelno, logging.ERROR)
                self.assertIsNone(record.exc_info)
                self.assertIsNone(record.exc_text)
                message = captured.output[0]
                self.assertIn(f"event_type={event_type}", message)
                self.assertIn(f"assignment_id={event.assignment_id}", message)
                self.assertIn("error_type=RuntimeError", message)
                for marker in (ERROR_MARKER, CAUSE_MARKER, PAYLOAD_MARKER, "Traceback"):
                    self.assertNotIn(marker, message)

    async def test_success_awaits_notifications_in_order(self):
        with self.assertNoLogs(LOG_NAME, "ERROR"):
            self.assertIsNone(await self.service._execute_post_commit(self.action))

        self.assertEqual(self.module5.mock_calls, self.expected_calls(len(self.events)))
        for _, method, event in self.events:
            getattr(self.module5, method).assert_awaited_once_with(event)
