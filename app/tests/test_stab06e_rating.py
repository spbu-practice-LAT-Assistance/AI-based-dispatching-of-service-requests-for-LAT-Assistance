"""PostgreSQL regression for historical rating and assignment integrity."""
import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
from unittest import skipUnless
from unittest.mock import patch
from uuid import UUID, uuid4

from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy import delete, event, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import Session

import completion_fixtures as fixtures
from completion_fixtures import API, READY, CompletionFixture, ObservedSession, table_of
from main import app
from models.assignment import Assignment, AssignmentAttempt, AttemptStatus, Recommendation
from models.contractor import Contractor, ContractorOrder, ContractorRating, ContractorServicePrice
from models.dispatch_operation import DispatchOperation
from models.request import ServiceRequest
from models.sla_case import SlaCase
from schemas.contractor_rating import ClosedOrderIn
from schemas.routing import RouteEstimate
from schemas.selection_contracts import RankingCandidateInput, RankingRequest
from services import assignment_service
from services.contractor_identity import assignment_contractor_uuid
from services.contractor_rating import ContractorRatingService
from services.routing import MockRouter, RoutingService
from stab06c_fixtures import logs
from stab06e_oracle import dynamic, historical
from test_assignment_completion_integration import LostResponse, ResponseLost
import test_completion_sla_concurrency as accepted_concurrency

EPOCH = datetime(2026, 1, 1, tzinfo=UTC)
TICK = timedelta(microseconds=1)
ADMITTED = fixtures.fixtures.DATABASE_URL


def payload(**kwargs):
    return {"order_id": uuid4().hex, **kwargs}


def metrics(row, names):
    return {name: getattr(row, name) for name in names} if row is not None else None


class DirectSession(ObservedSession):
    """Observe actual SELECT results. SQL predicates and transaction ordering stay in the service."""
    async def execute(self, statement, *args, **kwargs):
        result = await super().execute(statement, *args, **kwargs)
        if getattr(statement, "is_select", False) and table_of(statement) == "contractor_orders":
            await self.observe("orders:after-select", self)
        return result

    async def get(self, entity, ident, **kwargs):
        value = await super().get(entity, ident, **kwargs)
        if entity is ContractorRating:
            await self.observe("rating:after-get", self)
        return value


class FixedETA(MockRouter):
    def __init__(self, approaches):
        self.approaches = approaches

    async def route(self, start, end, profile, *, departure_at=None):
        eta = self.approaches[start.latitude] if departure_at is None else 600.0
        return RouteEstimate(distance_meters=1000, duration_seconds=eta)


