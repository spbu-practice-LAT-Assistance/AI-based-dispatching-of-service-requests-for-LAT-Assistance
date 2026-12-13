import asyncio
from datetime import datetime
from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

from pydantic import ValidationError
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import DBAPIError

import seed_contractors
import test_stab06d_geometry_dispatch as geometry
from models.assignment import Assignment, AssignmentAttempt
from models.contractor import Contractor, ContractorOrder, ContractorRating, ContractorServicePrice
from schemas.contractor_rating import RankedCandidate, RatingCandidate, RankingDiagnostics
from schemas.routing import RouteEstimate, RouteLeg, RoutePlan, RouteStatus, RoutingFailure, TowTruck
from services.contractor_rating import ContractorRatingService, estimate_execution_price
from stab06c_fixtures import DiagnosticFixture, REQUESTS
from stab06e_oracle import historical
from stab07g_regression.diagnostic_common import wait_blocked
from stab08r_oracle import order, price_from_legs


def amount(value):
    return Decimal(str(value)) if value is not None else None


class RatingV2Numerics(TestCase):
    def test_tariff_and_estimate_validation_and_json_roundtrip(self):
        for value in (None, Decimal("0"), Decimal("17.905"), Decimal("99999999.99")):
            with self.subTest(value=value):
                candidate = RatingCandidate(contractor_id="a", truck_id="truck", truck=TowTruck(),
                                            base_price=value, price_per_minute=value)
                ranked = RankedCandidate(contractor_id="a", truck_id="truck", rank=1,
                                         score=70, eta_to_pickup_seconds=90, estimated_price=value)
                for model in (candidate, ranked):
                    self.assertEqual(type(model).model_validate_json(model.model_dump_json()), model)
                    self.assertEqual(model.contractor_id, "a")
                    self.assertEqual(model.truck_id, "truck")
                self.assertEqual(amount(candidate.base_price), value)
                self.assertEqual(amount(candidate.price_per_minute), value)
                self.assertEqual(amount(ranked.estimated_price), value)
        for value in (-0.01, float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value):
                for name in ("base_price", "price_per_minute"):
                    with self.assertRaises(ValidationError):
                        RatingCandidate(contractor_id="a", truck=TowTruck(), **{name: value})
                with self.assertRaises(ValidationError):
                    RankedCandidate(contractor_id="a", rank=1, score=70, eta_to_pickup_seconds=90,
                                    estimated_price=value)
        diagnostic = RankingDiagnostics(route_status=RouteStatus.OK,
                                        routing_failures={"tow": {RoutingFailure.NO_ROUTE: 1}})
        self.assertEqual(RankingDiagnostics.model_validate_json(diagnostic.model_dump_json()), diagnostic)

    @staticmethod
    def plan(approach, tow):
        return RoutePlan(
            status=RouteStatus.OK, provider="mock",
            approach=RouteLeg(distance_meters=420, duration_seconds=approach, profile=geometry.EMPTY),
            tow=RouteLeg(distance_meters=1120, duration_seconds=tow, profile=geometry.LOADED),
        )

    def test_team_price_against_independent_oracle(self):
        examples = (
            ("100", "9", 120, 300),
            ("13.29", "7.89", 30.5, 97.5),
            ("0", "7.89", 30.25, 30.75),
            ("13.29", "0", 5, 7),
            ("0", "0", 1, 200),
            (None, "5", 120, 300),
            ("5", None, 120, 300),
            (None, None, 120, 300),
            ("99999999.98", "0.01", 30, 30),
        )
        for base, rate, approach, tow in examples:
            with self.subTest(base=base, rate=rate):
                candidate = RatingCandidate(contractor_id="a", truck=TowTruck(), base_price=base, price_per_minute=rate)
                expected = price_from_legs(base, rate, approach, tow)
                self.assertEqual(amount(estimate_execution_price(candidate, self.plan(approach, tow))), expected)
                self.assertIsNone(estimate_execution_price(candidate, self.plan(approach, tow).model_copy(update={"tow": None})))
        half_cent = RatingCandidate(contractor_id="a", truck=TowTruck(), base_price="2.675", price_per_minute=0)
        self.assertEqual(estimate_execution_price(half_cent, self.plan(0, 0)), 2.67)

    def test_nonpersistable_price_is_unknown_and_zero_rate_still_works(self):
        candidate = RatingCandidate(contractor_id="a", truck=TowTruck(), base_price="99999999.99",
                                    price_per_minute="0.01")
        self.assertIsNone(estimate_execution_price(candidate, self.plan(30, 30)))
        self.assertIsNone(estimate_execution_price(candidate, self.plan(1e308, 1e308)))
        zero_rate = candidate.model_copy(update={"price_per_minute": 0.0})
        self.assertEqual(estimate_execution_price(zero_rate, self.plan(1e308, 1e308)), 99_999_999.99)


