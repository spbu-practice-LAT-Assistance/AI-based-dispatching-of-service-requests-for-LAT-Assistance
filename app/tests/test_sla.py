import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy.dialects import postgresql

from _isolated_settings import isolated_settings

with isolated_settings():
    from models.sla_case import SlaCase, SlaCaseState, SlaStage, SlaViolationReason
    from services.sla import (
        close_control,
        complete_execution,
        deadline_met,
        fetch_case,
        fetch_case_queue,
        fetch_overdue_cases,
        is_overdue,
        mark_overdue_violations,
        register_escalation,
        resolve_case,
        start_control,
    )

T0 = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
DEADLINE = T0 + timedelta(seconds=240)


def make_case(**overrides):
    values = {
        "id": uuid.uuid4(),
        "request_id": uuid.uuid4(),
        "stage": SlaStage.ASSIGNMENT,
        "state": SlaCaseState.OPEN,
        "deadline": DEADLINE,
    }
    return SlaCase(**{**values, **overrides})


def db_with_cases(*cases):
    """Заглушка сессии: db.scalars(...) возвращает первый случай из списка."""
    result = SimpleNamespace(first=lambda: cases[0] if cases else None)
    db = AsyncMock()
    db.add = MagicMock()
    db.scalars.return_value = result
    return db


class OverdueBoundaryTest(TestCase):
    def test_not_overdue_before_deadline(self):
        case = make_case(deadline=T0 + timedelta(seconds=60))
        self.assertFalse(is_overdue(case, T0 + timedelta(seconds=59)))

    def test_not_overdue_exactly_at_deadline(self):
        # Дедлайн включителен для завершения: completed_at == deadline
        # ещё соблюдает срок, поэтому нарушение — только строго после.
        case = make_case(deadline=T0 + timedelta(seconds=60))
        self.assertFalse(is_overdue(case, T0 + timedelta(seconds=60)))

    def test_overdue_after_deadline(self):
        case = make_case(deadline=T0 + timedelta(seconds=60))
        self.assertTrue(is_overdue(case, T0 + timedelta(seconds=61)))

    def test_control_recovers_after_restart_from_persisted_deadline(self):
        # «Перезапуск»: новый процесс видит только сохранённый в БД дедлайн
        # и текущее время; в памяти ничего не остаётся.
        case = make_case(deadline=T0 + timedelta(seconds=60))
        self.assertTrue(is_overdue(case, T0 + timedelta(minutes=10)))
        self.assertEqual(case.state, SlaCaseState.OPEN)


class StartControlTest(IsolatedAsyncioTestCase):
    async def test_opens_case_with_deadline_from_module2(self):
        db = db_with_cases()
        request_id = uuid.uuid4()
        case = await start_control(db, request_id, SlaStage.ASSIGNMENT, DEADLINE)
        db.add.assert_called_once_with(case)
        self.assertEqual(case.request_id, request_id)
        self.assertEqual(case.stage, SlaStage.ASSIGNMENT)
        self.assertEqual(case.state, SlaCaseState.OPEN)
        self.assertEqual(case.deadline, DEADLINE)

    async def test_repeat_start_returns_existing_case(self):
        existing = make_case()
        db = db_with_cases(existing)
        case = await start_control(db, existing.request_id, SlaStage.ASSIGNMENT, DEADLINE)
        self.assertIs(case, existing)
        db.add.assert_not_called()


class CloseControlTest(IsolatedAsyncioTestCase):
    async def test_closes_open_case(self):
        case = make_case()
        db = db_with_cases(case)
        closed = await close_control(db, case.request_id, T0)
        self.assertIs(closed, case)
        self.assertEqual(case.state, SlaCaseState.RESOLVED)
        self.assertEqual(case.closed_at, T0)

    async def test_closing_without_open_case_raises(self):
        db = db_with_cases()
        with self.assertRaises(LookupError):
            await close_control(db, uuid.uuid4(), T0)


