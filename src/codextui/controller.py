from __future__ import annotations

import asyncio
import hashlib
import secrets
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from codextui.auth_import import (
    DEFAULT_EMAIL,
    DEFAULT_PLAN,
    OpenAIAuthClaims,
    claims_from_auth,
    extract_id_token_claims,
    generate_unique_account_id,
    parse_auth_json,
)
from codextui.models import (
    AccountRecord,
    AccountTokens,
    ApiKeyRecord,
    AppData,
    AppSettings,
    BrowserOAuthState,
    DeviceOAuthState,
    LimitRule,
    Overview,
    utcnow,
)
from codextui.oauth import (
    OAuthError,
    OAuthCallbackServer,
    build_browser_oauth_start,
    exchange_authorization_code,
    exchange_device_token,
    parse_callback_url,
    refresh_access_token,
    render_error_page,
    render_success_page,
    request_device_code,
)
from codextui.store import JsonStore


def discover_auth_files(path_value: str) -> list[Path]:
    root = Path(path_value).expanduser()
    if not root.exists():
        raise FileNotFoundError(f"Path not found: {root}")
    if root.is_file():
        return [root]
    exact = sorted(p for p in root.rglob("auth.json") if p.is_file())
    if exact:
        return exact
    fallback = sorted(p for p in root.rglob("*.json") if p.is_file())
    if fallback:
        return fallback
    raise FileNotFoundError(f"No JSON files found under {root}")


