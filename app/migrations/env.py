import asyncio
from logging.config import fileConfig

from alembic import context

from config import settings
from database import Base, engine
from models import ServiceRequest  # noqa: F401 — регистрация таблицы в metadata

fileConfig(context.config.config_file_name, disable_existing_loggers=False)


def configure_migrations(connection=None, **connection_options):
    context.configure(
        connection=connection,
        target_metadata=Base.metadata,
        compare_server_default=True,
        **connection_options,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_online():
    try:
        async with engine.connect() as connection:
            await connection.run_sync(configure_migrations)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    configure_migrations(url=settings.DATABASE_URL, literal_binds=True)
else:
    asyncio.run(run_online())
