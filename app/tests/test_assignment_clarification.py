import asyncio
import uuid
from datetime import timedelta
from unittest import TestCase, skipUnless
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import delete, select

import test_request_parse as parse
import test_request_processing as fixtures
from test_telegram_bridge import settings_with_token
from _isolated_settings import isolated_settings

with isolated_settings():
    from models.request import ServiceRequest
    from models.assignment import Assignment, Recommendation
    from models.dispatch_operation import DispatchOperation
    from models.sla_case import SlaCase, SlaCaseState
    from nlp_config import NLPSettings
    from schemas.assignment import OperatorAnswer, OperatorClarificationRequest
    from services.assignment_service import AssignmentService
    from services.candidate_filter import select_candidates
    from services import module5_client, telegram_notify


API = "/api/v1/requests"
PICKUP = {"location_lat": 55.1, "location_lon": 37.2}
DESTINATION = {"destination_lat": 55.2, "destination_lon": 37.3}
POINTS = PICKUP | DESTINATION


class ClarificationContractTest(TestCase):
    def test_only_editable_fields_and_bounded_comments(self):
        for overrides in (
            {"fields": []}, {"fields": ["status"]}, {"fields": ["expected_revision"]},
            {"fields": ["execution_conditions.unknown"]}, {"comment": " "},
            {"comment": "x" * 501}, {"comment": "x\x00y"}, {"expected_revision": 0},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(ValidationError):
                OperatorClarificationRequest.model_validate(
                    {"fields": ["vehicle_model"], "expected_revision": 1, **overrides}
                )

    def test_telegram_includes_fields_and_comment(self):
        text = telegram_notify.format_operator_message(
            case_id="1", request_id="2", stage="assignment", reason="needs_clarification",
            missing_fields=["vehicle_model", "execution_conditions.details"],
            comment="Уточните тип платформы",
        )
        self.assertIn("vehicle_model, execution_conditions.details", text)
        self.assertIn("Уточните тип платформы", text)


@skipUnless(fixtures.DATABASE_URL, "Requires isolated PostgreSQL")
class AssignmentClarificationTest(fixtures.RequestProcessingPostgresFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.enterContext(patch.object(fixtures.database, "async_session", self.sessions))
        self.enterContext(patch("routers.requests.settings", NLPSettings(_env_file=None, NLP_PROVIDER="mock")))
        self.push = self.enterContext(patch.object(
            module5_client, "push_operator_case", wraps=module5_client.push_operator_case,
        ))
        self.enterContext(patch.object(module5_client, "settings", settings_with_token()))
        self.schedule = self.enterContext(patch.object(telegram_notify, "schedule_operator_messages"))
        self.client = await self.enterAsyncContext(AsyncClient(
            transport=ASGITransport(app=fixtures.app), base_url="http://synthetic",
        ))

    async def create_card(self, **fields):
        response = await self.client.post(API, json=parse.ready_fields(**fields))
        self.assertEqual(response.status_code, 201, response.text)
        request_id = uuid.UUID(response.json()["id"])
        self.addAsyncCleanup(self.remove_card, request_id)
        response = await self.client.post(f"{API}/{request_id}/parse")
        self.assertEqual(response.status_code, 200, response.text)
        return request_id

    async def remove_card(self, request_id):
        async with self.sessions.begin() as db:
            for model in (Assignment, Recommendation, SlaCase, fixtures.RequestStatusHistory):
                await db.execute(delete(model).where(model.request_id == request_id))
            await db.execute(delete(ServiceRequest).where(ServiceRequest.id == request_id))

    async def cases(self, request_id):
        async with self.sessions() as db:
            return list(await db.scalars(select(SlaCase).where(SlaCase.request_id == request_id)))

    async def test_full_answer_dispatches_all_combinations_without_editing_input(self):
        for points in ({}, PICKUP, DESTINATION):
            with self.subTest(points=points):
                request_id = await self.create_card(**points)
                url = f"{API}/{request_id}"
                with patch("services.assignment_service.select_candidates") as select_candidates:
                    response = await self.client.post(f"{url}/assign")
                    self.assertEqual(response.status_code, 202, response.text)
                    select_candidates.assert_not_awaited()
                missing = {key: value for key, value in POINTS.items() if key not in points}
                self.assertEqual(response.json()["missing_fields"], list(missing))
                case, = await self.cases(request_id)
                self.assertEqual(case.state, SlaCaseState.ESCALATED)
                self.assertIn(f"/answer {case.id}", self.schedule.call_args.args[2])
                async with self.sessions() as db:
                    for model in (DispatchOperation, Assignment, Recommendation):
                        self.assertIsNone(await db.scalar(select(model).where(model.request_id == request_id)))
                with patch("services.assignment_service.select_candidates", wraps=select_candidates) as select_mock:
                    result = await self.client.post(f"/api/v1/escalations/{case.id}/answer", json={"values": missing})
                    self.assertEqual(result.status_code, 200, result.text)
                    snapshot = select_mock.await_args.args[1]
                    self.assertEqual(snapshot.city, parse.ready_fields()["city"])
                    self.assertEqual({key: getattr(snapshot, key) for key in POINTS}, POINTS)
                async with self.sessions() as db:
                    request = await db.get(ServiceRequest, request_id)
                    self.assertEqual((request.revision, request.validated_revision), (1, 1))
                    self.assertEqual({key: getattr(request, key) for key in POINTS}, {k: points.get(k) for k in POINTS})
                    self.assertEqual((await db.get(SlaCase, case.id)).state, SlaCaseState.RESOLVED)
                    from services.assignment_clarification import operator_snapshot
                    self.assertEqual(await operator_snapshot(db, request), snapshot)

    async def test_incomplete_or_extra_answer_or_resolve_cannot_bypass(self):
        request_id = await self.create_card(**PICKUP)
        result = await self.client.post(f"{API}/{request_id}/assign")
        url = "/api/v1/escalations/" + result.json()["case_id"]
        self.assertEqual((await self.client.post(url + "/resolve")).status_code, 409)
        for values in ({}, {"destination_lat": 0}, DESTINATION | {"city": "Москва"},
                       DESTINATION | {"destination_lat": 91}, DESTINATION | {"destination_lon": None}):
            response = await self.client.post(url + "/answer", json={"values": values})
            self.assertEqual(response.status_code, 422, response.text)
        case, = await self.cases(request_id)
        self.assertEqual(case.state, SlaCaseState.ESCALATED)
        self.assertNotIn("answers", case.details)
        async with self.sessions() as db:
            self.assertIsNone(await db.scalar(select(DispatchOperation).where(DispatchOperation.request_id == request_id)))

    async def test_two_simultaneous_requests_and_answers(self):
        request_id = await self.create_card()
        url = f"{API}/{request_id}/assign"
        results = await asyncio.gather(self.client.post(url), self.client.post(url))
        self.assertEqual([r.status_code for r in results], [202, 202])
        self.assertEqual(results[0].json(), results[1].json())
        self.schedule.assert_called_once()
        case, = await self.cases(request_id)
        url = f"/api/v1/escalations/{case.id}/answer"
        answers = await asyncio.gather(*(self.client.post(url, json={"values": POINTS}) for _ in range(2)))
        self.assertEqual(sorted(r.status_code for r in answers), [200, 409])

    async def test_generic_answer_is_mandatory_even_with_full_geometry(self):
        request_id = await self.create_card(**POINTS)
        url = f"/api/v1/assignments/requests/{request_id}/clarification"
        payload = {"expected_revision": 1, "fields": ["vehicle_model", "execution_conditions.wheels_locked"],
                   "comment": "Проверьте модель и колёса"}
        response = await self.client.post(url, json=payload)
        self.assertEqual(response.status_code, 202, response.text)
        self.assertIn(payload["comment"], self.schedule.call_args.args[2])
        bypass = await self.client.post(f"{API}/{request_id}/assign")
        self.assertEqual(bypass.status_code, 202)
        self.assertEqual(bypass.json()["case_id"], response.json()["case_id"])
        path = "/api/v1/escalations/" + response.json()["case_id"] + "/answer"
        for model in ("  ", None, "Polo"):
            values = {"vehicle_model": model, "execution_conditions.wheels_locked": False}
            with patch("services.assignment_service.select_candidates", wraps=select_candidates) as select_mock:
                result = await self.client.post(path, json={"values": values})
            self.assertEqual(result.status_code, 200 if model == "Polo" else 422, result.text)
        self.assertEqual(select_mock.await_args.args[1].operator_fields, values)

    async def test_recovery_after_answer_commit_uses_saved_fields(self):
        request_id = await self.create_card()
        await self.client.post(f"{API}/{request_id}/assign")
        case, = await self.cases(request_id)
        service = AssignmentService(self.sessions)
        with patch.object(service, "_run_owned_dispatch", side_effect=ConnectionError):
            with self.assertRaises(ConnectionError):
                await service.submit_operator_answer(case.id, OperatorAnswer(values=POINTS))
        async with self.sessions.begin() as db:
            op = await db.scalar(select(DispatchOperation).where(DispatchOperation.request_id == request_id))
            op.lease_expires_at = await self.db_time() - timedelta(milliseconds=1)
        with patch("services.assignment_service.select_candidates", wraps=select_candidates) as select_mock:
            await AssignmentService(self.sessions).recover_dispatch(request_id, 1)
        snapshot = select_mock.await_args.args[1]
        self.assertEqual({key: getattr(snapshot, key) for key in POINTS}, POINTS)
        self.assertIsNotNone(await service.get_latest_assignment_for_request(request_id))

    async def test_stale_case_rejected(self):
        request_id = await self.create_card()
        result = await self.client.post(f"{API}/{request_id}/assign")
        await self.adjust_attempt(request_id, revision=2, validated_revision=None)
        response = await self.client.post(
            "/api/v1/escalations/" + result.json()["case_id"] + "/answer", json={"values": POINTS},
        )
        self.assertEqual(response.status_code, 409)
        queue = (await self.client.get("/api/v1/escalations")).json()["cases"]
        self.assertNotIn(result.json()["case_id"], [item["id"] for item in queue])

    async def test_telegram_failure_preserves_case(self):
        self.push.side_effect = RuntimeError("offline")
        request_id = await self.create_card()
        response = await self.client.post(f"{API}/{request_id}/assign")
        self.assertEqual(response.status_code, 202)
        self.assertEqual(len(await self.cases(request_id)), 1)