class LocalController:
    def __init__(self, data_dir: Path) -> None:
        self.store = JsonStore(data_dir)
        self.data = self.store.load()
        self.browser_oauth = BrowserOAuthState()
        self.device_oauth = DeviceOAuthState()
        self._browser_callback_server: OAuthCallbackServer | None = None
        self._browser_result_future: asyncio.Future[AccountRecord] | None = None

    @property
    def data_dir(self) -> Path:
        return self.store.data_dir

    def save(self) -> None:
        self.store.save(self.data)

    def reload(self) -> None:
        self.data = self.store.load()

    def overview(self) -> Overview:
        accounts = self.data.accounts
        api_keys = self.data.api_keys
        settings = self.data.settings
        return Overview(
            account_count=len(accounts),
            active_accounts=sum(1 for item in accounts if item.status == "active"),
            paused_accounts=sum(1 for item in accounts if item.status == "paused"),
            api_key_count=len(api_keys),
            active_api_keys=sum(1 for item in api_keys if item.is_active),
            default_model=settings.default_model,
            listen_address=f"http://{settings.listen_host}:{settings.listen_port}",
        )

    def list_accounts(self) -> list[AccountRecord]:
        return sorted(self.data.accounts, key=lambda item: (item.email, item.account_id))

    def list_api_keys(self) -> list[ApiKeyRecord]:
        return sorted(self.data.api_keys, key=lambda item: item.created_at, reverse=True)

    def get_settings(self) -> AppSettings:
        return self.data.settings

    def get_browser_oauth_state(self) -> BrowserOAuthState:
        return self.browser_oauth.model_copy(deep=True)

    def get_device_oauth_state(self) -> DeviceOAuthState:
        return self.device_oauth.model_copy(deep=True)

    def update_settings(self, settings: AppSettings) -> None:
        self.data.settings = settings
        self.save()

    def import_account_file(self, path: Path, *, source: str = "auth_json") -> AccountRecord:
        raw = path.read_bytes()
        return self.import_account_payload(raw, source=source)

    def import_account_payload(self, raw: bytes, *, source: str = "auth_json") -> AccountRecord:
        auth = parse_auth_json(raw)
        claims = claims_from_auth(auth)
        email = claims.email or DEFAULT_EMAIL
        account_id = generate_unique_account_id(claims.account_id, email)
        plan_type = claims.plan_type or DEFAULT_PLAN

        record = AccountRecord(
            account_id=self._resolve_account_id(account_id, email),
            email=email,
            plan_type=plan_type,
            chatgpt_account_id=claims.account_id,
            source=source,
            last_refresh_at=auth.last_refresh_at or utcnow(),
            tokens=AccountTokens(
                access_token=auth.tokens.access_token,
                refresh_token=auth.tokens.refresh_token,
                id_token=auth.tokens.id_token,
            ),
        )
        self._upsert_account(record)
        self.save()
        return record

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
        account = self._get_account(account_id)
        account.status = "paused"
        account.updated_at = utcnow()
        self.save()

    def reactivate_account(self, account_id: str) -> None:
        account = self._get_account(account_id)
        account.status = "active"
        account.updated_at = utcnow()
        self.save()

    def delete_account(self, account_id: str) -> None:
        self.data.accounts = [item for item in self.data.accounts if item.account_id != account_id]
        for api_key in self.data.api_keys:
            api_key.assigned_account_ids = [item for item in api_key.assigned_account_ids if item != account_id]
        self.save()

    async def start_browser_oauth(self) -> BrowserOAuthState:
        settings = self.data.settings
        await self._stop_browser_callback_server()
        start = build_browser_oauth_start(
            auth_base_url=settings.auth_base_url,
            client_id=settings.oauth_client_id,
            originator=settings.oauth_originator,
            redirect_uri=settings.oauth_redirect_uri,
            scope=settings.oauth_scope,
        )
        parsed_redirect = urlparse(settings.oauth_redirect_uri)
        host = settings.oauth_callback_host or parsed_redirect.hostname or "127.0.0.1"
        port = settings.oauth_callback_port or parsed_redirect.port or 1455
        path = parsed_redirect.path or "/auth/callback"
        self._browser_result_future = asyncio.get_running_loop().create_future()
        self._browser_callback_server = OAuthCallbackServer(
            host=host,
            port=port,
            path=path,
            handler=self._handle_browser_callback,
        )
        try:
            await self._browser_callback_server.start()
        except OSError as exc:
            self._browser_callback_server = None
            self._browser_result_future = None
            raise RuntimeError(
                f"Cannot listen on {host}:{port} for OAuth callback. Make sure the port is free. ({exc})"
            ) from exc
        self.browser_oauth = BrowserOAuthState(
            status="pending",
            state_token=start.state_token,
            code_verifier=start.code_verifier,
            authorization_url=start.authorization_url,
            callback_url=start.callback_url,
        )
        return self.browser_oauth

    async def wait_for_browser_oauth(self) -> AccountRecord:
        if self._browser_result_future is None:
            raise RuntimeError("Browser OAuth has not been started.")
        return await self._browser_result_future

    async def cancel_browser_oauth(self) -> None:
        if self._browser_result_future is not None and not self._browser_result_future.done():
            self._browser_result_future.cancel()
        self._browser_result_future = None
        await self._stop_browser_callback_server()
        self.browser_oauth = BrowserOAuthState()

    async def submit_manual_callback(self, callback_url: str) -> AccountRecord:
        error, code, state = parse_callback_url(callback_url)
        if error:
            self.browser_oauth.status = "error"
            self.browser_oauth.error_message = error
            raise OAuthError("oauth_error", error)
        if (
            not code
            or not state
            or state != self.browser_oauth.state_token
            or not self.browser_oauth.code_verifier
        ):
            self.browser_oauth.status = "error"
            self.browser_oauth.error_message = "Invalid OAuth callback."
            raise OAuthError("invalid_callback", "Invalid OAuth callback.")

        tokens = await exchange_authorization_code(
            auth_base_url=self.data.settings.auth_base_url,
            client_id=self.data.settings.oauth_client_id,
            redirect_uri=self.data.settings.oauth_redirect_uri,
            code=code,
            code_verifier=self.browser_oauth.code_verifier,
        )
        account = self._import_tokens(tokens.access_token, tokens.refresh_token, tokens.id_token, source="oauth_browser")
        self.browser_oauth.status = "success"
        self.browser_oauth.error_message = None
        if self._browser_result_future is not None and not self._browser_result_future.done():
            self._browser_result_future.set_result(account)
        return account

    async def start_device_oauth(self) -> DeviceOAuthState:
        settings = self.data.settings
        start = await request_device_code(
            auth_base_url=settings.auth_base_url,
            client_id=settings.oauth_client_id,
        )
        self.device_oauth = DeviceOAuthState(
            status="pending",
            device_auth_id=start.device_auth_id,
            user_code=start.user_code,
            verification_url=start.verification_url,
            interval_seconds=start.interval_seconds,
            expires_in_seconds=start.expires_in_seconds,
        )
        return self.device_oauth

    async def poll_device_oauth(self) -> AccountRecord | None:
        state = self.device_oauth
        if not state.device_auth_id or not state.user_code:
            raise OAuthError("device_auth_missing", "Device auth flow has not been started.")
        tokens = await exchange_device_token(
            auth_base_url=self.data.settings.auth_base_url,
            client_id=self.data.settings.oauth_client_id,
            device_auth_id=state.device_auth_id,
            user_code=state.user_code,
        )
        if tokens is None:
            return None
        account = self._import_tokens(tokens.access_token, tokens.refresh_token, tokens.id_token, source="oauth_device")
        self.device_oauth.status = "success"
        self.device_oauth.error_message = None
        return account

    def authenticate_proxy_api_key(self, authorization: str | None) -> ApiKeyRecord | None:
        token = self._extract_bearer_token(authorization)
        if token is None:
            if self.data.settings.api_key_auth_enabled:
                raise PermissionError("Missing API key in Authorization header.")
            return None
        api_key = self._find_api_key_by_token(token)
        if api_key is None:
            raise PermissionError("Invalid API key.")
        if not api_key.is_active:
            raise PermissionError("API key is inactive.")
        if api_key.expires_at is not None and _to_utc_naive(api_key.expires_at) <= utcnow():
            raise PermissionError("API key has expired.")
        return api_key

    def effective_allowed_models(self, api_key: ApiKeyRecord | None) -> set[str] | None:
        allowed = {item for item in (api_key.allowed_models or []) if item} if api_key else None
        if api_key and api_key.enforced_model:
            forced = {api_key.enforced_model}
            return forced if allowed is None else (allowed & forced)
        return allowed

    def apply_api_key_request_policy(self, payload: dict[str, Any], api_key: ApiKeyRecord | None) -> dict[str, Any]:
        normalized = dict(payload)
        requested_model = normalized.get("model")
        if api_key and api_key.enforced_model:
            normalized["model"] = api_key.enforced_model
            requested_model = api_key.enforced_model
        elif not isinstance(requested_model, str) or not requested_model.strip():
            normalized["model"] = self.data.settings.default_model
            requested_model = normalized["model"]

        allowed_models = self.effective_allowed_models(api_key)
        if allowed_models is not None and requested_model not in allowed_models:
            raise ValueError(f"Model {requested_model!r} is not allowed for this API key.")

        if api_key and api_key.enforced_reasoning_effort:
            reasoning = normalized.get("reasoning")
            if isinstance(reasoning, dict):
                updated_reasoning = dict(reasoning)
                updated_reasoning["effort"] = api_key.enforced_reasoning_effort
                normalized["reasoning"] = updated_reasoning
            else:
                normalized["reasoning_effort"] = api_key.enforced_reasoning_effort

        if api_key and api_key.enforced_service_tier:
            normalized["service_tier"] = api_key.enforced_service_tier

        return normalized

    def select_proxy_account(
        self,
        api_key: ApiKeyRecord | None,
        *,
        requested_model: str | None = None,
    ) -> AccountRecord:
        allowed_models = self.effective_allowed_models(api_key)
        if requested_model and allowed_models is not None and requested_model not in allowed_models:
            raise ValueError(f"Model {requested_model!r} is not allowed for this API key.")

        candidate_ids = set(api_key.assigned_account_ids) if api_key and api_key.assigned_account_ids else None
        candidates = [
            account
            for account in self.data.accounts
            if account.status == "active" and (candidate_ids is None or account.account_id in candidate_ids)
        ]
        if not candidates:
            raise RuntimeError("No active accounts available for this API key.")

        selected = min(
            candidates,
            key=lambda account: (
                account.last_used_at or account.created_at,
                account.created_at,
                account.account_id,
            ),
        )
        now = utcnow()
        selected.last_used_at = now
        selected.updated_at = now
        if api_key is not None:
            api_key.last_used_at = now
        self.save()
        return selected

    def prepare_proxy_request(
        self,
        authorization: str | None,
        *,
        requested_model: str | None = None,
    ) -> tuple[ApiKeyRecord | None, AccountRecord]:
        api_key = self.authenticate_proxy_api_key(authorization)
        account = self.select_proxy_account(api_key, requested_model=requested_model)
        return (
            api_key.model_copy(deep=True) if api_key is not None else None,
            account.model_copy(deep=True),
        )

    async def refresh_account_tokens(self, account_id: str, *, force: bool = False) -> AccountRecord:
        account = self._get_account(account_id)
        if not force and account.status != "active":
            return account

        settings = self.data.settings
        tokens = await refresh_access_token(
            auth_base_url=settings.auth_base_url,
            client_id=settings.oauth_client_id,
            scope=settings.oauth_scope,
            refresh_token=account.tokens.refresh_token,
        )
        claims = extract_id_token_claims(tokens.id_token)
        auth_claims = claims.auth or OpenAIAuthClaims()

        account.tokens.access_token = tokens.access_token
        account.tokens.refresh_token = tokens.refresh_token
        account.tokens.id_token = tokens.id_token
        account.last_refresh_at = utcnow()
        account.updated_at = utcnow()
        if claims.email:
            account.email = claims.email
        plan_type = auth_claims.chatgpt_plan_type or claims.chatgpt_plan_type
        if plan_type:
            account.plan_type = plan_type
        chatgpt_account_id = auth_claims.chatgpt_account_id or claims.chatgpt_account_id
        if chatgpt_account_id:
            account.chatgpt_account_id = chatgpt_account_id
        self.save()
        return account

    def fallback_model_slugs(self, api_key: ApiKeyRecord | None) -> list[str]:
        allowed_models = self.effective_allowed_models(api_key)
        if allowed_models:
            return sorted(allowed_models)
        return [self.data.settings.default_model]

    def get_account_snapshot(self, account_id: str) -> AccountRecord:
        return self._get_account(account_id).model_copy(deep=True)

    def create_api_key(
        self,
        *,
        name: str,
        allowed_models: list[str] | None = None,
        enforced_model: str | None = None,
        enforced_reasoning_effort: str | None = None,
        enforced_service_tier: str | None = None,
        assigned_account_ids: list[str] | None = None,
        limits: list[LimitRule] | None = None,
        expires_at=None,
    ) -> tuple[ApiKeyRecord, str]:
        plain_key = self._generate_plain_key()
        record = ApiKeyRecord(
            id=str(uuid.uuid4()),
            name=name,
            key_hash=self._hash_key(plain_key),
            key_prefix=plain_key[:15],
            allowed_models=allowed_models,
            enforced_model=enforced_model,
            enforced_reasoning_effort=enforced_reasoning_effort,
            enforced_service_tier=enforced_service_tier,
            assigned_account_ids=assigned_account_ids or [],
            limits=limits or [],
            expires_at=expires_at,
        )
        self.data.api_keys.append(record)
        self.save()
        return record, plain_key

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
        key = self._get_api_key(key_id)
        if name is not None:
            key.name = name
        if allowed_models is not ...:
            key.allowed_models = allowed_models
        if enforced_model is not ...:
            key.enforced_model = enforced_model
        if enforced_reasoning_effort is not ...:
            key.enforced_reasoning_effort = enforced_reasoning_effort
        if enforced_service_tier is not ...:
            key.enforced_service_tier = enforced_service_tier
        if assigned_account_ids is not ...:
            key.assigned_account_ids = assigned_account_ids or []
        if expires_at is not ...:
            key.expires_at = expires_at
        if is_active is not ...:
            key.is_active = bool(is_active)
        self.save()
        return key

    def regenerate_api_key(self, key_id: str) -> tuple[ApiKeyRecord, str]:
        key = self._get_api_key(key_id)
        plain_key = self._generate_plain_key()
        key.key_hash = self._hash_key(plain_key)
        key.key_prefix = plain_key[:15]
        self.save()
        return key, plain_key

    def delete_api_key(self, key_id: str) -> None:
        self.data.api_keys = [item for item in self.data.api_keys if item.id != key_id]
        self.save()

    def _import_tokens(self, access_token: str, refresh_token: str, id_token: str, *, source: str) -> AccountRecord:
        fake_auth = parse_auth_json(
            (
                '{"tokens":{"idToken":"%s","accessToken":"%s","refreshToken":"%s"}}'
                % (id_token, access_token, refresh_token)
            ).encode("utf-8")
        )
        claims = claims_from_auth(fake_auth)
        email = claims.email or DEFAULT_EMAIL
        account_id = self._resolve_account_id(generate_unique_account_id(claims.account_id, email), email)
        record = AccountRecord(
            account_id=account_id,
            email=email,
            plan_type=claims.plan_type or DEFAULT_PLAN,
            chatgpt_account_id=claims.account_id,
            source=source,
            tokens=AccountTokens(
                access_token=access_token,
                refresh_token=refresh_token,
                id_token=id_token,
            ),
        )
        self._upsert_account(record)
        self.save()
        return record

    def _upsert_account(self, record: AccountRecord) -> None:
        existing = next((item for item in self.data.accounts if item.account_id == record.account_id), None)
        if existing is not None:
            if self.data.settings.import_without_overwrite:
                record.account_id = self._next_available_account_id(record.account_id)
                self.data.accounts.append(record)
                return
            existing.email = record.email
            existing.plan_type = record.plan_type
            existing.chatgpt_account_id = record.chatgpt_account_id
            existing.status = record.status
            existing.source = record.source
            existing.last_refresh_at = record.last_refresh_at
            existing.updated_at = utcnow()
            existing.tokens = record.tokens
            return
        self.data.accounts.append(record)

    def _resolve_account_id(self, base_id: str, email: str) -> str:
        if self.data.settings.import_without_overwrite:
            if any(item.account_id == base_id for item in self.data.accounts):
                return self._next_available_account_id(base_id)
            return base_id
        matches = [item for item in self.data.accounts if item.email == email]
        if len(matches) <= 1:
            return matches[0].account_id if matches else base_id
        raise ValueError(f"Multiple existing accounts match email {email}; clean duplicates first.")

    def _next_available_account_id(self, base_id: str) -> str:
        candidate = base_id
        index = 2
        while any(item.account_id == candidate for item in self.data.accounts):
            candidate = f"{base_id}__copy{index}"
            index += 1
        return candidate

    def _generate_plain_key(self) -> str:
        return f"sk-ctui-{secrets.token_urlsafe(24)}"

    def _hash_key(self, plain_key: str) -> str:
        return hashlib.sha256(plain_key.encode("utf-8")).hexdigest()

    def _extract_bearer_token(self, authorization: str | None) -> str | None:
        if not authorization:
            return None
        parts = authorization.strip().split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
            raise PermissionError("Authorization header must use Bearer auth.")
        return parts[1].strip()

    def _find_api_key_by_token(self, plain_key: str) -> ApiKeyRecord | None:
        key_hash = self._hash_key(plain_key)
        for api_key in self.data.api_keys:
            if api_key.key_hash == key_hash:
                return api_key
        return None

    def _get_account(self, account_id: str) -> AccountRecord:
        for account in self.data.accounts:
            if account.account_id == account_id:
                return account
        raise KeyError(f"Unknown account: {account_id}")

    def _get_api_key(self, key_id: str) -> ApiKeyRecord:
        for api_key in self.data.api_keys:
            if api_key.id == key_id:
                return api_key
        raise KeyError(f"Unknown API key: {key_id}")

    async def _handle_browser_callback(self, target: str) -> tuple[int, str]:
        error, code, state = parse_callback_url(target)
        if error:
            self.browser_oauth.status = "error"
            self.browser_oauth.error_message = error
            exc = OAuthError("oauth_error", error)
            if self._browser_result_future is not None and not self._browser_result_future.done():
                self._browser_result_future.set_exception(exc)
            return 400, render_error_page(error)
        if (
            not code
            or not state
            or state != self.browser_oauth.state_token
            or not self.browser_oauth.code_verifier
        ):
            message = "Invalid OAuth callback."
            self.browser_oauth.status = "error"
            self.browser_oauth.error_message = message
            exc = OAuthError("invalid_callback", message)
            if self._browser_result_future is not None and not self._browser_result_future.done():
                self._browser_result_future.set_exception(exc)
            return 400, render_error_page(message)
        try:
            tokens = await exchange_authorization_code(
                auth_base_url=self.data.settings.auth_base_url,
                client_id=self.data.settings.oauth_client_id,
                redirect_uri=self.data.settings.oauth_redirect_uri,
                code=code,
                code_verifier=self.browser_oauth.code_verifier,
            )
            account = self._import_tokens(
                tokens.access_token,
                tokens.refresh_token,
                tokens.id_token,
                source="oauth_browser",
            )
            self.browser_oauth.status = "success"
            self.browser_oauth.error_message = None
            if self._browser_result_future is not None and not self._browser_result_future.done():
                self._browser_result_future.set_result(account)
            return 200, render_success_page()
        except Exception as exc:
            self.browser_oauth.status = "error"
            self.browser_oauth.error_message = str(exc)
            if self._browser_result_future is not None and not self._browser_result_future.done():
                self._browser_result_future.set_exception(exc)
            return 500, render_error_page(str(exc))

    async def _stop_browser_callback_server(self) -> None:
        if self._browser_callback_server is None:
            return
        server = self._browser_callback_server
        self._browser_callback_server = None
        await server.stop()


def _to_utc_naive(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)
