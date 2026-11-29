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
    # Пороги SLA (окно подбора, тайм-аут попытки) владеет модуль 2
    # и передаёт дедлайны модулю 5 через SlaServiceProtocol.

    # Настройки модуля 2 (подбор и назначение)
    SELECTION_RANKING_PROVIDER: Literal["mock", "module3"] = "mock"
    SELECTION_NOTIFICATION_PROVIDER: Literal["mock", "module5"] = "mock"
    SELECTION_CANDIDATES_LIMIT: int = Field(default=10, ge=1, le=50)
    SELECTION_ATTEMPT_TIMEOUT_SECONDS: int = Field(default=60, ge=5, le=300)
    SELECTION_WINDOW_TIMEOUT_SECONDS: int = Field(default=240, ge=30, le=600)

settings = Settings()