@skipUnless(ADMITTED, "isolated PostgreSQL required")
class RatingInvestigation(CompletionFixture):
    tasks = accepted_concurrency.CompletionConcurrency.tasks
    wait_on = accepted_concurrency.CompletionConcurrency.wait_on

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.order_keys = set()
        self.events = []
        self.writer_statements = []
        self.cities = {}
        self.direct = async_sessionmaker(
            self.writes.kw["bind"],
            class_=type("RatingDiagnosticSession", (DirectSession,), {"observe": staticmethod(self.observe)}),
            expire_on_commit=False,
        )
        notifications = self.dispatch._module5_client
        for name in ("send_offer", "notify_assigned", "notify_escalation"):
            original = getattr(notifications, name)

            async def wrapped(db, event, *, method=name, forward=original):
                self.events.append(dict(method=method, event=event.model_dump(mode="json")))
                return await forward(db, event)

            self.enterContext(patch.object(notifications, name, wrapped))

    def publish(self, event_type, label, value):
        if event_type == "sql_trace":
            if label == "http-length-constraint":
                return
            self.writer_statements.append((label, value))
        super().publish(event_type, label, value)

    def evidence(self, case, **observed):
        print("STAB07E_OBSERVATION " + json.dumps(
            dict(case=case, test_id=self.id(), **observed), ensure_ascii=False, default=str
        ), flush=True)

    async def assert_clean(self):
        # The canonical full suite runs earlier modules that intentionally leave synthetic rows.
        # Compare our cleanup against the census from before this scenario.
        models = (ServiceRequest, fixtures.HISTORY, SlaCase, DispatchOperation, Assignment,
                  AssignmentAttempt, Recommendation, Contractor, ContractorOrder, ContractorRating,
                  ContractorServicePrice)
        async with self.readers() as db:
            counts = {model.__tablename__: await db.scalar(select(func.count()).select_from(model))
                      for model in models}
        if not hasattr(self, "starting_counts"):
            self.starting_counts = counts
        self.publish("sql", "rating fixture census", {"starting": self.starting_counts, "observed": counts})
        self.assertEqual(self.starting_counts, counts)

    async def cleanup_rows(self):
        async with self.sessions.begin() as db:
            for contractor, order in self.order_keys:
                await db.execute(delete(ContractorOrder).where(
                    ContractorOrder.contractor_id == contractor, ContractorOrder.order_id == order,
                ))
        await super().cleanup_rows()

    async def contractor(self, identity=None, *, capacity=2, latitude=55.1005, city=None):
        identifier = str(uuid4()) if identity is None else identity
        city = city or "Учебноград " + uuid4().hex[:12]
        async with self.sessions.begin() as db:
            db.add(Contractor(
                id=identifier, name="Synthetic STAB-07E", latitude=latitude, longitude=37.2005,
                service_types=["towing"], service_area=[city], vehicle_types=["эвакуатор"],
                avg_response_minutes=10, active_requests_count=0, max_concurrent_requests=capacity,
                empty_profile=dict(height_m=2.6, width_m=2.2, length_m=6, weight_t=3),
                loaded_profile=dict(height_m=3.2, width_m=2.2, length_m=6, weight_t=4.5),
            ))
            await db.flush()
            db.add(ContractorServicePrice(contractor_id=identifier, service_type="towing",
                                          base_price=Decimal("1250"), price_per_minute=Decimal("31")))
        self.contractor_ids.add(identifier)
        self.cities[identifier] = city
        return identifier

    async def seed_orders(self, contractor, batches):
        async with self.sessions.begin() as db:
            for row in batches:
                self.order_keys.add((contractor, row["order_id"]))
                db.add(ContractorOrder(contractor_id=contractor, **row))

    async def dataset(self, contractor):
        async with self.readers() as db:
            await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            rows = (await db.execute(select(ContractorOrder.__table__)
                                     .where(ContractorOrder.contractor_id == contractor)
                                     .order_by(ContractorOrder.order_id))).mappings()
            orders = [dict(row) for row in rows]
            expected, denominators = historical(orders)
            saved = await db.get(ContractorRating, contractor)
            actual = metrics(saved, expected)
            return dict(
                contractor_id=contractor, orders=orders, expected=expected,
                saved=actual, denominators=denominators,
                rating_updated_at=saved.updated_at if saved else None,
                rating_note=saved.note if saved else None,
                reader_pid=await db.scalar(text("SELECT pg_backend_pid()")),
            )

    async def recalculate(self, contractor):
        async with self.direct.begin() as db:
            await ContractorRatingService(db).recalculate_contractor(contractor)

    async def record(self, contractor, row):
        self.order_keys.add((contractor, row["order_id"]))
        async with self.direct.begin() as db:
            await ContractorRatingService(db).record_closed_order(contractor_id=contractor, **row)

    async def modern_offer(self, contractor):
        request_id, _ = await self.intake(READY | {"city": self.cities[contractor]}, status="parsed")
        await self.assign(request_id, expected=200)
        offered = await self.rows(request_id, "committed offer")
        assignment, = offered["assignments"]
        attempt, = offered["assignment_attempts"]
        self.assertEqual((assignment["status"], attempt["status"]), ("searching", "offered"))
        return request_id, assignment, attempt

    async def workflow(self, contractor):
        request_id, assignment, attempt = await self.modern_offer(contractor)
        await self.http("POST", self.accept_path(assignment, attempt), expected=200, label="accept offer")
        accepted = await self.rows(request_id, "committed before completion")
        return request_id, accepted

    async def test_hr01_formula_reference(self):
        vectors = {
            "zero": [payload(response_minutes=0), payload(response_minutes=0)],
            "positive": [payload(response_minutes=0.1), payload(response_minutes=0.2)],
            "threshold": [payload(response_minutes=30), payload(response_minutes=30)],
            "above": [payload(response_minutes=35), payload(response_minutes=60)],
            "unknown": [payload(deadline_met=False), payload(successful=True)],
            "negative_explicit": [payload(response_minutes=-1, deadline_met=True),
                                  payload(response_minutes=3, successful=False)],
            "negative_derived": [payload(offered_at=EPOCH, accepted_at=EPOCH - TICK, successful=True),
                                 payload(response_minutes=6)],
            "rounding_half": [payload(response_minutes=0.1125), payload(response_minutes=0.1125)],
            "rounding_below": [payload(response_minutes=0.11251), payload(response_minutes=0.11251)],
            "rounding_above": [payload(response_minutes=0.11249), payload(response_minutes=0.11249)],
        }
        try:
            ClosedOrderIn(contractor_id="synthetic", order_id="synthetic", response_minutes=-1)
        except ValidationError as error:
            self.evidence("HR-01", variant="negative_dto", validation=[row["type"] for row in error.errors()])
        else:
            self.fail("ClosedOrderIn admitted negative response_minutes")
        for label, rows in vectors.items():
            with self.subTest(label=label):
                contractor = await self.contractor()
                await self.seed_orders(contractor, rows)
                await self.recalculate(contractor)
                state = await self.dataset(contractor)
                self.evidence("HR-01", variant=label, state=state)
                self.assertEqual(state["saved"], state["expected"])

    async def test_hr02_evidence_threshold(self):
        vectors = {
            "A_empty": [],
            "B_one": [payload(response_minutes=6)],
            "C_threshold_union": [payload(response_minutes=6), payload(deadline_met=False)],
            "D_many": [payload(response_minutes=3), payload(deadline_met=True), payload(successful=False)],
            "E_filtered": [payload(cancelled=True, successful=True), payload(excluded=True, response_minutes=0),
                           payload(successful=False), payload()],
        }
        for label, rows in vectors.items():
            contractor = await self.contractor()
            await self.seed_orders(contractor, rows)
            await self.recalculate(contractor)
            first = await self.dataset(contractor)
            await self.recalculate(contractor)
            second = await self.dataset(contractor)
            self.evidence("HR-02", variant=label, state=first, repeat=second)
            self.assertEqual(first["saved"], first["expected"])
            self.assertEqual(second["saved"], first["saved"])

    async def test_hr03_nullable_metrics(self):
        contractor = await self.contractor()
        await self.seed_orders(contractor, [
            payload(response_minutes=6, successful=True),
            payload(deadline_met=False, offered_at=EPOCH),
            payload(deadline_met=True, accepted_at=EPOCH),
            payload(offered_at=EPOCH, accepted_at=EPOCH + timedelta(minutes=3)),
            payload(response_minutes=12, offered_at=EPOCH, accepted_at=EPOCH),
            payload(),
        ])
        await self.recalculate(contractor)
        state = await self.dataset(contractor)
        self.evidence("HR-03", state=state)
        self.assertEqual(state["denominators"], dict(response=3, deadline=2, outcome=1))
        self.assertEqual(state["saved"], state["expected"])

    async def test_hr04_cancellation_and_exclusion(self):
        contractor = await self.contractor()
        excluded = payload(excluded=True, response_minutes=0, successful=False, cancellation_reason="synthetic")
        await self.seed_orders(contractor, [
            excluded, payload(cancelled=True, deadline_met=True),
            payload(successful=False), payload(successful=True, deadline_met=False),
        ])
        await self.recalculate(contractor)
        before = await self.dataset(contractor)
        await self.record(contractor, excluded)
        explicit = await self.dataset(contractor)
        await self.record(contractor, dict(order_id=excluded["order_id"], successful=False))
        omitted = await self.dataset(contractor)
        await self.record(contractor, dict(order_id=excluded["order_id"], cancellation_reason=None))
        reason_cleared = await self.dataset(contractor)
        await self.record(contractor, dict(order_id=excluded["order_id"], excluded=False))
        included = await self.dataset(contractor)
        self.evidence("HR-04", before=before, explicit_replay=explicit, omitted_replay=omitted,
                      reason_cleared=reason_cleared, explicitly_included=included)
        for state in (before, explicit, omitted, reason_cleared, included):
            self.assertEqual(state["saved"], state["expected"])
        self.assertEqual(before["orders"], omitted["orders"])
        self.assertEqual(before["saved"], explicit["saved"])
        self.assertEqual(before["saved"], omitted["saved"])
        self.assertEqual(omitted["saved"]["evidence_orders"], 2)
        self.assertEqual(included["saved"]["evidence_orders"], 3)
        row = next(row for row in reason_cleared["orders"] if row["order_id"] == excluded["order_id"])
        self.assertTrue(row["excluded"])
        self.assertIsNone(row["cancellation_reason"])
        self.assertEqual(row["response_minutes"], 0)

    async def test_hr05_new_order(self):
        contractor = await self.contractor()
        await self.record(contractor, payload(offered_at=EPOCH, accepted_at=EPOCH + timedelta(minutes=6),
                                              completed_at=EPOCH + timedelta(minutes=7),
                                              deadline_met=False, successful=True))
        await self.record(contractor, payload())
        state = await self.dataset(contractor)
        self.evidence("HR-05", state=state)
        self.assertEqual(len(state["orders"]), 2)
        self.assertEqual(state["saved"]["response_score"], 80.0)
        self.assertTrue(all(row["response_minutes"] is None for row in state["orders"]))
        self.assertTrue(all(not row["excluded"] and not row["cancelled"] for row in state["orders"]))
        omitted = next(row for row in state["orders"] if row["offered_at"] is None)
        self.assertTrue(all(omitted[field] is None for field in
                            ("accepted_at", "completed_at", "deadline_met", "successful", "cancellation_reason")))
        self.assertEqual(state["saved"], state["expected"])

    async def test_hr06_presence_matrix_and_public_preexisting_metrics(self):
        old = dict(offered_at=EPOCH, accepted_at=EPOCH + timedelta(minutes=15), response_minutes=15,
                   deadline_met=False, successful=False, cancelled=True, excluded=True,
                   cancellation_reason="STAB06E synthetic exclusion")
        variants = {
            "omitted": {},
            "explicit_null": dict(offered_at=None, accepted_at=None, response_minutes=None, cancellation_reason=None),
            "known": dict(offered_at=EPOCH, accepted_at=EPOCH + TICK, response_minutes=1, excluded=True),
            "false_zero": dict(response_minutes=0, deadline_met=False, successful=False, excluded=False, cancelled=False),
        }
        for label, changes in variants.items():
            contractor = await self.contractor()
            row = payload(**old)
            await self.seed_orders(contractor, [row])
            before = await self.dataset(contractor)
            await self.record(contractor, dict(order_id=row["order_id"], completed_at=EPOCH, **changes))
            after = await self.dataset(contractor)
            self.evidence("HR-06", variant=label, before=before, after=after)
            final, = after["orders"]
            self.assertEqual(final["id"], before["orders"][0]["id"])
            expected = old | changes | {"completed_at": EPOCH}
            self.assertEqual({key: final[key] for key in expected}, expected)
            self.assertEqual(after["saved"], after["expected"])
        contractor = await self.contractor()
        request_id, accepted = await self.workflow(contractor)
        await self.seed_orders(contractor, [payload(order_id=str(request_id), **old),
                                            payload(response_minutes=30, successful=True)])
        await self.recalculate(contractor)
        before = await self.dataset(contractor)
        status, _ = await self.complete(request_id, self.execution(accepted)[0]["deadline"] - TICK)
        after = await self.dataset(contractor)
        self.evidence("HR-06", variant="public_with_historical_order", status=status, before=before, after=after,
                      arguments=self.rating_calls)
        self.assertEqual(status, 200)
        prior = next(row for row in before["orders"] if row["order_id"] == str(request_id))
        final = next(row for row in after["orders"] if row["order_id"] == str(request_id))
        self.assertEqual(final["id"], prior["id"])
        self.assertEqual({key: final[key] for key in old}, old | {"deadline_met": True, "successful": True})
        self.assertEqual(final["completed_at"], self.execution(accepted)[0]["deadline"] - TICK)
        self.assertEqual(after["saved"], after["expected"])

    async def test_hr07_direct_repeat_and_rollback(self):
        contractor = await self.contractor()
        row = payload(response_minutes=12, deadline_met=False, successful=True)
        for variant, update in (("initial", row), ("identical", row),
                                ("deadline", row | {"deadline_met": True}),
                                ("omitted", dict(order_id=row["order_id"], deadline_met=True))):
            await self.record(contractor, update)
            state = await self.dataset(contractor)
            self.evidence("HR-07", variant=variant, state=state)
            saved_order, = state["orders"]
            self.assertEqual(saved_order["response_minutes"], 12)
            self.assertEqual(saved_order["deadline_met"], variant in {"deadline", "omitted"})
            self.assertTrue(saved_order["successful"])
            self.assertEqual(state["saved"], state["expected"])
        before = await self.dataset(contractor)
        self.fault = ("direct-fault", "rating-write")
        try:
            with self.acting("direct-fault"), self.assertRaises(fixtures.InjectedFailure):
                await self.record(contractor, row)
        finally:
            self.fault = None
        rolled_back = await self.dataset(contractor)
        self.assertEqual({k:v for k,v in before.items() if k != "reader_pid"},
                         {k:v for k,v in rolled_back.items() if k != "reader_pid"})
        await self.record(contractor, row)
        self.evidence("HR-07", variant="rolled_back_then_retried", before=before, rollback=rolled_back,
                      retry=await self.dataset(contractor), fault_boundaries=self.faults_reached)

    async def recommendation(self, request_id):
        async with self.readers() as db:
            row = await db.scalar(select(Recommendation).where(Recommendation.request_id == request_id))
            return metrics(row, ("id", "rules_version", "candidates"))

    async def timing_case(self, contractor):
        request_id, assignment, offer = await self.modern_offer(contractor)
        with patch.object(assignment_service, "_utc_now", return_value=offer["offered_at"] + timedelta(seconds=13)):
            await self.http("POST", self.accept_path(assignment, offer), expected=200, label="accept with controlled clock")
        accepted = await self.rows(request_id, "after timed accept")
        execution, = self.execution(accepted)
        status, response = await self.complete(request_id, execution["deadline"] - TICK)
        self.assertEqual(status, 200)
        complete = await self.rows(request_id, "after timed completion")
        state = await self.dataset(contractor)
        return request_id, offer, accepted, complete, state, response

    async def test_hr08_modern_timestamp_invariant(self):
        contractor = await self.contractor()
        _, offer, accepted, complete, state, response = await self.timing_case(contractor)
        attempt, = accepted["assignment_attempts"]
        actual_seconds = (attempt["responded_at"] - offer["offered_at"]).total_seconds()
        order, = state["orders"]
        self.evidence("HR-08", offered=offer, accepted=accepted, completed=complete, state=state,
                      actual_reaction_seconds=actual_seconds, response=response, writer_arguments=self.rating_calls)
        self.assertEqual(actual_seconds, 13)
        self.assertEqual(self.rating_calls[-1][1]["accepted_attempt_timestamps"],
                         (attempt["offered_at"], attempt["responded_at"]))
        self.assertEqual(state["saved"], state["expected"])
        self.assertEqual(state["saved"]["response_score"], 99.28)
        self.assertIsNone(order["response_minutes"])
        self.assertEqual(
            (order["offered_at"], order["accepted_at"]), (attempt["offered_at"], attempt["responded_at"]),
            "the durable rating input should retain both accepted-attempt timestamps",
        )

    async def test_hr08_ambiguous_historical_attempts_leave_reaction_unknown(self):
        for variant in ("absent", "missing_response", "wrong_contractor", "ambiguous", "reversed", "unlinked"):
            with self.subTest(variant=variant):
                contractor = await self.contractor()
                request_id, accepted = await self.workflow(contractor)
                row, = accepted["assignment_attempts"]
                async with self.sessions.begin() as db:
                    attempt = await db.get(AssignmentAttempt, row["id"])
                    if variant == "absent":
                        attempt.status = AttemptStatus.REJECTED
                    elif variant == "missing_response":
                        attempt.responded_at = None
                    elif variant == "wrong_contractor":
                        attempt.contractor_id = await self.contractor()
                    elif variant == "ambiguous":
                        db.add(AssignmentAttempt(assignment_id=attempt.assignment_id, contractor_id=contractor,
                                                 attempt_order=attempt.attempt_order + 1, rank=2,
                                                 offered_at=attempt.offered_at, expires_at=attempt.expires_at,
                                                 responded_at=attempt.responded_at, status=AttemptStatus.ACCEPTED))
                    elif variant == "reversed":
                        attempt.responded_at = attempt.offered_at - TICK
                    else:
                        attempt.attempt_order += 1
                if variant == "missing_response":
                    await self.seed_orders(contractor, [payload(order_id=str(request_id), response_minutes=4)])
                status, _ = await self.complete(request_id, self.execution(accepted)[0]["deadline"] - TICK)
                state = await self.dataset(contractor)
                self.evidence("HR-08", variant=variant, status=status, state=state,
                              arguments=self.rating_calls[-1][1])
                self.assertEqual(status, 200)
                self.assertIsNone(self.rating_calls[-1][1]["accepted_attempt_timestamps"])
                order, = state["orders"]
                self.assertIsNone(order["offered_at"])
                self.assertIsNone(order["accepted_at"])
                self.assertEqual(order["response_minutes"], 4 if variant == "missing_response" else None)
                self.assertEqual(state["saved"], state["expected"])

    async def test_hr09_reject_then_accept(self):
        await self.cascade(timeout=False)

    async def test_hr09_timeout_then_accept(self):
        await self.cascade(timeout=True)

    async def cascade(self, *, timeout):
        first_id = await self.contractor(latitude=55.1005)
        second_id = await self.contractor(latitude=55.1055, city=self.cities[first_id])
        request_id, assignment, first = await self.modern_offer(first_id)
        self.assertEqual(first["contractor_id"], first_id)
        variant = "rejection"
        if timeout:
            clock = first["expires_at"] + TICK
            with patch.object(assignment_service, "_utc_now", return_value=clock):
                if any(self.starting_counts.values()):
                    variant = "timeout_scoped_accept"
                    _, body = await self.http("POST", self.accept_path(assignment, first), expected=409)
                    self.assertEqual(body["detail"], "attempt_expired")
                else:
                    variant = "timeout_global_worker"
                    _, body = await self.http("POST", "/api/v1/assignments/process-timeouts", expected=200)
                    self.assertEqual(body["processed_assignment_ids"], [str(assignment["id"])])
        else:
            url = self.accept_path(assignment, first).removesuffix("/accept") + "/reject"
            await self.http("POST", url, payload={"reason": "synthetic rejection"}, expected=200)
        interim = await self.rows(request_id, "second attempt issued")
        attempts = sorted(interim["assignment_attempts"], key=lambda row: row["attempt_order"])
        initial, next_offer = attempts
        self.assertEqual((initial["status"], next_offer["status"]), ("timeout" if timeout else "rejected", "offered"))
        self.assertEqual(next_offer["contractor_id"], second_id)
        clock = next_offer["offered_at"] + timedelta(seconds=17)
        with patch.object(assignment_service, "_utc_now", return_value=clock):
            await self.http("POST", self.accept_path(assignment, next_offer), expected=200)
        accepted = await self.rows(request_id, "second attempt accepted")
        self.assertEqual((await self.complete(request_id, self.execution(accepted)[0]["deadline"] - TICK))[0], 200)
        defeated, winner = await self.dataset(first_id), await self.dataset(second_id)
        second = next(row for row in accepted["assignment_attempts"] if row["attempt_order"] == 2)
        self.evidence("HR-09", variant=variant, attempts=attempts, accepted=accepted,
                      winner=winner, other=defeated, events=self.events, writer_arguments=self.rating_calls,
                      winner_reaction_seconds=(second["responded_at"] - second["offered_at"]).total_seconds(),
                      selection_elapsed_seconds=(second["responded_at"] - first["offered_at"]).total_seconds())
        self.assertFalse(defeated["orders"])
        self.assertIsNone(defeated["saved"])
        order, = winner["orders"]
        self.assertEqual((order["offered_at"], order["accepted_at"]), (second["offered_at"], second["responded_at"]))
        self.assertEqual((order["accepted_at"] - order["offered_at"]).total_seconds(), 17)
        if timeout:
            self.assertGreater((order["accepted_at"] - first["offered_at"]).total_seconds(), 17)
        self.assertEqual(winner["saved"]["response_score"], 99.06)
        self.assertEqual(winner["saved"], winner["expected"])

    async def test_hr10_dynamic_order_and_tie_breaks(self):
        a = await self.contractor(latitude=55.1005)
        b = await self.contractor(latitude=55.1015)
        missing = await self.contractor(latitude=55.1025)
        explicit_neutral = await self.contractor(latitude=55.1035)
        history = payload(response_minutes=0, deadline_met=False, successful=False)
        await self.seed_orders(a, [history, payload(successful=False)])
        await self.seed_orders(b, [payload(response_minutes=12), payload(response_minutes=12)])
        await self.seed_orders(explicit_neutral, [payload(response_minutes=0)])
        for contractor in (a, b, explicit_neutral):
            await self.recalculate(contractor)
        ranking = RankingRequest(
            request_id=uuid4(), request_revision=1, service_type="towing", city="Synthetic",
            location_address="Synthetic pickup", destination_address="Synthetic destination",
            vehicle_category="passenger_car", location_lat=55.1, location_lon=37.2,
            destination_lat=55.12, destination_lon=37.23, wheels_locked=False, access_restricted=False,
            candidates=[RankingCandidateInput(contractor_id=value, company_name="Synthetic")
                        for value in (a, b, missing, explicit_neutral)],
        )
        coordinates = dict(zip((a, b, missing, explicit_neutral), (55.1005, 55.1015, 55.1025, 55.1035), strict=True))

        async def run(variant, times, candidates):
            @asynccontextmanager
            async def routes(settings):
                yield RoutingService(FixedETA({coordinates[key]: value for key, value in times.items()}))
            data = {key: await self.dataset(key) for key in times}
            expected = dynamic([(key, (data[key]["saved"] or {"score": 50})["score"], eta) for key, eta in times.items()])
            with patch("services.module3_ranking_client.create_configured_routing_service", routes):
                actual = await self.dispatch._ranking_client.rank_candidates(ranking.model_copy(update={
                    "candidates": [row for row in ranking.candidates if row.contractor_id in candidates],
                }))
            observed = [(row.contractor_id, row.score, row.eta_to_pickup_seconds, row.rank) for row in actual.candidates]
            self.evidence("HR-10", variant=variant, historical=data, expected=expected,
                          actual=actual.model_dump(mode="json"))
            self.assertEqual(actual.rules_version, "rating-v2")
            self.assertEqual(observed, [(row["contractor_id"], row["score"], row["eta"], rank)
                                        for rank, row in enumerate(expected, 1)])
            return [row[0] for row in observed]

        before = await run("before_completion_update_eta_and_identity_ties",
                           {a: 100, b: 200, missing: 150, explicit_neutral: 150}, (a, b, missing, explicit_neutral))
        await self.record(a, dict(order_id=history["order_id"], deadline_met=True, successful=True))
        after = await run("after_completion_update",
                          {a: 100, b: 200, missing: 150, explicit_neutral: 150}, (a, b, missing, explicit_neutral))
        self.assertNotEqual(before, after)
        equal_time = await run("equal_eta_on_neutral_records",
                               {missing: 100, explicit_neutral: 100}, (missing, explicit_neutral))
        self.assertEqual(equal_time, sorted((missing, explicit_neutral)))

    async def direct_actor(self, contractor, row, label):
        with self.acting(label):
            async with self.direct() as db:
                pid, isolation = (await db.execute(text(
                    "SELECT pg_backend_pid(), current_setting('transaction_isolation')"
                ))).one()
                try:
                    writer = ContractorRatingService(db)
                    if row is None:
                        await writer.recalculate_contractor(contractor)
                    else:
                        await writer.record_closed_order(contractor_id=contractor, **row)
                    await db.commit()
                except DBAPIError as error:
                    await db.rollback()
                    return dict(actor=label, pid=pid, isolation=isolation, outcome="rolled_back",
                                sqlstate=error.orig.sqlstate, exception=type(error.orig).__name__)
        return dict(actor=label, pid=pid, isolation=isolation, outcome="committed", sqlstate=None)

    async def direct_race(self, contractor, rows, reached, first_label):
        second_label = "B" if first_label == "A" else "A"
        for row in rows.values():
            if row is not None:
                self.order_keys.add((contractor, row["order_id"]))
        first_select = self.pause(first_label, reached)
        second_lock = self.pause(second_label, "contractors:before-scalar")
        first_commit = self.pause(first_label, "before-commit")
        async with self.tasks() as start:
            winner = start(self.direct_actor(contractor, rows[first_label], first_label))
            await first_select.reached.wait()
            first_select.resume.set()
            await first_commit.reached.wait()
            self.assertEqual(first_commit.pid, first_select.pid)
            loser = start(self.direct_actor(contractor, rows[second_label], second_label))
            await second_lock.reached.wait()
            second_lock.resume.set()
            locks = await self.wait_on(second_lock.pid, first_commit.pid, "writer waits before order/rating reads")
            self.assertFalse(any(actor == second_label and "contractor_orders" in sql
                                 for actor, sql in self.writer_statements))
            first_commit.resume.set()
            winners, losers = await asyncio.gather(winner, loser)
        self.assertEqual((winners["pid"], losers["pid"]), (first_commit.pid, second_lock.pid))
        self.assertEqual([actor["isolation"] for actor in (winners, losers)], ["read committed"] * 2)
        self.assertEqual([actor["outcome"] for actor in (winners, losers)], ["committed"] * 2)
        self.assertEqual([actor["sqlstate"] for actor in (winners, losers)], [None, None])
        self.assertEqual(self.sql_errors, [])
        return dict(first=first_label, first_result=winners, second_result=losers,
                    locks=[dict(row) for row in locks], sql_errors=self.sql_errors[:])

    async def test_hr11_same_order_insert_race(self):
        for first in ("A", "B"):
            self.writer_statements.clear()
            contractor = await self.contractor()
            a = payload(response_minutes=3, successful=True)
            b = a | {"response_minutes": 15, "successful": False}
            rows = dict(A=a, B=b)
            race = await self.direct_race(contractor, rows, "orders:after-select", first)
            committed = await self.dataset(contractor)
            retry_row = rows[race["second_result"]["actor"]]
            await self.record(contractor, retry_row)
            retry = await self.dataset(contractor)
            self.evidence("HR-11", race=race, committed=committed, retry=retry)
            self.assertEqual(committed["orders"], retry["orders"])
            order, = committed["orders"]
            self.assertEqual(order["response_minutes"], retry_row["response_minutes"])
            self.assertEqual(order["successful"], retry_row["successful"])
            self.assertEqual(committed["saved"], committed["expected"])
            self.assertEqual(retry["saved"], committed["saved"])

    async def test_hr12_first_rating_insert_race(self):
        for first in ("A", "B"):
            self.writer_statements.clear()
            self.sql_errors.clear()
            contractor = await self.contractor()
            rows = dict(A=payload(response_minutes=3, successful=True), B=payload(deadline_met=False))
            race = await self.direct_race(contractor, rows, "rating:after-get", first)
            committed = await self.dataset(contractor)
            self.assertEqual({row["order_id"] for row in committed["orders"]}, {row["order_id"] for row in rows.values()})
            self.assertEqual(committed["saved"], committed["expected"])
            self.assertEqual(committed["saved"]["evidence_orders"], 2)
            self.assertEqual(committed["saved"]["score"], 63.33)

            faulted = await self.contractor()
            row = payload(response_minutes=3, successful=True)
            self.fault = ("direct-first-rating-fault", "rating-write")
            try:
                with self.acting("direct-first-rating-fault"), self.assertRaises(fixtures.InjectedFailure):
                    await self.record(faulted, row)
            finally:
                self.fault = None
            rolled_back = await self.dataset(faulted)
            self.assertEqual((rolled_back["orders"], rolled_back["saved"]), ([], None))
            await self.record(faulted, row)
            retry = await self.dataset(faulted)
            self.assertEqual(len(retry["orders"]), 1)
            self.assertEqual(retry["saved"], retry["expected"])
            self.evidence("HR-12", race=race, committed=committed, rolled_back=rolled_back, retry=retry)

    async def test_hr13_existing_rating_concurrent_aggregation_invariant(self):
        for first in ("A", "B"):
            self.writer_statements.clear()
            contractor = await self.contractor()
            await self.seed_orders(contractor, [payload(response_minutes=0, successful=True),
                                                payload(response_minutes=30, deadline_met=False)])
            await self.recalculate(contractor)
            initial = await self.dataset(contractor)
            rows = dict(A=payload(response_minutes=3, deadline_met=True, successful=True),
                        B=payload(response_minutes=27, deadline_met=False, successful=False))
            race = await self.direct_race(contractor, rows, "rating:after-get", first)
            state = await self.dataset(contractor)
            self.evidence("HR-13", race=race, initial=initial, committed=state)
            self.assertEqual(len(state["orders"]), 4)
            self.assertEqual(state["saved"], state["expected"])
            self.assertEqual((state["saved"]["evidence_orders"], state["saved"]["score"]), (4, 50.0))

    async def test_hr13_direct_recalculate_shares_writer_lock(self):
        for first in ("A", "B"):
            self.writer_statements.clear()
            contractor = await self.contractor()
            await self.seed_orders(contractor, [payload(response_minutes=0)])
            initial = await self.dataset(contractor)
            race = await self.direct_race(contractor, dict(A=payload(response_minutes=30), B=None),
                                          "rating:after-get", first)
            final = await self.dataset(contractor)
            self.evidence("HR-13", variant="direct_recalculate", race=race, initial=initial, committed=final)
            self.assertEqual(final["saved"], final["expected"])
            self.assertEqual((final["saved"]["evidence_orders"], final["saved"]["score"]), (2, 50.0))

    async def test_hr13_recalculate_refreshes_loaded_orders_after_lock(self):
        contractor = await self.contractor()
        baseline = payload(response_minutes=0)
        another = payload(response_minutes=0)
        await self.seed_orders(contractor, [baseline, another])
        await self.recalculate(contractor)
        pending = payload(response_minutes=30)
        self.order_keys.add((contractor, pending["order_id"]))
        preload = self.pause("reader", "orders:after-select")
        publisher = self.pause("writer", "before-commit")
        lock = self.pause("reader", "contractors:before-scalar")

        async def recalculate():
            with self.acting("reader"):
                async with self.direct.begin() as db:
                    cached = (await db.execute(select(ContractorOrder).where(
                        ContractorOrder.contractor_id == contractor, ContractorOrder.order_id == baseline["order_id"],
                    ))).scalar_one()
                    self.assertEqual(cached.response_minutes, 0)
                    db.add(ContractorOrder(contractor_id=contractor, **pending))
                    # The cache entry must remain referenced while the writer waits on the production lock.
                    rating = await ContractorRatingService(db).recalculate_contractor(contractor)
                    return cached.response_minutes, rating.score

        async with self.tasks() as start:
            reader = start(recalculate())
            await preload.reached.wait()
            writer = start(self.direct_actor(contractor, baseline | {"response_minutes": 30}, "writer"))
            await publisher.reached.wait()
            preload.resume.set()
            await lock.reached.wait()
            lock.resume.set()
            locks = await self.wait_on(lock.pid, publisher.pid, "cached recalculate waits before pending ORM flush")
            self.assertFalse(any(actor == "reader" and sql.startswith("INSERT") for actor, sql in self.writer_statements))
            publisher.resume.set()
            written, refreshed = await asyncio.gather(writer, reader)
        state = await self.dataset(contractor)
        self.evidence("HR-13", variant="cached_orders_and_pending_flush", writer=written, refreshed=refreshed,
                      committed=state, locks=[dict(row) for row in locks])
        self.assertEqual(written["outcome"], "committed")
        self.assertEqual(refreshed, (30, 33.33))
        self.assertEqual(state["saved"]["evidence_orders"], 3)
        self.assertEqual(state["saved"], state["expected"])

    async def test_hr14_modern_concurrent_completion(self):
        for first in ("A", "B"):
            self.rating_calls.clear()
            self.sql_errors.clear()
            contractor = await self.contractor()
            requests = {"A": await self.workflow(contractor), "B": await self.workflow(contractor)}
            latest = requests["B"][1]
            row = next(item for item in latest["contractors"] if item["id"] == contractor)
            self.assertEqual(row["active_requests_count"], 2)
            self.assertTrue(all(before["assignments"][0]["reservation_state"] == "reserved"
                                for _, before in requests.values()))
            second = "B" if first == "A" else "A"

            def finish(label):
                request_id, before = requests[label]
                deadline = self.execution(before)[0]["deadline"]
                now = deadline - TICK if label == "A" else deadline + TICK
                return self.complete(request_id, now, actor=label)

            leading = self.pause(first, "before-commit")
            trailing = self.pause(second, "contractors:before-scalar")
            async with self.tasks() as start:
                a = start(finish(first))
                await leading.reached.wait()
                b = start(finish(second))
                await trailing.reached.wait()
                trailing.resume.set()
                locks = await self.wait_on(trailing.pid, leading.pid, "public completeness holds contractor row")
                leading.resume.set()
                outcomes = await asyncio.gather(a, b)
            saved = await self.dataset(contractor)
            snapshots = {label: await self.rows(request_id, f"committed result {label}")
                         for label, (request_id, _) in requests.items()}
            self.evidence("HR-14", first=first, outcomes=outcomes, before=latest, after=snapshots, dataset=saved,
                          locks=[dict(item) for item in locks], rating_calls=self.rating_calls, sql_errors=self.sql_errors)
            self.assertEqual([status for status, _ in outcomes], [200, 200])
            self.assertEqual(len(saved["orders"]), 2)
            self.assertEqual(saved["saved"], saved["expected"])
            self.assertEqual(saved["saved"]["evidence_orders"], 2)
            self.assertEqual(saved["saved"]["deadline_score"], 50)
            self.assertEqual(saved["saved"]["outcome_score"], 100)
            self.assertTrue(all(order["offered_at"] and order["accepted_at"] for order in saved["orders"]))
            for label, snapshot in snapshots.items():
                request, = snapshot["service_requests"]
                assignment, = snapshot["assignments"]
                execution, = self.execution(snapshot)
                self.assertEqual(execution["details"]["assignment_id"], str(assignment["id"]))
                self.assertEqual((request["status"], assignment["status"], assignment["reservation_state"]),
                                 ("completed", "completed", "released"))
                self.assertEqual(next(row["active_requests_count"] for row in snapshot["contractors"]
                                      if row["id"] == contractor), 0)

    async def test_hr15_failure_retry_and_durable_response_loss(self):
        contractor = await self.contractor()
        await self.seed_orders(contractor, [payload(response_minutes=9, successful=True)])
        await self.recalculate(contractor)
        request_id, before = await self.workflow(contractor)
        now = self.execution(before)[0]["deadline"] - TICK
        self.fault = ("existing-rating-fault", "rating-write")
        try:
            error, _ = await self.complete(request_id, now, actor="existing-rating-fault")
        finally:
            self.fault = None
        after_failure = await self.rows(request_id, "after rollback of existing rating")
        self.assertEqual(error, 500)
        self.assertIn(("existing-rating-fault", "rating-write"), self.faults_reached)
        self.assertEqual(self.persisted(before), self.persisted(after_failure))
        transport = LostResponse(app=app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://synthetic") as loss_client:
            with self.completion_at("lost-response", now), self.assertRaises(ResponseLost):
                await loss_client.post(f"{API}/{request_id}/complete")
        durable = await self.rows(request_id, "durable successful retry, lost response")
        retry, retry_body = await self.complete(request_id, now, actor="post-commit-replay")
        _, get_body = await self.http("GET", f"{API}/{request_id}", expected=200)
        after_replay = await self.rows(request_id, "committed state after replay")
        data = await self.dataset(contractor)
        self.evidence("HR-15", before=before, rollback=after_failure, fault_status=error,
                      discarded_response=transport.discarded_status, durable=durable,
                      replay_status=retry, replay_body=retry_body, get_status=get_body["status"], after_replay=after_replay,
                      dataset=data, writer_arguments=self.rating_calls)
        self.assertEqual((transport.discarded_status, retry, get_body["status"]), (200, 409, "completed"))
        self.assertEqual(self.persisted(durable), self.persisted(after_replay))
        self.assertEqual(len(self.rating_calls), 2)
        self.assert_completed(before, durable, before["assignments"][0], contractor, now)
        self.assertEqual(data["saved"], data["expected"])

    async def test_id01_uuid_full_lifecycle(self):
        contractor = await self.contractor()
        request_id, offer, accepted, complete, state, response = await self.timing_case(contractor)
        recommendation = await self.recommendation(request_id)
        assignment, = accepted["assignments"]
        execution, = self.execution(accepted)
        order, = state["orders"]
        identities = [offer["contractor_id"], str(accepted["service_requests"][0]["assigned_contractor_id"]),
                      assignment["assigned_contractor_id"], accepted["contractors"][0]["id"],
                      recommendation["candidates"][0]["contractor_id"], order["contractor_id"], response["contractor_id"],
                      *(item["event"]["contractor_id"] for item in self.events)]
        self.evidence("ID-01", accepted=accepted, completed=complete, data=state, recommendation=recommendation,
                      events=self.events, identities=identities)
        self.assertTrue(all(value == contractor for value in identities))
        self.assertEqual(execution["details"]["assignment_id"], str(assignment["id"]))
        self.assertEqual((assignment["reservation_state"], complete["assignments"][0]["reservation_state"]),
                         ("reserved", "released"))
        self.assertEqual((accepted["contractors"][0]["active_requests_count"],
                          complete["contractors"][0]["active_requests_count"]), (1, 0))

    async def test_id02_id03_non_uuid_lifecycle_and_capacity(self):
        invalid = await self.contractor("CTR-SYNTH-" + uuid4().hex[:12], capacity=1)
        request_id, _ = await self.intake(READY | {"city": self.cities[invalid]}, status="parsed")
        await self.assign(request_id, expected=200)
        state = await self.rows(request_id, "incompatible identity rejected at selection")
        assignment, = state["assignments"]
        data = await self.dataset(invalid)
        self.evidence("ID-02", state=state, dataset=data, events=self.events[:])
        self.assertEqual((assignment["status"], assignment["escalation_reason"]), ("escalated", "no_candidates"))
        self.assertEqual(assignment["escalation_details"]["rejected_counts"]["incompatible_contractor_identity"], 1)
        self.assertEqual(assignment["reservation_state"], "unknown")
        self.assertIsNone(state["service_requests"][0]["assigned_contractor_id"])
        self.assertEqual(state["assignment_attempts"], [])
        self.assertFalse(self.execution(state))
        self.assertEqual((data["orders"], data["saved"]), ([], None))

        valid = await self.contractor(capacity=1, latitude=55.1055, city=self.cities[invalid])
        second_id, accepted = await self.workflow(valid)
        done = await self.complete(second_id, self.execution(accepted)[0]["deadline"] - TICK)
        final = await self.rows(second_id, "valid peer completed")
        self.evidence("ID-03", variant="mixed", accepted=accepted, final=final, result=done)
        self.assertEqual(done[0], 200)
        self.assertEqual(accepted["assignments"][0]["assigned_contractor_id"], valid)
        self.assertEqual({row["id"]: row["active_requests_count"] for row in accepted["contractors"]},
                         {invalid: 0, valid: 1})
        self.assertEqual({row["id"]: row["active_requests_count"] for row in final["contractors"]},
                         {invalid: 0, valid: 0})

    async def test_id03_legacy_offer_is_blocked_then_cascades(self):
        for action in ("reject", "timeout"):
            valid = await self.contractor(capacity=1)
            invalid = await self.contractor("CTR-OLD-" + uuid4().hex[:12], capacity=1, city=self.cities[valid])
            request_id, assignment, offer = await self.modern_offer(valid)
            async with self.sessions.begin() as db:
                attempt = await db.get(AssignmentAttempt, offer["id"])
                attempt.contractor_id = invalid
                recommendation = await db.scalar(select(Recommendation).where(Recommendation.request_id == request_id))
                candidate, = recommendation.candidates
                recommendation.candidates = [
                    candidate | {"contractor_id": invalid},
                    candidate | {"contractor_id": valid, "rank": 2},
                ]
            before = await self.rows(request_id, "synthetic historical offer")
            path = self.accept_path(assignment, offer)
            clock = offer["offered_at"] + timedelta(seconds=1)
            with patch.object(assignment_service, "_utc_now", return_value=clock):
                blocked = await self.http("POST", path, expected=409)
            after = await self.rows(request_id, "blocked historical accept")
            self.assertEqual(blocked[1]["detail"], "incompatible_contractor_identity")
            self.assertEqual(self.persisted(before), self.persisted(after))
            self.assertFalse(self.execution(after))
            self.assertFalse(any(event["method"] == "notify_assigned" and event["event"]["request_id"] == str(request_id)
                                 for event in self.events))
            if action == "reject":
                clock = offer["offered_at"] + timedelta(seconds=2)
                with patch.object(assignment_service, "_utc_now", return_value=clock):
                    await self.http("POST", path.removesuffix("/accept") + "/reject", expected=200)
            else:
                clock = offer["expires_at"] + TICK
                with patch.object(assignment_service, "_utc_now", return_value=clock):
                    await self.http("POST", path, expected=409)
            next_offer = await self.rows(request_id, "legitimate historical cascade offer")
            attempt = next(row for row in next_offer["assignment_attempts"] if row["status"] == "offered")
            self.assertEqual(attempt["contractor_id"], valid)
            clock = attempt["offered_at"] + timedelta(seconds=1)
            with patch.object(assignment_service, "_utc_now", return_value=clock):
                await self.http("POST", self.accept_path(assignment, attempt), expected=200)
            accepted = await self.rows(request_id, "valid peer accepted")
            result = await self.complete(request_id, self.execution(accepted)[0]["deadline"] - TICK)
            final = await self.rows(request_id, "valid peer completed historical cascade")
            self.evidence("ID-03", variant="historical_" + action, before=before, blocked=blocked,
                          after=after, cascade=next_offer, result=result, final=final)
            self.assertEqual(result[0], 200)
            self.assertEqual(final["assignments"][0]["reservation_state"], "released")
            self.assertTrue(all(row["active_requests_count"] == 0 for row in final["contractors"]))

    async def test_id04_string_and_uuid_representations(self):
        values = {
            "lowercase": str(uuid4()), "uppercase": str(uuid4()).upper(), "unhyphenated": uuid4().hex,
            "non_uuid": "CTR-" + uuid4().hex[:8], "empty": "", "malformed": "invalid-" + uuid4().hex,
        }
        for variant, identity in values.items():
            dto = RankingCandidateInput(contractor_id=identity, company_name="Synthetic")
            contractor = await self.contractor(identity)
            request_id, _ = await self.intake(READY | {"city": self.cities[contractor]}, status="parsed")
            assign_status, assigned = await self.assign(request_id)
            before = await self.rows(request_id, "identity representation after assign")
            attempt = next((row for row in before["assignment_attempts"] if row["status"] == "offered"), None)
            accept = complete = None
            if attempt is not None:
                accept = await self.http("POST", self.accept_path(before["assignments"][0], attempt))
            accepted = await self.rows(request_id, "identity representation after accept")
            if accept is not None and accept[0] == 200:
                complete = await self.complete(request_id, self.execution(accepted)[0]["deadline"] - TICK)
            final = await self.rows(request_id, "identity representation final state")
            self.evidence("ID-04", variant=variant, raw_identity=identity, dto=dto.contractor_id,
                          parsed_uuid=assignment_contractor_uuid(identity), assign_status=assign_status, assigned=assigned,
                          accept=accept, complete=complete, accepted=accepted, final=final,
                          recommendation=await self.recommendation(request_id))
            if variant in {"lowercase", "uppercase", "unhyphenated"}:
                self.assertIsNotNone(complete)
                self.assertEqual(complete[0], 200)
                self.assertEqual(final["contractor_orders"][0]["contractor_id"], identity)
                self.assertEqual(final["assignment_attempts"][0]["contractor_id"], identity)
            else:
                self.assertEqual(assign_status, 200)
                self.assertIsNone(accept)
                self.assertEqual(final["assignments"][0]["escalation_details"]["rejected_counts"]
                                 ["incompatible_contractor_identity"], 1)

        shared_uuid = uuid4()
        keys = [str(shared_uuid), shared_uuid.hex.upper()]
        for key in keys:
            contractor = await self.contractor(key)
            request_id, accepted = await self.workflow(contractor)
            self.assertEqual(accepted["service_requests"][0]["assigned_contractor_id"], UUID(key))
            self.assertEqual((await self.complete(request_id, self.execution(accepted)[0]["deadline"] - TICK))[0], 200)
        states = [await self.dataset(key) for key in keys]
        self.evidence("ID-04", variant="same_uuid_distinct_raw_keys", states=states)
        for key, state in zip(keys, states, strict=True):
            order, = state["orders"]
            self.assertEqual(order["contractor_id"], key)
            self.assertEqual(state["saved"], state["expected"])

        oversized = "SYN-" + "x" * 61
        dto = RankingCandidateInput(contractor_id=oversized, company_name="Synthetic")
        try:
            await self.contractor(oversized)
        except DBAPIError as error:
            sqlstate = error.orig.sqlstate
        else:
            self.fail("Contractor.id accepted 65 characters")
        async with self.readers() as db:
            absent = await db.get(Contractor, oversized) is None
        self.evidence("ID-04", variant="too_long", dto_length=len(dto.contractor_id), sqlstate=sqlstate, absent=absent)
        self.assertEqual((sqlstate, absent), ("22001", True))

    async def test_hr_api_and_constraint_privacy(self):
        contractor = await self.contractor()
        request_id, before = await self.workflow(contractor)
        routes = sorted(path for path in app.openapi()["paths"] if "rating" in path or "complete" in path)
        paths = {
            "list": ("GET", "/api/v1/ratings/contractors"),
            "ingestion": ("POST", "/api/v1/ratings/closed-order"),
        }
        statuses = {}
        for label, (method, path) in paths.items():
            statuses[label], _ = await self.http(method, path, expected=404)
        marker = "STAB06E_CONSTRAINT_SYNTHETIC_" + "Z" * 260
        actor = "http-length-constraint"

        def invalidate(session, flush_context, instances):
            if self.actor.get() == actor:
                for row in session.new:
                    if isinstance(row, ContractorOrder):
                        row.cancellation_reason = marker

        event.listen(Session, "before_flush", invalidate)
        try:
            with logs() as sink:
                code, response = await self.complete(request_id, self.execution(before)[0]["deadline"] - TICK, actor=actor)
        finally:
            event.remove(Session, "before_flush", invalidate)
        hits = sink.hits([marker[:29], "INSERT INTO contractor_orders", "value too long"])
        outputs = sink.raw_stdout.getvalue() + sink.raw_stderr.getvalue() + str(response)
        leaked_marker = any(anchor in outputs for anchor in hits)
        after = await self.rows(request_id, "after privacy control")
        self.evidence("RATING-API", openapi_rating_related=routes, http_statuses=statuses, seed_via_openapi=any(
            "seed-demo" in path for path in app.openapi()["paths"]), failed_completion_status=code, safe_body=response,
            sql_errors=self.sql_errors, forbidden_sinks_hits=hits, stream_or_body_hit=leaked_marker,
            logging=[dict(logger=row["logger"], level=row["level"], exc_info=row["exc_info"])
                     for row in sink.records], before=before, after=after)
        self.assertEqual((code, response), (500, "Internal Server Error"))
        self.assertIn((actor, "22001"), self.sql_errors)
        self.assertFalse(leaked_marker)
        self.assertFalse(any(values for by_channel in hits.values() for values in by_channel.values()))
        self.assertEqual(self.persisted(before), self.persisted(after))

    async def test_hr06_independent_reaction_preservation_invariant(self):
        contractor = await self.contractor()
        request_id, accepted = await self.workflow(contractor)
        previous = payload(order_id=str(request_id), response_minutes=18,
                           offered_at=EPOCH, accepted_at=EPOCH + timedelta(minutes=18),
                           deadline_met=True, successful=True)
        await self.seed_orders(contractor, [previous])
        before = await self.dataset(contractor)
        result = await self.complete(request_id, self.execution(accepted)[0]["deadline"] - TICK)
        after = await self.dataset(contractor)
        self.evidence("HR-06", variant="independent_reaction_invariant", http_status=result[0],
                      before=before, after=after, writer_arguments=self.rating_calls)
        self.assertEqual(result[0], 200)
        fields = ("response_minutes", "offered_at", "accepted_at")
        self.assertEqual({key: after["orders"][0][key] for key in fields},
                         {key: before["orders"][0][key] for key in fields})

    async def test_hr07_direct_repeat_after_committed_response_loss(self):
        contractor = await self.contractor()
        row = payload(response_minutes=6, deadline_met=True, successful=True)

        async def service_caller():
            await self.record(contractor, row)
            raise ResponseLost

        with self.assertRaises(ResponseLost):
            await service_caller()
        durable = await self.dataset(contractor)
        await self.record(contractor, row)
        replay = await self.dataset(contractor)
        self.evidence("HR-07", variant="direct_caller_loses_response_after_commit", durable=durable, replay=replay)
        self.assertEqual(durable["orders"], replay["orders"])
        self.assertEqual(durable["saved"], replay["saved"])
        self.assertGreaterEqual(replay["rating_updated_at"], durable["rating_updated_at"])

    async def test_hr10_isolated_reaction_loss_changes_rank(self):
        contractor = await self.contractor(latitude=55.1005)
        competitor = await self.contractor(latitude=55.1055)
        lost = payload(response_minutes=30, deadline_met=True, successful=True)
        await self.seed_orders(contractor, [lost, payload(successful=True)])
        await self.seed_orders(competitor, [payload(response_minutes=7.5), payload(response_minutes=7.5)])
        for candidate in (contractor, competitor):
            await self.recalculate(candidate)
        request = RankingRequest(
            request_id=uuid4(), request_revision=1, service_type="towing", city="Synthetic",
            location_address="Synthetic pickup", destination_address="Synthetic destination",
            vehicle_category="passenger_car", location_lat=55.1, location_lon=37.2,
            destination_lat=55.12, destination_lon=37.23, wheels_locked=False, access_restricted=False,
            candidates=[RankingCandidateInput(contractor_id=value, company_name="Synthetic")
                        for value in (contractor, competitor)],
        )

        @asynccontextmanager
        async def routes(settings):
            yield RoutingService(FixedETA({55.1005: 100, 55.1055: 100}))

        async def compare():
            states = [await self.dataset(key) for key in (contractor, competitor)]
            expected = dynamic([(row["contractor_id"], row["expected"]["score"], 100) for row in states])
            with patch("services.module3_ranking_client.create_configured_routing_service", routes):
                response = await self.dispatch._ranking_client.rank_candidates(request)
            seen = [(row.contractor_id, row.score) for row in response.candidates]
            self.assertEqual(seen, [(row["contractor_id"], row["score"]) for row in expected])
            self.assertEqual(response.rules_version, "rating-v2")
            return dict(ranks=seen, data=states, expected=expected)

        before = await compare()
        await self.record(contractor, dict(order_id=lost["order_id"], deadline_met=True, successful=True,
                                           completed_at=EPOCH))
        after = await compare()
        self.evidence("HR-10", variant="isolated_reaction_change", before=before, after=after)
        self.assertEqual(before["ranks"][0][0], competitor)
        self.assertEqual(after["ranks"], before["ranks"])
        first = before["data"][0]["saved"]
        second = after["data"][0]["saved"]
        self.assertEqual(first, second)
        self.assertEqual((first["score"], after["ranks"][1][1]), (66.67, 86.67))
