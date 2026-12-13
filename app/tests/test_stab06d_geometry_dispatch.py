"""STAB-06D PostgreSQL diagnostics on the real dispatch, ranking and SLA path."""
import asyncio
from collections import defaultdict
from contextlib import asynccontextmanager, ExitStack
from dataclasses import asdict
from decimal import Decimal
import math
import time
import uuid
from unittest.mock import patch

import httpx
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from config import Settings
from models.assignment import Assignment, AssignmentAttempt
from models.contractor import Contractor, ContractorOrder, ContractorRating, ContractorServicePrice
from models.request import ServiceRequest
from schemas.routing import RoutingFailure
from schemas.selection_contracts import RankedCandidate, RankingResponse
from services import assignment_service, candidate_filter, module3_ranking_client
from services.contractor_rating import ContractorRatingService
from services.module3_ranking_client import Module3RankingClient
from services.routing import MockRouter, RoutingError, RoutingService
from stab06c_fixtures import DiagnosticFixture, REQUESTS, ESCALATIONS, logs
from stab08r_oracle import price_from_legs
from test_request_parse import ready_fields
from test_stab06d_routing_contracts import DESTINATION, EMPTY, LOADED, PICKUP, KEY, emit, provider_response


def safe(value):
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {key: safe(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [safe(item) for item in value]
    return value


def dumps(model):
    return model.model_dump(mode="python")


def body(response):
    try:
        payload = response.json()
    except ValueError:
        payload = response.text
    return dict(status=response.status_code, body=payload)


class ControlledRouter(MockRouter):
    def __init__(self, approach_fail=None, tow_fail=None, delay_at=None):
        self.approach_fail = approach_fail or {}
        self.tow_fail = tow_fail or {}
        self.delay_at = delay_at
        self.calls = []
        self.pending = set()
        self.entered = asyncio.Event()
        self.released = asyncio.Event()
        self.cancelled = 0
        self.max_in_flight = 0

    async def route(self, start, end, profile, *, departure_at=None):
        index = len(self.calls) + 1
        self.pending.add(index)
        self.max_in_flight = max(self.max_in_flight, len(self.pending))
        row = dict(index=index, start=dumps(start), end=dumps(end), profile=dumps(profile),
                   leg="approach" if departure_at is None else "tow", result=None)
        self.calls.append(row)
        try:
            if self.delay_at == index:
                self.entered.set()
                await self.released.wait()
            if departure_at is None:
                failure = self.approach_fail.get(start.latitude)
            else:
                failure = self.tow_fail.get(self.calls[-2]["start"]["latitude"])
            if failure:
                row["result"] = failure.value
                raise RoutingError(failure)
            estimate = await super().route(start, end, profile, departure_at=departure_at)
            row["result"] = dumps(estimate)
            return estimate
        except asyncio.CancelledError:
            self.cancelled += 1
            row["result"] = "cancelled"
            raise
        finally:
            self.pending.remove(index)


class GeometryDiagnostics(DiagnosticFixture):
    @staticmethod
    def latitude(index):
        return round(55.1005 + index / 1000, 7)

    async def request_case(self, contractors=(), *, coordinates=None, **request_fields):
        city = "Учебноград " + uuid.uuid4().hex[:12]
        ids = [str(uuid.uuid4()) for _ in contractors]
        requests = []
        self.addAsyncCleanup(self.remove_fixture, requests, ids)
        async with self.sessions.begin() as db:
            for index, (contractor_id, overrides) in enumerate(zip(ids, contractors, strict=True)):
                data = dict(id=contractor_id, name=f"Учебный {index}", is_active=True, is_available=True,
                            latitude=self.latitude(index), longitude=37.2005,
                            empty_profile=dumps(EMPTY), loaded_profile=dumps(LOADED), service_types=["towing"],
                            service_area=[city], vehicle_types=["эвакуатор с подкатными тележками"],
                            avg_response_minutes=10, active_requests_count=0, max_concurrent_requests=2)
                db.add(Contractor(**(data | overrides)))
        coords = dict(location_lat=PICKUP.latitude, location_lon=PICKUP.longitude,
                      destination_lat=DESTINATION.latitude, destination_lon=DESTINATION.longitude)
        payload = ready_fields(city=city, equipment_requirements=["wheel_dollies"],
                               **(coords | (coordinates or {}) | request_fields))
        created = await self.client.post(REQUESTS, json=payload)
        if created.status_code != 201:
            return None, ids, {"create": body(created)}
        request_id = uuid.UUID(created.json()["id"])
        requests.append(request_id)
        parsed = await self.client.post(f"{REQUESTS}/{request_id}/parse")
        return request_id, ids, {"create": body(created), "parse": body(parsed)}

    async def remove_fixture(self, request_ids, contractor_ids):
        async with self.sessions.begin() as db:
            await db.execute(delete(ContractorOrder).where(
                ContractorOrder.contractor_id.in_(contractor_ids),
                ContractorOrder.order_id.in_([str(request_id) for request_id in request_ids]),
            ))
        await super().remove_fixture(request_ids, contractor_ids)

    async def committed(self, request_id, contractor_ids=()):
        observed = await super().committed(request_id, contractor_ids)
        if observed["operation"]:
            observed["operation"]["owner_present"] = observed["operation"].pop("owner_token") is not None
        async with self.sessions() as db:
            request = await db.get(ServiceRequest, request_id)
            observed["request"].update(
                estimated_arrival_minutes=request.estimated_arrival_minutes,
                missing_fields=request.missing_fields,
                readiness=(request.parsed_data or {}).get("readiness"),
                geometry={key: getattr(request, key) for key in ("location_lat", "location_lon",
                                                                  "destination_lat", "destination_lon")},
            )
            for table, model, field_names in (
                ("attempts", AssignmentAttempt, ("base_price", "price_per_minute")),
                ("assignments", Assignment, ("assigned_price",)),
            ):
                for row in observed[table]:
                    record = await db.get(model, row["id"])
                    row.update({name: getattr(record, name) for name in field_names})
        return observed

    @asynccontextmanager
    async def trace_dispatch(self, request_id, contractor_ids, *, router=None, settings=None, price=None):
        trail = defaultdict(list)
        real_select = assignment_service.select_candidates
        real_haversine = candidate_filter.haversine_km
        real_rank = Module3RankingClient.rank_candidates
        real_rate = ContractorRatingService.rank
        real_plan = RoutingService.plan_for_dispatch
        real_claim = self.assignment._dispatch_service.claim_dispatch

        async def claim(*args, **kwargs):
            result = await real_claim(*args, **kwargs)
            trail["claims"].append(await self.committed(request_id, contractor_ids))
            return result

        async def select_candidates(db, snapshot, **kwargs):
            trail["frozen_snapshots"].append(asdict(snapshot))
            try:
                result = await real_select(db, snapshot, **kwargs)
            except Exception as exc:
                trail["selection_errors"].append(type(exc).__name__)
                raise
            trail["selections"].append(dict(
                available=result.total_available_checked, rejection_counts=result.rejected_counts,
                eligible_top_n=len(result.candidates), candidates=[dumps(row) for row in result.candidates],
            ))
            return result

        def haversine(*points):
            event = dict(points=points)
            trail["haversine"].append(event)
            try:
                result = real_haversine(*points)
            except Exception as exc:
                event["error_type"] = type(exc).__name__
                raise
            event["km"] = result
            return result

        async def rank(client, payload):
            trail["ranking_input"].append(dumps(payload))
            try:
                response = await real_rank(client, payload)
            except Exception as exc:
                trail["ranking_errors"].append(dict(type=type(exc).__name__, code=str(exc)
                                                    if type(exc).__name__ == "RankingServiceError" else None))
                raise
            if price is not None:
                # Genuine DTO at the downstream boundary, with the same real ranked candidate.
                first, *rest = response.candidates
                ranked = RankedCandidate.model_validate(dumps(first) | price)
                response = RankingResponse(rules_version=response.rules_version, candidates=[ranked, *rest])
            trail["ranking_output"].append(dumps(response))
            return response

        async def rate(service, snapshot, candidates):
            trail["rating_input"].append([dumps(row) for row in candidates])
            result = await real_rate(service, snapshot, candidates)
            trail["rating_output"].append(dumps(result))
            return result

        async def plan(service, snapshot, truck):
            result = await real_plan(service, snapshot, truck)
            trail["plans"].append(dict(truck=dumps(truck), plan=dumps(result)))
            return result

        @asynccontextmanager
        async def routing_override(_settings):
            yield RoutingService(router)

        def record_notification(name):
            method = getattr(self.notifications, name)

            async def wrapped(db, event):
                trail[name].append(dumps(event))
                return await method(db, event)

            return patch.object(self.notifications, name, wrapped)

        with ExitStack() as stack:
            stack.enter_context(patch.object(self.assignment._dispatch_service, "claim_dispatch", claim))
            stack.enter_context(patch.object(assignment_service, "select_candidates", select_candidates))
            stack.enter_context(patch.object(candidate_filter, "haversine_km", haversine))
            stack.enter_context(patch.object(Module3RankingClient, "rank_candidates", rank))
            stack.enter_context(patch.object(ContractorRatingService, "rank", rate))
            stack.enter_context(patch.object(RoutingService, "plan_for_dispatch", plan))
            for method in ("send_offer", "notify_assigned", "notify_escalation"):
                stack.enter_context(record_notification(method))
            if router is not None:
                stack.enter_context(patch.object(module3_ranking_client, "create_configured_routing_service", routing_override))
            if settings is not None:
                stack.enter_context(patch.object(self.assignment, "_settings", settings))
                stack.enter_context(patch.object(self.assignment._dispatch_service, "_settings", settings))
                stack.enter_context(patch.object(self.assignment._ranking_client, "settings", settings))
            yield trail

    async def assign(self, request_id):
        return body(await self.client.post(f"{REQUESTS}/{request_id}/assign"))

    async def operator(self, request_id):
        response = await self.client.get(ESCALATIONS)
        return dict(status=response.status_code, cases=[
            row for row in response.json()["cases"] if row["request_id"] == str(request_id)
        ])

    async def run_case(self, case, variant, contractors, *, coordinates=None, router=None, settings=None,
                       request_fields=None):
        request_id, ids, http = await self.request_case(contractors, coordinates=coordinates, **(request_fields or {}))
        try:
            if request_id is None:
                emit(self, case, variant=variant, http=http, scope="public_intake")
                return http, {}, {}
            async with self.sessions() as db:
                records = list(await db.scalars(select(Contractor).where(Contractor.id.in_(ids))))
                imported = [dict(id=row.id, latitude=row.latitude, longitude=row.longitude,
                                 active=row.is_active, available=row.is_available,
                                 active_requests=row.active_requests_count,
                                 capacity=row.max_concurrent_requests) for row in records]
            async with self.trace_dispatch(request_id, ids, router=router, settings=settings) as trace:
                http["assign"] = await self.assign(request_id)
            http["operator"] = await self.operator(request_id)
            state = await self.committed(request_id, ids)
            emit(self, case, **safe(dict(variant=variant, http=http, trace=trace, state=state,
                                         initial_fixture_count=len(imported), imported_contractors=imported,
                                         provider_calls=router.calls if router else None, fixture_ids=ids)))
            return http, trace, state
        finally:
            # Remove fixture-owned rows before the next variant can affect eligibility counts.
            await self.remove_fixture([request_id] if request_id is not None else [], ids)

    async def test_gr01_full_workflow(self):
        request_id, ids, http = await self.request_case(({}, {}, {"is_available": False}))
        async with self.trace_dispatch(request_id, ids) as trail:
            http["assign"] = await self.assign(request_id)
            issued = await self.committed(request_id, ids)
            self.assertEqual(http["assign"]["status"], 200, http)
            assignment = http["assign"]["body"]
            http["accept"] = body(await self.client.post(self.transition_url(assignment, "accept")))
            accepted = await self.committed(request_id, ids)
            http["operator"] = await self.operator(request_id)
            http["complete"] = body(await self.client.post(f"{REQUESTS}/{request_id}/complete"))
            completed = await self.committed(request_id, ids)
        emit(self, "GR-01", http=http, trace=trail, issued=issued, accepted=accepted, completed=completed)
        self.assertEqual([http[key]["status"] for key in ("create", "parse", "assign", "accept", "complete")],
                         [201, 200, 200, 200, 200])
        self.assertEqual(trail["claims"][0]["operation"]["status"], "running")
        self.assertEqual(issued["recommendations"][0]["rules_version"], "rating-v2")
        self.assertEqual(trail["selections"][0]["eligible_top_n"], 2)
        self.assertEqual(len([event for event in trail["plans"] if event["plan"]["tow"] is not None]), 2)
        offered = issued["attempts"][0]
        self.assertEqual(offered["eta_to_pickup_seconds"], trail["send_offer"][0]["eta_to_pickup_seconds"])
        self.assertEqual(accepted["assignments"][0]["reservation_state"], "reserved")
        self.assertEqual(accepted["capacity"][offered["contractor_id"]], 1)
        event = trail["notify_assigned"][0]
        minutes = max(1, math.ceil(offered["eta_to_pickup_seconds"] / 60))
        self.assertEqual(accepted["request"]["estimated_arrival_minutes"], minutes)
        execution, = [row for row in accepted["sla"] if row["stage"] == "execution"]
        self.assertEqual((execution["deadline"] - event["assigned_at"]).total_seconds(), minutes * 60)
        self.assertEqual(completed["assignments"][0]["reservation_state"], "released")
        self.assertEqual(completed["capacity"][offered["contractor_id"]], 0)
        self.assertEqual(completed["request"]["status"], "completed")

    async def test_gr02_address_only_observation(self):
        http, trace, state = await self.run_case("GR-02", "addresses_only", ({},), coordinates=dict(
            location_lat=None, location_lon=None, destination_lat=None, destination_lon=None,
        ))
        self.assertEqual(http["parse"]["status"], 200)
        parsed = http["parse"]["body"]
        self.assertEqual((parsed["status"], parsed["revision"], parsed["validated_revision"]), ("parsed", 1, 1))
        self.assertEqual(parsed["missing_fields"], [])
        self.assertEqual(parsed["blocking_reasons"], [])
        self.assertEqual(http["assign"], {"status": 409, "body": {"detail": {
            "code": "route_geometry_required",
            "paths": ["location_lat", "location_lon", "destination_lat", "destination_lon"],
        }}})
        self.assertFalse(trace)
        self.assertIsNone(state["operation"])
        self.assertEqual(state["request"]["status"], "parsed")
        self.assertEqual(http["operator"]["cases"], [])

    async def test_gr03_public_partial_geometry_matrix(self):
        variants = {
            "A_missing_pickup": dict(location_lat=None, location_lon=None),
            "B_missing_destination": dict(destination_lat=None, destination_lon=None),
            "C_partial_pair": dict(destination_lon=None),
            "D_missing_address": dict(destination_address=None),
            "E_complete": {},
            "F_range_boundary": dict(location_lat=90, location_lon=180, destination_lat=-90, destination_lon=-180),
            "G_out_of_range": dict(location_lat=91),
        }
        for variant, geometry in variants.items():
            with self.subTest(variant=variant):
                http, _, _ = await self.run_case("GR-03", variant, ({},), coordinates=geometry)
                if variant.startswith(("C_", "G_")):
                    self.assertEqual(http["create"]["status"], 422)
                if variant.startswith("D_"):
                    self.assertEqual(http["assign"], {"status": 409, "body": {"detail": "request_not_ready"}})
                if variant.startswith(("A_", "B_")):
                    paths = ["location_lat", "location_lon"] if variant.startswith("A_") else [
                        "destination_lat", "destination_lon",
                    ]
                    self.assertEqual(http["assign"], {"status": 409, "body": {"detail": {
                        "code": "route_geometry_required", "paths": paths,
                    }}})

    async def test_gr03_public_routing_schema_and_status(self):
        config = Settings(_env_file=None, NLP_PROVIDER="mock", ROUTING_PROVIDER="mock", ROUTING_DEMO_ENABLED=True)
        endpoint = "/api/v1/routing/plan"
        truck = dict(position=dict(latitude=self.latitude(0), longitude=37.2005),
                     empty_profile=dumps(EMPTY), loaded_profile=dumps(LOADED))
        normal = dict(pickup=dumps(PICKUP), destination=dumps(DESTINATION), truck=truck)
        with patch("routers.routing.settings", config):
            requests = {"valid": normal, "missing_pickup": normal | {"pickup": None},
                        "latitude_out_of_range": normal | {"pickup": {"latitude": 91, "longitude": 37.2}},
                        "partial_pickup": normal | {"pickup": {"latitude": 55.1}}}
            results = {label: body(await self.client.post(endpoint, json=value)) for label, value in requests.items()}
        emit(self, "GR-03/07", variant="registered_routing_endpoint", http=results)
        self.assertEqual(results["valid"]["body"]["status"], "ok")
        self.assertEqual(results["missing_pickup"]["body"]["status"], "needs_clarification")
        self.assertEqual(results["latitude_out_of_range"]["status"], 422)
        self.assertEqual(results["partial_pickup"]["status"], 422)

    async def test_gr04_geometry_patch_revalidates_current_revision(self):
        rid, ids, http = await self.request_case(({},), coordinates=dict(
            location_lat=None, location_lon=None, destination_lat=None, destination_lon=None,
        ))
        endpoint = f"{REQUESTS}/{rid}"
        http["patch"] = body(await self.client.patch(endpoint, json={
            "location_lat": PICKUP.latitude, "location_lon": PICKUP.longitude,
            "destination_lat": DESTINATION.latitude, "destination_lon": DESTINATION.longitude,
        }))
        stale = await self.committed(rid, ids)
        http["assign_before_parse"] = await self.assign(rid)
        http["reparse"] = body(await self.client.post(f"{endpoint}/parse"))
        async with self.trace_dispatch(rid, ids) as trace:
            http["assign"] = await self.assign(rid)
        state = await self.committed(rid, ids)
        emit(self, "GR-04", http=http, trace=trace, stale=stale, state=state)
        self.assertEqual(http["patch"]["status"], 200)
        self.assertIsNone(stale["request"]["validated_revision"])
        self.assertEqual(http["assign_before_parse"]["status"], 409)
        self.assertEqual(http["reparse"]["status"], 200)
        frozen, = trace["frozen_snapshots"]
        self.assertEqual(frozen["validated_revision"], frozen["revision"])
        self.assertEqual(frozen["location_lat"], PICKUP.latitude)
        self.assertEqual(state["request"]["revision"], frozen["revision"])

    async def test_gr04_terminal_geometry_patch_uses_public_boundary(self):
        rid, ids, http = await self.request_case(())
        async with self.trace_dispatch(rid, ids) as trace:
            http["assign"] = await self.assign(rid)
        http["patch"] = body(await self.client.patch(f"{REQUESTS}/{rid}", json={
            "location_lat": PICKUP.latitude, "location_lon": PICKUP.longitude,
            "destination_lat": DESTINATION.latitude, "destination_lon": DESTINATION.longitude,
        }))
        emit(self, "GR-04", variant="patch_after_business_escalation", http=http,
             trace=trace, state=await self.committed(rid, ids))
        self.assertEqual(http["assign"]["body"]["status"], "escalated")
        self.assertEqual(http["patch"]["status"], 409)

    async def test_gr05_gr06_hard_filters_and_incomplete_profiles(self):
        for label, record in {
            "wrong_city": {"service_area": ["Иноград"]}, "inactive": {"is_active": False},
            "unavailable": {"is_available": False}, "capacity": {"active_requests_count": 2},
            "unsupported_service": {"service_types": ["roadside_assistance"]},
            "equipment": {"vehicle_types": ["легковая машина"]},
            "incomplete_profile": {"empty_profile": None}, "missing_pair": {"latitude": None, "longitude": None},
        }.items():
            with self.subTest(label=label):
                http, trace, state = await self.run_case("GR-05/06", label, (record,))
                self.assertEqual(http["assign"]["status"], 200)
                self.assertEqual(state["assignments"][0]["escalation_reason"], "no_candidates")
                details = state["assignments"][0]["escalation_details"]
                physically_available = label not in {"inactive", "unavailable", "capacity"}
                self.assertGreaterEqual(details["total_available_checked"], int(physically_available))
                known_rejections = {"wrong_city": "service_area", "unsupported_service": "service_type",
                                    "equipment": "equipment", "missing_pair": "missing_contractor_coordinates"}
                if label in known_rejections:
                    self.assertGreaterEqual(details["rejected_counts"][known_rejections[label]], 1)
                if label == "incomplete_profile":
                    self.assertEqual(details["ranking_diagnostics"]["missing_contractor_profile"], 1)
                    self.assertFalse(trace.get("plans"))
                self.assertEqual(state["sla"][0]["details"]["rejected_counts"], details["rejected_counts"])

    async def test_gr07_routing_status_to_assignment(self):
        for reason in RoutingFailure:
            with self.subTest(reason=reason):
                if reason is RoutingFailure.NOT_CONFIGURED:
                    kwargs = {"settings": Settings(_env_file=None, NLP_PROVIDER="mock", ROUTING_PROVIDER="yandex")}
                else:
                    kwargs = {"router": ControlledRouter(approach_fail={self.latitude(0): reason})}
                http, _, state = await self.run_case("GR-07", reason.value, ({},), **kwargs)
                self.assertEqual(http["assign"]["status"], 200)
                self.assertEqual(state["assignments"][0]["escalation_reason"],
                                 "no_candidates" if reason is RoutingFailure.NO_ROUTE else "ranking_unavailable")
                diagnostics = state["assignments"][0]["escalation_details"]["ranking_diagnostics"]
                if reason is not RoutingFailure.NOT_CONFIGURED:
                    self.assertEqual(diagnostics["routing_failures"], {"approach": {reason.value: 1}})
                if reason is RoutingFailure.NO_ROUTE:
                    self.assertNotIn("provider_failure_code", diagnostics)
                    self.assertEqual(state["sla"][0]["violation_reason"], "no_route")
                else:
                    self.assertEqual(diagnostics["provider_failure_code"], reason.value)
                    self.assertEqual(state["sla"][0]["violation_reason"], "provider_error")
                self.assertEqual(state["sla"][0]["details"]["ranking_diagnostics"], diagnostics)
                self.assertEqual(http["operator"]["cases"][0]["details"]["ranking_diagnostics"], diagnostics)

    async def test_gr08_mixed_legs_and_all_failed(self):
        for label, first_reason, second_reason, first_also_fails in (
            ("one_success", RoutingFailure.NO_ROUTE, RoutingFailure.TIMEOUT, False),
            ("all_no_route", RoutingFailure.NO_ROUTE, RoutingFailure.NO_ROUTE, True),
            ("all_failed_with_provider_error", RoutingFailure.NO_ROUTE, RoutingFailure.TIMEOUT, True),
        ):
            approach = {self.latitude(1): first_reason}
            if first_also_fails:
                approach[self.latitude(0)] = first_reason
            router = ControlledRouter(approach, {self.latitude(2): second_reason})
            http, trace, state = await self.run_case("GR-08", label, ({}, {}, {}), router=router)
            self.assertEqual(http["assign"]["status"], 200)
            self.assertEqual(len(trace["plans"]), 3)
            if not first_also_fails:
                response, = trace["ranking_output"]
                self.assertEqual(len(response["candidates"]), 1)
                self.assertEqual(response["diagnostics"]["routing_failures"], {
                    "approach": {"no_route": 1}, "tow": {"provider_timeout": 1},
                })
                self.assertEqual(len(trace["send_offer"]), 1)
                self.assertFalse(state["sla"])
                self.assertEqual(state["recommendations"][0]["candidates"][0]["contractor_id"],
                                 trace["send_offer"][0]["contractor_id"])
                self.assertGreater(trace["send_offer"][0]["eta_to_pickup_seconds"], 0)
            else:
                details = state["sla"][0]["details"]["ranking_diagnostics"]
                self.assertEqual(details["routing_failures"], {
                    "approach": {"no_route": 2}, "tow": {second_reason.value: 1},
                })
                self.assertFalse(state["attempts"])
                self.assertEqual(state["sla"][0]["violation_reason"],
                                 "no_route" if second_reason is RoutingFailure.NO_ROUTE else "provider_error")

    async def test_gr09_gr12_historical_coordinates(self):
        variants = {
            "null": dict(latitude=None, longitude=None),
            "nan": dict(latitude=math.nan),
            "positive_infinity": dict(latitude=math.inf),
            "negative_infinity": dict(latitude=-math.inf),
            "latitude_out_of_range": dict(latitude=91),
            "longitude_out_of_range": dict(longitude=181),
            "half_pair": dict(latitude=None),
            "valid": {},
        }
        for label, geometry in variants.items():
            for placement, rows in (("alone", (geometry,)), ("one_valid", (geometry, {})),
                                    ("between_valid", ({}, geometry, {})), ("multiple", (geometry, geometry, {}))):
                with self.subTest(label=label, placement=placement):
                    router = ControlledRouter()
                    with logs() as sink:
                        http, trace, state = await self.run_case(
                            "GR-09/10/11/12", f"{label}_{placement}", rows, router=router,
                        )
                    invalid = sum(bool(row) for row in rows)
                    valid = len(rows) - invalid
                    reason = ("missing_contractor_coordinates" if label in {"null", "half_pair"}
                              else "invalid_contractor_coordinates")
                    self.assertEqual(http["assign"]["status"], 200)
                    self.assertEqual(len(state["assignments"]), 1)
                    self.assertEqual(trace["selections"][0]["rejection_counts"][reason], invalid)
                    self.assertEqual(len(trace.get("haversine", [])), valid)
                    self.assertEqual(len(router.calls), 2 * valid)
                    self.assertFalse(trace.get("selection_errors"))
                    self.assertFalse(any(row["exc_info"] for row in sink.records))
                    self.assertNotIn("Traceback", sink.raw_stderr.getvalue())
                    self.assertFalse(any("longitude" in row["formatted"] or "latitude" in row["formatted"]
                                         for row in sink.records))
                    if valid:
                        ranked = state["recommendations"][0]["candidates"]
                        self.assertEqual(len(ranked), valid)
                        self.assertEqual(state["attempts"][0]["contractor_id"], ranked[0]["contractor_id"])
                        self.assertEqual(len(state["attempts"]), 1)
                        self.assertIsNone(state["assignments"][0]["escalation_reason"])
                        self.assertFalse(state["sla"])
                    else:
                        self.assertFalse(state["recommendations"] or state["attempts"])
                        self.assertEqual(state["assignments"][0]["escalation_details"]["rejected_counts"][reason],
                                         invalid)
                    self.assertTrue(all(count == 0 for count in state["capacity"].values()))

    async def test_rt07_configured_candidate_limit_and_sequential_calls(self):
        limit = self.config.SELECTION_CANDIDATES_LIMIT
        for size in (1, 2, 4, limit, limit + 1):
            router = ControlledRouter()
            start = time.monotonic()
            _, trace, _ = await self.run_case("RT-07", str(size), [{} for _ in range(size)], router=router)
            seconds = time.monotonic() - start
            emit(self, "RT-07", variant=f"{size}_timing", measured_case_seconds=seconds,
                 completed_legs=len(router.calls), completed_candidates=len(trace["plans"]),
                 configured_limit=limit, max_in_flight=router.max_in_flight)
            self.assertEqual(len(router.calls), min(size, limit) * 2)
            self.assertEqual(router.max_in_flight, 1)

    async def budget_observation(self, variant, *, assert_partial=False):
        config = Settings(_env_file=None, NLP_PROVIDER="mock", ROUTING_PROVIDER="mock",
                          DISPATCH_PREPARATION_SECONDS=4, DISPATCH_FINALIZATION_RESERVE_SECONDS=1,
                          DISPATCH_LEASE_SECONDS=2)
        router = ControlledRouter(delay_at={"all_finish": None, "first_finishes": 3, "none_finish": 1}[variant])
        rid, ids, http = await self.request_case(({}, {}))
        before_tasks = asyncio.all_tasks()
        started = time.monotonic()
        async with self.trace_dispatch(rid, ids, router=router, settings=config) as trace:
            if router.delay_at:
                async with asyncio.TaskGroup() as group:
                    submitted = group.create_task(self.assign(rid))
                    await asyncio.wait_for(router.entered.wait(), timeout=2)
                    at_barrier = await self.committed(rid, ids)
                http["assign"] = submitted.result()
            else:
                at_barrier = None
                http["assign"] = await self.assign(rid)
            elapsed = time.monotonic() - started
            after_prepare = await self.committed(rid, ids)
            await self.assignment.recover_dispatch(rid, after_prepare["request"]["revision"])
            state = await self.committed(rid, ids)
        leftovers = [task.get_coro().__qualname__ for task in asyncio.all_tasks() - before_tasks]
        emit(self, "RT-08/09/10", variant=variant, http=http, trace=trace, measured_seconds=elapsed,
             at_barrier=at_barrier, after_prepare=after_prepare, after_recovery=state, calls=router.calls,
             cancelled_calls=router.cancelled, in_flight=len(router.pending), extra_tasks=leftovers,
             settings=dict(preparation=4, finalization_reserve=1, lease=2, heartbeat=2 / 3))
        self.assertFalse(router.pending)
        self.assertFalse(leftovers)
        self.assertFalse(state["operation"]["owner_present"])
        if router.delay_at:
            self.assertEqual(router.cancelled, 1)
        if assert_partial:
            self.assertTrue(after_prepare["recommendations"], "completed candidate disappears at preparation timeout")

    async def test_rt08_rt10_budget_observations(self):
        for variant in ("all_finish", "first_finishes", "none_finish"):
            with self.subTest(variant=variant):
                await self.budget_observation(variant)

    async def test_rt10_provider_timeout_before_budget_and_safe_logs(self):
        for variant in ("timeout", "connection_failure"):
            with self.subTest(variant=variant):
                await self.adapter_error_observation(variant)

    async def adapter_error_observation(self, variant):
        config = Settings(_env_file=None, NLP_PROVIDER="mock", ROUTING_PROVIDER="yandex",
                          YANDEX_ROUTER_API_KEY=KEY, YANDEX_ROUTER_TIMEOUT_SECONDS=0.03,
                          DISPATCH_PREPARATION_SECONDS=4, DISPATCH_FINALIZATION_RESERVE_SECONDS=1,
                          DISPATCH_LEASE_SECONDS=2)
        events = []
        sentinel = "stab06d-private-provider-argument"

        async def handler(request):
            events.append(dict(method=request.method, auth_matches=request.url.params["apikey"] == KEY))
            if variant == "connection_failure":
                raise httpx.ConnectError(sentinel, request=request)
            try:
                await asyncio.Event().wait()
            finally:
                events.append("transport_cancelled")

        class Transport(httpx.MockTransport):
            def __init__(self):
                super().__init__(handler)

        with patch("services.routing.httpx.AsyncHTTPTransport", Transport), logs() as sink:
            rid, ids, http = await self.request_case(({},))
            started = time.monotonic()
            async with self.trace_dispatch(rid, ids, settings=config) as trail:
                http["assign"] = await self.assign(rid)
            elapsed = time.monotonic() - started
            outcome = await self.committed(rid, ids)
            http["operator"] = await self.operator(rid)
        labels = {KEY: "authorization", sentinel: "transport_exception_message"}
        hits = {labels[marker]: channels for marker, channels in sink.hits(labels).items()}
        raw_hits = {label: bool(marker in sink.raw_stdout.getvalue() or marker in sink.raw_stderr.getvalue())
                    for marker, label in labels.items()}
        emit(self, "RT-10", variant=f"actual_adapter_{variant}_before_budget", http=http, trace=trail,
             state=outcome, calls=events, measured_seconds=elapsed, formatted_log_marker_hits=hits,
             stdout_or_stderr_marker_hits=raw_hits)
        expected = RoutingFailure.TIMEOUT if variant == "timeout" else RoutingFailure.UNAVAILABLE
        self.assertEqual(trail["plans"][0]["plan"]["reason"], expected)
        self.assertEqual(outcome["assignments"][0]["escalation_reason"], "ranking_unavailable")
        diagnostics = outcome["sla"][0]["details"]["ranking_diagnostics"]
        self.assertEqual(diagnostics["provider_failure_code"], expected.value)
        self.assertEqual(diagnostics["routing_failures"], {"approach": {expected.value: 1}})
        serialized_diagnostics = str(http["operator"]["cases"][0]["details"])
        self.assertNotIn(sentinel, serialized_diagnostics)
        self.assertNotIn(KEY, serialized_diagnostics)
        self.assertFalse(any(channel for row in hits.values() for channel in row.values()))
        self.assertFalse(any(raw_hits.values()))

    async def test_prc01_prc04_tariff_source_and_unknown_price(self):
        for variant, prices, blocked in (
            ("none", [], False), ("different", [("123.45", "17.90"), ("456.78", "8.12")], False),
            ("zero", [("0", "0")], False), ("nullable", [(None, "5.00")], False),
            ("no_route_with_tariff", [("100.01", "12.34")], True),
        ):
            with self.subTest(variant=variant):
                rid, ids, http = await self.request_case(({}, {}))
                persisted = []
                errors = []
                if variant == "different":
                    async with self.sessions.begin() as db:
                        db.add(ContractorRating(contractor_id=ids[1], score=100))
                        db.add(ContractorServicePrice(
                            contractor_id=ids[1], service_type="jump_start",
                            base_price=Decimal("999.99"), price_per_minute=Decimal("99.99"),
                        ))
                for party, (base, minute) in zip(ids, prices):
                    try:
                        async with self.sessions.begin() as db:
                            db.add(ContractorServicePrice(
                                contractor_id=party, service_type="towing",
                                base_price=Decimal(base) if base is not None else None, price_per_minute=Decimal(minute),
                            ))
                    except IntegrityError as exc:
                        errors.append(dict(type=type(exc).__name__, sqlstate=exc.orig.sqlstate))
                async with self.sessions() as db:
                    rows = await db.scalars(select(ContractorServicePrice).where(ContractorServicePrice.contractor_id.in_(ids)))
                    persisted = [dict(contractor_id=row.contractor_id, service_type=row.service_type,
                                      base_price=row.base_price, price_per_minute=row.price_per_minute) for row in rows]
                router = ControlledRouter({self.latitude(i): RoutingFailure.NO_ROUTE for i in range(2)}) if blocked else None
                async with self.trace_dispatch(rid, ids, router=router) as trace:
                    http["assign"] = await self.assign(rid)
                    if http["assign"]["status"] == 200 and http["assign"]["body"]["attempts"]:
                        http["accept"] = body(await self.client.post(self.transition_url(http["assign"]["body"], "accept")))
                state = await self.committed(rid, ids)
                emit(self, "PRC-01/02/04", variant=variant, tariffs=persisted, sql_rejections=errors, http=http,
                     trace=trace, state=state)
                self.assertEqual(http["assign"]["status"], 200)
                if not blocked:
                    self.assertEqual(http["accept"]["status"], 200)
                    ranked = trace["ranking_output"][0]["candidates"]
                    if variant == "different":
                        self.assertEqual([row["contractor_id"] for row in trace["ranking_input"][0]["candidates"]], ids)
                        self.assertEqual([row["contractor_id"] for row in ranked], ids[::-1])
                    if variant == "nullable":
                        self.assertEqual(errors, [{"type": "IntegrityError", "sqlstate": "23502"}])
                    by_id = {row["contractor_id"]: (row["base_price"], row["price_per_minute"])
                             for row in persisted if row["service_type"] == "towing"}
                    legs = {row["truck"]["position"]["latitude"]: row["plan"] for row in trace["plans"]}
                    positions = {row["contractor_id"]: row["truck"]["position"]["latitude"]
                                 for row in trace["rating_input"][0]}
                    expected_prices = {}
                    for item in ranked:
                        actual = tuple(Decimal(str(item[key])) if item[key] is not None else None
                                       for key in ("base_price", "price_per_minute"))
                        self.assertEqual(actual, by_id.get(item["contractor_id"], (None, None)))
                        plan = legs[positions[item["contractor_id"]]]
                        expected = price_from_legs(*actual, plan["approach"]["duration_seconds"],
                                                   plan["tow"]["duration_seconds"])
                        observed = Decimal(str(item["estimated_price"])) if item["estimated_price"] is not None else None
                        self.assertEqual(observed, expected)
                        expected_prices[item["contractor_id"]] = expected
                    self.assertEqual(ranked, state["recommendations"][0]["candidates"])
                    attempt, = state["attempts"]
                    self.assertEqual((attempt["base_price"], attempt["price_per_minute"]),
                                     by_id.get(attempt["contractor_id"], (None, None)))
                    expected = expected_prices[attempt["contractor_id"]]
                    self.assertEqual(attempt["estimated_price"], expected)
                    self.assertEqual(trace["send_offer"][0]["estimated_price"], float(expected) if expected is not None else None)
                    self.assertEqual(state["assignments"][0]["assigned_price"], expected)
                else:
                    self.assertTrue(persisted)
                    self.assertFalse(state["recommendations"] or state["attempts"])

    async def test_prc03_computed_price_transport_only(self):
        rid, ids, http = await self.request_case(({},))
        controlled = dict(base_price=112.34, price_per_minute=7.89, estimated_price=Decimal("123.456"))
        async with self.trace_dispatch(rid, ids, price=controlled) as trace:
            http["assign"] = await self.assign(rid)
            issued = await self.committed(rid, ids)
            self.assertEqual(http["assign"]["status"], 200)
            http["accept"] = body(await self.client.post(self.transition_url(http["assign"]["body"], "accept")))
            accepted = await self.committed(rid, ids)
        emit(self, "PRC-03", source="controlled validated RankingResponse", http=http, trace=trace,
             issued=issued, accepted=accepted)
        self.assertEqual(issued["attempts"][0]["estimated_price"], Decimal("123.46"))
        self.assertEqual(accepted["assignments"][0]["assigned_price"], Decimal("123.46"))
        self.assertEqual(trace["send_offer"][0]["estimated_price"], 123.456)
        self.assertEqual(trace["notify_assigned"][0]["estimated_price"], 123.46)

    async def test_red_prc01_existing_base_tariff_survives_module3_adapter(self):
        rid, ids, http = await self.request_case(({},))
        async with self.sessions.begin() as db:
            db.add(ContractorServicePrice(contractor_id=ids[0], service_type="towing",
                                          base_price=Decimal("101.09"), price_per_minute=Decimal("12.34")))
        async with self.trace_dispatch(rid, ids) as trace:
            http["assign"] = await self.assign(rid)
        emit(self, "PRC-01-RED", http=http, trace=trace, state=await self.committed(rid, ids))
        self.assertEqual(trace["ranking_input"][0]["candidates"][0]["base_price"], 101.09)
        ranked = trace["ranking_output"][0]["candidates"][0]
        self.assertEqual((ranked["base_price"], ranked["price_per_minute"]), (101.09, 12.34))
        self.assertEqual(ranked["contractor_id"], ids[0])
        plan = trace["plans"][0]["plan"]
        expected = price_from_legs("101.09", "12.34", plan["approach"]["duration_seconds"],
                                   plan["tow"]["duration_seconds"])
        self.assertEqual(Decimal(str(ranked["estimated_price"])), expected)

    async def test_red_gr02_missing_geometry_is_distinct_from_no_eligible(self):
        rid, ids, http = await self.request_case(({},), coordinates=dict(
            location_lat=None, location_lon=None, destination_lat=None, destination_lon=None,
        ))
        endpoint = f"{REQUESTS}/{rid}"
        before = await self.committed(rid, ids)
        router = ControlledRouter()
        async with self.trace_dispatch(rid, ids, router=router) as rejected_trace:
            http["assign"] = await self.assign(rid)
            http["assign_repeat"] = await self.assign(rid)
        rejected = await self.committed(rid, ids)
        self.assertEqual(http["assign"], http["assign_repeat"])
        self.assertEqual(http["assign"]["status"], 409)
        self.assertEqual(http["assign"]["body"]["detail"]["code"], "route_geometry_required")
        self.assertEqual(rejected, before)
        self.assertEqual(rejected["request"]["status"], "parsed")
        self.assertIsNone(rejected["operation"])
        self.assertFalse(rejected_trace or router.calls)
        for table in ("assignments", "attempts", "recommendations", "sla"):
            self.assertEqual(rejected[table], [])
        self.assertEqual(list(rejected["capacity"].values()), [0])
        self.assertFalse((await self.operator(rid))["cases"])

        coords = dict(location_lat=PICKUP.latitude, location_lon=PICKUP.longitude,
                      destination_lat=DESTINATION.latitude, destination_lon=DESTINATION.longitude)
        http["patch"] = body(await self.client.patch(endpoint, json={"expected_revision": 1, **coords}))
        self.assertEqual(http["patch"]["status"], 200)
        self.assertEqual(http["patch"]["body"]["revision"], 2)
        self.assertIsNone(http["patch"]["body"]["validated_revision"])
        http["assign_before_parse"] = await self.assign(rid)
        self.assertEqual(http["assign_before_parse"], {"status": 409, "body": {"detail": "request_not_ready"}})
        http["reparse"] = body(await self.client.post(f"{endpoint}/parse"))
        self.assertEqual(http["reparse"]["body"]["validated_revision"], 2)
        async with self.trace_dispatch(rid, ids, router=router) as corrected_trace:
            http["assign_corrected"] = await self.assign(rid)
            self.assertEqual(http["assign_corrected"]["status"], 200)
            http["accept"] = body(await self.client.post(self.transition_url(http["assign_corrected"]["body"], "accept")))
        accepted = await self.committed(rid, ids)
        emit(self, "GR-02-CORRECTION", http=http, before=before, rejected=rejected, accepted=accepted,
             corrected_trace=corrected_trace, provider_calls=router.calls)
        self.assertEqual(http["accept"]["status"], 200)
        frozen, = corrected_trace["frozen_snapshots"]
        self.assertEqual(frozen["validated_revision"], 2)
        self.assertEqual({key: frozen[key] for key in coords}, coords)
        self.assertEqual([row["leg"] for row in router.calls], ["approach", "tow"])
        self.assertEqual(accepted["operation"]["request_revision"], 2)
        for table in ("assignments", "recommendations"):
            self.assertEqual([row["request_revision"] for row in accepted[table]], [2])
        self.assertEqual([row["stage"] for row in accepted["sla"]], ["execution"])
        self.assertEqual(list(accepted["capacity"].values()), [1])

    async def test_red_gr11_invalid_contractor_does_not_remove_valid_candidate(self):
        _, _, state = await self.run_case("GR-11-RED", "desired_isolation", ({}, {"latitude": math.inf}, {}))
        self.assertTrue(state["recommendations"], "valid candidates disappear with a nonfinite historical Contractor")

    async def test_current_contractor_geometry_and_profile_are_revalidated(self):
        rid, ids, http = await self.request_case(({}, {}, {}))
        router = ControlledRouter()
        select_candidates = assignment_service.select_candidates

        async def change_after_selection(*args, **kwargs):
            result = await select_candidates(*args, **kwargs)
            self.assertEqual(len(result.candidates), 3)
            async with self.sessions.begin() as db:
                await db.execute(update(Contractor).where(Contractor.id == ids[0]).values(latitude=math.inf))
                await db.execute(update(Contractor).where(Contractor.id == ids[1]).values(
                    empty_profile={"height_m": -1},
                ))
            return result

        with patch.object(assignment_service, "select_candidates", change_after_selection):
            async with self.trace_dispatch(rid, ids, router=router) as trace:
                http["assign"] = await self.assign(rid)
        state = await self.committed(rid, ids)
        emit(self, "GR-12-RECHECK", http=http, trace=trace, state=state, provider_calls=router.calls)
        self.assertEqual(http["assign"]["status"], 200)
        result, = trace["ranking_output"]
        self.assertEqual(result["diagnostics"]["invalid_contractor_coordinates"], 1)
        self.assertEqual(result["diagnostics"]["invalid_contractor_profile"], 1)
        self.assertEqual([row["contractor_id"] for row in result["candidates"]], [ids[2]])
        self.assertEqual(len(router.calls), 2)
        self.assertEqual(state["attempts"][0]["contractor_id"], ids[2])

    async def test_red_rt09_completed_candidate_survives_timeout_if_contract_allows(self):
        await self.budget_observation("first_finishes", assert_partial=True)
