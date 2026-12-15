"""Сквозные интеграционные тесты модуля 5 (MS5.4).

Сценарии демо MVP на изолированной PostgreSQL (та же роль и база
`lat_processing_test`, что в тестах модулей 1 и 2):

* заявка -> подбор (МС2) -> accept -> контроль исполнения (МС5)
  -> POST /complete -> факт заказа и пересчёт рейтинга (МС3);
* отказ исполнителя -> переход к следующему кандидату;
* исчерпание кандидатов / отсутствие подходящих / тайм-аут окна
  -> эскалация SlaCase в МС5;
* тайм-аут попытки -> автоматический переход к следующему кандидату.

Запуск:
    LAT_PROCESSING_TEST_DATABASE_URL=postgresql+asyncpg://lat_processing_test@localhost/lat_processing_test

МС3 ранжирует кандидатов через штатный МС4 с локальным провайдером mock.
Уведомления и эскалации обрабатывает Module5ClientImpl модуля 5.
"""

import uuid
from datetime import timedelta
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

import test_request_parse as parse_fixtures
import test_request_processing as fixtures
from _isolated_settings import isolated_settings
from nlp_config import NLPSettings


with isolated_settings():
    import database
    from config import Settings
    from main import app
    from models.assignment import Assignment, AssignmentAttempt, AssignmentStatus, AttemptStatus
    from models.contractor import Contractor, ContractorOrder, ContractorRating
    from models.request import ServiceRequest
    from models.sla_case import SlaCase, SlaCaseState, SlaStage, SlaViolationReason
    from services.assignment_service import AssignmentService
    from services.module5_client import Module5ClientImpl


    SELECTION_SETTINGS = Settings(
        _env_file=None,
        SELECTION_RANKING_PROVIDER="module3",
        SELECTION_NOTIFICATION_PROVIDER="module5",
        SELECTION_ATTEMPT_TIMEOUT_SECONDS=60,
        SELECTION_WINDOW_TIMEOUT_SECONDS=240,
    )


