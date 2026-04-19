from __future__ import annotations

import asyncio
import base64
import hashlib
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import parse_qs, quote, urlencode, urlparse

import httpx
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, StrictStr, field_validator


class OAuthError(Exception):
    def __init__(self, code: str, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


class OAuthTokenPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    access_token: StrictStr | None = None
    refresh_token: StrictStr | None = None
    id_token: StrictStr | None = None
    authorization_code: StrictStr | None = None
    code_verifier: StrictStr | None = None
    error: dict | StrictStr | None = None
    error_description: StrictStr | None = None
    message: StrictStr | None = None
    error_code: StrictStr | None = None
    code: StrictStr | None = None
    status: StrictStr | None = None


class DeviceCodePayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    device_auth_id: StrictStr | None = None
    user_code: StrictStr | None = Field(default=None, validation_alias=AliasChoices("user_code", "usercode"))
    interval: int | None = None
    expires_in: int | None = None
    expires_at: StrictStr | None = None

    @field_validator("interval", mode="before")
    @classmethod
    def _parse_interval(cls, value):
        if value is None:
            return None
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.strip().isdigit():
            return int(value.strip())
        raise ValueError("Invalid interval")


@dataclass(frozen=True)
class OAuthTokens:
    access_token: str
    refresh_token: str
    id_token: str


@dataclass(frozen=True)
class BrowserOAuthStart:
    authorization_url: str
    state_token: str
    code_verifier: str
    callback_url: str


@dataclass(frozen=True)
class DeviceOAuthStart:
    verification_url: str
    user_code: str
    device_auth_id: str
    interval_seconds: int
    expires_in_seconds: int


class OAuthCallbackServer:
    def __init__(
        self,
        *,
        host: str,
        port: int,
        path: str,
        handler: Callable[[str], Awaitable[tuple[int, str]]],
    ) -> None:
        self._host = host
        self._port = port
        self._path = path
        self._handler = handler
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle_connection, self._host, self._port)

    async def stop(self) -> None:
        if self._server is None:
            return
        self._server.close()
        await self._server.wait_closed()
        self._server = None

    async def _handle_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        status = 500
        body = _render_html_page("OAuth Error", "Unexpected callback handling error.")
        should_stop = False
        try:
            raw = await reader.read(65536)
            request_line = raw.split(b"\r\n", 1)[0].decode("utf-8", errors="replace")
            parts = request_line.split(" ")
            if len(parts) < 2:
                status = 400
                body = _render_html_page("OAuth Error", "Malformed callback request.")
            else:
                method, target = parts[0], parts[1]
                parsed = urlparse(target)
                if method != "GET":
                    status = 405
                    body = _render_html_page("OAuth Error", "Unsupported callback method.")
                elif parsed.path != self._path:
                    status = 404
                    body = _render_html_page("OAuth Error", "Unknown callback path.")
                else:
                    should_stop = True
                    status, body = await self._handler(target)
        except Exception as exc:
            status = 500
            body = _render_html_page("OAuth Error", f"Callback handling failed: {exc}")
        finally:
            payload = body.encode("utf-8")
            writer.write(
                (
                    f"HTTP/1.1 {status} {_http_status_text(status)}\r\n"
                    "Content-Type: text/html; charset=utf-8\r\n"
                    f"Content-Length: {len(payload)}\r\n"
                    "Connection: close\r\n"
                    "\r\n"
                ).encode("utf-8")
                + payload
            )
            await writer.drain()
            writer.close()
            await writer.wait_closed()
            if should_stop:
                asyncio.create_task(self.stop())


def pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def generate_pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(32)
    return verifier, pkce_challenge(verifier)


