from typing import Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator

from nlp_config import NLPSettings
from schemas.routing import RoutingProvider


class Settings(NLPSettings):
    """Конфигурация приложения из переменных окружения."""

    APP_NAME: str = "ЛАТ Ассистанс — Диспетчеризация"
    DEBUG: bool = False
    DATABASE_URL: str
    REDIS_URL: str = "redis://redis:6379/0"
    ROUTING_PROVIDER: RoutingProvider = "mock"
    ROUTING_DEMO_ENABLED: bool = False
    YANDEX_ROUTER_API_KEY: SecretStr | None = Field(default=None, exclude=True, repr=False)
    YANDEX_ROUTER_TIMEOUT_SECONDS: float = Field(default=5, gt=0, le=30, allow_inf_nan=False)
    OPENROUTESERVICE_API_KEY: SecretStr | None = Field(default=None, exclude=True, repr=False)
    OPENROUTESERVICE_TIMEOUT_SECONDS: float = Field(default=5, gt=0, le=30, allow_inf_nan=False)
    # Пороги SLA (окно подбора, тайм-аут попытки) владеет модуль 2
    # и передаёт дедлайны модулю 5 через SlaServiceProtocol.

    # Настройки модуля 2 (подбор и назначение)
    SELECTION_RANKING_PROVIDER: Literal["module3"] = "module3"
    SELECTION_NOTIFICATION_PROVIDER: Literal["module5"] = "module5"
    SELECTION_CANDIDATES_LIMIT: int = Field(default=10, ge=1, le=50)
    SELECTION_ATTEMPT_TIMEOUT_SECONDS: int = Field(
        default=60, ge=5, le=300,
        validation_alias=AliasChoices("SELECTION_ATTEMPT_TIMEOUT_SECONDS", "DISPATCH_ATTEMPT_TIMEOUT_SECONDS"),
    )
    SELECTION_WINDOW_TIMEOUT_SECONDS: int = Field(
        default=240, ge=30, le=600,
        validation_alias=AliasChoices("SELECTION_WINDOW_TIMEOUT_SECONDS", "DISPATCH_SLA_WINDOW_SECONDS"),
    )

    DISPATCH_TIMEOUT_POLL_INTERVAL_SECONDS: float = Field(default=5, gt=0, le=60, allow_inf_nan=False)
    DISPATCH_PREPARATION_SECONDS: int = Field(default=45, ge=3, le=120)
    DISPATCH_FINALIZATION_RESERVE_SECONDS: int = Field(default=5, ge=1, le=20)
    DISPATCH_LEASE_SECONDS: int = Field(default=12, ge=2, le=60)
    DISPATCH_MAX_ATTEMPTS: int = Field(default=3, ge=1, le=10)
    DISPATCH_RECOVERY_ENABLED: bool = True

    # Настройки модуля 5 (контроль SLA исполнения)
    SLA_OVERDUE_CHECK_ENABLED: bool = True
    SLA_OVERDUE_CHECK_INTERVAL_SECONDS: float = Field(default=30.0, ge=2.0, le=300.0)

    # Настройки модуля 5 (уточнение данных у заказчика)
    CLARIFICATION_CHECK_ENABLED: bool = True
    CLARIFICATION_CHECK_INTERVAL_SECONDS: float = Field(default=15.0, ge=2.0, le=300.0)
    CLARIFICATION_WAIT_SECONDS: float = Field(default=300.0, ge=30.0, le=3600.0)
    CLARIFICATION_MAX_NOTICES: int = Field(default=2, ge=1, le=5)

    # Настройки модуля 5 (доставка уведомлений ботам через Telegram).
    # У каждого бота свой токен: два поллера на одном токене конфликтуют.
    TELEGRAM_CONTRACTOR_BOT_TOKEN: SecretStr | None = Field(default=None, exclude=True, repr=False)
    TELEGRAM_CONTRACTOR_CHAT_ID: int | None = Field(default=None, gt=0, lt=2**52)
    TELEGRAM_OPERATOR_BOT_TOKEN: SecretStr | None = Field(default=None, exclude=True, repr=False)
    TELEGRAM_CLIENT_BOT_TOKEN: SecretStr | None = Field(default=None, exclude=True, repr=False)
    TELEGRAM_OPERATOR_CHAT_IDS: list[int] = Field(default_factory=list)
    TELEGRAM_NOTIFICATION_TIMEOUT_SECONDS: float = Field(default=5, gt=0, le=30, allow_inf_nan=False)

    @field_validator("TELEGRAM_CONTRACTOR_CHAT_ID", mode="before")
    @classmethod
    def empty_chat_id(cls, value):
        return None if isinstance(value, str) and not value.strip() else value

    @model_validator(mode="after")
    def validate_dispatch_budget(self) -> "Settings":
        if self.DISPATCH_LEASE_SECONDS + self.DISPATCH_FINALIZATION_RESERVE_SECONDS >= self.dispatch_budget_seconds:
            raise ValueError("The initial lease must expire before the finalization reserve starts")
        return self

    @property
    def dispatch_budget_seconds(self) -> int:
        return min(self.DISPATCH_PREPARATION_SECONDS, self.SELECTION_WINDOW_TIMEOUT_SECONDS)


settings = Settings()
