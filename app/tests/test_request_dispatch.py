import asyncio
import uuid
from dataclasses import asdict
from datetime import datetime, timezone
from unittest import TestCase, skipUnless
from unittest.mock import AsyncMock, patch

import httpx
from sqlalchemy import delete, select

import test_request_parse as parse_fixtures
import test_request_processing as fixtures
from _isolated_settings import SYNTHETIC_DATABASE_URL
from config import Settings
from models.assignment import Assignment, AssignmentAttempt, AssignmentStatus, AttemptStatus, Recommendation
from models.contractor import Contractor
from nlp_config import NLPSettings
from routers.assignments import get_assignment_service
from schemas.routing import RoutePoint, RouteStatus, TowTruck, TruckProfile
from services.assignment_service import AssignmentService
from services.mock_module5 import MockModule5Client
from services.mock_ranking import MockRankingClient
from services.nlp import NLPTimeout
from services.request_dispatch import (
    DispatchCode, DispatchError, DispatchSnapshot, RequestDispatchService, check_dispatch_readiness,
)
from services.request_validation import validate_request_readiness
from services.routing import create_routing_service


API = "/api/v1/requests"
Status = fixtures.RequestStatus
ROUTE_GEOMETRY = dict(location_lat=55.1, location_lon=37.2, destination_lat=55.2, destination_lon=37.3)


def checked_card(**overrides):
    values = parse_fixtures.ready_fields(service_type="towing")
    source_fields = set(values) - {"execution_conditions", "source_channel"}
    source_fields.update({"execution_conditions.wheels_locked", "execution_conditions.access_restricted"})
    sources = {path: {"source": "structured", "revision": 1, "input_path": path} for path in source_fields}
    return fixtures.ServiceRequest(**{
        **values, "id": uuid.uuid4(), "revision": 1, "validated_revision": 1, "status": Status.PARSED,
        "parsed_data": parse_fixtures.stored(ready=True), "missing_fields": [], "conflicts": [],
        "field_sources": sources, **overrides,
    })


def conflict(path="city", *, blocking=True, resolution=None):
    return {
        "field": path, "blocking": blocking, "resolution": resolution,
        "selected_value": "Учебное значение", "alternative_value": "Альтернатива",
        "selected_source": "structured", "alternative_source": "nlp",
    }


