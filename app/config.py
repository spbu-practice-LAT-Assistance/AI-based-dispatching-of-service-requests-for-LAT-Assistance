from typing import Literal

from pydantic import Field, SecretStr

from nlp_config import NLPSettings


class Settings(NLPSettings):
    """Конфигурация приложения из переменных окружения."""

    APP_NAME: str = "ЛАТ Ассистанс — Диспетчеризация"
    DEBUG: bool = False
    DATABASE_URL: str
    REDIS_URL: str = "redis://redis:6379/0"
    ROUTING_PROVIDER: Literal["mock", "yandex"] = "mock"
    ROUTING_DEMO_ENABLED: bool = False
    YANDEX_ROUTER_API_KEY: SecretStr | None = Field(default=None, exclude=True, repr=False)
    YANDEX_ROUTER_TIMEOUT_SECONDS: float = Field(default=5, gt=0, le=30, allow_inf_nan=False)

    # --- SLA (модуль 5) ---
    # Предельный срок ответа исполнителя на предложение заявки, секунды
    SLA_RESPONSE_TIMEOUT_SECONDS: int = Field(default=60, gt=0, le=3600)
    # Общее окно назначения заявки (последовательные предложения кандидатам),
    # секунды; по плану 3–5 минут
    SLA_ASSIGNMENT_WINDOW_SECONDS: int = Field(default=240, gt=0, le=1800)


settings = Settings()
