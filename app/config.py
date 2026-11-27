from nlp_config import NLPSettings


class Settings(NLPSettings):
    """Конфигурация приложения из переменных окружения."""

    APP_NAME: str = "ЛАТ Ассистанс — Диспетчеризация"
    DEBUG: bool = False
    DATABASE_URL: str
    REDIS_URL: str = "redis://redis:6379/0"


settings = Settings()