class RegisterEscalationTest(IsolatedAsyncioTestCase):
    async def test_registers_case_for_every_contract_reason(self):
        for reason in SlaViolationReason:
            db = db_with_cases()
            case = await register_escalation(
                db, uuid.uuid4(), SlaStage.ASSIGNMENT, DEADLINE, reason,
                details={"source": "module2"}, now=T0,
            )
            self.assertEqual(case.state, SlaCaseState.ESCALATED)
            self.assertEqual(case.violation_reason, reason)
            self.assertEqual(case.details, {"source": "module2"})
            self.assertEqual(case.escalated_at, T0)
            db.add.assert_called_once_with(case)

    async def test_repeat_registration_returns_existing_case(self):
        existing = make_case(
            state=SlaCaseState.ESCALATED,
            violation_reason=SlaViolationReason.CANDIDATES_EXHAUSTED,
            escalated_at=T0,
        )
        db = db_with_cases(existing)
        case = await register_escalation(
            db, existing.request_id, SlaStage.ASSIGNMENT, DEADLINE,
            SlaViolationReason.CANDIDATES_EXHAUSTED, details=None, now=T0,
        )
        self.assertIs(case, existing)
        db.add.assert_not_called()


class FetchOverdueTest(IsolatedAsyncioTestCase):
    async def test_returns_selected_cases(self):
        overdue = make_case(deadline=T0 - timedelta(seconds=1))
        db = AsyncMock()
        # Заглушка подменяет выборку: фильтр по state и deadline
        # проверяется интеграционным тестом на PostgreSQL.
        db.scalars.return_value = [overdue]

        cases = await fetch_overdue_cases(db, T0)
        self.assertEqual(cases, [overdue])


class MarkOverdueViolationsTest(IsolatedAsyncioTestCase):
    async def test_marks_open_overdue_case_once(self):
        case = make_case(deadline=T0 - timedelta(seconds=1))
        db = AsyncMock()
        db.scalars.return_value = [case]
        db.execute.return_value = SimpleNamespace(scalar_one_or_none=lambda: case)

        violated = await mark_overdue_violations(db, T0)
        self.assertEqual(violated, [case])
        self.assertEqual(case.violation_reason, SlaViolationReason.EXECUTION_OVERDUE)
        db.execute.assert_awaited_once()

    async def test_race_with_complete_skips_case(self):
        # /complete успел первым: условный UPDATE не тронул ни одной строки.
        case = make_case(deadline=T0 - timedelta(seconds=1))
        db = AsyncMock()
        db.scalars.return_value = [case]
        db.execute.return_value = SimpleNamespace(scalar_one_or_none=lambda: None)

        violated = await mark_overdue_violations(db, T0)
        self.assertEqual(violated, [])

    async def test_no_overdue_cases_nothing_marked(self):
        db = AsyncMock()
        db.scalars.return_value = []

        violated = await mark_overdue_violations(db, T0)
        self.assertEqual(violated, [])
        db.execute.assert_not_awaited()

    async def test_second_pass_does_not_duplicate_violation(self):
        # После фиксации случай перестаёт быть OPEN: повторный проход
        # не находит его в выборке и не дублирует нарушение.
        case = make_case(deadline=T0 - timedelta(seconds=1))
        db = AsyncMock()
        db.scalars.side_effect = [[case], []]
        db.execute.return_value = SimpleNamespace(scalar_one_or_none=lambda: case)

        first = await mark_overdue_violations(db, T0)
        second = await mark_overdue_violations(db, T0)
        self.assertEqual(first, [case])
        self.assertEqual(second, [])

    async def test_skips_clarification_wait_cases(self):
        # Ожидание ответа заказчика обрабатывает services.clarification:
        # общая фиксация просрочки исключает такие случаи условием
        # violation_reason IS NULL в выборке (проверяется интеграционным
        # тестом на PostgreSQL). Заглушка возвращает пустую выборку.
        db = AsyncMock()
        db.scalars.return_value = []

        violated = await mark_overdue_violations(db, T0)
        self.assertEqual(violated, [])
        db.execute.assert_not_awaited()