class DispatchReadinessTest(TestCase):
    def assert_rejected(self, request, code=DispatchCode.NOT_READY):
        with self.assertRaises(DispatchError) as raised:
            check_dispatch_readiness(request)
        self.assertEqual(raised.exception.code, code)
        self.assertEqual(str(raised.exception), code.value)

    def test_checked_towing_with_only_nonblocking_conflict_passes(self):
        check_dispatch_readiness(checked_card())
        check_dispatch_readiness(checked_card(conflicts=[conflict("issue_description", blocking=False)]))

    def test_every_other_status_is_denied_and_handed_off_statuses_are_distinguished(self):
        for status in Status:
            if status == Status.PARSED:
                continue
            with self.subTest(status=status):
                expected = DispatchCode.ALREADY_STARTED if status in {
                    Status.DISPATCHING, Status.ASSIGNED, Status.IN_PROGRESS, Status.COMPLETED, Status.ESCALATED,
                } else DispatchCode.NOT_READY
                self.assert_rejected(checked_card(status=status), expected)
        self.assert_rejected(checked_card(assigned_contractor_id=uuid.uuid4()), DispatchCode.ALREADY_STARTED)

    def test_revision_and_explicit_empty_success_metadata_are_required(self):
        for overrides in (
            {"validated_revision": None}, {"validated_revision": 2}, {"revision": 0, "validated_revision": 0},
            {"missing_fields": None}, {"missing_fields": ["city"]}, {"conflicts": None},
            {"processing_error": {}}, {"service_type": "jump_start"}, {"attempt_id": uuid.uuid4()},
            {"attempt_started_at": datetime(2025, 1, 1, tzinfo=timezone.utc)},
            {"attempt_expires_at": datetime(2025, 1, 1, tzinfo=timezone.utc)},
        ):
            with self.subTest(overrides=overrides):
                self.assert_rejected(checked_card(**overrides))

    def test_ready_wrapper_is_required_for_the_current_revision(self):
        for parsed_data in (
            None, {"city": "Учебноград"}, parse_fixtures.result().model_dump(mode="json"),
            {"storage_version": 1, "nlp_result": None}, {**parse_fixtures.stored(ready=True), "storage_version": 2},
            parse_fixtures.stored(revision=2, ready=True), parse_fixtures.stored(),
            {**parse_fixtures.stored(ready=True), "readiness": {"checked_revision": 1, "ready": True,
                "blocking_reasons": [{"code": "rejected_nlp_fact", "paths": ["vehicle_model"]}]}},
        ):
            with self.subTest(parsed_data=parsed_data):
                self.assert_rejected(checked_card(parsed_data=parsed_data))

    def test_saved_conflict_flags_and_schema_are_checked(self):
        for value in (
            conflict(), conflict(resolution="operator_confirmed"), conflict(blocking=False),
            {"field": "issue_type", "blocking": False}, {**conflict("issue_type"), "blocking": 0},
            {**conflict("issue_type", blocking=False), "selected_source": "invalid"},
        ):
            with self.subTest(conflict=value):
                self.assert_rejected(checked_card(conflicts=[value]))

    def test_current_fields_and_source_metadatas_are_rechecked(self):
        for overrides in (
            {"city": None}, {"destination_address": "Москва"}, {"vehicle_category": " "},
            {"execution_conditions": {"wheels_locked": True, "access_restricted": False}, "equipment_requirements": []},
            {"field_sources": None}, {"field_sources": {"city": ["synthetic-private-metadata"]}},
        ):
            with self.subTest(fields=tuple(overrides)):
                self.assert_rejected(checked_card(**overrides))
        request = checked_card()
        for city_source in ({"source": "legacy_unknown"}, {"source": "structured", "revision": 2},
                            {"source": "structured", "revision": 1, "cleared": True}):
            request.field_sources["city"] = city_source
            self.assert_rejected(request)
        request = checked_card()
        request.field_sources["service_type"]["original_value"] = "Прежняя неизвестная услуга"
        self.assert_rejected(request)

    def test_nlp_provenance_must_belong_to_the_stored_fact(self):
        nlp = parse_fixtures.result(fields={"city": "Москва"}, evidence={"city": "Москва"})
        request = checked_card(parsed_data=parse_fixtures.stored(nlp, ready=True))
        request.field_sources["city"] = {"source": "nlp", "revision": 1, "evidence_path": "city"}
        check_dispatch_readiness(request)
        request.city = "Казань"
        self.assert_rejected(request)
        request.city = "Москва"
        request.field_sources["city"]["evidence_path"] = "vehicle_category"
        self.assert_rejected(request)
        request.field_sources["city"]["evidence_path"] = "city"
        request.parsed_data = parse_fixtures.stored(ready=True)
        self.assert_rejected(request)


