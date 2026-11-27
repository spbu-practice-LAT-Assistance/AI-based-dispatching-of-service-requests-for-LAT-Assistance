import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import Mock, patch

from alembic import command
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, make_url, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from nlp_config import NLPSettings


DATABASE_URL = os.environ.get("LAT_PROCESSING_TEST_DATABASE_URL")
SYNTHETIC_RAW_TEXT = "Учебное обращение для проверки транзакций"
SYNTHETIC_FAILURE_DETAIL = "synthetic-private-provider-detail"


with (
    patch.dict(NLPSettings.model_config, {"env_file": None}),
    patch.dict("os.environ", {"DATABASE_URL": "postgresql+asyncpg://synthetic@localhost/synthetic"}, clear=True),
):
    import database
    from main import app
    from models import RequestStatusHistory
    from models.request import RequestStatus, ServiceRequest, SourceChannel
    from services.request_history import record_status_transition
    from services.request_processing import (
        AttemptConflictCode, ProcessingAttemptConflict, ProcessingFailure, ProcessingRequestNotFound,
        ProcessingStorageUnavailable, RequestProcessingService,
    )


class RequestProcessingPolicyTest(IsolatedAsyncioTestCase):
    def test_invalid_timeout_does_not_open_a_session(self):
        sessions = Mock()
        for value in (0, -1, 121, True, float("inf"), float("nan"), "20"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "^invalid_nlp_timeout$"):
                    RequestProcessingService(sessions, nlp_timeout_seconds=value)
        sessions.begin.assert_not_called()

    async def test_only_fixed_failure_codes_are_accepted(self):
        sessions = Mock()
        service = RequestProcessingService(sessions, nlp_timeout_seconds=20)
        with self.assertRaisesRegex(ValueError, "^invalid_processing_failure$") as rejected:
            await service.fail_attempt(None, SYNTHETIC_FAILURE_DETAIL)
        self.assertNotIn(SYNTHETIC_FAILURE_DETAIL, str(rejected.exception))
        sessions.begin.assert_not_called()

    async def test_unavailable_storage_has_its_own_safe_error(self):
        sessions = Mock()
        sessions.begin.side_effect = ConnectionRefusedError(SYNTHETIC_FAILURE_DETAIL)
        service = RequestProcessingService(sessions, nlp_timeout_seconds=20)
        with self.assertRaisesRegex(ProcessingStorageUnavailable, "^storage_unavailable$") as failure:
            await service.start_attempt(uuid.uuid4())
        self.assertNotIn(SYNTHETIC_FAILURE_DETAIL, str(failure.exception))
        self.assertTrue(failure.exception.__suppress_context__)


