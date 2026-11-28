import redis.asyncio as aioredis

from config import settings

redis_client: aioredis.Redis | None = None


async def connect_redis() -> None:
    """Подключение к Redis."""
    global redis_client
    redis_client = aioredis.from_url(settings.REDIS_URL, decode_responses=True)


async def disconnect_redis() -> None:
    """Отключение от Redis."""
    global redis_client
    if redis_client:
        await redis_client.aclose()
        redis_client = None


async def get_redis() -> aioredis.Redis:
    """Dependency: клиент Redis."""
    if redis_client is None:
        raise RuntimeError("Redis не подключён")
    return redis_client
