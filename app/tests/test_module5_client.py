import uuid
from datetime import datetime, timedelta, timezone
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from _isolated_settings import isolated_settings

T0 = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)

with isolated_settings():
    from models.sla_case import SlaCaseState, SlaStage, SlaViolationReason
    from schemas.selection_contracts import (
        AssignmentConfirmedEvent,
        EscalationEvent,
        EscalationReason,
        OfferNotification,
    )
    from services import module5_client
    from services.module5_client import Module5ClientImpl


def make_offer(**overrides):
    values = {
        "assignment_id": uuid.uuid4(),
        "attempt_id": uuid.uuid4(),
        "request_id": uuid.uuid4(),
        "contractor_id": "contractor-1",
        "company_name": "Тестовый эвакуатор",
        "attempt_order": 1,
        "city": "Санкт-Петербург",
        "location_address": "Невский пр., 1",
        "destination_address": "Лиговский пр., 10",
        "vehicle_category": "sedan",
        "expires_at": T0 + timedelta(seconds=60),
    }
    return OfferNotification(**{**values, **overrides})


def make_confirmed(**overrides):
    values = {
        "assignment_id": uuid.uuid4(),
        "request_id": uuid.uuid4(),
        "contractor_id": "contractor-1",
        "estimated_arrival_minutes": 25,
        "assigned_at": T0,
    }
    return AssignmentConfirmedEvent(**{**values, **overrides})


def make_escalation(**overrides):
    values = {
        "assignment_id": uuid.uuid4(),
        "request_id": uuid.uuid4(),
        "request_revision": 1,
        "reason": EscalationReason.WINDOW_TIMEOUT,
        "attempts_made": 3,
        "details": {"window_expires_at": T0.isoformat()},
        "escalated_at": T0,
    }
    return EscalationEvent(**{**values, **overrides})


class SendOfferTest(IsolatedAsyncioTestCase):
    async def test_returns_delivery_result(self):
        result = await Module5ClientImpl().send_offer(AsyncMock(), make_offer())
        self.assertTrue(result.delivered)
        self.assertEqual(result.channel, "log")
        self.assertTrue(result.external_message_id)

    async def test_includes_price_in_payload_when_present(self):
        with patch.object(module5_client, "logger") as log:
            await Module5ClientImpl().send_offer(
                AsyncMock(), make_offer(estimated_price=3500.0)
            )
        payload = " ".join(str(arg) for arg in log.info.call_args.args)
        self.assertIn("estimated_price=3500.00₽", payload)

    async def test_omits_price_when_not_provided(self):
        with patch.object(module5_client, "logger") as log:
            await Module5ClientImpl().send_offer(AsyncMock(), make_offer())
        payload = " ".join(str(arg) for arg in log.info.call_args.args)
        self.assertNotIn("estimated_price", payload)


class NotifyAssignedTest(IsolatedAsyncioTestCase):
    async def test_opens_execution_control_with_eta_deadline(self):
        db = AsyncMock()
        event = make_confirmed(estimated_arrival_minutes=25)
        with patch.object(module5_client.sla_service, "start_control", new=AsyncMock()) as start:
            await Module5ClientImpl().notify_assigned(db, event)
        start.assert_awaited_once_with(
            db, event.request_id, SlaStage.EXECUTION,
            T0 + timedelta(minutes=25),
            assignment_id=event.assignment_id,
        )
        db.commit.assert_not_awaited()

    async def test_without_eta_opens_no_control(self):
        db = AsyncMock()
        event = make_confirmed(estimated_arrival_minutes=None)
        with patch.object(module5_client.sla_service, "start_control", new=AsyncMock()) as start:
            await Module5ClientImpl().notify_assigned(db, event)
        start.assert_not_awaited()

    async def test_with_price_passes_details_to_control(self):
        db = AsyncMock()
        event = make_confirmed(estimated_price=3500.0)
        with patch.object(module5_client.sla_service, "start_control", new=AsyncMock()) as start:
            await Module5ClientImpl().notify_assigned(db, event)
        start.assert_awaited_once_with(
            db, event.request_id, SlaStage.EXECUTION,
            T0 + timedelta(minutes=25),
            assignment_id=event.assignment_id,
            details={"estimated_price": 3500.0},
        )
        db.commit.assert_not_awaited()

    async def test_without_price_keeps_control_call_unchanged(self):
        db = AsyncMock()
        event = make_confirmed()
        with patch.object(module5_client.sla_service, "start_control", new=AsyncMock()) as start:
            await Module5ClientImpl().notify_assigned(db, event)
        start.assert_awaited_once_with(
            db, event.request_id, SlaStage.EXECUTION,
            T0 + timedelta(minutes=25),
            assignment_id=event.assignment_id,
        )
        self.assertNotIn("details", start.await_args.kwargs)

    async def test_control_failure_raises_notification_error(self):
        db = AsyncMock()
        event = make_confirmed()
        with patch.object(module5_client.sla_service, "start_control", new=AsyncMock(side_effect=RuntimeError("db down"))):
            with self.assertRaises(module5_client.NotificationServiceError):
                await Module5ClientImpl().notify_assigned(db, event)