class CompleteExecutionTest(IsolatedAsyncioTestCase):
    async def test_closes_open_execution_case(self):
        assignment_id = uuid.uuid4()
        case = make_case(stage=SlaStage.EXECUTION, details={"assignment_id": str(assignment_id)},
                         state=SlaCaseState.RESOLVED, closed_at=T0)
        db = AsyncMock()
        db.scalars.return_value = SimpleNamespace(all=lambda: [case.id])
        db.execute.return_value = SimpleNamespace(scalar_one_or_none=lambda: case)
        closed = await complete_execution(db, case.request_id, assignment_id, T0)
        self.assertIs(closed, case)
        self.assertEqual(case.state, SlaCaseState.RESOLVED)
        self.assertEqual(case.closed_at, T0)
        update = db.execute.await_args.args[0]
        sql = str(update.compile(dialect=postgresql.dialect()))
        self.assertIn("WHERE sla_cases.id", sql)
        self.assertIn("sla_cases.state =", sql.split("WHERE")[1])
        self.assertIn("sla_cases.details ->>", sql)
        self.assertEqual(db.execute.await_count, 1)

    async def test_completion_without_open_case_raises(self):
        for ids in ([], [uuid.uuid4()]):
            with self.subTest(ids=ids):
                db = AsyncMock()
                db.scalars.return_value = SimpleNamespace(all=lambda: ids)
                db.execute.return_value = SimpleNamespace(scalar_one_or_none=lambda: None)
                with self.assertRaises(LookupError):
                    await complete_execution(db, uuid.uuid4(), uuid.uuid4(), T0)
                self.assertEqual(db.execute.await_count, len(ids))


class DeadlineMetTest(TestCase):
    def test_met_when_completed_at_deadline(self):
        case = make_case(deadline=T0 + timedelta(minutes=25), stage=SlaStage.EXECUTION)
        self.assertTrue(deadline_met(case, T0 + timedelta(minutes=25)))

    def test_met_when_completed_before_deadline(self):
        case = make_case(deadline=T0 + timedelta(minutes=25), stage=SlaStage.EXECUTION)
        self.assertTrue(deadline_met(case, T0 + timedelta(minutes=20)))

    def test_not_met_when_completed_after_deadline(self):
        case = make_case(deadline=T0 + timedelta(minutes=25), stage=SlaStage.EXECUTION)
        self.assertFalse(deadline_met(case, T0 + timedelta(minutes=26)))


class OperatorQueueTest(IsolatedAsyncioTestCase):
    async def test_queue_returns_cases_ordered_by_deadline(self):
        cases = [make_case(), make_case()]
        db = AsyncMock()
        # Заглушка подменяет выборку: фильтр по состояниям
        # проверяется интеграционным тестом на PostgreSQL.
        db.scalars.return_value = cases

        queued = await fetch_case_queue(db, states=[SlaCaseState.ESCALATED])
        self.assertEqual(queued, cases)

    async def test_fetch_case_returns_found_case(self):
        case = make_case()
        db = AsyncMock()
        result = SimpleNamespace(first=lambda: case)
        db.scalars.return_value = result

        found = await fetch_case(db, case.id)
        self.assertIs(found, case)

    async def test_resolve_closes_active_case_once(self):
        case = make_case(state=SlaCaseState.ESCALATED)
        db = AsyncMock()
        db.scalar.return_value = None
        db.execute.return_value = SimpleNamespace(scalar_one_or_none=lambda: case)

        resolved = await resolve_case(db, case.id, now=T0)
        self.assertIs(resolved, case)
        self.assertEqual(case.state, SlaCaseState.CLOSED)
        self.assertEqual(case.closed_at, T0)

    async def test_resolve_already_closed_returns_none(self):
        db = AsyncMock()
        db.scalar.return_value = None
        db.execute.return_value = SimpleNamespace(scalar_one_or_none=lambda: None)

        self.assertIsNone(await resolve_case(db, uuid.uuid4(), now=T0))
