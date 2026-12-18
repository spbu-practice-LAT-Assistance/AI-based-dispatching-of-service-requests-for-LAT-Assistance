"""Схемы ручек привязки Telegram-чатов исполнителей (модуль 5)."""

from __future__ import annotations

from pydantic import BaseModel, Field


class ContractorBindRequest(BaseModel):
    """Привязка Telegram-чата к исполнителю по коду или номеру телефона."""

    telegram_chat_id: int
    contractor_id: str | None = Field(default=None, max_length=64)
    phone: str | None = Field(default=None, max_length=30)


class ContractorBindResponse(BaseModel):
    contractor_id: str
    name: str
    telegram_chat_id: int


class ContractorAvailabilityRequest(BaseModel):
    """Переключение статуса смены исполнителя по привязанному чату."""

    telegram_chat_id: int
    is_available: bool


class ContractorAvailabilityResponse(BaseModel):
    contractor_id: str | None
    name: str
    is_available: bool
    contractor_count: int
    available_count: int
