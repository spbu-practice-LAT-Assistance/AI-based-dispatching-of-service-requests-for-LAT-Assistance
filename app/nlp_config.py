from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

GIGACHAT_BASE_URL = "https://api.giga.chat"
GIGACHAT_AUTH_URL = "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"


class NLPSettings(BaseSettings):
    NLP_PROVIDER: str = "mock"
    GIGACHAT_AUTH_KEY: SecretStr | None = Field(default=None, exclude=True, repr=False)
    GIGACHAT_SCOPE: str = "GIGACHAT_API_PERS"
    GIGACHAT_MODEL: str = "GigaChat-2-Max"
    GIGACHAT_BASE_URL: str = GIGACHAT_BASE_URL
    GIGACHAT_AUTH_URL: str = GIGACHAT_AUTH_URL
    GIGACHAT_TIMEOUT_SECONDS: float = 20
    GIGACHAT_CA_BUNDLE: str = ""

    model_config = SettingsConfigDict(
        env_file=(Path(__file__).resolve().parents[1] / ".env", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )
