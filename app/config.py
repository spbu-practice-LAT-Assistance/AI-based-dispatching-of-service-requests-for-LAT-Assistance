from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """Конфигурация приложения из переменных окружения."""

    APP_NAME: str = "ЛАТ Ассистанс — Диспетчеризация"
    DEBUG: bool = True
    DATABASE_URL: str = "postgresql+asyncpg://lat_user:lat_secret_dev@postgres:5432/lat_assistance"
    REDIS_URL: str = "redis://redis:6379/0"

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"


settings = Settings()