class RequestProcessingPostgresFixture(IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        url = make_url(DATABASE_URL)
        socket = url.query.get("host")
        local_socket = isinstance(socket, str) and Path(socket).is_absolute()
        local_tcp = not socket and url.host in {"127.0.0.1", "::1", "localhost"} and url.port is not None
        if (
            url.drivername != "postgresql+asyncpg" or url.database != "lat_processing_test"
            or url.username != "lat_processing_test" or not (local_socket or local_tcp)
            or set(url.query) - {"host"}
        ):
            raise ValueError("Use a dedicated local lat_processing_test database and role")
        cls.url = url
        engine = create_async_engine(url, hide_parameters=True)
        with patch.object(database, "engine", engine):
            command.upgrade(Config(str(Path(__file__).resolve().parents[1] / "alembic.ini")), "head")

    async def asyncSetUp(self):
        self.engine = create_async_engine(
            self.url, hide_parameters=True,
            connect_args={"server_settings": {"application_name": f"lat_processing_{uuid.uuid4().hex}"}},
        )
        self.addAsyncCleanup(self.engine.dispose)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.service = RequestProcessingService(self.sessions, nlp_timeout_seconds=20)

    async def create_request(self, status=RequestStatus.NEW, **overrides):
        async with self.sessions.begin() as db:
            request = ServiceRequest(
                **{"raw_text": SYNTHETIC_RAW_TEXT, "revision": 4, "source_channel": SourceChannel.API, **overrides},
            )
            db.add(request)
            await record_status_transition(db, request, status, "synthetic_seed")
            await db.flush()
            return request.id

    async def snapshot(self, request_id):
        async with self.sessions() as db:
            request = await db.get(ServiceRequest, request_id)
            events = await db.scalars(select(RequestStatusHistory).where(
                RequestStatusHistory.request_id == request_id,
            ).order_by(RequestStatusHistory.sequence))
            fields = {
                name: getattr(request, name) for name in (
                    "raw_text", "status", "revision", "validated_revision", "attempt_id", "attempt_started_at",
                    "attempt_expires_at", "processing_error", "missing_fields", "conflicts", "parsed_data",
                    "field_sources", "ai_confidence_score", "service_type", "issue_type", "issue_description", "city",
                    "vehicle_brand", "vehicle_model", "vehicle_vin", "execution_conditions", "equipment_requirements",
                )
            }
            history = [(event.sequence, event.from_status, event.to_status, event.reason_code, event.revision)
                       for event in events]
        return fields, history

    async def db_time(self):
        async with self.sessions() as db:
            return await db.scalar(select(func.clock_timestamp()))

    async def adjust_attempt(self, request_id, **overrides):
        async with self.sessions.begin() as db:
            request = await db.get(ServiceRequest, request_id, with_for_update=True)
            for key, value in overrides.items():
                setattr(request, key, value)

    async def expire(self, request_id):
        now = await self.db_time()
        await self.adjust_attempt(request_id, attempt_started_at=now - timedelta(seconds=2),
                                  attempt_expires_at=now - timedelta(seconds=1))

    async def wait_for_row_waiters(self, count):
        async with asyncio.timeout(5), self.sessions() as db:
            while True:
                oldest = await db.scalar(text("""
                    SELECT min(xact_start) FROM pg_stat_activity
                    WHERE datname = current_database() AND wait_event_type = 'Lock'
                      AND application_name = current_setting('application_name')
                    HAVING count(*) >= :count
                """), {"count": count})
                if oldest is not None:
                    return oldest
                await asyncio.sleep(0.01)
                await db.rollback()  # Refresh the transaction-local statistics snapshot.

    @asynccontextmanager
    async def commit_failure(self, request_id, reason_code):
        test_id = uuid.uuid4().hex
        function_name = f"reject_history_{test_id}"
        trigger_name = f"reject_event_{test_id}"
        # The database defers this constraint trigger to COMMIT. Both values are test fixtures.
        async with self.engine.begin() as db:
            await db.execute(text(f"""
                CREATE FUNCTION {function_name}() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    IF NEW.request_id = '{request_id}' AND NEW.reason_code = '{reason_code}' THEN
                        RAISE EXCEPTION '{SYNTHETIC_FAILURE_DETAIL}';
                    END IF;
                    RETURN NEW;
                END;
                $$
            """))
            await db.execute(text(f"""
                CREATE CONSTRAINT TRIGGER {trigger_name} AFTER INSERT ON request_status_history
                DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION {function_name}()
            """))
        try:
            yield
        finally:
            async with self.engine.begin() as db:
                await db.execute(text(f"DROP TRIGGER {trigger_name} ON request_status_history"))
                await db.execute(text(f"DROP FUNCTION {function_name}()"))


@skipUnless(DATABASE_URL, "Set LAT_PROCESSING_TEST_DATABASE_URL for isolated PostgreSQL tests")
class RequestProcessingPostgresTest(RequestProcessingPostgresFixture):
    async def test_start_commits_detached_snapshot_postgresql_time_and_history(self):
        request_id = await self.create_request()
        before = await self.db_time()
        # The service also supports sessions which expire ORM attributes after commit.
        service = RequestProcessingService(async_sessionmaker(self.engine), nlp_timeout_seconds=20)
        attempt = await service.start_attempt(request_id)
        after = await self.db_time()
        self.assertEqual(attempt.key.request_id, request_id)
        self.assertEqual(attempt.key.revision, 4)
        self.assertIsInstance(attempt.key.attempt_id, uuid.UUID)
        self.assertEqual(attempt.raw_text, SYNTHETIC_RAW_TEXT)
        self.assertNotIn(SYNTHETIC_RAW_TEXT, repr(attempt))
        self.assertLessEqual(before, attempt.started_at)
        self.assertLessEqual(attempt.started_at, after)
        self.assertEqual(attempt.expires_at - attempt.started_at, timedelta(seconds=35))
        fields, history = await self.snapshot(request_id)
        self.assertEqual(fields["status"], RequestStatus.PARSING)
        self.assertEqual(fields["attempt_id"], attempt.key.attempt_id)
        self.assertEqual(fields["attempt_started_at"], attempt.started_at)
        self.assertEqual(fields["attempt_expires_at"], attempt.expires_at)
        self.assertEqual(history[-1], (2, RequestStatus.NEW, RequestStatus.PARSING, "processing_started", 4))

    async def test_allowed_reprocessing_invalidates_previous_readiness(self):
        for status in (RequestStatus.PARSED, RequestStatus.NEEDS_CLARIFICATION, RequestStatus.PROCESSING_ERROR):
            with self.subTest(status=status):
                request_id = await self.create_request(
                    status, validated_revision=4, missing_fields=["city"], conflicts=[],
                    processing_error={"code": "provider_timeout"}, parsed_data={"city": "Учебноград"},
                )
                await self.service.start_attempt(request_id)
                fields, history = await self.snapshot(request_id)
                self.assertEqual(fields["revision"], 4)
                for path in ("validated_revision", "missing_fields", "conflicts", "processing_error"):
                    self.assertIsNone(fields[path])
                self.assertEqual(fields["parsed_data"], {"city": "Учебноград"})
                self.assertEqual(history[-1], (2, status, RequestStatus.PARSING, "processing_started", 4))

    async def test_forbidden_statuses_and_an_existing_assignment_are_unchanged(self):
        for status, extras in (
            (RequestStatus.DISPATCHING, {}), (RequestStatus.ASSIGNED, {}), (RequestStatus.IN_PROGRESS, {}),
            (RequestStatus.COMPLETED, {}), (RequestStatus.CANCELLED, {}), (RequestStatus.ESCALATED, {}),
            (RequestStatus.PARSED, {"assigned_contractor_id": uuid.uuid4()}),
        ):
            with self.subTest(status=status):
                request_id = await self.create_request(status, **extras)
                original = await self.snapshot(request_id)
                with self.assertRaises(ProcessingAttemptConflict) as conflict:
                    await self.service.start_attempt(request_id)
                self.assertEqual(conflict.exception.code, AttemptConflictCode.NOT_PARSEABLE)
                self.assertEqual(await self.snapshot(request_id), original)

    async def test_nonexistent_request_returns_a_safe_typed_error(self):
        with self.assertRaisesRegex(ProcessingRequestNotFound, "^request_not_found$"):
            await self.service.start_attempt(uuid.uuid4())

    async def test_second_start_is_rejected_without_renewing_the_attempt(self):
        request_id = await self.create_request()
        await self.service.start_attempt(request_id)
        original = await self.snapshot(request_id)
        with self.assertRaises(ProcessingAttemptConflict) as conflict:
            await self.service.start_attempt(request_id)
        self.assertEqual(conflict.exception.code, AttemptConflictCode.ACTIVE)
        self.assertEqual(await self.snapshot(request_id), original)

    async def test_two_independent_transactions_compete_for_the_same_row(self):
        request_id = await self.create_request()
        tasks = []
        try:
            async with self.sessions.begin() as holder:
                await holder.get(ServiceRequest, request_id, with_for_update=True)
                tasks = [asyncio.create_task(self.service.start_attempt(request_id)) for _ in range(2)]
                await self.wait_for_row_waiters(2)
                released_after = await holder.scalar(select(func.clock_timestamp()))
        finally:
            outcomes = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=5)
        attempts = [outcome for outcome in outcomes if not isinstance(outcome, BaseException)]
        conflicts = [outcome for outcome in outcomes if isinstance(outcome, ProcessingAttemptConflict)]
        self.assertEqual(len(attempts), 1)
        self.assertEqual([conflict.code for conflict in conflicts], [AttemptConflictCode.ACTIVE])
        attempt = attempts[0]
        self.assertGreaterEqual(attempt.started_at, released_after)
        fields, history = await self.snapshot(request_id)
        self.assertEqual(fields["attempt_id"], attempt.key.attempt_id)
        self.assertEqual(len(history), 2)

    async def test_other_request_is_not_blocked_by_a_row_lock(self):
        first, second = await self.create_request(), await self.create_request()
        waiting = None
        try:
            async with self.sessions.begin() as holder:
                await holder.get(ServiceRequest, first, with_for_update=True)
                waiting = asyncio.create_task(self.service.start_attempt(first))
                await self.wait_for_row_waiters(1)
                other = await asyncio.wait_for(self.service.start_attempt(second), timeout=5)
                self.assertFalse(waiting.done())
        finally:
            if waiting is not None:
                first_attempt = await asyncio.wait_for(waiting, timeout=5)
        self.assertNotEqual(other.key.attempt_id, first_attempt.key.attempt_id)

    async def test_expired_attempt_is_recovered_with_two_consecutive_events(self):
        request_id = await self.create_request()
        old = await self.service.start_attempt(request_id)
        await self.expire(request_id)
        new = await self.service.start_attempt(request_id)
        self.assertNotEqual(old.key.attempt_id, new.key.attempt_id)
        self.assertEqual(old.key.revision, new.key.revision)
        fields, history = await self.snapshot(request_id)
        self.assertEqual(fields["attempt_id"], new.key.attempt_id)
        self.assertIsNone(fields["processing_error"])
        self.assertEqual(history[-2:], [
            (3, RequestStatus.PARSING, RequestStatus.PROCESSING_ERROR, "attempt_expired", 4),
            (4, RequestStatus.PROCESSING_ERROR, RequestStatus.PARSING, "processing_started", 4),
        ])
        await self.service.verify_attempt(new.key)
        for operation in (self.service.verify_attempt(old.key), self.service.fail_attempt(old.key, ProcessingFailure.PROVIDER_TIMEOUT)):
            with self.assertRaisesRegex(ProcessingAttemptConflict, "^attempt_not_current$"):
                await operation
        self.assertEqual(await self.snapshot(request_id), (fields, history))

    async def test_two_transactions_can_only_recover_one_expired_attempt(self):
        request_id = await self.create_request()
        old = await self.service.start_attempt(request_id)
        await self.expire(request_id)
        tasks = []
        try:
            async with self.sessions.begin() as holder:
                await holder.get(ServiceRequest, request_id, with_for_update=True)
                tasks = [asyncio.create_task(self.service.start_attempt(request_id)) for _ in range(2)]
                await self.wait_for_row_waiters(2)
        finally:
            outcomes = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=5)
        attempts = [outcome for outcome in outcomes if not isinstance(outcome, BaseException)]
        conflicts = [outcome for outcome in outcomes if isinstance(outcome, ProcessingAttemptConflict)]
        self.assertEqual(len(attempts), 1)
        self.assertEqual([conflict.code for conflict in conflicts], [AttemptConflictCode.ACTIVE])
        self.assertNotEqual(attempts[0].key.attempt_id, old.key.attempt_id)
        fields, history = await self.snapshot(request_id)
        self.assertEqual(fields["attempt_id"], attempts[0].key.attempt_id)
        self.assertEqual([event[3] for event in history], [
            "synthetic_seed", "processing_started", "attempt_expired", "processing_started",
        ])

    async def test_corrupt_parsing_metadata_prevents_recovery_or_completion(self):
        request_id = await self.create_request()
        attempt = await self.service.start_attempt(request_id)
        for corrupt in (
            {"attempt_id": None}, {"attempt_started_at": None}, {"attempt_expires_at": None},
            {"attempt_expires_at": attempt.started_at},
            {"attempt_expires_at": attempt.started_at + timedelta(hours=1)},
        ):
            with self.subTest(fields=tuple(corrupt)):
                initial = {"attempt_id": attempt.key.attempt_id, "attempt_started_at": attempt.started_at,
                           "attempt_expires_at": attempt.expires_at}
                await self.adjust_attempt(request_id, **{**initial, **corrupt})
                original = await self.snapshot(request_id)
                with self.assertRaisesRegex(ProcessingAttemptConflict, "^attempt_metadata_invalid$"):
                    await self.service.start_attempt(request_id)
                with self.assertRaisesRegex(ProcessingAttemptConflict, "^attempt_not_current$"):
                    await self.service.verify_attempt(attempt.key)
                self.assertEqual(await self.snapshot(request_id), original)

        for fields in ({"attempt_id": uuid.uuid4()}, {"revision": 0}):
            with self.subTest(fields=tuple(fields)):
                request_id = await self.create_request(**fields)
                original = await self.snapshot(request_id)
                with self.assertRaisesRegex(ProcessingAttemptConflict, "^attempt_metadata_invalid$"):
                    await self.service.start_attempt(request_id)
                self.assertEqual(await self.snapshot(request_id), original)

    async def test_current_attempt_is_accepted_and_mismatched_keys_are_rejected(self):
        request_id = await self.create_request()
        attempt = await self.service.start_attempt(request_id)
        original = await self.snapshot(request_id)
        await self.service.verify_attempt(attempt.key)
        for key in (
            replace(attempt.key, attempt_id=uuid.uuid4()), replace(attempt.key, revision=3),
            replace(attempt.key, request_id=uuid.uuid4()),
        ):
            with self.subTest(key=key):
                with self.assertRaisesRegex(ProcessingAttemptConflict, "^attempt_not_current$"):
                    await self.service.verify_attempt(key)
        self.assertEqual(await self.snapshot(request_id), original)

    async def test_expired_attempt_cannot_update_request_before_recovery(self):
        request_id = await self.create_request()
        attempt = await self.service.start_attempt(request_id)
        await self.expire(request_id)
        original = await self.snapshot(request_id)
        with self.assertRaisesRegex(ProcessingAttemptConflict, "^attempt_not_current$"):
            await self.service.verify_attempt(attempt.key)
        with self.assertRaisesRegex(ProcessingAttemptConflict, "^attempt_not_current$"):
            await self.service.fail_attempt(attempt.key, ProcessingFailure.INVALID_NLP_RESULT)
        self.assertEqual(await self.snapshot(request_id), original)

    async def test_completion_reads_the_actual_clock_after_waiting_for_the_lock(self):
        request_id = await self.create_request()
        attempt = await self.service.start_attempt(request_id)
        waiting = None
        try:
            async with self.sessions.begin() as holder:
                request = await holder.get(ServiceRequest, request_id, with_for_update=True)
                now = await holder.scalar(select(func.clock_timestamp()))
                deadline = now + timedelta(seconds=0.7)
                request.attempt_expires_at = deadline
                await holder.flush()
                waiting = asyncio.create_task(self.service.fail_attempt(attempt.key, ProcessingFailure.PROVIDER_TIMEOUT))
                waiting_since = await self.wait_for_row_waiters(1)
                self.assertLess(waiting_since, deadline)
                await holder.execute(select(func.pg_sleep(0.71)))
        finally:
            if waiting is not None:
                outcome, = await asyncio.wait_for(asyncio.gather(waiting, return_exceptions=True), timeout=5)
        self.assertIsInstance(outcome, ProcessingAttemptConflict)
        self.assertEqual(outcome.code, AttemptConflictCode.NOT_CURRENT)
        fields, history = await self.snapshot(request_id)
        self.assertEqual(fields["status"], RequestStatus.PARSING)
        self.assertEqual(fields["attempt_id"], attempt.key.attempt_id)
        self.assertIsNone(fields["processing_error"])
        self.assertEqual(len(history), 2)

    async def test_patch_and_cancel_use_the_existing_http_policy_between_transactions(self):
        request_id = await self.create_request()
        attempt = await self.service.start_attempt(request_id)
        original = await self.snapshot(request_id)
        path = f"/api/v1/requests/{request_id}"
        provider_finished = asyncio.Event()

        async def provider_failure():
            await provider_finished.wait()
            await self.service.fail_attempt(attempt.key, ProcessingFailure.PROVIDER_TIMEOUT)

        pending = asyncio.create_task(provider_failure())
        try:
            with patch.object(database, "async_session", self.sessions):
                async with AsyncClient(transport=ASGITransport(app=app), base_url="http://synthetic") as client:
                    update = await asyncio.wait_for(client.patch(
                        path, json={"raw_text": "Учебная правка", "expected_revision": 4},
                    ), 5)
                    self.assertEqual(update.status_code, 409)
                    self.assertEqual(update.json()["detail"], "request_not_editable")
                    self.assertEqual(await self.snapshot(request_id), original)
                    cancelled = await asyncio.wait_for(client.delete(path), 5)
        finally:
            provider_finished.set()
            outcome, = await asyncio.wait_for(asyncio.gather(pending, return_exceptions=True), 5)
        self.assertEqual(cancelled.status_code, 200)
        self.assertEqual(cancelled.json()["status"], "cancelled")
        fields, history = await self.snapshot(request_id)
        self.assertIsNone(fields["attempt_id"])
        self.assertIsNone(fields["attempt_started_at"])
        self.assertIsNone(fields["attempt_expires_at"])
        self.assertEqual(history[-1], (3, RequestStatus.PARSING, RequestStatus.CANCELLED, "request_cancelled", 4))
        with self.assertRaisesRegex(ProcessingAttemptConflict, "^attempt_not_current$"):
            await self.service.verify_attempt(attempt.key)
        self.assertIsInstance(outcome, ProcessingAttemptConflict)
        self.assertEqual(outcome.code, AttemptConflictCode.NOT_CURRENT)
        self.assertEqual(await self.snapshot(request_id), (fields, history))

    async def test_current_technical_failure_is_committed_with_minimal_safe_diagnostics(self):
        for failure, stage, retryable in (
            (ProcessingFailure.PROVIDER_TIMEOUT, "extraction", True),
            (ProcessingFailure.VALIDATION_ERROR, "validation", False),
        ):
            with self.subTest(failure=failure):
                request_id = await self.create_request()
                attempt = await self.service.start_attempt(request_id)
                await self.service.fail_attempt(attempt.key, failure)
                fields, history = await self.snapshot(request_id)
                self.assertEqual(fields["status"], RequestStatus.PROCESSING_ERROR)
                self.assertEqual(fields["processing_error"], {"code": failure.value, "stage": stage, "retryable": retryable})
                for path in ("validated_revision", "attempt_id", "attempt_started_at", "attempt_expires_at"):
                    self.assertIsNone(fields[path])
                self.assertEqual(history[-1], (3, RequestStatus.PARSING, RequestStatus.PROCESSING_ERROR, failure.value, 4))
                self.assertNotIn(SYNTHETIC_RAW_TEXT, str(fields["processing_error"]))

    async def test_commit_failure_at_start_rolls_back_attempt_and_history(self):
        request_id = await self.create_request(RequestStatus.PARSED, validated_revision=4)
        original = await self.snapshot(request_id)
        async with self.commit_failure(request_id, "processing_started"):
            with self.assertRaisesRegex(ProcessingStorageUnavailable, "^storage_unavailable$") as failure:
                await self.service.start_attempt(request_id)
        self.assertNotIn(SYNTHETIC_FAILURE_DETAIL, str(failure.exception))
        self.assertTrue(failure.exception.__suppress_context__)
        self.assertEqual(await self.snapshot(request_id), original)

    async def test_commit_failure_at_recovery_rolls_back_both_events(self):
        request_id = await self.create_request()
        await self.service.start_attempt(request_id)
        await self.expire(request_id)
        original = await self.snapshot(request_id)
        async with self.commit_failure(request_id, "processing_started"):
            with self.assertRaisesRegex(ProcessingStorageUnavailable, "^storage_unavailable$"):
                await self.service.start_attempt(request_id)
        self.assertEqual(await self.snapshot(request_id), original)

    async def test_commit_failure_at_error_write_leaves_the_original_attempt_current(self):
        request_id = await self.create_request()
        attempt = await self.service.start_attempt(request_id)
        original = await self.snapshot(request_id)
        async with self.commit_failure(request_id, "provider_timeout"):
            with self.assertRaisesRegex(ProcessingStorageUnavailable, "^storage_unavailable$"):
                await self.service.fail_attempt(attempt.key, ProcessingFailure.PROVIDER_TIMEOUT)
        self.assertEqual(await self.snapshot(request_id), original)
        await self.service.verify_attempt(attempt.key)
