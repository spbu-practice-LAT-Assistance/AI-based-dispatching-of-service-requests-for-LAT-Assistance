"""STAB-06D routing contracts with synthetic HTTP responses and no TCP."""
import asyncio
from datetime import UTC, datetime, timedelta
import json
import logging
import math
from unittest import IsolatedAsyncioTestCase, TestCase

import httpx
from pydantic import SecretStr, ValidationError
from schemas.routing import RouteEstimate, RoutePoint, RoutingFailure, RoutingRequest, RouteStatus, TowTruck, TruckProfile
from services.routing import MockRouter, OpenRouteServiceRouter, RoutingError, RoutingService, YandexRouter

PICKUP = RoutePoint(latitude=55.1, longitude=37.2)
DESTINATION = RoutePoint(latitude=55.12, longitude=37.23)
START = RoutePoint(latitude=55.1005, longitude=37.2005)
EMPTY = TruckProfile(height_m=2.6, width_m=2.2, length_m=6.0, weight_t=3.0, axle_weight_t=1.5)
LOADED = TruckProfile(height_m=3.2, width_m=2.2, length_m=6.0, weight_t=4.5, max_weight_t=6.0)
KEY = "stab06d-synthetic-http-key"


def emit(test, case, **result):
    print("STAB06D_OBSERVATION " + json.dumps(
        dict(case=case, test_id=test.id(), **result), default=str, ensure_ascii=False, allow_nan=False,
    ), flush=True)


def provider_response(provider, distance=1260.5, duration=125.25):
    if provider == "yandex":
        return {"route": {"legs": [{"status": "OK", "steps": [
            {"mode": "truck", "length": distance, "duration": duration},
        ]}]}, "traffic_type": "forecast"}
    return {"routes": [{"summary": {"distance": distance, "duration": duration}}],
            "metadata": {"query": {"profile": "driving-hgv"}}}


def spherical_distance(start, end):
    # Independent vector geometry on a sphere. MockRouter uses haversine.
    def unit(point):
        lat, lon = map(math.radians, (point.latitude, point.longitude))
        return math.cos(lat) * math.cos(lon), math.cos(lat) * math.sin(lon), math.sin(lat)

    left, right = unit(start), unit(end)
    chord = math.sqrt(sum((a - b) ** 2 for a, b in zip(left, right, strict=True)))
    return 2 * math.asin(chord / 2) * 6_371_000