@skipUnless(fixtures.DATABASE_URL, "Set LAT_PROCESSING_TEST_DATABASE_URL for isolated PostgreSQL tests")
class RequestDispatchPostgresTest(fixtures.RequestProcessingPostgresFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.enterContext(patch.object(fixtures.database, "async_session", self.sessions))
        self.enterContext(patch("routers.requests.settings", NLPSettings(_env_file=None, NLP_PROVIDER="mock")))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=fixtures.app), base_url="http://synthetic",
        ))
        self.dispatch = RequestDispatchService(self.sessions)

    async def create_card(self, **payload):
        response = await self.client.post(API, json={"source_channel": "api", **payload})
        self.assertEqual(response.status_code, 201)
        return uuid.UUID(response.json()["id"])

    async def parse(self, request_id):
        return await self.client.post(f"{API}/{request_id}/parse")

    async def ready(self, **payload):
        request_id = await self.create_card(**parse_fixtures.ready_fields(**(ROUTE_GEOMETRY | payload)))
        parsed = await self.parse(request_id)
        self.assertEqual(parsed.status_code, 200)
        self.assertEqual(parsed.json()["status"], "parsed")
        return request_id

    async def assert_claim_denied(self, request_id, code=DispatchCode.NOT_READY):
        with self.assertRaises(DispatchError) as raised:
            await self.dispatch.claim_dispatch(request_id)
        self.assertEqual(raised.exception.code, code)
        self.assertEqual(str(raised.exception), code.value)

    async def race(self, first, second, *, transition_module):
        locked, release = asyncio.Event(), asyncio.Event()

        async def pause_transition(*args, **kwargs):
            locked.set()
            await release.wait()
            return await fixtures.record_status_transition(*args, **kwargs)

        with patch(f"{transition_module}.record_status_transition", new=pause_transition):
            async with asyncio.timeout(10), asyncio.TaskGroup() as group:
                winner = group.create_task(first())
                try:
                    await locked.wait()
                    loser = group.create_task(second())
                    await self.wait_for_row_waiters(1)
                finally:
                    release.set()
        return winner.result(), loser.result()

    async def test_readiness_is_computed_on_the_values_actually_written_to_orm(self):
        request_id = await self.create_request(
            raw_text=None, service_type="towing", city="  Учебноград  ",
            field_sources={"city": {"source": "legacy_unknown"}},
        )
        observed = []

        def inspect_values(merged, *, revision):
            observed.append(merged.values["city"])
            return validate_request_readiness(merged, revision=revision)

        with patch("services.request_processing.validate_request_readiness", side_effect=inspect_values):
            response = await self.client.post(f"{API}/{request_id}/parse")
        self.assertEqual(response.status_code, 200)
        fields, _ = await self.snapshot(request_id)
        self.assertEqual(observed, [fields["city"]])

    async def test_empty_patch_is_rejected_after_dispatch_and_during_parsing(self):
        for status in (fixtures.RequestStatus.DISPATCHING, fixtures.RequestStatus.PARSING):
            with self.subTest(status=status):
                request_id = await self.create_request(status)
                before = await self.snapshot(request_id)
                response = await self.client.patch(f"{API}/{request_id}", json={})
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.json(), {"detail": "request_not_editable"})
                self.assertEqual(await self.snapshot(request_id), before)

    async def test_structured_handoff_returns_a_minimal_snapshot_after_commit(self):
        request_id = await self.ready(
            raw_text=parse_fixtures.SAFE_TEXT, client_name="Учебный контакт", vehicle_vin="synthetic-vin",
            location_lat=55.1, location_lon=37.2, destination_lat=55.2, destination_lon=37.3,
        )
        before, history = await self.snapshot(request_id)

        async def accept(snapshot):
            async with self.sessions.begin() as db:
                row = await db.get(fixtures.ServiceRequest, snapshot.id, with_for_update=True)
                self.assertEqual(row.status, Status.DISPATCHING)
                self.assertIsNone(row.assigned_contractor_id)

        receiver = AsyncMock(side_effect=accept)
        snapshot = await self.dispatch.claim_dispatch(request_id)
        await asyncio.wait_for(receiver(snapshot), 5)
        receiver.assert_awaited_once_with(snapshot)
        self.assertIsInstance(snapshot, DispatchSnapshot)
        self.assertEqual(asdict(snapshot), {
            "id": request_id, "revision": 1, "validated_revision": 1, "status": Status.DISPATCHING,
            "service_type": "towing", "city": "Москва", "location_address": "Учебный проезд, 7",
            "destination_address": "Учебный бокс Маяк", "vehicle_category": "passenger_car",
            "execution_conditions": {"wheels_locked": False, "access_restricted": False, "details": None},
            "equipment_requirements": (),
            "location_lat": 55.1, "location_lon": 37.2, "destination_lat": 55.2, "destination_lon": 37.3,
        })
        self.assertNotIn("evidence", repr(snapshot))
        fields, after_events = await self.snapshot(request_id)
        self.assertEqual(fields, {**before, "status": Status.DISPATCHING})
        self.assertEqual(after_events, history + [(4, Status.PARSED, Status.DISPATCHING, "dispatch_started", 1)])
        await self.assert_claim_denied(request_id, DispatchCode.ALREADY_STARTED)
        self.assertEqual(await self.snapshot(request_id), (fields, after_events))

    async def test_structured_card_without_text_can_be_admitted_without_constructing_nlp(self):
        with patch("services.request_extraction.create_nlp_adapter") as factory:
            request_id = await self.ready()
        factory.assert_not_called()
        saved, _ = await self.snapshot(request_id)
        self.assertIsNone(saved["parsed_data"]["nlp_result"])
        self.assertEqual((await self.dispatch.claim_dispatch(request_id)).status, Status.DISPATCHING)

    async def test_routing_consumes_saved_dispatch_coordinates(self):
        request_id = await self.ready(
            location_lat=59.9635, location_lon=30.4165, destination_lat=59.9472, destination_lon=30.4338,
        )
        snapshot = await self.dispatch.claim_dispatch(request_id)
        before = await self.snapshot(request_id)
        empty = TruckProfile(height_m=2.6, width_m=2.2, length_m=6.5, weight_t=3.2)
        loaded = TruckProfile(height_m=3.2, width_m=2.2, length_m=6.5, weight_t=4.7)
        truck = TowTruck(
            position=RoutePoint(latitude=59.9732, longitude=30.4023), empty_profile=empty, loaded_profile=loaded,
        )
        async with create_routing_service("mock") as routing:
            plan = await routing.plan_for_dispatch(snapshot, truck)
        self.assertEqual(plan.status, RouteStatus.OK)
        self.assertEqual((plan.approach.profile, plan.tow.profile), (empty, loaded))
        self.assertGreater(plan.approach.duration_seconds, 0)
        self.assertGreater(plan.tow.distance_meters, plan.approach.distance_meters)
        self.assertEqual(await self.snapshot(request_id), before)

    async def test_public_assign_starts_one_assignment_for_the_checked_revision(self):
        contractor_id = f"CTR-{uuid.uuid4().hex}"
        city = f"Учебноград {uuid.uuid4().hex}"
        request_id = await self.create_card(**parse_fixtures.ready_fields(
            city=city,
            location_lat=55.1, location_lon=37.2,
            destination_lat=55.2, destination_lon=37.3,
        ))

        async def cleanup():
            async with self.sessions.begin() as db:
                # The assignment FK cascades to its attempts.
                await db.execute(delete(Assignment).where(Assignment.request_id == request_id))
                await db.execute(delete(Recommendation).where(Recommendation.request_id == request_id))
                await db.execute(delete(fixtures.RequestStatusHistory).where(
                    fixtures.RequestStatusHistory.request_id == request_id,
                ))
                await db.execute(delete(fixtures.ServiceRequest).where(fixtures.ServiceRequest.id == request_id))
                await db.execute(delete(Contractor).where(Contractor.id == contractor_id))

        self.addAsyncCleanup(cleanup)
        parsed = await self.parse(request_id)
        self.assertEqual(parsed.status_code, 200, parsed.text)
        self.assertEqual(parsed.json()["status"], "parsed")
        original, history = await self.snapshot(request_id)
        self.assertEqual((original["revision"], original["validated_revision"]), (1, 1))

        async with self.sessions.begin() as db:
            db.add(Contractor(
                id=contractor_id, name="Учебный эвакуатор", service_types=["towing"],
                service_area=[city], vehicle_types=["эвакуатор"], avg_response_minutes=10,
            ))

        service = AssignmentService(
            self.sessions,
            ranking_client=MockRankingClient(),
            module5_client=MockModule5Client(),
            app_settings=Settings(
                _env_file=None, DATABASE_URL=SYNTHETIC_DATABASE_URL, NLP_PROVIDER="mock",
                SELECTION_RANKING_PROVIDER="module3", SELECTION_NOTIFICATION_PROVIDER="module5",
            ),
        )
        self.enterContext(patch.dict(fixtures.app.dependency_overrides, {get_assignment_service: lambda: service}))

        async def dispatch_rows():
            async with self.sessions() as db:
                assignments = (await db.execute(
                    select(Assignment.__table__).where(Assignment.request_id == request_id)
                )).mappings().all()
                recommendations = (await db.execute(
                    select(Recommendation.__table__).where(Recommendation.request_id == request_id)
                )).mappings().all()
                attempts = (await db.execute(select(AssignmentAttempt.__table__).where(
                    AssignmentAttempt.assignment_id.in_(select(Assignment.id).where(Assignment.request_id == request_id)),
                ))).mappings().all()
                return assignments, recommendations, attempts

        response = await self.client.post(f"{API}/{request_id}/assign")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["status"], AssignmentStatus.SEARCHING.value)
        self.assertEqual((body["request_id"], body["request_revision"]), (str(request_id), 1))
        self.assertEqual(len(body["attempts"]), 1)
        self.assertEqual(body["attempts"][0]["status"], AttemptStatus.OFFERED.value)
        self.assertEqual(body["attempts"][0]["contractor_id"], contractor_id)
        self.assertEqual(body["attempts"][0]["assignment_id"], body["id"])
        self.assertEqual(body["recommendation"]["rules_version"], "mock-ranking-v1")
        self.assertEqual([c["contractor_id"] for c in body["recommendation"]["candidates"]], [contractor_id])

        persisted = await dispatch_rows()
        assignments, recommendations, attempts = persisted
        self.assertEqual(tuple(map(len, persisted)), (1, 1, 1))
        self.assertEqual(str(assignments[0]["id"]), body["id"])
        self.assertEqual(assignments[0]["recommendation_id"], recommendations[0]["id"])
        self.assertEqual((recommendations[0]["request_id"], recommendations[0]["request_revision"]), (request_id, 1))
        self.assertEqual(attempts[0]["assignment_id"], assignments[0]["id"])
        self.assertEqual(str(attempts[0]["id"]), body["attempts"][0]["id"])
        dispatched = await self.snapshot(request_id)
        self.assertEqual(dispatched, (
            {**original, "status": Status.DISPATCHING},
            history + [(len(history) + 1, Status.PARSED, Status.DISPATCHING, "dispatch_started", 1)],
        ))

        repeated = await self.client.post(f"{API}/{request_id}/assign")
        self.assertEqual(repeated.status_code, 409)
        self.assertEqual(repeated.json(), {"detail": "dispatch_already_started"})
        self.assertEqual(await dispatch_rows(), persisted)
        self.assertEqual(await self.snapshot(request_id), dispatched)
        absent = uuid.uuid4()
        missing = await self.client.post(f"{API}/{absent}/assign")
        self.assertEqual((missing.status_code, missing.json()), (404, {"detail": "request_not_found"}))
        await self.assert_claim_denied(absent, DispatchCode.NOT_FOUND)
        openapi = (await self.client.get("/openapi.json")).json()
        responses = openapi["paths"][f"{API}/{{request_id}}/assign"]["post"]["responses"]
        self.assertTrue({"200", "404", "409", "503"} <= responses.keys())

    async def test_clarification_patch_and_reparse_produce_a_new_eligible_revision(self):
        request_id = await self.create_card(raw_text="После ДТП нужен эвакуатор.")
        initial = await self.parse(request_id)
        self.assertEqual(initial.json()["status"], "needs_clarification")
        await self.assert_claim_denied(request_id)
        payload = parse_fixtures.ready_fields(**ROUTE_GEOMETRY)
        payload.pop("source_channel")
        patched = await self.client.patch(f"{API}/{request_id}", json={**payload, "expected_revision": 1})
        self.assertEqual(patched.status_code, 200)
        self.assertEqual(patched.json()["status"], "new")
        self.assertIsNone(patched.json()["blocking_reasons"])
        await self.assert_claim_denied(request_id)
        self.assertEqual((await self.parse(request_id)).json()["status"], "parsed")
        granted = await self.dispatch.claim_dispatch(request_id)
        self.assertEqual((granted.revision, granted.validated_revision), (2, 2))

    async def test_structured_nlp_conflict_never_grants_dispatch_rights(self):
        request_id = await self.create_card(**parse_fixtures.ready_fields(raw_text="Казань. Нужен эвакуатор."))
        parsed = (await self.parse(request_id)).json()
        self.assertEqual(parsed["status"], "needs_clarification")
        self.assertEqual(parsed["missing_fields"], [])
        self.assertEqual(parsed["blocking_reasons"], [{"code": "blocking_conflict", "paths": ["city"]}])
        before = await self.snapshot(request_id)
        await self.assert_claim_denied(request_id)
        self.assertEqual(await self.snapshot(request_id), before)

    async def test_rejected_nlp_model_is_still_blocking_without_conflicts_or_missing_fields(self):
        request_id = await self.create_card(**parse_fixtures.ready_fields(raw_text="Учебная модель X5", vehicle_brand="Toyota"))
        model = parse_fixtures.result(fields={"vehicle_model": "X5"}, evidence={"vehicle_model": "X5"})
        with patch("routers.requests.extract_request_nlp", new=AsyncMock(return_value=model)):
            parsed = (await self.parse(request_id)).json()
        self.assertEqual(parsed["blocking_reasons"], [{"code": "rejected_nlp_fact", "paths": ["vehicle_model"]}])
        fields, _ = await self.snapshot(request_id)
        self.assertEqual((fields["missing_fields"], fields["conflicts"]), ([], []))
        await self.assert_claim_denied(request_id)
        # An inconsistent status alone cannot turn the saved decision into readiness.
        await self.adjust_attempt(request_id, status=Status.PARSED)
        await self.assert_claim_denied(request_id)

    async def test_provider_failure_is_safe_then_a_retry_can_be_admitted(self):
        request_id = await self.create_card(**parse_fixtures.ready_fields(raw_text=parse_fixtures.SAFE_TEXT, **ROUTE_GEOMETRY))
        error = NLPTimeout()
        error.args = ("synthetic-private-error",)
        with patch("routers.requests.extract_request_nlp", new=AsyncMock(side_effect=error)):
            failure = await self.parse(request_id)
        self.assertEqual(failure.status_code, 503)
        self.assertEqual(failure.json(), {"detail": "provider_timeout"})
        saved, _ = await self.snapshot(request_id)
        self.assertEqual(saved["processing_error"], {"code": "provider_timeout", "stage": "extraction", "retryable": True})
        await self.assert_claim_denied(request_id)
        self.assertEqual((await self.parse(request_id)).json()["status"], "parsed")
        await self.dispatch.claim_dispatch(request_id)

    async def test_historical_results_are_readable_but_need_a_new_parse_before_handoff(self):
        for historical in ({"city": "Москва"}, parse_fixtures.result().model_dump(mode="json")):
            request_id = await self.create_card(**parse_fixtures.ready_fields(**ROUTE_GEOMETRY))
            await self.adjust_attempt(
                request_id, status=Status.PARSED, service_type="towing", validated_revision=1,
                missing_fields=[], conflicts=[], parsed_data=historical,
            )
            response = await self.client.get(f"{API}/{request_id}")
            self.assertEqual(response.status_code, 200)
            self.assertIsNone(response.json()["blocking_reasons"])
            await self.assert_claim_denied(request_id)
            self.assertEqual((await self.parse(request_id)).json()["status"], "parsed")
            await self.dispatch.claim_dispatch(request_id)

    async def test_unknown_and_unsupported_service_are_registered_but_cannot_dispatch(self):
        for service_type in ("Учебная неизвестная услуга", "jump_start"):
            with self.subTest(service_type=service_type):
                request_id = await self.create_card(service_type=service_type)
                parsed = (await self.parse(request_id)).json()
                self.assertEqual(parsed["status"], "needs_clarification")
                await self.assert_claim_denied(request_id)
                if parsed["service_type"] is None:
                    fields, _ = await self.snapshot(request_id)
                    self.assertEqual(fields["field_sources"]["service_type"]["original_value"], service_type)

    async def test_two_transactions_compete_for_one_dispatch_right(self):
        request_id = await self.ready()
        async with self.sessions.begin() as db:
            await db.get(fixtures.ServiceRequest, request_id, with_for_update=True)
            claims = [asyncio.create_task(self.dispatch.claim_dispatch(request_id)) for _ in range(2)]
            try:
                await self.wait_for_row_waiters(2)
            except BaseException:
                for task in claims:
                    task.cancel()
                await asyncio.gather(*claims, return_exceptions=True)
                raise
        results = await asyncio.wait_for(asyncio.gather(*claims, return_exceptions=True), 5)
        winners = [result for result in results if isinstance(result, DispatchSnapshot)]
        losers = [result for result in results if isinstance(result, DispatchError)]
        self.assertEqual(len(winners), 1)
        self.assertEqual([loser.code for loser in losers], [DispatchCode.ALREADY_STARTED])
        fields, history = await self.snapshot(request_id)
        self.assertEqual(fields["status"], Status.DISPATCHING)
        self.assertEqual([entry[3] for entry in history].count("dispatch_started"), 1)

    async def test_dispatch_and_content_patch_follow_both_lock_orders(self):
        for dispatch_first in (True, False):
            with self.subTest(dispatch_first=dispatch_first):
                request_id = await self.ready()
                url = f"{API}/{request_id}"

                async def edit():
                    return await self.client.patch(url, json={"expected_revision": 1, "city": "Учебноград"})

                if dispatch_first:
                    snapshot, response = await self.race(
                        lambda: self.dispatch.claim_dispatch(request_id), edit,
                        transition_module="services.request_dispatch",
                    )
                    self.assertEqual(snapshot.revision, 1)
                    self.assertEqual(response.status_code, 409)
                    self.assertEqual(response.json()["detail"], "request_not_editable")
                else:
                    response, _ = await self.race(
                        edit, lambda: self.assert_claim_denied(request_id), transition_module="routers.requests",
                    )
                    self.assertEqual(response.status_code, 200)
                fields, history = await self.snapshot(request_id)
                expected_status, revision, reason = (
                    (Status.DISPATCHING, 1, "dispatch_started") if dispatch_first else (Status.NEW, 2, "input_updated")
                )
                self.assertEqual((fields["status"], fields["revision"]), (expected_status, revision))
                self.assertEqual([entry[3] for entry in history[3:]], [reason])

    async def test_dispatch_and_cancel_follow_both_lock_orders(self):
        for dispatch_first in (True, False):
            with self.subTest(dispatch_first=dispatch_first):
                request_id = await self.ready()

                async def cancel():
                    return await self.client.delete(f"{API}/{request_id}")

                if dispatch_first:
                    _, response = await self.race(
                        lambda: self.dispatch.claim_dispatch(request_id), cancel,
                        transition_module="services.request_dispatch",
                    )
                    self.assertEqual(response.status_code, 409)
                    self.assertEqual(response.json()["detail"], "request_not_cancellable")
                else:
                    response, _ = await self.race(
                        cancel, lambda: self.assert_claim_denied(request_id), transition_module="routers.requests",
                    )
                    self.assertEqual(response.status_code, 200)
                    self.assertIsNone(response.json()["blocking_reasons"])
                fields, history = await self.snapshot(request_id)
                self.assertEqual(fields["status"], Status.DISPATCHING if dispatch_first else Status.CANCELLED)
                self.assertEqual([entry[3] for entry in history[3:]], [
                    "dispatch_started" if dispatch_first else "request_cancelled",
                ])

    async def test_dispatch_and_reparse_follow_both_lock_orders(self):
        request_id = await self.ready()
        _, response = await self.race(
            lambda: self.dispatch.claim_dispatch(request_id), lambda: self.parse(request_id),
            transition_module="services.request_dispatch",
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"], "request_not_parseable")

        request_id = await self.ready(raw_text=parse_fixtures.SAFE_TEXT)
        response, _ = await self.race(
            lambda: self.parse(request_id), lambda: self.assert_claim_denied(request_id),
            transition_module="services.request_processing",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "parsed")
        await self.dispatch.claim_dispatch(request_id)

    async def test_late_nlp_result_cannot_write_after_recovery_and_dispatch(self):
        for late_failure in (False, True):
            with self.subTest(late_failure=late_failure):
                request_id = await self.create_card(**parse_fixtures.ready_fields(raw_text=parse_fixtures.SAFE_TEXT, **ROUTE_GEOMETRY))
                waiting, release = asyncio.Event(), asyncio.Event()

                async def extract(raw_text, revision, settings):
                    if not waiting.is_set():
                        waiting.set()
                        await release.wait()
                        if late_failure:
                            raise NLPTimeout()
                    return parse_fixtures.result(revision=revision)

                with patch("routers.requests.extract_request_nlp", new=extract):
                    async with asyncio.timeout(10), asyncio.TaskGroup() as group:
                        old = group.create_task(self.parse(request_id))
                        try:
                            await waiting.wait()
                            await self.expire(request_id)
                            self.assertEqual((await self.parse(request_id)).json()["status"], "parsed")
                            await self.dispatch.claim_dispatch(request_id)
                            before = await self.snapshot(request_id)
                        finally:
                            release.set()
                self.assertEqual(old.result().status_code, 409)
                self.assertEqual(old.result().json()["detail"], "attempt_not_current")
                self.assertEqual(await self.snapshot(request_id), before)
                self.assertEqual([event[3] for event in before[1]], [
                    "request_created", "processing_started", "attempt_expired",
                    "processing_started", "validation_passed", "dispatch_started",
                ])

    async def test_failed_commit_leaves_status_and_history_intact(self):
        request_id = await self.ready()
        before = await self.snapshot(request_id)
        async with self.commit_failure(request_id, "dispatch_started"):
            await self.assert_claim_denied(request_id, DispatchCode.STORAGE_UNAVAILABLE)
        self.assertEqual(await self.snapshot(request_id), before)
        self.assertEqual((await self.dispatch.claim_dispatch(request_id)).status, Status.DISPATCHING)

    async def test_previous_blocking_reasons_are_hidden_on_technical_failure_and_cancel(self):
        request_id = await self.create_card(raw_text="После ДТП нужен эвакуатор.")
        self.assertTrue((await self.parse(request_id)).json()["blocking_reasons"])
        before, _ = await self.snapshot(request_id)
        with patch("routers.requests.extract_request_nlp", new=AsyncMock(side_effect=NLPTimeout())):
            failed = await self.parse(request_id)
        self.assertEqual(failed.status_code, 503)
        result = (await self.client.get(f"{API}/{request_id}")).json()
        self.assertEqual(result["status"], "processing_error")
        self.assertIsNone(result["blocking_reasons"])
        self.assertEqual((await self.snapshot(request_id))[0]["parsed_data"], before["parsed_data"])
        self.assertTrue((await self.parse(request_id)).json()["blocking_reasons"])
        cancelled = await self.client.delete(f"{API}/{request_id}")
        self.assertEqual(cancelled.json()["status"], "cancelled")
        self.assertIsNone(cancelled.json()["blocking_reasons"])
        await self.assert_claim_denied(request_id)
