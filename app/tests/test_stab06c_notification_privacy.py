"""Synthetic marker tests for the actual Module5/ASGI and watcher output paths."""
import asyncio
import logging
from types import SimpleNamespace
import traceback
from unittest.mock import Mock, patch

import asyncpg
import httpx
from sqlalchemy.exc import DBAPIError
from uvicorn.protocols.http.h11_impl import RequestResponseCycle

import stab06c_fixtures as fx
import main
from services import sla
from services.selection_contracts import NotificationServiceError, NotificationStage


def marks(case, *categories):
    return [f"SYNTH_{category}_STAB06C_{case}_" for category in categories]


async def uvicorn_asgi_boundary(scope, receive, send):
    """Reuse the pinned Uvicorn exception path with ASGI events and no listener."""
    cycle = object.__new__(RequestResponseCycle)
    cycle.scope = scope
    cycle.receive = receive
    cycle.logger = logging.getLogger("uvicorn.error")
    cycle.transport = Mock()
    cycle.response_started = False
    cycle.response_complete = False

    async def track(event):
        if event["type"] == "http.response.start":
            cycle.response_started = True
        if event["type"] == "http.response.body" and not event.get("more_body"):
            cycle.response_complete = True
        await send(event)

    cycle.send = track
    await cycle.run_asgi(main.app)


def matches(markers, **channels):
    return {key: [marker for marker in markers if marker in value] for key, value in channels.items()}


def summaries(sink):
    return [dict(logger=row["logger"], level=row["level"], template=row["template"],
                 exc_info=row["exc_info"]) for row in sink.records]


def stimuli(sink, wanted):
    return matches(wanted, formatter_stderr=sink.stderr.getvalue(), stdout=sink.raw_stdout.getvalue(),
                   stderr=sink.raw_stderr.getvalue())


