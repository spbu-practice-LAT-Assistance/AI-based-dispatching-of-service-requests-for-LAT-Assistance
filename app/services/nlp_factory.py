from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx

from nlp_config import NLPSettings
from services.gigachat import GigaChatNLPAdapter
from services.mock_nlp import MockNLPAdapter
from services.nlp import NLPAdapter, NLPConfigurationError


@asynccontextmanager
async def create_nlp_adapter(
    settings: NLPSettings, *, transport: httpx.MockTransport | None = None,
) -> AsyncIterator[NLPAdapter]:
    if settings.NLP_PROVIDER == "mock":
        yield MockNLPAdapter()
        return
    if settings.NLP_PROVIDER != "gigachat":
        raise NLPConfigurationError
    adapter = GigaChatNLPAdapter(settings, transport=transport)
    try:
        yield adapter
    finally:
        await adapter.aclose()
