import json
from datetime import UTC, datetime
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

import httpx
from pydantic import SecretStr, ValidationError

from schemas.routing import RoutePoint, RouteStatus, RoutingFailure, RoutingRequest
from services.routing import RoutingService, YandexRouter, create_routing_service
from test_request_processing import app


FIXTURE = Path(__file__).resolve().parents[2] / "mock_data/sample_routing_request.json"
DEMO = json.loads(FIXTURE.read_text(encoding="utf-8"))
ROUTING_URL = "/api/v1/routing/plan"


def provider_response(*, status="OK", mode="truck"):
    return httpx.Response(200, json={
        "traffic_type": "realtime",
        "route": {"legs": [{
            "status": status,
            "steps": [
                {"mode": mode, "length": 41.5, "duration": 5},
                {"mode": mode, "length": 159.5, "duration": 15},
            ] if status == "OK" else [],
        }]},
    })


class RoutingInputTest(TestCase):
    def test_invalid_coordinate_and_vehicle_profiles(self):
        for field, value in (
            ("height_m", 0),
            ("length_m", float("inf")),
            ("weight_t", 6),
            ("axle_weight_t", 4),
        ):
            with self.subTest(field=field), self.assertRaises(ValidationError):
                truck = {**DEMO["truck"], "empty_profile": {**DEMO["truck"]["empty_profile"], field: value}}
                RoutingRequest.model_validate({**DEMO, "truck": truck})
        with self.assertRaises(ValidationError):
            RoutePoint(latitude=91, longitude=30.4)


class RoutingServiceTest(IsolatedAsyncioTestCase):
    def setUp(self):
        self.input = RoutingRequest.model_validate(DEMO)

    def service(self, handler):
        transport = httpx.MockTransport(handler)
        return RoutingService(YandexRouter(SecretStr("test-key"), transport, timeout_seconds=1))

    async def test_profiles_in_order_and_step_totals(self):
        seen = []

        def send(request):
            seen.append(request.url.params)
            return provider_response()

        loaded = self.input.truck.loaded_profile.model_copy(update={"axle_weight_t": 2.5})
        data = self.input.model_copy(update={"truck": self.input.truck.model_copy(update={"loaded_profile": loaded})})
        before = datetime.now(UTC).timestamp()
        plan = await self.service(send).plan(data)
        after = datetime.now(UTC).timestamp()
        self.assertEqual(plan.status, RouteStatus.OK)
        self.assertEqual(plan.provider, "yandex")
        self.assertEqual(len(seen), 2)
        approach, tow = seen
        self.assertEqual(approach["waypoints"], "59.9732,30.4023|59.9635,30.4165")
        self.assertEqual(tow["waypoints"], "59.9635,30.4165|59.9472,30.4338")
        self.assertNotIn("departure_time", approach)
        self.assertIn(int(tow["departure_time"]), range(int(before) + 320, int(after) + 322))
        self.assertEqual((approach["weight"], tow["weight"]), ("3.2", "4.7"))
        self.assertEqual((approach["height"], tow["height"]), ("2.6", "3.2"))
        self.assertNotIn("axle_weight", approach)
        self.assertEqual(tow["axle_weight"], "2.5")
        for params in seen:
            self.assertEqual((params["mode"], params["apikey"]), ("truck", "test-key"))
            self.assertEqual((params["max_weight"], params["width"], params["length"]), ("5.0", "2.2", "6.5"))
        for leg in (plan.approach, plan.tow):
            self.assertEqual((leg.distance_meters, leg.duration_seconds, leg.traffic_type), (201, 20, "realtime"))

    async def test_missing_fields_make_no_provider_requests(self):
        service = self.service(lambda request: self.fail("Unexpected Yandex request"))
        plan = await service.plan(RoutingRequest(pickup=self.input.pickup))
        self.assertEqual(plan.status, RouteStatus.NEEDS_CLARIFICATION)
        self.assertEqual(plan.missing_fields, ("destination", "truck.position", "truck.empty_profile", "truck.loaded_profile"))
        self.assertIsNone(plan.approach)

    async def test_no_route_on_either_leg(self):
        for failed_leg in ("approach", "tow"):
            with self.subTest(failed_leg=failed_leg):
                results = iter(
                    [provider_response(status="FAIL")] if failed_leg == "approach"
                    else [provider_response(), provider_response(status="FAIL")]
                )
                service = self.service(lambda request: next(results))
                plan = await service.plan(self.input)
                self.assertEqual((plan.status, plan.failed_leg, plan.reason), (
                    RouteStatus.NO_ROUTE, failed_leg, RoutingFailure.NO_ROUTE,
                ))
                self.assertIsNone(plan.tow)
                self.assertEqual(plan.approach is None, failed_leg == "approach")
                self.assertIsNone(next(results, None))

    async def test_provider_errors_are_distinct_and_safe(self):
        for code, reason in (
            (401, RoutingFailure.AUTHENTICATION),
            (429, RoutingFailure.RATE_LIMIT),
            (400, RoutingFailure.REQUEST_REJECTED),
            (503, RoutingFailure.UNAVAILABLE),
        ):
            with self.subTest(code=code):
                service = self.service(lambda request: httpx.Response(code, text=str(request.url)))
                plan = await service.plan(self.input)
                self.assertEqual((plan.status, plan.failed_leg, plan.reason), (RouteStatus.PROVIDER_ERROR, "approach", reason))
                self.assertNotIn("test-key", plan.model_dump_json())

    async def test_transport_timeout_is_reported(self):
        def send(request):
            raise httpx.ReadTimeout(str(request.url), request=request)

        plan = await self.service(send).plan(self.input)
        self.assertEqual((plan.status, plan.reason), (RouteStatus.PROVIDER_ERROR, RoutingFailure.TIMEOUT))
        self.assertNotIn("test-key", plan.model_dump_json())

    async def test_malformed_response_and_driving_fallback_are_rejected(self):
        for response in (httpx.Response(200, text="invalid JSON"), provider_response(mode="driving")):
            with self.subTest(response=response):
                plan = await self.service(lambda request: response).plan(self.input)
                self.assertEqual((plan.status, plan.reason), (RouteStatus.PROVIDER_ERROR, RoutingFailure.INVALID_RESPONSE))

    async def test_mock_mode_is_deterministic(self):
        async with create_routing_service("mock") as service:
            first = await service.plan(self.input)
            second = await service.plan(self.input)
        self.assertEqual(first, second)
        self.assertEqual((first.status, first.provider), (RouteStatus.OK, "mock"))
        self.assertGreater(first.approach.distance_meters, 0)
        self.assertGreater(first.tow.duration_seconds, 0)


class RoutingEndpointTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://synthetic",
        ))

    async def test_demo_requires_explicit_enablement(self):
        with patch("routers.routing.settings.ROUTING_DEMO_ENABLED", False):
            response = await self.client.post(ROUTING_URL, json=DEMO)
        self.assertEqual((response.status_code, response.json()), (404, {"detail": "routing_demo_disabled"}))

    async def test_mock_demo_success_and_clarification(self):
        with (
            patch("routers.routing.settings.ROUTING_DEMO_ENABLED", True),
            patch("routers.routing.settings.ROUTING_PROVIDER", "mock"),
        ):
            success = await self.client.post(ROUTING_URL, json=DEMO)
            missing = await self.client.post(ROUTING_URL, json={**DEMO, "destination": None})
            invalid = await self.client.post(ROUTING_URL, json={**DEMO, "pickup": {"latitude": -200}})
        self.assertEqual(success.status_code, 200)
        self.assertEqual(success.json()["status"], "ok")
        self.assertEqual(success.json()["provider"], "mock")
        self.assertEqual(missing.status_code, 200)
        self.assertEqual(missing.json()["status"], "needs_clarification")
        self.assertEqual(missing.json()["missing_fields"], ["destination"])
        self.assertEqual(invalid.status_code, 422)

    async def test_yandex_without_key_fails_without_using_mock(self):
        with (
            patch("routers.routing.settings.ROUTING_DEMO_ENABLED", True),
            patch("routers.routing.settings.ROUTING_PROVIDER", "yandex"),
            patch("routers.routing.settings.YANDEX_ROUTER_API_KEY", None),
        ):
            response = await self.client.post(ROUTING_URL, json=DEMO)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"detail": "provider_not_configured"})
