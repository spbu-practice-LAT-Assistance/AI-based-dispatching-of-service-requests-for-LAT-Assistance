import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock

from _isolated_settings import isolated_settings

T0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)
WAIT_SECONDS = 300.0

with isolated_settings():
    from models.request import RequestStatus
    from models.sla_case import SlaCase, SlaCaseState, SlaStage, SlaViolationReason
    from services import clarification


def make_request(**overrides):
    values = {
        "id": uuid.uuid4(),
        "revision": 3,
        "validated_revision": 3,
        "status": RequestStatus.NEEDS_CLARIFICATION,
        "parsed_data": None,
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
        db.add = MagicMock()
        request = make_request()

        case = clarification._start_clarification_wait(db, request, now=T0, wait_seconds=WAIT_SECONDS)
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
        request = make_request()
        db = AsyncMock()
        db.add = MagicMock()
        db.execute.return_value = [request]
        db.scalar.side_effect = [None, request]
        db.scalars.return_value = []

        started = await clarification.process_pending(db, T0, WAIT_SECONDS)
        self.assertEqual(len(started), 1)
        db.add.assert_called_once_with(started[0])

    async def test_skips_when_nothing_pending(self):
        db = AsyncMock()
        db.add = MagicMock()
        db.execute.return_value = []

        started = await clarification.process_pending(db, T0, WAIT_SECONDS)
        self.assertEqual(started, [])
        db.add.assert_not_called()


def overdue_session(case, *, current=True):
    request = make_request(id=case.request_id)
    db = AsyncMock()
    db.scalars.return_value = [case]
    db.scalar.side_effect = [None, request]
    hint = SimpleNamespace(request_id=case.request_id, id=case.id)

    async def advance(statement):
        if not current:
            return SimpleNamespace(scalar_one_or_none=lambda: None)
        values = statement.compile().params
        # The returning ORM row is refreshed by PostgreSQL in the integration tests.
        for key in ("details", "deadline", "state", "escalated_at"):
            if key in values:
                setattr(case, key, values[key])
        return SimpleNamespace(scalar_one_or_none=lambda: case)

    async def execute(statement):
        if statement.is_select:
            return [hint] if case.state == SlaCaseState.OPEN else []
        return await advance(statement)

    db.execute.side_effect = execute
    return db


class ProcessOverdueTest(IsolatedAsyncioTestCase):
    async def test_repeats_notice_within_limit(self):
        case = make_case()
        db = overdue_session(case)

        outcome = await clarification.process_overdue(
            db, now=T0, wait_seconds=WAIT_SECONDS, max_notices=2
        )
        self.assertEqual(outcome["repeated"], [case])
        self.assertEqual(outcome["escalated"], [])
        self.assertEqual(case.deadline, T0 + timedelta(seconds=WAIT_SECONDS))
        self.assertEqual(case.details["notice_count"], 2)

    async def test_escalates_to_operator_after_limit(self):
        case = make_case()
        case.details["notice_count"] = 2
        db = overdue_session(case)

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
        # Защитный UPDATE может не затронуть ни одной строки.
        case = make_case()
        db = overdue_session(case, current=False)

        outcome = await clarification.process_overdue(
            db, now=T0, wait_seconds=WAIT_SECONDS, max_notices=2
        )
        self.assertEqual(outcome["repeated"], [])
        self.assertEqual(outcome["escalated"], [])

    async def test_second_pass_does_not_duplicate_escalation(self):
        case = make_case()
        case.details["notice_count"] = 2
        db = overdue_session(case)

        first = await clarification.process_overdue(
            db, now=T0, wait_seconds=WAIT_SECONDS, max_notices=2
        )
        second = await clarification.process_overdue(
            db, now=T0, wait_seconds=WAIT_SECONDS, max_notices=2
        )
        self.assertEqual(first["escalated"], [case])
        self.assertEqual(second["repeated"], [])
        self.assertEqual(second["escalated"], [])