@skipUnless(fixtures.DATABASE_URL, "Set LAT_PROCESSING_TEST_DATABASE_URL for isolated PostgreSQL tests")
class Module5IntegrationPostgresTest(fixtures.RequestProcessingPostgresFixture):
    """Сквозной контур: МС1 (заявка) -> МС2 (подбор) -> МС5 (SLA) -> МС3 (рейтинг)."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        # Сценарии чувствительны к посторонним исполнителям в выборке:
        # перед каждым тестом очищаем затрагиваемые таблицы (протокол
        # проекта разрешает интеграционным тестам очищать тестовые таблицы).
        async with self.engine.begin() as db:
            await db.execute(text("""
                TRUNCATE customers, service_requests, request_status_history,
                         contractors, contractor_ratings, contractor_orders,
                         recommendations, assignments, assignment_attempts, sla_cases
                CASCADE
            """))
        self.enterContext(patch("routers.requests.settings", NLPSettings(_env_file=None, NLP_PROVIDER="mock")))
        self.client = await self.enterAsyncContext(AsyncClient(
            transport=ASGITransport(app=app), base_url="http://synthetic",
        ))
        self.service = AssignmentService(
            self.sessions,
            module5_client=Module5ClientImpl(),
            app_settings=SELECTION_SETTINGS,
        )

    # --- Хелперы ---

    async def add_contractor(self, contractor_id, *, lat=55.1005, lon=37.2005, city="Москва",
                             is_available=True, active_requests_count=0):
        async with self.sessions.begin() as db:
            db.add(Contractor(
                id=contractor_id,
                name=f"Исполнитель {contractor_id}",
                is_active=True,
                is_available=is_available,
                latitude=lat,
                longitude=lon,
                empty_profile=dict(height_m=2.6, width_m=2.2, length_m=6.0, weight_t=3.0),
                loaded_profile=dict(height_m=3.2, width_m=2.2, length_m=6.0, weight_t=4.5),
                service_types=["towing"],
                service_area=[city],
                vehicle_types=["эвакуатор"],
                avg_response_minutes=10,
                active_requests_count=active_requests_count,
                max_concurrent_requests=2,
            ))

    async def post(self, path, **kwargs):
        # HTTP endpoints use the database module. Direct assignment and ranking
        # calls exercise the injected factory with the global factory restored.
        with patch.object(database, "async_session", self.sessions):
            return await self.client.post(path, **kwargs)

    async def ready_request(self, **payload):
        """Создаёт заявку через API модуля 1 и доводит её до статуса parsed."""
        payload = {"destination_lat": 55.12, "destination_lon": 37.23, **payload}
        response = await self.post("/api/v1/requests", json={"source_channel": "api", **parse_fixtures.ready_fields(**payload)})
        self.assertEqual(response.status_code, 201)
        request_id = uuid.UUID(response.json()["id"])
        parsed = await self.post(f"/api/v1/requests/{request_id}/parse")
        self.assertEqual(parsed.status_code, 200)
        self.assertEqual(parsed.json()["status"], "parsed")
        return request_id

    async def attempts_of(self, assignment_id):
        async with self.sessions() as db:
            return list((await db.scalars(
                select(AssignmentAttempt).where(AssignmentAttempt.assignment_id == assignment_id)
                .order_by(AssignmentAttempt.attempt_order)
            )).all())

    async def sla_cases_of(self, request_id):
        async with self.sessions() as db:
            return list((await db.scalars(
                select(SlaCase).where(SlaCase.request_id == request_id)
            )).all())

    async def assignment_row(self, assignment_id):
        async with self.sessions() as db:
            return await db.get(Assignment, assignment_id)

    async def move_attempt_clock(self, assignment_id, *, attempt_shift=None, window_shift=None):
        """Переносит дедлайны попытки/окна в прошлое относительно часов БД."""
        now = await self.db_time()
        async with self.sessions.begin() as db:
            assignment = await db.get(Assignment, assignment_id, with_for_update=True)
            if window_shift is not None:
                assignment.window_expires_at = now - window_shift
            if attempt_shift is not None:
                offered = (await db.scalars(select(AssignmentAttempt).where(
                    AssignmentAttempt.assignment_id == assignment_id,
                    AssignmentAttempt.status == AttemptStatus.OFFERED,
                ))).all()
                for attempt in offered:
                    attempt.expires_at = now - attempt_shift

    # --- Сценарий 1: успешный путь до пересчёта рейтинга ---

    async def test_dispatch_accept_complete_recalculates_rating(self):
        contractor_id = str(uuid.uuid4())
        await self.add_contractor(contractor_id)
        request_id = await self.ready_request(location_lat=55.1, location_lon=37.2)

        assignment = await self.service.start_assignment(request_id)
        self.assertEqual(assignment.status, AssignmentStatus.SEARCHING)
        attempts = await self.attempts_of(assignment.id)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0].status, AttemptStatus.OFFERED)
        self.assertEqual(attempts[0].contractor_id, contractor_id)

        accepted = await self.service.accept_attempt(assignment.id, attempts[0].id)
        self.assertEqual(accepted.status, AssignmentStatus.ASSIGNED)
        self.assertEqual(accepted.assigned_contractor_id, contractor_id)

        # МС5 открыл контроль исполнения: дедлайн = назначение + ETA из МС3
        cases = await self.sla_cases_of(request_id)
        execution = [case for case in cases if case.stage == SlaStage.EXECUTION]
        self.assertEqual(len(execution), 1)
        self.assertEqual(execution[0].state, SlaCaseState.OPEN)
        self.assertGreater(execution[0].deadline, accepted.window_started_at)

        # Исполнитель завершает заявку -> контроль закрыт, рейтинг пересчитан
        response = await self.post(f"/api/v1/requests/{request_id}/complete")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["contractor_id"], contractor_id)
        self.assertTrue(body["deadline_met"])
        self.assertTrue(body["rating_is_neutral"])  # одного заказа мало для оценки

        async with self.sessions() as db:
            order = await db.scalar(select(ContractorOrder).where(
                ContractorOrder.contractor_id == contractor_id,
                ContractorOrder.order_id == str(request_id),
            ))
            self.assertIsNotNone(order)
            self.assertTrue(order.deadline_met)
            self.assertTrue(order.successful)
            rating = await db.get(ContractorRating, contractor_id)
            self.assertIsNotNone(rating)
            self.assertTrue(rating.is_neutral)

        cases = await self.sla_cases_of(request_id)
        execution = [case for case in cases if case.stage == SlaStage.EXECUTION]
        self.assertEqual(execution[0].state, SlaCaseState.RESOLVED)
        self.assertIsNotNone(execution[0].closed_at)

        # Повторное завершение отклонено: дубль рейтинга невозможен
        repeated = await self.post(f"/api/v1/requests/{request_id}/complete")
        self.assertEqual(repeated.status_code, 409)

    # --- Сценарий 2: отказ -> следующий кандидат -> подтверждение ---

    async def test_reject_advances_to_next_candidate_who_accepts(self):
        near = str(uuid.uuid4())
        far = str(uuid.uuid4())
        await self.add_contractor(near, lat=55.1005, lon=37.2005)
        await self.add_contractor(far, lat=55.4, lon=37.5)
        request_id = await self.ready_request(location_lat=55.1, location_lon=37.2)

        assignment = await self.service.start_assignment(request_id)
        first, = await self.attempts_of(assignment.id)
        self.assertEqual(first.contractor_id, near)

        await self.service.reject_attempt(assignment.id, first.id, reason="занят другим заказом")
        second, = [a for a in await self.attempts_of(assignment.id) if a.status == AttemptStatus.OFFERED]
        self.assertEqual(second.contractor_id, far)
        self.assertEqual(second.attempt_order, 2)

        rejected = [a for a in await self.attempts_of(assignment.id) if a.attempt_order == 1][0]
        self.assertEqual(rejected.status, AttemptStatus.REJECTED)
        self.assertEqual(rejected.reason, "занят другим заказом")

        accepted = await self.service.accept_attempt(assignment.id, second.id)
        self.assertEqual(accepted.status, AssignmentStatus.ASSIGNED)
        self.assertEqual(accepted.assigned_contractor_id, far)

        response = await self.post(f"/api/v1/requests/{request_id}/complete")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["contractor_id"], far)

    # --- Сценарий 3: исчерпание кандидатов -> эскалация в МС5 ---

    async def test_rejection_of_last_candidate_escalates_to_module5(self):
        contractor_id = str(uuid.uuid4())
        await self.add_contractor(contractor_id)
        request_id = await self.ready_request(location_lat=55.1, location_lon=37.2)

        assignment = await self.service.start_assignment(request_id)
        first, = await self.attempts_of(assignment.id)
        await self.service.reject_attempt(assignment.id, first.id)

        row = await self.assignment_row(assignment.id)
        self.assertEqual(row.status, AssignmentStatus.ESCALATED)
        self.assertEqual(row.escalation_reason, "all_candidates_exhausted")

        cases = await self.sla_cases_of(request_id)
        escalated = [case for case in cases if case.state == SlaCaseState.ESCALATED]
        self.assertEqual(len(escalated), 1)
        self.assertEqual(escalated[0].stage, SlaStage.ASSIGNMENT)
        self.assertEqual(escalated[0].violation_reason, SlaViolationReason.CANDIDATES_EXHAUSTED)
        self.assertEqual(escalated[0].details["source_reason"], "all_candidates_exhausted")

        fields, history = await self.snapshot(request_id)
        self.assertEqual(fields["status"], fixtures.RequestStatus.ESCALATED)
        self.assertEqual(history[-1][3], "assignment_all_candidates_exhausted")

    # --- Сценарий 4: нет подходящих исполнителей -> немедленная эскалация ---

    async def test_no_eligible_contractors_escalates_without_ranking(self):
        contractor_id = str(uuid.uuid4())
        await self.add_contractor(contractor_id, city="Санкт-Петербург")
        request_id = await self.ready_request(city="Москва", location_lat=55.1, location_lon=37.2)

        assignment = await self.service.start_assignment(request_id)
        self.assertEqual(assignment.status, AssignmentStatus.ESCALATED)
        self.assertEqual(assignment.escalation_reason, "no_candidates")
        self.assertEqual(assignment.current_attempt_order, 0)

        cases = await self.sla_cases_of(request_id)
        escalated = [case for case in cases if case.state == SlaCaseState.ESCALATED]
        self.assertEqual(len(escalated), 1)
        self.assertEqual(escalated[0].violation_reason, SlaViolationReason.NO_ELIGIBLE_CONTRACTORS)
        self.assertEqual(escalated[0].details["source_reason"], "no_candidates")
        self.assertIn("rejected_counts", escalated[0].details)

    # --- Сценарий 5: тайм-аут попытки -> автоматический переход к следующему ---

    async def test_attempt_timeout_advances_to_next_candidate(self):
        near = str(uuid.uuid4())
        far = str(uuid.uuid4())
        await self.add_contractor(near, lat=55.1005, lon=37.2005)
        await self.add_contractor(far, lat=55.4, lon=37.5)
        request_id = await self.ready_request(location_lat=55.1, location_lon=37.2)

        assignment = await self.service.start_assignment(request_id)
        await self.move_attempt_clock(assignment.id, attempt_shift=timedelta(seconds=1))
        processed = await self.service.process_expired_attempts()
        self.assertEqual(processed, [assignment.id])

        attempts = await self.attempts_of(assignment.id)
        self.assertEqual([(a.attempt_order, a.status.value, a.contractor_id) for a in attempts], [
            (1, "timeout", near),
            (2, "offered", far),
        ])
        self.assertEqual(attempts[0].reason, "attempt_timeout")
        row = await self.assignment_row(assignment.id)
        self.assertEqual(row.status, AssignmentStatus.SEARCHING)

    # --- Сценарий 6: истечение общего окна -> эскалация с фиксацией причины ---

    async def test_window_timeout_escalates_to_module5(self):
        contractor_id = str(uuid.uuid4())
        await self.add_contractor(contractor_id)
        request_id = await self.ready_request(location_lat=55.1, location_lon=37.2)

        assignment = await self.service.start_assignment(request_id)
        await self.move_attempt_clock(assignment.id, attempt_shift=timedelta(seconds=1),
                                      window_shift=timedelta(seconds=1))
        await self.service.process_expired_attempts()

        row = await self.assignment_row(assignment.id)
        self.assertEqual(row.status, AssignmentStatus.ESCALATED)
        self.assertEqual(row.escalation_reason, "window_timeout")

        attempts = await self.attempts_of(assignment.id)
        self.assertEqual(attempts[0].status, AttemptStatus.TIMEOUT)
        self.assertEqual(attempts[0].reason, "window_timeout")

        cases = await self.sla_cases_of(request_id)
        escalated = [case for case in cases if case.state == SlaCaseState.ESCALATED]
        self.assertEqual(len(escalated), 1)
        self.assertEqual(escalated[0].violation_reason, SlaViolationReason.SLA_WINDOW_EXPIRED)
        self.assertEqual(escalated[0].details["source_reason"], "window_timeout")