class RoutingContracts(IsolatedAsyncioTestCase):
    async def test_rt01_rt03_mock_zero_near_and_two_legs(self):
        service = RoutingService(MockRouter())
        for label, point in (("normal", START), ("zero", PICKUP),
                             ("near", RoutePoint(latitude=55.100001, longitude=37.2))):
            plan = await service.plan(RoutingRequest(
                pickup=PICKUP, destination=DESTINATION, truck=TowTruck(
                    position=point, empty_profile=EMPTY, loaded_profile=LOADED,
                ),
            ))
            distances = spherical_distance(point, PICKUP), spherical_distance(PICKUP, DESTINATION)
            emit(self, "RT-01/02/03", variant=label, plan=plan.model_dump(mode="json"),
                 expected_meters=distances, expected_seconds=[distance * 3600 / 30000 for distance in distances])
            self.assertEqual(plan.status, RouteStatus.OK)
            for leg, distance in zip((plan.approach, plan.tow), distances, strict=True):
                self.assertAlmostEqual(leg.distance_meters, distance, places=6)
                self.assertAlmostEqual(leg.duration_seconds, distance * 3600 / 30000, places=6)

    async def test_rt04_rt06_adapter_requests_and_errors(self):
        for provider, router_type in (("yandex", YandexRouter), ("openrouteservice", OpenRouteServiceRouter)):
            no_route = (200, {"route": {"legs": [{"status": "FAIL"}]}}) if provider == "yandex" else (
                404, {"error": {"code": 2009}},
            )
            fixtures = [
                ("ok", 200, provider_response(provider), None),
                ("zero", 200, provider_response(provider, 0, 0), None),
                ("no_route", *no_route, RoutingFailure.NO_ROUTE),
                ("401", 401, {}, RoutingFailure.AUTHENTICATION),
                ("403", 403, {}, RoutingFailure.AUTHENTICATION),
                ("429", 429, {}, RoutingFailure.RATE_LIMIT),
                ("400", 400, {}, RoutingFailure.REQUEST_REJECTED),
                ("404_with_unknown_body", 404, {}, RoutingFailure.REQUEST_REJECTED),
                ("503", 503, {}, RoutingFailure.UNAVAILABLE),
                ("invalid_json", 200, b"{broken", RoutingFailure.INVALID_RESPONSE),
                ("invalid_shape", 200, {}, RoutingFailure.INVALID_RESPONSE),
                ("negative", 200, provider_response(provider, -1), RoutingFailure.INVALID_RESPONSE),
                ("negative_duration", 200, provider_response(provider, 1, -1), RoutingFailure.INVALID_RESPONSE),
                ("nonfinite", 200, json.dumps(provider_response(provider, math.inf)).encode(), RoutingFailure.INVALID_RESPONSE),
                ("timeout_exception", 0, None, RoutingFailure.TIMEOUT),
                ("timeout_boundary", 0, None, RoutingFailure.TIMEOUT),
                ("connect_error", 0, None, RoutingFailure.UNAVAILABLE),
            ]
            if provider == "openrouteservice":
                fixtures.append(("unsnappable", 404, {"error": {"code": 2010}}, RoutingFailure.NO_ROUTE))
            for variant, status, body, expected in fixtures:
                with self.subTest(provider=provider, variant=variant):
                    requests = []
                    cancelled = []

                    async def handler(request):
                        params = dict(request.url.params)
                        auth = (params.pop("apikey", None) if provider == "yandex" else
                                request.headers.get("Authorization"))
                        requests.append(dict(method=request.method, host=request.url.host, path=request.url.path,
                                             params=params, payload=json.loads(request.content) if request.content else None,
                                             synthetic_auth_matches=auth == KEY))
                        if variant == "timeout_exception":
                            raise httpx.ReadTimeout("synthetic message", request=request)
                        if variant == "connect_error":
                            raise httpx.ConnectError("synthetic message", request=request)
                        if variant == "timeout_boundary":
                            try:
                                await asyncio.Event().wait()
                            finally:
                                cancelled.append(True)
                        if isinstance(body, bytes):
                            return httpx.Response(status, content=body)
                        return httpx.Response(status, json=body)

                    async with httpx.MockTransport(handler) as transport:
                        router = router_type(SecretStr(KEY), transport, timeout_seconds=0.03)
                        departure = datetime.now(UTC) + timedelta(hours=1)
                        if expected is None:
                            route = await router.route(START, PICKUP, EMPTY, departure_at=departure)
                            outcome = route.model_dump(mode="json")
                            self.assertEqual((route.distance_meters, route.duration_seconds),
                                             (0, 0) if variant == "zero" else (1260.5, 125.25))
                        else:
                            with self.assertRaises(RoutingError) as caught:
                                await router.route(START, PICKUP, EMPTY, departure_at=departure)
                            outcome = caught.exception.reason.value
                            self.assertEqual(caught.exception.reason, expected)
                            self.assertNotIn("synthetic message", str(caught.exception))
                            self.assertNotIn(KEY, str(caught.exception))
                    row, = requests
                    self.assertTrue(row["synthetic_auth_matches"])
                    if provider == "yandex":
                        self.assertEqual(row["method"], "GET")
                        self.assertEqual(row["params"]["waypoints"], "55.1005,37.2005|55.1,37.2")
                        self.assertEqual(row["params"]["mode"], "truck")
                        self.assertEqual(row["params"]["departure_time"], str(math.ceil(departure.timestamp())))
                    else:
                        self.assertEqual(row["method"], "POST")
                        self.assertEqual(row["payload"]["coordinates"], [[37.2005, 55.1005], [37.2, 55.1]])
                        self.assertEqual(row["payload"]["units"], "m")
                        self.assertEqual(row["payload"]["options"]["vehicle_type"], "hgv")
                    self.assertEqual(bool(cancelled), variant == "timeout_boundary")
                    emit(self, "RT-04/05/06", provider=provider, variant=variant, request=row, outcome=outcome,
                         http_status=status or None, timeout_cleanup=bool(cancelled))

    async def test_rt04_invalid_routing_input_and_measures(self):
        for lat, lon in ((None, 1), (91, 1), (0, -181), (math.nan, 0), (0, math.inf), (-math.inf, 0)):
            with self.assertRaises(ValidationError) as caught:
                RoutePoint(latitude=lat, longitude=lon)
            emit(self, "RT-04", variant="point_validation", coordinates=[str(lat), str(lon)],
                 errors=[row["type"] for row in caught.exception.errors()])
        for distance, duration in ((-1, 0), (0, -1), (math.inf, 0), (0, math.nan)):
            with self.assertRaises(ValidationError):
                RouteEstimate(distance_meters=distance, duration_seconds=duration)


class RankingDiagnosticCompatibility(TestCase):
    def test_legacy_ranking_response_without_diagnostics(self):
        from schemas.selection_contracts import RankingResponse

        response = RankingResponse.model_validate({"rules_version": "rating-v1", "candidates": []})
        self.assertEqual(response.candidates, [])
        self.assertIsNone(response.diagnostics)