class SecondsRouter(geometry.ControlledRouter):
    """Supply synthetic route legs through the accepted MockRouter interface."""

    def __init__(self, approaches, tow_seconds=90.5, **failures):
        super().__init__(**failures)
        self.approaches = approaches
        self.tow_seconds = tow_seconds

    async def route(self, start, end, profile, *, departure_at=None):
        await super().route(start, end, profile, departure_at=departure_at)
        seconds = self.approaches[start.latitude] if departure_at is None else self.tow_seconds
        result = RouteEstimate(distance_meters=731, duration_seconds=seconds)
        self.calls[-1]["result"] = result.model_dump()
        return result


class RatingV2Postgres(DiagnosticFixture):
    latitude = staticmethod(geometry.GeometryDiagnostics.latitude)
    request_case = geometry.GeometryDiagnostics.request_case
    trace_dispatch = geometry.GeometryDiagnostics.trace_dispatch
    assign = geometry.GeometryDiagnostics.assign
    operator = geometry.GeometryDiagnostics.operator

    async def remove_fixture(self, request_ids, contractor_ids):
        async with self.sessions.begin() as db:
            await db.execute(delete(ContractorOrder).where(ContractorOrder.contractor_id.in_(contractor_ids)))
        await super().remove_fixture(request_ids, contractor_ids)

    async def tariffs(self, ids, prices, scores=()):
        async with self.sessions.begin() as db:
            for contractor, pair in zip(ids, prices):
                if pair is not None:
                    db.add(ContractorServicePrice(contractor_id=contractor, service_type="towing",
                                                  base_price=Decimal(pair[0]), price_per_minute=Decimal(pair[1])))
            for contractor, score in zip(ids, scores):
                db.add(ContractorRating(contractor_id=contractor, score=score))

    def router(self, *approaches, **kwargs):
        return SecondsRouter({self.latitude(i): seconds for i, seconds in enumerate(approaches)}, **kwargs)

    async def dispatch(self, rid, ids, router):
        async with self.trace_dispatch(rid, ids, router=router) as trace:
            result = await self.assign(rid)
        self.assertEqual(result["status"], 200, result)
        return result, trace

    def assert_rank(self, trace, expected):
        response, = trace["ranking_output"]
        self.assertEqual(response["rules_version"], "rating-v2")
        actual = [(row["contractor_id"], row["truck_id"], amount(row["score"]),
                   row["eta_to_pickup_seconds"], amount(row["estimated_price"]))
                  for row in response["candidates"]]
        self.assertEqual(actual, expected)
        self.assertEqual([row["rank"] for row in response["candidates"]], list(range(1, len(expected) + 1)))
        self.assertTrue(all(0 <= row[2] <= 140 for row in actual))

    async def test_rv01_rv02_rv03_rv09_rv10_rank_change_and_public_price_lifecycle(self):
        rid, ids, _ = await self.request_case(({}, {}, {}))
        prices = (("210", "7.50"), ("100", "5.20"), ("170", "6.25"))
        scores = (60, 67, 55)
        approaches = (30.5, 80.5, 50.5)
        await self.tariffs(ids, prices, scores)
        router = self.router(*approaches)
        async with self.trace_dispatch(rid, ids, router=router) as trace:
            assigned = await self.assign(rid)
            self.assertEqual(assigned["status"], 200, assigned)
            issued = await self.committed(rid, ids)
            accepted = await self.client.post(self.transition_url(assigned["body"], "accept"))
            self.assertEqual(accepted.status_code, 200, accepted.text)
            before_complete = await self.committed(rid, ids)
            completed = await self.client.post(f"{REQUESTS}/{rid}/complete")
            self.assertEqual(completed.status_code, 200, completed.text)
        rows = [(cid, None, historical_points, eta, price_from_legs(*tariff, eta, router.tow_seconds))
                for cid, historical_points, eta, tariff in zip(ids, scores, approaches, prices, strict=True)]
        expected = order(rows)
        old_winner = order([(*row[:-1], None) for row in rows])[0][0]
        self.assertEqual(old_winner, ids[0])
        self.assertEqual(expected[0][0], ids[1])
        self.assert_rank(trace, expected)
        self.assertCountEqual([row["leg"] for row in router.calls], ["approach", "tow"] * 3)
        by_id = dict(zip(ids, prices, strict=True))
        for ranked in trace["ranking_output"][0]["candidates"]:
            self.assertEqual((amount(ranked["base_price"]), amount(ranked["price_per_minute"])),
                             tuple(map(Decimal, by_id[ranked["contractor_id"]])))
        self.assertEqual(issued["recommendations"][0]["candidates"], trace["ranking_output"][0]["candidates"])
        winner, _, _, _, estimated = expected[0]
        attempt, = issued["attempts"]
        self.assertEqual((attempt["contractor_id"], attempt["estimated_price"]), (winner, estimated))
        self.assertEqual((trace["send_offer"][0]["contractor_id"], amount(trace["send_offer"][0]["estimated_price"])),
                         (winner, estimated))
        self.assertEqual(amount(trace["notify_assigned"][0]["estimated_price"]), estimated)
        self.assertEqual(before_complete["assignments"][0]["reservation_state"], "reserved")
        self.assertEqual(before_complete["capacity"][winner], 1)
        final = await self.committed(rid, ids)
        self.assertEqual(final["assignments"][0]["reservation_state"], "released")
        self.assertEqual(final["capacity"][winner], 0)
        async with self.sessions() as db:
            assignment = await db.get(Assignment, final["assignments"][0]["id"])
            saved_attempt = await db.get(AssignmentAttempt, attempt["id"])
            saved_order = await db.scalar(select(ContractorOrder).where(ContractorOrder.order_id == str(rid)))
            saved_rating = await db.get(ContractorRating, winner)
            self.assertEqual((assignment.assigned_contractor_id, assignment.assigned_price), (winner, estimated))
            self.assertEqual((saved_attempt.base_price, saved_attempt.price_per_minute),
                             tuple(map(Decimal, by_id[winner])))
            self.assertIsInstance(saved_order.completed_at, datetime)
            self.assertEqual((saved_order.offered_at, saved_order.accepted_at),
                             (saved_attempt.offered_at, saved_attempt.responded_at))
            self.assertGreaterEqual(saved_order.accepted_at, saved_order.offered_at)
            expected_rating, _ = historical([dict(
                order_id=str(rid), offered_at=saved_attempt.offered_at, accepted_at=saved_attempt.responded_at,
                deadline_met=saved_order.deadline_met, successful=True,
            )])
            self.assertTrue(saved_order.successful)
            self.assertEqual({key: getattr(saved_rating, key) for key in expected_rating}, expected_rating)
        self.observe("RV-01/02/03/09/10", expected_order=expected, former_winner=old_winner, stored_price=estimated,
                     reservation=final["assignments"][0]["reservation_state"])

    async def test_rv04_rv05_equal_zero_and_unknown_prices(self):
        for prices in ((("100", "0"), ("100", "0"), None), (None, ("0", "0"), None)):
            with self.subTest(prices=prices):
                rid, ids, _ = await self.request_case(({}, {}, {}))
                await self.tariffs(ids, prices)
                _, trace = await self.dispatch(rid, ids, self.router(30, 30, 30))
                expected = order([(cid, None, 50, 30, Decimal(pair[0]) if pair else None)
                                  for cid, pair in zip(ids, prices, strict=True)])
                self.assert_rank(trace, expected)
                self.assertEqual([row[0] for row in expected], sorted(ids))
                self.assertEqual([row[2] for row in expected], [70] * 3)
                self.observe("RV-04/05", expected_order=expected)

    async def test_rv06_rv08_profile_and_mixed_route_failures_keep_healthy_identity(self):
        rid, ids, _ = await self.request_case(({}, {"empty_profile": {}}, {}, {}))
        await self.tariffs(ids, (("132", "4"), ("0", "0"), ("1", "1"), ("2", "2")))
        router = self.router(20, 20, 20, 20, approach_fail={self.latitude(2): RoutingFailure.NO_ROUTE},
                             tow_fail={self.latitude(3): RoutingFailure.TIMEOUT})
        _, trace = await self.dispatch(rid, ids, router)
        self.assert_rank(trace, [(ids[0], None, Decimal(70), 20, price_from_legs(132, 4, 20, router.tow_seconds))])
        diagnostic = trace["ranking_output"][0]["diagnostics"]
        self.assertEqual(diagnostic["invalid_contractor_profile"], 1)
        self.assertEqual(diagnostic["route_status"], RouteStatus.OK)
        self.assertEqual(diagnostic["routing_failures"], {"approach": {"no_route": 1}, "tow": {"provider_timeout": 1}})
        self.observe("RV-06/08", diagnostics=diagnostic)

    async def test_rv07_all_failed_preserves_safe_operator_diagnostics(self):
        rid, ids, _ = await self.request_case(({},))
        await self.tariffs(ids, (("100", "5"),))
        router = self.router(20, tow_fail={self.latitude(0): RoutingFailure.UNAVAILABLE})
        _, trace = await self.dispatch(rid, ids, router)
        state = await self.committed(rid, ids)
        self.assertFalse(state["attempts"])
        self.assertFalse(trace["send_offer"])
        details = state["sla"][0]["details"]["ranking_diagnostics"]
        self.assertEqual(details["routing_failures"], {"tow": {"provider_unavailable": 1}})
        self.assertEqual(details["provider_failure_code"], "provider_unavailable")
        operator = await self.operator(rid)
        self.assertEqual(operator["cases"][0]["details"]["ranking_diagnostics"], details)
        self.assertNotIn("location_address", str(details))
        self.observe("RV-07", diagnostics=details)

    async def test_rv11_concurrent_writers_commit_one_consistent_history(self):
        _, (cid,), _ = await self.request_case(({},))
        ready = asyncio.Future()
        async def second_writer():
            async with self.sessions.begin() as db:
                ready.set_result(await db.scalar(select(func.pg_backend_pid())))
                await ContractorRatingService(db).record_closed_order(
                    contractor_id=cid, order_id="rv11-second", response_minutes=5, successful=True)

        task = None
        try:
            async with self.sessions.begin() as db:
                holder = await db.scalar(select(func.pg_backend_pid()))
                await ContractorRatingService(db).record_closed_order(
                    contractor_id=cid, order_id="rv11-first", response_minutes=9, successful=False)
                task = asyncio.create_task(second_writer())
                actor = await asyncio.wait_for(ready, 3)
                blocked = await wait_blocked(self.sessions, holder, actor)
                self.assertIn(holder, blocked["blockers"])
            await asyncio.wait_for(task, 5)
        finally:
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        async with self.sessions() as db:
            rows = list(await db.scalars(select(ContractorOrder).where(ContractorOrder.contractor_id == cid)))
            self.assertEqual({row.order_id for row in rows}, {"rv11-first", "rv11-second"})
            expected, _ = historical([dict(order_id="rv11-first", response_minutes=9, successful=False),
                                      dict(order_id="rv11-second", response_minutes=5, successful=True)])
            saved = await db.get(ContractorRating, cid)
            self.assertEqual({key: getattr(saved, key) for key in expected}, expected)
        self.observe("RV-11", expected=expected, serialization=blocked)

    async def test_rv12_seed_refuses_rewriting_tariff_rating_or_capacity(self):
        _, (cid,), _ = await self.request_case(({"active_requests_count": 1},))
        await self.tariffs([cid], (("313.37", "7.05"),))
        async with self.sessions.begin() as db:
            writer = ContractorRatingService(db)
            for index in range(2):
                await writer.record_closed_order(contractor_id=cid, order_id=f"rv12-{index}",
                                                 response_minutes=3, successful=False)

        async def readback():
            async with self.sessions() as db:
                contractor = await db.get(Contractor, cid)
                tariff = await db.scalar(select(ContractorServicePrice).where(ContractorServicePrice.contractor_id == cid))
                rating = await db.get(ContractorRating, cid)
                return contractor.active_requests_count, tariff.base_price, tariff.price_per_minute, rating.score, rating.updated_at

        before = await readback()
        for _ in range(2):
            with patch.object(seed_contractors, "async_session", self.sessions), self.assertRaises(seed_contractors.SeedRefusedError):
                await seed_contractors.seed_contractors()
            self.assertEqual(await readback(), before)
        self.assertEqual(before[:4], (1, Decimal("313.37"), Decimal("7.05"), 45))
        self.observe("RV-12", capacity=before[0], tariff=before[1:3], score=before[3])

    async def test_rv13_rv14_public_geometry_and_service_still_block_claim(self):
        for fields, coordinates, expected in (
            ({}, {"destination_lat": None, "destination_lon": None}, "route_geometry_required"),
            ({"service_type": "jump_start"}, None, "request_not_ready"),
        ):
            with self.subTest(expected=expected):
                rid, ids, intake = await self.request_case(({},), coordinates=coordinates, **fields)
                self.assertEqual(intake["create"]["status"], 201, intake)
                self.assertEqual(intake["parse"]["status"], 200, intake)
                response = await self.assign(rid)
                self.assertEqual(response["status"], 409)
                detail = response["body"]["detail"]
                self.assertEqual(detail["code"] if isinstance(detail, dict) else detail, expected)
                saved = await self.committed(rid, ids)
                self.assertIsNone(saved["operation"])
                self.assertFalse(saved["assignments"] or saved["recommendations"])
                self.observe("RV-13/14", outcome=detail)

    async def test_rv15_postgresql_numeric_capacity_and_route_price_overflow(self):
        rid, ids, _ = await self.request_case(({}, {}))
        await self.tariffs(ids, (("99999999.99", "0.01"), ("99999999.99", "0")))
        result, trace = await self.dispatch(rid, ids, self.router(30, 30))
        self.assert_rank(trace, order([(ids[0], None, 50, 30, None),
                                      (ids[1], None, 50, 30, Decimal("99999999.99"))]))
        self.assertEqual(trace["ranking_output"][0]["diagnostics"]["unrepresentable_estimated_price"], 1)
        self.assertTrue(result["body"]["attempts"])
        for raw, expected in (("99999999.99", "99999999.99"), ("123.456", "123.46")):
            async with self.sessions() as db:
                actual = await db.scalar(text("SELECT CAST(CAST(:value AS text) AS numeric(10,2))"), {"value": raw})
                self.assertEqual(actual, Decimal(expected))
        async with self.sessions() as db:
            with self.assertRaises(DBAPIError) as raised:
                await db.scalar(text("SELECT CAST(CAST(:value AS text) AS numeric(10,2))"), {"value": "99999999.995"})
            self.assertEqual(raised.exception.orig.sqlstate, "22003")
        self.observe("RV-15", overflow_count=1, postgres_sqlstate="22003")
