import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from _isolated_settings import isolated_settings

T0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)
WAIT_SECONDS = 300.0

with isolated_settings():
    from models.sla_case import SlaCase, SlaCaseState, SlaStage, SlaViolationReason
    from services import clarification


def make_request(**overrides):
    values = {
        "id": uuid.uuid4(),
        "revision": 3,
        "missing_fields": ["location_address", "vehicle_category"],
    }
    return SimpleNamespace(**{**values, **overrides})


def make_case(**overrides):
    values = {
        "id": uuid.uuid4(),
        "request_id": uuid.uuid4(),
        "stage": SlaStage.ASSIGNMENT,
        "state": SlaCaseState.OPEN,
        "deadline": T0 - timedelta(seconds=1),
        "violation_reason": SlaViolationReason.NEEDS_CLARIFICATION,
        "details": {
            "missing_fields": ["location_address"],
            "request_revision": 3,
            "notice_count": 1,
            "last_notice_at": (T0 - timedelta(seconds=301)).isoformat(),
        },
    }
    return SlaCase(**{**values, **overrides})


class StartClarificationWaitTest(IsolatedAsyncioTestCase):
    async def test_opens_wait_case_with_deadline_and_context(self):
        db = AsyncMock()
        request = make_request()

        case = await clarification.start_clarification_wait(
            db, request, now=T0, wait_seconds=WAIT_SECONDS
        )
        db.add.assert_called_once_with(case)
        self.assertEqual(case.request_id, request.id)
        self.assertEqual(case.stage, SlaStage.ASSIGNMENT)
        self.assertEqual(case.state, SlaCaseState.OPEN)
        self.assertEqual(case.violation_reason, SlaViolationReason.NEEDS_CLARIFICATION)
        self.assertEqual(case.deadline, T0 + timedelta(seconds=WAIT_SECONDS))
        self.assertEqual(case.details["missing_fields"], request.missing_fields)
        self.assertEqual(case.details["request_revision"], request.revision)
        self.assertEqual(case.details["notice_count"], 1)


class ProcessPendingTest(IsolatedAsyncioTestCase):
    async def test_starts_wait_for_pending_request(self):
        db = AsyncMock()
        db.scalars.return_value = [make_request()]

        started = await clarification.process_pending(db, T0, WAIT_SECONDS)
        self.assertEqual(len(started), 1)
        db.add.assert_called_once()

    async def test_skips_when_nothing_pending(self):
        db = AsyncMock()
        db.scalars.return_value = []

        started = await clarification.process_pending(db, T0, WAIT_SECONDS)
        self.assertEqual(started, [])
        db.add.assert_not_awaited()


class ProcessOverdueTest(IsolatedAsyncioTestCase):
    async def test_repeats_notice_within_limit(self):
        case = make_case(details={"missing_fields": ["location_address"], "notice_count": 1})
        db = AsyncMock()
        db.scalars.return_value = [case]
        db.execute.return_value = SimpleNamespace(scalar_one_or_none=lambda: case)

        outcome = await clarification.process_overdue(
            db, now=T0, wait_seconds=WAIT_SECONDS, max_notices=2
        )
        self.assertEqual(outcome["repeated"], [case])
        self.assertEqual(outcome["escalated"], [])
        self.assertEqual(case.deadline, T0 + timedelta(seconds=WAIT_SECONDS))
        self.assertEqual(case.details["notice_count"], 2)

    async def test_escalates_to_operator_after_limit(self):
        case = make_case(details={"missing_fields": ["location_address"], "notice_count": 2})
        db = AsyncMock()
        db.scalars.return_value = [case]
        db.execute.return_value = SimpleNamespace(scalar_one_or_none=lambda: case)

        outcome = await clarification.process_overdue(
            db, now=T0, wait_seconds=WAIT_SECONDS, max_notices=2
        )
        self.assertEqual(outcome["repeated"], [])
        self.assertEqual(outcome["escalated"], [case])
        self.assertEqual(case.state, SlaCaseState.ESCALATED)
        self.assertEqual(case.escalated_at, T0)
        # Дедлайн ожидания не продлевается при эскалации.
        self.assertEqual(case.deadline, T0 - timedelta(seconds=1))

    async def test_claim_race_skips_case(self):
        # Другой обработчик захватил случай первым: UPDATE не тронул строку.
        case = make_case(details={"notice_count": 1})
        db = AsyncMock()
        db.scalars.return_value = [case]
        db.execute.return_value = SimpleNamespace(scalar_one_or_none=lambda: None)

        outcome = await clarification.process_overdue(
            db, now=T0, wait_seconds=WAIT_SECONDS, max_notices=2
        )
        self.assertEqual(outcome["repeated"], [])
        self.assertEqual(outcome["escalated"], [])

    async def test_second_pass_does_not_duplicate_escalation(self):
        # После эскалации случай перестаёт быть OPEN: повторный проход
        # не находит его в выборке.
        case = make_case(details={"notice_count": 2})
        db = AsyncMock()
        db.scalars.side_effect = [[case], []]
        db.execute.return_value = SimpleNamespace(scalar_one_or_none=lambda: case)

        first = await clarification.process_overdue(
            db, now=T0, wait_seconds=WAIT_SECONDS, max_notices=2
        )
        second = await clarification.process_overdue(
            db, now=T0, wait_seconds=WAIT_SECONDS, max_notices=2
        )
        self.assertEqual(first["escalated"], [case])
        self.assertEqual(second["repeated"], [])
        self.assertEqual(second["escalated"], [])
