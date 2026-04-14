from __future__ import annotations

import base64
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from codextui.controller import discover_auth_files
from codextui.models import (
    AccountRecord,
    ApiKeyRecord,
    AppSettings,
    BrowserOAuthState,
    DeviceOAuthState,
    Overview,
)
class RemoteController:
    def __init__(self, daemon_url: str) -> None:
        self.base_url = daemon_url.rstrip("/")
        self._client = httpx.Client(base_url=self.base_url, timeout=30.0)
        self._async_client = httpx.AsyncClient(base_url=self.base_url, timeout=30.0)
        meta = self._request("GET", "/v1/meta")
        data_dir = meta["data_dir"]
        self.data_dir = f"{self.base_url} -> {data_dir}"

    def close(self) -> None:
        self._client.close()

    async def aclose(self) -> None:
        await self._async_client.aclose()
        self._client.close()

    def save(self) -> None:
        self._request("POST", "/v1/save")

    def reload(self) -> None:
        self._request("POST", "/v1/reload")

    def overview(self) -> Overview:
        return Overview.model_validate(self._request("GET", "/v1/overview"))

    def list_accounts(self) -> list[AccountRecord]:
        payload = self._request("GET", "/v1/accounts")
        return [AccountRecord.model_validate(item) for item in payload]

    def list_api_keys(self) -> list[ApiKeyRecord]:
        payload = self._request("GET", "/v1/api-keys")
        return [ApiKeyRecord.model_validate(item) for item in payload]

    def get_settings(self) -> AppSettings:
        return AppSettings.model_validate(self._request("GET", "/v1/settings"))

    def get_browser_oauth_state(self) -> BrowserOAuthState:
        return BrowserOAuthState.model_validate(self._request("GET", "/v1/oauth/browser"))

    def get_device_oauth_state(self) -> DeviceOAuthState:
        return DeviceOAuthState.model_validate(self._request("GET", "/v1/oauth/device"))

    def update_settings(self, settings: AppSettings) -> None:
        self._request("PUT", "/v1/settings", json=settings.model_dump(mode="json"))

    def import_account_file(self, path: Path, *, source: str = "auth_json") -> AccountRecord:
        payload = {
            "source": source,
            "content_b64": base64.b64encode(path.read_bytes()).decode("ascii"),
        }
        return AccountRecord.model_validate(self._request("POST", "/v1/imports/account", json=payload))

    def batch_import_directory(self, path_value: str) -> tuple[list[AccountRecord], list[tuple[Path, str]]]:
        imported: list[AccountRecord] = []
        failed: list[tuple[Path, str]] = []
        for file_path in discover_auth_files(path_value):
            try:
                imported.append(self.import_account_file(file_path))
            except Exception as exc:
                failed.append((file_path, str(exc)))
        return imported, failed

    def pause_account(self, account_id: str) -> None:
        self._request("POST", f"/v1/accounts/{quote(account_id, safe='')}/pause")

    def reactivate_account(self, account_id: str) -> None:
        self._request("POST", f"/v1/accounts/{quote(account_id, safe='')}/resume")

    def delete_account(self, account_id: str) -> None:
        self._request("POST", f"/v1/accounts/{quote(account_id, safe='')}/delete")

    async def start_browser_oauth(self) -> BrowserOAuthState:
        payload = await self._arequest("POST", "/v1/oauth/browser/start")
        return BrowserOAuthState.model_validate(payload)

    async def wait_for_browser_oauth(self) -> AccountRecord:
        payload = await self._arequest("GET", "/v1/oauth/browser/wait", timeout=None)
        return AccountRecord.model_validate(payload)

    async def cancel_browser_oauth(self) -> None:
        await self._arequest("POST", "/v1/oauth/browser/cancel")

    async def submit_manual_callback(self, callback_url: str) -> AccountRecord:
        payload = await self._arequest("POST", "/v1/oauth/browser/manual-callback", json={"callback_url": callback_url})
        return AccountRecord.model_validate(payload)

    async def start_device_oauth(self) -> DeviceOAuthState:
        payload = await self._arequest("POST", "/v1/oauth/device/start")
        return DeviceOAuthState.model_validate(payload)

    async def poll_device_oauth(self) -> AccountRecord | None:
        payload = await self._arequest("POST", "/v1/oauth/device/poll")
        if payload is None:
            return None
        return AccountRecord.model_validate(payload)

    def create_api_key(
        self,
        *,
        name: str,
        allowed_models: list[str] | None = None,
        enforced_model: str | None = None,
        enforced_reasoning_effort: str | None = None,
        enforced_service_tier: str | None = None,
        assigned_account_ids: list[str] | None = None,
        limits: list | None = None,
        expires_at=None,
    ) -> tuple[ApiKeyRecord, str]:
        payload = self._request(
            "POST",
            "/v1/api-keys",
            json={
                "name": name,
                "allowed_models": allowed_models,
                "enforced_model": enforced_model,
                "enforced_reasoning_effort": enforced_reasoning_effort,
                "enforced_service_tier": enforced_service_tier,
                "assigned_account_ids": assigned_account_ids,
                "limits": limits,
                "expires_at": expires_at.isoformat() if isinstance(expires_at, datetime) else expires_at,
            },
        )
        return ApiKeyRecord.model_validate(payload[0]), payload[1]

    def update_api_key(
        self,
        key_id: str,
        *,
        name: str | None = None,
        allowed_models: list[str] | None | object = ...,
        enforced_model: str | None | object = ...,
        enforced_reasoning_effort: str | None | object = ...,
        enforced_service_tier: str | None | object = ...,
        assigned_account_ids: list[str] | None | object = ...,
        expires_at=...,
        is_active: bool | object = ...,
    ) -> ApiKeyRecord:
        payload: dict[str, Any] = {}
        if name is not None:
            payload["name"] = name
        if allowed_models is not ...:
            payload["allowed_models"] = allowed_models
        if enforced_model is not ...:
            payload["enforced_model"] = enforced_model
        if enforced_reasoning_effort is not ...:
            payload["enforced_reasoning_effort"] = enforced_reasoning_effort
        if enforced_service_tier is not ...:
            payload["enforced_service_tier"] = enforced_service_tier
        if assigned_account_ids is not ...:
            payload["assigned_account_ids"] = assigned_account_ids
        if expires_at is not ...:
            payload["expires_at"] = expires_at.isoformat() if isinstance(expires_at, datetime) else expires_at
        if is_active is not ...:
            payload["is_active"] = is_active
        return ApiKeyRecord.model_validate(
            self._request("PATCH", f"/v1/api-keys/{quote(key_id, safe='')}", json=payload)
        )

    def regenerate_api_key(self, key_id: str) -> tuple[ApiKeyRecord, str]:
        payload = self._request("POST", f"/v1/api-keys/{quote(key_id, safe='')}/regenerate")
        return ApiKeyRecord.model_validate(payload[0]), payload[1]

    def delete_api_key(self, key_id: str) -> None:
        self._request("POST", f"/v1/api-keys/{quote(key_id, safe='')}/delete")

    def _request(self, method: str, path: str, *, json: dict[str, Any] | None = None):
        response = self._client.request(method, path, json=json)
        return self._extract(response)

    async def _arequest(self, method: str, path: str, *, json: dict[str, Any] | None = None, timeout: float | None = 30.0):
        response = await self._async_client.request(method, path, json=json, timeout=timeout)
        return self._extract(response)

    def _extract(self, response: httpx.Response):
        payload = response.json()
        if response.status_code >= 400 or not payload.get("ok", False):
            error = payload.get("error", {})
            message = error.get("message") or response.text
            raise RuntimeError(message)
        return payload.get("data")
