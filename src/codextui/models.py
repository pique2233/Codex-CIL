from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


def utcnow() -> datetime:
    return datetime.utcnow()


class AppModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True)


class AccountTokens(AppModel):
    access_token: str
    refresh_token: str
    id_token: str


class AccountRecord(AppModel):
    account_id: str
    email: str
    plan_type: str
    status: Literal["active", "paused"] = "active"
    source: Literal["auth_json", "oauth_browser", "oauth_device"] = "auth_json"
    chatgpt_account_id: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
    last_refresh_at: datetime = Field(default_factory=utcnow)
    last_used_at: datetime | None = None
    tokens: AccountTokens

    @property
    def display_name(self) -> str:
        return self.email.split("@", 1)[0] if "@" in self.email else self.email


class LimitRule(AppModel):
    limit_type: str
    limit_window: str
    max_value: int
    model_filter: str | None = None


class ApiKeyRecord(AppModel):
    id: str
    name: str
    key_hash: str
    key_prefix: str
    allowed_models: list[str] | None = None
    enforced_model: str | None = None
    enforced_reasoning_effort: str | None = None
    enforced_service_tier: str | None = None
    assigned_account_ids: list[str] = Field(default_factory=list)
    expires_at: datetime | None = None
    is_active: bool = True
    created_at: datetime = Field(default_factory=utcnow)
    last_used_at: datetime | None = None
    limits: list[LimitRule] = Field(default_factory=list)


class AppSettings(AppModel):
    listen_host: str = "127.0.0.1"
    listen_port: int = 8088
    api_key_auth_enabled: bool = True
    import_without_overwrite: bool = True
    sticky_threads_enabled: bool = True
    default_model: str = "gpt-5.4"
    upstream_base_url: str = "https://chatgpt.com/backend-api"
    auth_base_url: str = "https://auth.openai.com"
    oauth_client_id: str = "app_EMoamEEZ73f0CkXaXp7hrann"
    oauth_originator: str = "codex_chatgpt_desktop"
    oauth_scope: str = "openid profile email offline_access"
    oauth_redirect_uri: str = "http://localhost:1455/auth/callback"
    oauth_callback_host: str = "127.0.0.1"
    oauth_callback_port: int = 1455


class AppData(AppModel):
    settings: AppSettings = Field(default_factory=AppSettings)
    accounts: list[AccountRecord] = Field(default_factory=list)
    api_keys: list[ApiKeyRecord] = Field(default_factory=list)


class BrowserOAuthState(AppModel):
    status: Literal["idle", "pending", "success", "error"] = "idle"
    state_token: str | None = None
    code_verifier: str | None = None
    authorization_url: str | None = None
    callback_url: str | None = None
    error_message: str | None = None


class DeviceOAuthState(AppModel):
    status: Literal["idle", "pending", "success", "error"] = "idle"
    device_auth_id: str | None = None
    user_code: str | None = None
    verification_url: str | None = None
    interval_seconds: int | None = None
    expires_in_seconds: int | None = None
    error_message: str | None = None


class Overview(AppModel):
    account_count: int
    active_accounts: int
    paused_accounts: int
    api_key_count: int
    active_api_keys: int
    default_model: str
    listen_address: str