def build_browser_oauth_start(
    *,
    auth_base_url: str,
    client_id: str,
    originator: str,
    redirect_uri: str,
    scope: str,
) -> BrowserOAuthStart:
    verifier, challenge = generate_pkce_pair()
    state_token = secrets.token_urlsafe(16)
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": scope,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state_token,
        "id_token_add_organizations": "true",
        "codex_cli_simplified_flow": "true",
        "originator": originator,
    }
    authorization_url = f"{auth_base_url.rstrip('/')}/oauth/authorize?{urlencode(params, quote_via=quote)}"
    return BrowserOAuthStart(
        authorization_url=authorization_url,
        state_token=state_token,
        code_verifier=verifier,
        callback_url=redirect_uri,
    )


async def exchange_authorization_code(
    *,
    auth_base_url: str,
    client_id: str,
    redirect_uri: str,
    code: str,
    code_verifier: str,
) -> OAuthTokens:
    url = f"{auth_base_url.rstrip('/')}/oauth/token"
    payload = {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "code": code,
        "code_verifier": code_verifier,
        "redirect_uri": redirect_uri,
    }
    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.post(
            url,
            data=urlencode(payload, quote_via=quote),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
    data = _safe_json(response)
    parsed = OAuthTokenPayload.model_validate(data)
    if response.status_code >= 400:
        raise _oauth_error_from_payload(parsed, response.status_code)
    return _parse_tokens(parsed)


async def refresh_access_token(
    *,
    auth_base_url: str,
    client_id: str,
    scope: str,
    refresh_token: str,
) -> OAuthTokens:
    url = f"{auth_base_url.rstrip('/')}/oauth/token"
    payload = {
        "grant_type": "refresh_token",
        "client_id": client_id,
        "refresh_token": refresh_token,
        "scope": scope,
    }
    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.post(url, json=payload)
    data = _safe_json(response)
    parsed = OAuthTokenPayload.model_validate(data)
    if response.status_code >= 400:
        raise _oauth_error_from_payload(parsed, response.status_code)
    return _parse_tokens(parsed)


async def request_device_code(
    *,
    auth_base_url: str,
    client_id: str,
) -> DeviceOAuthStart:
    url = f"{auth_base_url.rstrip('/')}/api/accounts/deviceauth/usercode"
    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.post(url, json={"client_id": client_id})
    data = _safe_json(response)
    if response.status_code >= 400:
        if response.status_code == 404:
            raise OAuthError("device_auth_unavailable", "Device auth is not enabled for this upstream.")
        raise OAuthError("device_auth_failed", f"Device auth request failed ({response.status_code})", response.status_code)
    parsed = DeviceCodePayload.model_validate(data)
    if not parsed.user_code or not parsed.device_auth_id:
        raise OAuthError("invalid_response", "Device auth response missing fields")
    expires_in = parsed.expires_in or _expires_in_seconds(parsed.expires_at) or 900
    return DeviceOAuthStart(
        verification_url=f"{auth_base_url.rstrip('/')}/codex/device",
        user_code=parsed.user_code,
        device_auth_id=parsed.device_auth_id,
        interval_seconds=parsed.interval or 0,
        expires_in_seconds=expires_in,
    )


async def exchange_device_token(
    *,
    auth_base_url: str,
    client_id: str,
    device_auth_id: str,
    user_code: str,
) -> OAuthTokens | None:
    url = f"{auth_base_url.rstrip('/')}/api/accounts/deviceauth/token"
    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.post(url, json={"device_auth_id": device_auth_id, "user_code": user_code})
    data = _safe_json(response)
    parsed = OAuthTokenPayload.model_validate(data)
    if response.status_code in (403, 404):
        return None
    if response.status_code >= 400:
        if _is_pending_error(parsed):
            return None
        raise _oauth_error_from_payload(parsed, response.status_code)
    if _is_pending_error(parsed):
        return None
    if parsed.authorization_code:
        if not parsed.code_verifier:
            raise OAuthError("invalid_response", "Device auth response missing code verifier")
        redirect_uri = f"{auth_base_url.rstrip('/')}/deviceauth/callback"
        return await exchange_authorization_code(
            auth_base_url=auth_base_url,
            client_id=client_id,
            redirect_uri=redirect_uri,
            code=parsed.authorization_code,
            code_verifier=parsed.code_verifier,
        )
    return _parse_tokens(parsed)


def parse_callback_url(callback_url: str) -> tuple[str | None, str | None, str | None]:
    parsed = urlparse(callback_url)
    params = parse_qs(parsed.query)
    error = params.get("error", [None])[0]
    code = params.get("code", [None])[0]
    state = params.get("state", [None])[0]
    return error, code, state


def _safe_json(response: httpx.Response) -> dict:
    try:
        data = response.json()
    except Exception:
        return {"error": {"message": response.text.strip()}}
    return data if isinstance(data, dict) else {"error": {"message": str(data)}}


def _parse_tokens(payload: OAuthTokenPayload) -> OAuthTokens:
    if not payload.access_token or not payload.refresh_token or not payload.id_token:
        raise OAuthError("invalid_response", "OAuth response missing tokens")
    return OAuthTokens(
        access_token=payload.access_token,
        refresh_token=payload.refresh_token,
        id_token=payload.id_token,
    )


def _oauth_error_from_payload(payload: OAuthTokenPayload, status_code: int) -> OAuthError:
    code = _extract_error_code(payload) or f"http_{status_code}"
    message = _extract_error_message(payload) or f"OAuth request failed ({status_code})"
    return OAuthError(code, message, status_code)


def _extract_error_code(payload: OAuthTokenPayload) -> str | None:
    if isinstance(payload.error, dict):
        code = payload.error.get("code") or payload.error.get("error")
        return code if isinstance(code, str) else None
    if isinstance(payload.error, str):
        return payload.error
    return payload.error_code or payload.code


def _extract_error_message(payload: OAuthTokenPayload) -> str | None:
    if isinstance(payload.error, dict):
        message = payload.error.get("message") or payload.error.get("error_description")
        return message if isinstance(message, str) else None
    if isinstance(payload.error, str):
        return payload.error_description or payload.error
    return payload.message


def _is_pending_error(payload: OAuthTokenPayload) -> bool:
    code = _extract_error_code(payload)
    if code in {"authorization_pending", "slow_down"}:
        return True
    return bool(payload.status and payload.status.lower() in {"pending", "authorization_pending"})


def _expires_in_seconds(expires_at: str | None) -> int | None:
    if not expires_at:
        return None
    try:
        parsed = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    delta = (parsed - datetime.now(timezone.utc)).total_seconds()
    return int(delta) if delta > 0 else None


def _render_html_page(title: str, message: str) -> str:
    return f"""<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>{title}</title>
    <style>
      body {{
        margin: 0;
        font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
        background: #0f172a;
        color: #e2e8f0;
        display: grid;
        place-items: center;
        min-height: 100vh;
      }}
      .card {{
        width: min(560px, calc(100vw - 32px));
        border: 1px solid #334155;
        background: #111827;
        border-radius: 16px;
        padding: 24px;
        box-shadow: 0 20px 50px rgba(0, 0, 0, 0.35);
      }}
      h1 {{
        margin: 0 0 12px;
        font-size: 24px;
      }}
      p {{
        margin: 0;
        line-height: 1.6;
        color: #cbd5e1;
      }}
    </style>
  </head>
  <body>
    <div class="card">
      <h1>{title}</h1>
      <p>{message}</p>
    </div>
  </body>
</html>"""


def render_success_page() -> str:
    return _render_html_page("Login Completed", "Account login succeeded. You can close this tab and return to codextui.")


def render_error_page(message: str) -> str:
    return _render_html_page("Login Failed", message)


def _http_status_text(status: int) -> str:
    return {
        200: "OK",
        400: "Bad Request",
        404: "Not Found",
        405: "Method Not Allowed",
        500: "Internal Server Error",
    }.get(status, "OK")
