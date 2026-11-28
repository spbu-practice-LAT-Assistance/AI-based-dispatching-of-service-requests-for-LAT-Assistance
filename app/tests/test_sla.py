import os
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

with patch.dict(os.environ, {"DATABASE_URL": "postgresql+asyncpg://synthetic@localhost/synthetic"}, clear=True):
    from models.sla_case import SlaCase, SlaCaseState, SlaStage, SlaViolationReason
    from services.sla import (
        deadline_for,
        escalate,
        fetch_overdue_cases,
        is_overdue,
        open_case,
        resolve,
        violate,
    )

T0 = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)

SETTINGS = SimpleNamespace(SLA_RESPONSE_TIMEOUT_SECONDS=60, SLA_ASSIGNMENT_WINDOW_SECONDS=240)


def make_case(**overrides):
    values = {
        "id": uuid.uuid4(),
        "request_id": uuid.uuid4(),
        "stage": SlaStage.RESPONSE,
        "state": SlaCaseState.OPEN,
        "deadline": T0 + timedelta(seconds=60),
    }
    return SlaCase(**{**values, **overrides})


class DeadlineComputationTest(TestCase):
    def test_response_stage_uses_response_timeout(self):
        deadline = deadline_for(SlaStage.RESPONSE, T0, SETTINGS)
        self.assertEqual(deadline, T0 + timedelta(seconds=60))

    def test_assignment_stage_uses_assignment_window(self):
        deadline = deadline_for(SlaStage.ASSIGNMENT, T0, SETTINGS)
        self.assertEqual(deadline, T0 + timedelta(seconds=240))


class OverdueBoundaryTest(TestCase):
    def test_not_overdue_before_deadline(self):
        case = make_case(deadline=T0 + timedelta(seconds=60))
        self.assertFalse(is_overdue(case, T0 + timedelta(seconds=59)))

    def test_overdue_exactly_at_deadline(self):
        case = make_case(deadline=T0 + timedelta(seconds=60))
        self.assertTrue(is_overdue(case, T0 + timedelta(seconds=60)))

    def test_overdue_after_deadline(self):
        case = make_case(deadline=T0 + timedelta(seconds=60))
        self.assertTrue(is_overdue(case, T0 + timedelta(seconds=61)))

    def test_control_recovers_after_restart_from_persisted_deadline(self):
        # «Перезапуск»: новый процесс видит только сохранённый в БД дедлайн
        # и текущее время; в памяти ничего не остаётся.
        case = make_case(deadline=T0 + timedelta(seconds=60))
        self.assertTrue(is_overdue(case, T0 + timedelta(minutes=10)))
        self.assertEqual(case.state, SlaCaseState.OPEN)


class StateTransitionTest(TestCase):
    def test_violate_marks_case_with_reason(self):
        case = make_case()
        violate(case, SlaViolationReason.RESPONSE_TIMEOUT)
        self.assertEqual(case.state, SlaCaseState.VIOLATED)
        self.assertEqual(case.violation_reason, SlaViolationReason.RESPONSE_TIMEOUT)

    def test_escalate_requires_prior_violation_with_reason(self):
        case = make_case()
        with self.assertRaises(ValueError):
            escalate(case, T0)
        violate(case, SlaViolationReason.NO_CANDIDATES)
        escalate(case, T0)
        self.assertEqual(case.state, SlaCaseState.ESCALATED)
        self.assertEqual(case.escalated_at, T0)

    def test_escalate_without_reason_is_rejected(self):
        case = make_case(state=SlaCaseState.VIOLATED, violation_reason=None)
        with self.assertRaises(ValueError):
            escalate(case, T0)

    def test_resolve_closes_open_case_without_violation(self):
        case = make_case()
        resolve(case, T0)
        self.assertEqual(case.state, SlaCaseState.RESOLVED)
        self.assertEqual(case.closed_at, T0)

    def test_closed_case_cannot_violate_or_resolve_again(self):
        case = make_case(state=SlaCaseState.RESOLVED, closed_at=T0)
        with self.assertRaises(ValueError):
            violate(case, SlaViolationReason.RESPONSE_TIMEOUT)
        with self.assertRaises(ValueError):
            resolve(case, T0)

    def test_every_reason_from_plan_is_accepted(self):
        for reason in SlaViolationReason:
            case = make_case()
            violate(case, reason)
            self.assertEqual(case.violation_reason, reason)


class OpenCaseServiceTest(IsolatedAsyncioTestCase):
    async def test_open_case_persists_deadline_in_database(self):
        db = AsyncMock()
        case = await open_case(db, uuid.uuid4(), SlaStage.RESPONSE, T0, SETTINGS)
        db.add.assert_called_once_with(case)
        self.assertEqual(case.state, SlaCaseState.OPEN)
        self.assertEqual(case.deadline, T0 + timedelta(seconds=60))

    async def test_fetch_overdue_returns_selected_cases(self):
        overdue = make_case(deadline=T0 - timedelta(seconds=1))
        db = AsyncMock()
        # Заглушка подменяет выборку: фильтр по state и deadline
        # проверяется интеграционным тестом на PostgreSQL.
        db.scalars.return_value = [overdue]

        cases = await fetch_overdue_cases(db, T0)
        self.assertEqual(cases, [overdue])
