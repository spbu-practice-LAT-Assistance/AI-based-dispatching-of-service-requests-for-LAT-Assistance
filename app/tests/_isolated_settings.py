"""Settings for discovery and tests that import the application."""

import os
from contextlib import contextmanager
from unittest.mock import patch

from nlp_config import NLPSettings


SYNTHETIC_DATABASE_URL = "postgresql+asyncpg://synthetic@127.0.0.1:1/synthetic"


@contextmanager
def isolated_settings():
    """Disable dotenv and keep the import-time engine off the real test database."""
    with (
        patch.dict(NLPSettings.model_config, {"env_file": None}),
        patch.dict(
            os.environ,
            {"DATABASE_URL": SYNTHETIC_DATABASE_URL, "NLP_PROVIDER": "mock"},
            clear=True,
        ),
    ):
        yield
