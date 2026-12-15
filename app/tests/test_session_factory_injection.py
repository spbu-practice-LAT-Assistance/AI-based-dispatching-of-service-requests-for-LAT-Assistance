"""Assignment and ranking use the same factory and independent sessions."""
import uuid
from contextlib import asynccontextmanager
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, Mock, patch

import test_request_processing as fixtures
from _isolated_settings import SYNTHETIC_DATABASE_URL
from sqlalchemy import event

import database
from config import Settings
from schemas.selection_contracts import RankingCandidateInput, RankingRequest
from services.assignment_service import AssignmentService
from services.selection_factory import create_ranking_client


def settings():
    return Settings(_env_file=None, DATABASE_URL=SYNTHETIC_DATABASE_URL, NLP_PROVIDER="mock")


def ranking_request():
    return RankingRequest(
        request_id=uuid.uuid4(), request_revision=1, service_type="towing", city="Synthetic",
        location_address="Pickup", destination_address="Dropoff", vehicle_category="passenger",
        wheels_locked=False, access_restricted=False,
        candidates=[RankingCandidateInput(contractor_id=str(uuid.uuid4()), company_name="Synthetic")],
    )


class SessionFactoryInjectionTest(IsolatedAsyncioTestCase):
    async def test_services_use_their_own_factory_and_open_distinct_sessions(self):
        def factory():
            opened = []

            @asynccontextmanager
            async def session():
                db = Mock(scalars=AsyncMock(return_value=[]))
                opened.append(db)
                yield db

            return Mock(side_effect=session), opened

        original = database.async_session
        replacement = Mock(side_effect=AssertionError("unexpected default factory"))
        first, first_sessions = factory()
        second, second_sessions = factory()
        with patch.object(database, "async_session", replacement):
            services = [AssignmentService(maker, app_settings=settings()) for maker in (first, second)]
            for service, maker in zip(services, (first, second), strict=True):
                self.assertIs(service._ranking_client.sessions, maker)
                response = await service._ranking_client.rank_candidates(ranking_request())
                self.assertEqual(response.candidates, [])
            replacement.assert_not_called()
        for sessions in (first_sessions, second_sessions):
            self.assertEqual(len(sessions), 2)
            self.assertIsNot(sessions[0], sessions[1])
            sessions[0].scalars.assert_awaited_once()
            sessions[1].scalars.assert_not_awaited()
        self.assertIsNot(first_sessions[0], second_sessions[0])
        self.assertIs(database.async_session, original)

    def test_explicit_and_default_construction_and_existing_client_override(self):
        original = database.async_session
        self.assertIs(create_ranking_client(settings()).sessions, original)
        alternate = Mock()
        default = Mock()
        with patch.object(database, "async_session", default):
            self.assertIs(create_ranking_client(settings(), sessions=alternate).sessions, alternate)
            self.assertIs(create_ranking_client(settings()).sessions, default)
            supplied = Mock()
            service = AssignmentService(alternate, ranking_client=supplied, app_settings=settings())
            self.assertIs(service._ranking_client, supplied)
        self.assertIs(create_ranking_client(settings()).sessions, original)


@skipUnless(fixtures.DATABASE_URL, "Set LAT_PROCESSING_TEST_DATABASE_URL for isolated PostgreSQL tests")
class SessionFactoryPostgresTest(fixtures.RequestProcessingPostgresFixture):
    async def test_contractor_read_executes_on_fixture_engine(self):
        service = AssignmentService(self.sessions, app_settings=settings())
        executed = []

        def observe(_connection, _cursor, statement, _params, _context, _many):
            if "FROM contractors" in statement:
                executed.append(True)

        event.listen(self.engine.sync_engine, "after_cursor_execute", observe)
        self.addCleanup(event.remove, self.engine.sync_engine, "after_cursor_execute", observe)
        # A fresh identifier isolates the query from the historical scenario data.
        result = await service._ranking_client.rank_candidates(ranking_request())
        self.assertEqual(executed, [True])
        self.assertIs(service._ranking_client.sessions, self.sessions)
        self.assertEqual(result.candidates, [])