class NotifyEscalationTest(IsolatedAsyncioTestCase):
    async def test_reason_mapping_matches_contract(self):
        expected = {
            EscalationReason.NO_CANDIDATES: SlaViolationReason.NO_ELIGIBLE_CONTRACTORS,
            EscalationReason.ALL_CANDIDATES_EXHAUSTED: SlaViolationReason.CANDIDATES_EXHAUSTED,
            EscalationReason.WINDOW_TIMEOUT: SlaViolationReason.SLA_WINDOW_EXPIRED,
            EscalationReason.RANKING_UNAVAILABLE: SlaViolationReason.PROVIDER_ERROR,
        }
        for source, target in expected.items():
            self.assertIs(module5_client.REASON_MAP[source], target)

    async def test_registers_case_and_returns_escalation_id(self):
        db = AsyncMock()
        case = AsyncMock(id=uuid.uuid4())
        event = make_escalation()
        with patch.object(module5_client.sla_service, "register_escalation", new=AsyncMock(return_value=case)) as register:
            result = await Module5ClientImpl().notify_escalation(db, event)

        kwargs = register.await_args.kwargs
        self.assertEqual(kwargs["request_id"], event.request_id)
        self.assertEqual(kwargs["stage"], SlaStage.ASSIGNMENT)
        self.assertEqual(kwargs["deadline"], event.escalated_at)
        self.assertEqual(kwargs["now"], event.escalated_at)
        self.assertEqual(kwargs["reason"], SlaViolationReason.SLA_WINDOW_EXPIRED)
        self.assertEqual(kwargs["details"]["assignment_id"], str(event.assignment_id))
        self.assertEqual(kwargs["details"]["request_revision"], event.request_revision)
        self.assertEqual(kwargs["details"]["attempts_made"], event.attempts_made)
        self.assertEqual(kwargs["details"]["source_reason"], event.reason.value)
        self.assertEqual(kwargs["details"]["window_expires_at"], event.details["window_expires_at"])

        self.assertTrue(result.accepted)
        self.assertEqual(result.escalation_id, str(case.id))
        db.commit.assert_not_awaited()

    async def test_registers_case_without_assignment_id(self):
        db = AsyncMock()
        case = AsyncMock(id=uuid.uuid4())
        event = make_escalation(assignment_id=None)
        with patch.object(module5_client.sla_service, "register_escalation", new=AsyncMock(return_value=case)) as register:
            result = await Module5ClientImpl().notify_escalation(db, event)
        self.assertEqual(register.await_args.kwargs["details"]["assignment_id"], "None")
        self.assertTrue(result.accepted)

    async def test_registration_failure_raises_notification_error(self):
        db = AsyncMock()
        event = make_escalation()
        with patch.object(module5_client.sla_service, "register_escalation", new=AsyncMock(side_effect=RuntimeError("db down"))):
            with self.assertRaises(module5_client.NotificationServiceError):
                await Module5ClientImpl().notify_escalation(db, event)
