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

import asyncio
import os
import uuid
from datetime import timedelta
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, patch

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

import test_request_parse as parse_fixtures
import test_request_processing as fixtures
from _isolated_settings import isolated_settings
from nlp_config import NLPSettings


with isolated_settings():
    import database
    import main
    import seed_contractors
    from config import Settings
    from main import app
    from models.assignment import Assignment, AssignmentAttempt, AssignmentStatus, AttemptStatus
    from models.contractor import Contractor, ContractorOrder, ContractorRating
    from models.request import ServiceRequest
    from models.sla_case import SlaCase, SlaCaseState, SlaStage, SlaViolationReason
    from schemas.routing import RoutePlan, RouteStatus
    from services.routing import RoutingService
    from services.mock_ranking import MockRankingClient
    from services.assignment_service import AssignmentService
    from services import contractor_binding, module5_client, sla, telegram_notify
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

    async def test_late_completion_after_violation_releases_slot_once(self):
        await self.check_late_completion(operator_closed=False)

    async def test_late_completion_after_operator_closed_escalation(self):
        await self.check_late_completion(operator_closed=True)

    async def check_late_completion(self, *, operator_closed):
        cid = str(uuid.uuid4())
        await self.add_contractor(cid)
        rid = await self.ready_request(location_lat=55.1, location_lon=37.2)
        assignment = await self.service.start_assignment(rid)
        await self.service.accept_attempt(assignment.id, assignment.attempts[0].id)
        async with self.sessions.begin() as db:
            case = await db.scalar(select(SlaCase).where(SlaCase.request_id == rid))
            now = await self.db_time()
            case.deadline = now - timedelta(seconds=1)
            await db.flush()
            await sla.mark_overdue_violations(db, now)
        self.assertEqual((await self.sla_cases_of(rid))[0].state, SlaCaseState.VIOLATED)
        if operator_closed:
            response = await self.post(f"/api/v1/escalations/{case.id}/resolve")
            self.assertEqual(response.status_code, 200)
            operator_closed_at = (await self.sla_cases_of(rid))[0].closed_at
        url = f"/api/v1/requests/{rid}/complete"
        with patch.object(database, "async_session", self.sessions):
            replies = await asyncio.gather(self.client.post(url), self.client.post(url))
        self.assertEqual(sorted(r.status_code for r in replies), [200, 409])
        self.assertFalse(next(r for r in replies if r.is_success).json()["deadline_met"])
        closed, = await self.sla_cases_of(rid)
        self.assertEqual(closed.violation_reason, SlaViolationReason.EXECUTION_OVERDUE)
        if operator_closed:
            self.assertEqual(closed.state, SlaCaseState.CLOSED)
            self.assertEqual(closed.closed_at, operator_closed_at)
        else:
            self.assertEqual(closed.state, SlaCaseState.RESOLVED)
        async with self.sessions() as db:
            self.assertEqual((await db.get(Contractor, cid)).active_requests_count, 0)
            self.assertEqual(len((await db.scalars(select(ContractorOrder))).all()), 1)

    async def test_parallel_accepts_only_consume_one_slot(self):
        cid = str(uuid.uuid4())
        await self.add_contractor(cid)
        rid = await self.ready_request(location_lat=55.1, location_lon=37.2)
        assignment = await self.service.start_assignment(rid)
        self.assertIsNotNone(assignment.recommendation_id)
        url = f"/api/v1/assignments/{assignment.id}/attempts/{assignment.attempts[0].id}/accept"
        with patch.object(database, "async_session", self.sessions):
            replies = await asyncio.gather(self.client.post(url), self.client.post(url))
        self.assertEqual(sorted(r.status_code for r in replies), [200, 409])
        async with self.sessions() as db:
            self.assertEqual((await db.get(Contractor, cid)).active_requests_count, 1)
        self.assertEqual(len(await self.sla_cases_of(rid)), 1)

    async def test_lifespan_restart_picks_up_expired_offer_without_manual_poll(self):
        for lat in (55.1005, 55.4):
            await self.add_contractor(str(uuid.uuid4()), lat=lat)
        rid = await self.ready_request(location_lat=55.1, location_lon=37.2)
        config = SELECTION_SETTINGS.model_copy(update={
            "DISPATCH_TIMEOUT_POLL_INTERVAL_SECONDS": 0.05,
            "DISPATCH_RECOVERY_ENABLED": False,
            "SLA_OVERDUE_CHECK_ENABLED": False,
            "CLARIFICATION_CHECK_ENABLED": False,
        })
        with (
            patch.object(main, "settings", config),
            patch.object(database, "async_session", self.sessions),
            patch.object(main.redis_client, "connect_redis", new_callable=AsyncMock),
            patch.object(main.redis_client, "disconnect_redis", new_callable=AsyncMock),
            patch.object(main, "engine", new=AsyncMock()),
        ):
            async with main.lifespan(app):
                assignment = await self.service.start_assignment(rid)
            await self.move_attempt_clock(assignment.id, attempt_shift=timedelta(seconds=1))
            async with main.lifespan(app):
                async with asyncio.timeout(5):
                    while len(await self.attempts_of(assignment.id)) == 1:
                        await asyncio.sleep(0.05)
            attempts = await self.attempts_of(assignment.id)
            self.assertEqual([a.status for a in attempts], [AttemptStatus.TIMEOUT, AttemptStatus.OFFERED])

    async def test_restart_parallel_watchers_and_late_accept(self):
        for lat in (55.1005, 55.4):
            await self.add_contractor(str(uuid.uuid4()), lat=lat)
        rid = await self.ready_request(location_lat=55.1, location_lon=37.2)
        assignment = await self.service.start_assignment(rid)
        first = assignment.attempts[0]
        await self.move_attempt_clock(assignment.id, attempt_shift=timedelta(seconds=1))
        workers = [AssignmentService(self.sessions, app_settings=SELECTION_SETTINGS) for _ in range(2)]
        async with self.sessions.begin() as db:
            await db.get(Assignment, assignment.id, with_for_update=True)
            async with asyncio.timeout(3):
                self.assertEqual(await workers[0].process_expired_attempts(), [])
        runs = await asyncio.gather(*(w.process_expired_attempts() for w in workers))
        self.assertEqual(runs[0] + runs[1], [assignment.id])
        self.assertEqual(await workers[0].process_expired_attempts(), [])
        late = await self.post(f"/api/v1/assignments/{assignment.id}/attempts/{first.id}/accept")
        self.assertEqual(late.status_code, 409)
        one, two = await self.attempts_of(assignment.id)
        self.assertEqual((one.status, two.status), (AttemptStatus.TIMEOUT, AttemptStatus.OFFERED))
        self.assertNotEqual(one.contractor_id, two.contractor_id)
        self.assertLessEqual(two.expires_at, assignment.window_expires_at)
        self.assertIsNotNone(one.late_response_at)
        await self.move_attempt_clock(assignment.id, attempt_shift=timedelta(seconds=1))
        await asyncio.gather(*(w.process_expired_attempts() for w in workers))
        case, = await self.sla_cases_of(rid)
        self.assertEqual(case.violation_reason, SlaViolationReason.CANDIDATES_EXHAUSTED)

    async def test_no_route_is_distinct_from_no_eligible_contractors(self):
        await self.add_contractor(str(uuid.uuid4()))
        rid = await self.ready_request(location_lat=55.1, location_lon=37.2)
        with patch.object(RoutingService, "plan_for_dispatch", return_value=RoutePlan(
            status=RouteStatus.NO_ROUTE, provider="mock", reason="no_route",
        )):
            assignment = await self.service.start_assignment(rid)
        self.assertEqual(assignment.escalation_reason, "no_route")
        case, = await self.sla_cases_of(rid)
        self.assertEqual(case.violation_reason, SlaViolationReason.NO_ROUTE)

    async def test_hard_filters_before_ten_nearest_and_ranking(self):
        valid = [str(uuid.uuid4()) for _ in range(12)]
        for idx in reversed(range(len(valid))):
            await self.add_contractor(valid[idx], lat=55.11 + idx / 100)
        await self.add_contractor("busy", active_requests_count=2)
        await self.add_contractor("wrong-city", city="Казань")
        await self.add_contractor("passenger-only")
        await self.add_contractor("no-dollies")
        async with self.sessions.begin() as db:
            for c in await db.scalars(select(Contractor)):
                if c.id != "passenger-only":
                    c.service_types = ["towing", "lcv_box_towing"]
                c.vehicle_types = ["сдвижная платформа", "манипулятор"]
                if c.id != "no-dollies":
                    c.vehicle_types = [*c.vehicle_types, "подкатные тележки"]
        rid = await self.ready_request(
            location_lat=55.1, location_lon=37.2, vehicle_category="light_commercial",
            equipment_requirements=["wheel_dollies"],
            execution_conditions={"wheels_locked": True, "access_restricted": False},
        )
        ranking = MockRankingClient()
        notifications = AsyncMock()
        service = AssignmentService(self.sessions, ranking_client=ranking, module5_client=notifications)
        with patch.object(ranking, "rank_candidates", wraps=ranking.rank_candidates) as rank:
            await service.start_assignment(rid)
        rank.assert_awaited_once()
        self.assertEqual([c.contractor_id for c in rank.await_args.args[0].candidates], valid[:10])
        notifications.send_offer.assert_awaited_once()

    async def test_contractor_bot_http_flow(self):
        contractor_id = str(uuid.uuid4())
        await self.add_contractor(contractor_id)
        async with self.sessions.begin() as db:
            contractor = await db.get(Contractor, contractor_id)
            contractor.contact_phone = "+7 (812) 901-11-01"

        base = "/api/v1/contractors"
        chat = {"telegram_chat_id": 321}
        self.enterContext(patch.object(database, "async_session", self.sessions))

        async def active():
            response = await self.client.get(f"{base}/me/active", params=chat)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        for _ in range(2):
            bound = await self.client.post(f"{base}/bind", json={**chat, "phone": "78129011101"})
            self.assertEqual(bound.status_code, 200, bound.text)
        other = await self.client.post(f"{base}/bind", json={
            "telegram_chat_id": 999, "contractor_id": contractor_id,
        })
        self.assertEqual(other.status_code, 409)
        for available in (False, True):
            shift = await self.client.post(f"{base}/availability", json={**chat, "is_available": available})
            self.assertEqual(shift.status_code, 200)
            self.assertEqual((await active())["is_available"], available)

        request_id = await self.ready_request(location_lat=55.1, location_lon=37.2)
        assignment = await self.service.start_assignment(request_id)
        offer, = (await active())["offers"]
        self.assertEqual(offer["assignment_id"], str(assignment.id))
        self.assertEqual(offer["request_id"], str(request_id))
        self.assertTrue(offer["location_address"])
        url = f"/api/v1/assignments/{assignment.id}/attempts/{offer['attempt_id']}/accept"
        accepted = await self.client.post(url)
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.assertEqual((await self.client.post(url)).status_code, 409)
        state = await active()
        self.assertFalse(state["offers"])
        job, = state["active_assignments"]
        self.assertEqual(job["request_id"], str(request_id))
        self.assertEqual(job["destination_address"], offer["destination_address"])
        completed = await self.client.post(f"/api/v1/requests/{request_id}/complete")
        self.assertEqual(completed.status_code, 200, completed.text)
        self.assertFalse((await active())["active_assignments"])

    async def test_startup_assigns_env_chat_to_whole_catalog(self):
        with patch.object(seed_contractors, "async_session", self.sessions):
            await seed_contractors.seed_contractors()
            async with self.sessions.begin() as db:
                row = await db.scalar(select(Contractor).where(Contractor.is_available.is_(True)))
                row.is_available = False
                row.active_requests_count = row.max_concurrent_requests
                rating = await db.get(ContractorRating, row.id)
                rating.score = 45
            await seed_contractors.seed_contractors()
            async with self.sessions() as db:
                loaded = await db.get(Contractor, row.id)
                self.assertFalse(loaded.is_available)
                self.assertEqual(loaded.active_requests_count, loaded.max_concurrent_requests)
                self.assertEqual((await db.get(ContractorRating, row.id)).score, 45)
        with patch.dict(os.environ, {"TELEGRAM_CONTRACTOR_CHAT_ID": "5020000001"}):
            config = Settings(
                _env_file=None, DATABASE_URL=SELECTION_SETTINGS.DATABASE_URL,
                DISPATCH_RECOVERY_ENABLED=False, SLA_OVERDUE_CHECK_ENABLED=False,
                CLARIFICATION_CHECK_ENABLED=False,
            )
        with (
            patch.object(main, "settings", config),
            patch.object(database, "async_session", self.sessions),
            patch.object(main.redis_client, "connect_redis", new_callable=AsyncMock),
            patch.object(main.redis_client, "disconnect_redis", new_callable=AsyncMock),
            patch.object(main, "engine", new=AsyncMock()),
        ):
            async with main.lifespan(app):
                async with self.sessions() as db:
                    ids = (await db.scalars(select(Contractor.telegram_chat_id))).all()
                self.assertGreater(len(ids), 1)
                self.assertEqual(set(ids), {5020000001})
                response = await self.client.get("/api/v1/contractors/me/active", params={
                    "telegram_chat_id": 5020000001,
                })
                self.assertEqual(response.json()["contractor_count"], len(ids))

    async def test_same_chat_receives_two_distinct_contractors_in_order(self):
        first, second = str(uuid.uuid4()), str(uuid.uuid4())
        await self.add_contractor(first)
        await self.add_contractor(second, lat=55.4, lon=37.5)
        self.enterContext(patch.object(database, "async_session", self.sessions))
        base = "/api/v1/contractors"
        chat = {"telegram_chat_id": 321}
        bound = await self.client.post(f"{base}/bind", json={"telegram_chat_id": 456, "contractor_id": first})
        self.assertEqual(bound.status_code, 200)

        async def sync(chat_id):
            async with self.sessions.begin() as db:
                await contractor_binding.sync_delivery_chats(db, chat_id)

        async def active():
            response = await self.client.get(f"{base}/me/active", params=chat)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        await sync(321)
        await sync(321)
        self.assertEqual((await active())["contractor_count"], 2)
        for enabled in (False, True):
            result = await self.client.post(f"{base}/availability", json={**chat, "is_available": enabled})
            self.assertEqual(result.json()["available_count"], 2 if enabled else 0)

        request_id = await self.ready_request(location_lat=55.1, location_lon=37.2)
        self.enterContext(patch.object(module5_client, "settings", Settings(
            _env_file=None, DATABASE_URL=SELECTION_SETTINGS.DATABASE_URL, TELEGRAM_CONTRACTOR_BOT_TOKEN="test-token",
        )))
        send = self.enterContext(patch.object(telegram_notify, "schedule_offer"))
        assignment = await self.service.start_assignment(request_id)
        for index, (candidate, action) in enumerate(((first, "reject"), (second, "accept")), 1):
            self.assertEqual(send.call_count, index)
            self.assertEqual(send.call_args.args[1], 321)
            offer, = (await active())["offers"]
            self.assertEqual(offer["contractor_id"], candidate)
            self.assertEqual(offer["attempt_id"], str(send.call_args.args[2].attempt_id))
            response = await self.client.post(
                f"/api/v1/assignments/{assignment.id}/attempts/{offer['attempt_id']}/{action}"
            )
            self.assertEqual(response.status_code, 200, response.text)
        job, = (await active())["active_assignments"]
        self.assertEqual(job["contractor_id"], second)
        self.assertEqual((await self.client.post(f"/api/v1/requests/{request_id}/complete")).status_code, 200)
        await sync(999)
        self.assertEqual((await self.client.get(f"{base}/me/active", params=chat)).status_code, 404)
        await sync(None)
        async with self.sessions() as db:
            self.assertEqual((await db.get(Contractor, first)).telegram_chat_id, 456)
            self.assertIsNone((await db.get(Contractor, second)).telegram_chat_id)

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