class NotificationPrivacy(fx.DiagnosticFixture):
    def assert_private_sinks(self, sink, markers):
        for marker, channels in sink.hits(markers).items():
            for channel, loggers in channels.items():
                self.assertEqual(loggers, [], (marker, channel))
        self.assertEqual(stimuli(sink, markers), {"formatter_stderr": [], "stdout": [], "stderr": []})
        self.assertFalse(any(row["exc_info"] for row in sink.records))

    async def privacy_accept(self, case, markers, *, direct=False, database_error=False, nested=False):
        request_id, contractors, assignment = await self.open_offer()
        original = self.notifications.notify_assigned
        exceptions = {}

        async def fail(*args, **kwargs):
            if database_error:
                failure = DBAPIError(
                    'SELECT :synthetic /* ' + markers[0] + ' */',
                    {"synthetic": markers[1]}, asyncpg.CheckViolationError(markers[2]),
                    hide_parameters=True,
                )
                self.assertNotIn(markers[1], str(failure))
                self.assertTrue(all(marker in str(failure) for marker in (markers[0], markers[2])))
                raise failure
            if nested:
                try:
                    raise ValueError(markers[1])
                except ValueError as cause:
                    raise RuntimeError(markers[0]) from cause
            raise ValueError(markers[0])

        async def record(db, event):
            try:
                return await original(db, event)
            except NotificationServiceError as exc:
                exceptions.update(matches(
                    markers, wrapper=str(exc), repr=repr(exc), cause=str(exc.__cause__),
                    context=str(exc.__context__), traceback="".join(traceback.format_exception(exc)),
                ))
                self.assertEqual(exc.stage, NotificationStage.NOTIFY_ASSIGNED)
                self.assertIsNone(exc.__cause__)
                self.assertIsNone(exc.__context__)
                raise

        with fx.logs() as sink:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=uvicorn_asgi_boundary),
                                         base_url="http://synthetic") as client:
                if direct:
                    with patch.object(self.notifications, "notify_assigned", side_effect=fail):
                        response = await client.post(self.transition_url(assignment, "accept"))
                else:
                    with patch.object(self.notifications, "notify_assigned", side_effect=record), patch.object(
                        sla, "start_control", side_effect=fail
                    ):
                        response = await client.post(self.transition_url(assignment, "accept"))
        committed = await self.committed(request_id, contractors)
        leaks = sink.hits(markers)
        stream = stimuli(sink, markers)
        self.observe(case, request_id=request_id, synthetic_markers=markers, inner_exception=exceptions,
                     records=summaries(sink), record_matches=leaks, stream_matches=stream,
                     exposure=matches(markers, http=response.text, persisted=str(committed)),
                     http=[response.status_code, response.text], committed=committed, direct=direct,
                     database_error=database_error)
        self.assertEqual((response.status_code, response.text), (500, "Internal Server Error"))
        self.assert_private_sinks(sink, markers)
        self.assertFalse(any(exceptions.values()))
        if not direct:
            self.assertTrue(any(
                all(value in row["message"] for value in (str(request_id), str(assignment["id"]),
                    "code=module5_notify_assigned_failed", "stage=notify_assigned",
                    "category=database" if database_error else "category=unexpected"))
                for row in sink.records
            ))
        self.assertFalse(any(marker in response.text or marker in str(committed) for marker in markers))
        self.assertEqual(committed["assignments"][0]["reservation_state"], "unknown")
        self.assertEqual(committed["sla"], [])
        return stream, sink

    async def test_prv01_exception_message_must_not_reach_asgi_log(self):
        markers = marks("PRV01", "SECRET_TOKEN")
        stream, _ = await self.privacy_accept("PRV-01", markers)
        self.assertEqual(stream["formatter_stderr"], [], "synthetic exception message appears in formatted ASGI log")

    async def test_prv02_outer_message_and_nested_cause(self):
        markers = marks("PRV02", "PROVIDER_BODY", "EXCEPTION_CAUSE")
        stream, _ = await self.privacy_accept("PRV-02", markers, nested=True)
        self.assertEqual(stream["formatter_stderr"], [], "formatted ASGI log includes synthetic exception chain")

    async def test_prv03_direct_dbapi(self):
        markers = marks("PRV03_DIRECT", "SQL_STATEMENT", "SQL_PARAMETER", "DB_PASSWORD")
        stream, sink = await self.privacy_accept("PRV-03", markers, direct=True, database_error=True)
        self.assertEqual(stream["formatter_stderr"], [])
        self.assertTrue(any("Ошибка PostgreSQL" in row["message"] for row in sink.records))

    async def test_prv03_wrapped_dbapi(self):
        markers = marks("PRV03_WRAPPED", "SQL_STATEMENT", "SQL_PARAMETER", "DB_PASSWORD")
        stream, _ = await self.privacy_accept("PRV-03", markers, database_error=True)
        self.assertEqual(stream["formatter_stderr"], [], "wrapped DBAPI error reaches formatted ASGI log")

    async def watcher_once(self, runner, extra=()):
        waits = []

        async def one_sleep(delay):
            waits.append(delay)
            if len(waits) == 2:
                raise asyncio.CancelledError()

        with patch.object(main, "asyncio", SimpleNamespace(sleep=one_sleep, CancelledError=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                async with asyncio.timeout(5):
                    await runner(*extra)
        self.assertEqual(len(waits), 2)

    async def test_prv04_timeout_watcher(self):
        marker, = marks("PRV04_TIMEOUT", "EXCEPTION_CAUSE")
        request_id, _, _ = await self.open_offer()
        time = (await self.committed(request_id))["assignments"][0]["window_expires_at"]

        with self.scope_timeouts(request_id), fx.logs() as sink, patch.object(
            main, "AssignmentService", return_value=self.assignment
        ), patch(
            "services.assignment_service._utc_now", return_value=time
        ), patch.object(sla, "register_escalation", side_effect=RuntimeError(marker)):
            await self.watcher_once(main._assignment_timeout_watcher)
        state = await self.committed(request_id)
        self.observe("PRV-04", watcher="assignment_timeout", synthetic_markers=[marker], records=summaries(sink),
                     record_matches=sink.hits([marker]), stream_matches=stimuli(sink, [marker]), committed=state)
        self.assertEqual(state["attempts"][0]["status"], "offered")
        self.assertEqual(state["sla"], [])
        self.assert_private_sinks(sink, [marker])
        self.assertTrue(any(all(value in row["message"] for value in
                                ("assignment_timeout failed", "code=module5_notify_escalation_failed",
                                 str(request_id))) for row in sink.records))
        with self.scope_timeouts(request_id), fx.logs() as success, patch.object(
            main, "AssignmentService", return_value=self.assignment
        ), patch(
            "services.assignment_service._utc_now", return_value=time
        ):
            await self.watcher_once(main._assignment_timeout_watcher)
        recovered = await self.committed(request_id)
        self.assertEqual(recovered["assignments"][0]["status"], "escalated")
        self.assertTrue(any("assignment_timeout processed" in row["message"] for row in success.records))

    async def test_prv04_execution_and_clarification_watchers(self):
        results = []
        for watcher, target, method in (
            (main._sla_overdue_watcher, sla, "process_execution_overdue"),
            (main._clarification_watcher, main.clarification_service, "process_clarifications"),
        ):
            marker, = marks(method.upper(), "RAW_REQUEST")
            with fx.logs() as sink, patch.object(target, method, side_effect=ValueError(marker)) as injected:
                await self.watcher_once(watcher)
            self.assertEqual(injected.await_count, 1)
            self.assert_private_sinks(sink, [marker])
            self.assertTrue(any("failed category=unexpected" in row["message"] for row in sink.records))
            stream = stimuli(sink, [marker])
            results.append(stream["formatter_stderr"])
            self.observe("PRV-04", watcher=watcher.__name__, synthetic_markers=[marker], records=summaries(sink),
                         record_matches=sink.hits([marker]), stream_matches=stream)
        self.assertEqual(results, [[], []], "watchers format sensitive synthetic exception content")

    async def test_prv04_dispatch_recovery_preserves_safe_telemetry(self):
        marker, = marks("PRV04_RECOVERY", "EXCEPTION_CAUSE")
        request_id, contractors = await self.card()
        async def fail_offer(db, event):
            try:
                raise RuntimeError(marker)
            except RuntimeError as cause:
                raise NotificationServiceError(NotificationStage.SEND_OFFER) from cause

        with patch.object(self.notifications, "send_offer", side_effect=fail_offer):
            http = await self.client.post(f"{fx.REQUESTS}/{request_id}/assign")
            await self.expire_lease(request_id)
            with fx.logs() as sink:
                await self.run_recovery(request_id)
        state = await self.committed(request_id, contractors)
        recovery_logs = [row for row in sink.records if row["logger"] == "services.dispatch_recovery"]
        stream = stimuli(sink, [marker])
        self.observe("PRV-04", watcher="dispatch_recovery", synthetic_markers=[marker], records=summaries(sink),
                     record_matches=sink.hits([marker]), stream_matches=stream, committed=state,
                     failure_messages=[row["message"] for row in recovery_logs])
        self.assertEqual(http.status_code, 500)
        self.assert_private_sinks(sink, [marker])
        self.assertTrue(any(str(request_id) in row["message"] and "NotificationServiceError" in row["message"]
                            and f'revision={state["request"]["revision"]}' in row["message"]
                            for row in recovery_logs))

    async def test_prv05_local_offer_confirmation_and_rollback(self):
        address, raw, phone = marks("PRV05", "CUSTOMER_ADDRESS", "RAW_REQUEST", "CUSTOMER_PHONE")
        original = self.notifications.send_offer
        observed = []

        async def observe_fields(db, offer):
            event = offer.model_copy(update={"contact_phone": phone, "estimated_price": 123.45})
            observed.append(dict(address=event.location_address, phone=event.contact_phone, price=event.estimated_price,
                                 eta=event.eta_to_pickup_seconds, request_id=event.request_id))
            return await original(db, event)

        with fx.logs() as sink, patch.object(self.notifications, "send_offer", side_effect=observe_fields):
            request_id, contractors = await self.card(location_address=address, raw_text=raw)
            assigned = await self.client.post(f"{fx.REQUESTS}/{request_id}/assign")
            self.assertEqual(assigned.status_code, 200, assigned.text)
            async with self.commit_failure(request_id, "contractor_accepted"):
                failed = await self.client.post(self.transition_url(assigned.json(), "accept"))
        state = await self.committed(request_id, contractors)
        markers = [address, phone, raw]
        stream = stimuli(sink, markers)
        self.observe("PRV-05", synthetic_markers=markers, observed=observed,
                     records=[row["message"] for row in sink.records], record_matches=sink.hits(markers),
                     stream_matches=stream, committed=state, http=[assigned.status_code, failed.status_code])
        self.assertEqual(observed[0]["address"], address)
        self.assertEqual(stream["formatter_stderr"], [])
        self.assertEqual(failed.status_code, 500)
        self.assert_private_sinks(sink, markers)
        self.assertTrue(any("подготовлен оффер persistence=pending_commit" in row["message"] for row in sink.records))
        self.assertTrue(any("подготовлен контроль исполнения persistence=pending_commit" in row["message"]
                            for row in sink.records))
        self.assertFalse(any("открыт контроль исполнения" in row["message"] for row in sink.records))
        self.assertEqual(state["sla"], [])
        self.assertEqual(state["assignments"][0]["reservation_state"], "unknown")

    async def test_prv06_capture_calibration_and_safe_failure(self):
        marker, = marks("PRV06", "CALIBRATION_ONLY")
        sink = fx.RecordSink()
        private_logger = logging.Logger("stab06c.calibration")
        private_logger.addHandler(sink)
        private_logger.info("synthetic capture calibration %s", marker)
        self.assertIn(marker, sink.stderr.getvalue())
        self.assertEqual(sink.hits([marker])[marker]["args"], ["stab06c.calibration"])

        request_id, _ = await self.card()
        await self.client.post(f"{fx.REQUESTS}/{request_id}/assign")
        with fx.logs() as safe:
            response = await self.client.post(f"{fx.REQUESTS}/{request_id}/assign")
        state = await self.committed(request_id)
        self.observe("PRV-06", synthetic_markers=[marker], calibration=sink.hits([marker]),
                     safe_http=[response.status_code, response.json()], committed=state,
                     safe_logs=summaries(safe))
        self.assertEqual((response.status_code, response.json()), (409, {"detail": "dispatch_already_started"}))
        self.assertEqual(state["operation"]["status"], "completed")
