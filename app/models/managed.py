from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ManagedPushRequest(BaseModel):
    data: dict[str, Any] = Field(default_factory=dict)
    version: str = ""
    source: str = ""
    access_token: str | None = None
    rotation_id: str | None = Field(default=None, min_length=1, max_length=128)


class ManagedBotSettingsPayload(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    # Non-secret identity metadata is part of every push, including queue retries.
    external_bot: bool = False
    title: str | None = Field(None, max_length=128)
    bot_url: str
    web_url: str
    sub_support_url: str
    sub_subscription_domain: str
    sub_pay_url: str | None = None
    chat_base_url: str | None = None
    chat_website_token: str | None = None
    chat_identity_url: str | None = None
    show_ads: bool | None = None
    sub_profile_url: str | None = None
    # Панель владеет заголовком. Поле остаётся в схеме: бот ещё шлёт public_name,
    # и extra=forbid иначе роняет весь синк. Значение не применяется.
    sub_profile_title: str | None = None
    # Интервал обновления профиля принадлежит панели. Оставляем поле для
    # совместимости со старыми отправителями, но не применяем.
    sub_update_interval: str | None = None
    bs_extra_reset_pool_on_prolong: bool | None = None
    # Панель владеет жёсткой заглушкой. Поле остаётся в схеме: старый бот ещё шлёт его,
    # и extra=forbid иначе роняет весь синк. Значение не применяется.
    sub_device_limit_hard_mode: bool | None = None
    model_config = ConfigDict(extra="forbid")

    @field_validator("username")
    @classmethod
    def normalize_username(cls, value: str) -> str:
        normalized = value.strip().lstrip("@")
        if not normalized:
            raise ValueError("Bot username is required")
        return normalized

    @field_validator("title")
    @classmethod
    def normalize_title(cls, value: str | None) -> str | None:
        return value.strip() if value and value.strip() else None

    @field_validator("sub_subscription_domain", mode="before")
    @classmethod
    def normalize_subscription_domain(cls, value: Any) -> str:
        from app.subscription.subscription_url import normalize_subscription_domain

        return normalize_subscription_domain(value)


class ManagedStateResponse(BaseModel):
    key: str
    version: str
    source: str
    applied_at: Any = None
