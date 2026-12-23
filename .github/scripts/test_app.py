"""Run from app/ against the disposable PostgreSQL service created by GitHub Actions."""

import asyncio
import os
import sys
import unittest
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine


async def verify_database(expected: str) -> None:
    engine = create_async_engine(os.environ["LAT_PROCESSING_TEST_DATABASE_URL"])
    try:
        async with engine.connect() as connection:
            row = (await connection.execute(text(
                "SELECT current_database(), current_user, current_setting('server_version'), "
                "system_identifier::text FROM pg_control_system()"
            ))).one()
        if "|".join(row) != expected or row[:2] != ("lat_processing_test", "lat_processing_test"):
            raise SystemExit("Test DSN does not match the disposable PostgreSQL service")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(verify_database(sys.argv[1]))
    sys.path.insert(0, str(Path.cwd()))
    suite = unittest.defaultTestLoader.discover("tests")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.testsRun or result.skipped:
        raise SystemExit("CI requires a non-empty test suite with no skips")
    sys.exit(not result.wasSuccessful())
