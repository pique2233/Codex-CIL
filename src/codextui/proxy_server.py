from __future__ import annotations

import json
import threading
import time
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

import httpx

from codextui.models import AccountRecord, ApiKeyRecord, AppSettings

_BUFFERED_TIMEOUT = httpx.Timeout(60.0, connect=20.0)
_STREAM_TIMEOUT = httpx.Timeout(connect=20.0, read=None, write=60.0, pool=60.0)
_UPSTREAM_AUTH_ERROR_STATUSES = {401, 403}
_HEADER_ALLOWLIST = {
    "cache-control",
    "content-type",
    "openai-processing-ms",
    "request-id",
    "retry-after",
    "x-request-id",
}


class _ProxyHttpServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], request_handler_class, runtime: Any) -> None:
        super().__init__(server_address, request_handler_class)
        self.runtime = runtime


class CodexProxyServer:
    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime
        self._handler = _make_proxy_handler(runtime)
        self._lock = threading.Lock()
        self._server: _ProxyHttpServer | None = None
        self._thread: threading.Thread | None = None
        self.host: str | None = None
        self.port: int | None = None

    def start_from_settings(self) -> None:
        settings = self.runtime.call(self.runtime.controller.get_settings)
        self.restart(settings.listen_host, settings.listen_port)

    def restart_from_settings(self) -> None:
        settings = self.runtime.call(self.runtime.controller.get_settings)
        self.restart(settings.listen_host, settings.listen_port)

    def restart(self, host: str, port: int) -> None:
        old_server: _ProxyHttpServer | None = None
        old_thread: threading.Thread | None = None
        old_port: int | None = None
        with self._lock:
            if self._server is not None and self.host == host and self.port == port:
                return
            old_server = self._server
            old_thread = self._thread
            old_port = self.port

        if old_server is not None and old_port == port:
            with self._lock:
                self._server = None
                self._thread = None
                self.host = None
                self.port = None
            old_server.shutdown()
            old_server.server_close()
            if old_thread is not None:
                old_thread.join(timeout=5)
            old_server = None
            old_thread = None

        server = _ProxyHttpServer((host, port), self._handler, self.runtime)
        thread = threading.Thread(target=server.serve_forever, name="codextui-proxy", daemon=True)
        thread.start()

        with self._lock:
            previous_server = self._server
            previous_thread = self._thread
            self._server = server
            self._thread = thread
            self.host = host
            self.port = port

        if previous_server is not None and previous_server is not old_server:
            previous_server.shutdown()
            previous_server.server_close()
        if previous_thread is not None and previous_thread is not old_thread:
            previous_thread.join(timeout=5)

    def shutdown(self) -> None:
        with self._lock:
            server = self._server
            thread = self._thread
            self._server = None
            self._thread = None
            self.host = None
            self.port = None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5)


def _make_proxy_handler(runtime: Any):
    class CodexProxyHandler(BaseHTTPRequestHandler):
        server_version = "codextui-proxy/0.1"
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:  # noqa: N802
            try:
                self._dispatch("GET")
            except _HandledResponse:
                return
            except ValueError as exc:
                self._send_openai_error(400, "invalid_request", str(exc))
            except Exception as exc:  # pragma: no cover
                self._send_openai_error(500, "internal_error", str(exc))

        def do_POST(self) -> None:  # noqa: N802
            try:
                self._dispatch("POST")
            except _HandledResponse:
                return
            except ValueError as exc:
                self._send_openai_error(400, "invalid_request", str(exc))
            except Exception as exc:  # pragma: no cover
                self._send_openai_error(500, "internal_error", str(exc))

        def log_message(self, format: str, *args) -> None:  # noqa: A003
            return

        def _dispatch(self, method: str) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"

            if method == "GET" and path in {"/health", "/health/ready", "/v1/health"}:
                self._send_json(200, {"status": "ok"})
                return

            if method == "GET" and path in {"/backend-api/codex/models", "/v1/models"}:
                self._handle_models(path)
                return

            if method == "POST" and path in {
                "/backend-api/codex/responses",
                "/v1/responses",
                "/backend-api/codex/responses/compact",
                "/v1/responses/compact",
            }:
                self._handle_responses(path)
                return

            self._send_openai_error(404, "not_found", f"Unknown route: {method} {path}")

        def _handle_models(self, path: str) -> None:
            settings = runtime.call(runtime.controller.get_settings)
            api_key, account = self._prepare_proxy_access(settings, requested_model=None)
            allowed_models = _effective_allowed_models(api_key)
            model_names = runtime.call(runtime.controller.fallback_model_slugs, api_key)

            try:
                upstream_payload = self._request_models_payload(settings, account)
                raw_models = upstream_payload.get("models")
                if not isinstance(raw_models, list):
                    raise ValueError("Missing models list in upstream response.")
            except Exception:
                raw_models = _fallback_codex_models(model_names)

            filtered_models = _filter_codex_models(raw_models, allowed_models)
            if path == "/v1/models":
                self._send_json(200, _to_v1_models_payload(filtered_models))
                return
            self._send_json(200, {"models": filtered_models})

        def _handle_responses(self, path: str) -> None:
            settings = runtime.call(runtime.controller.get_settings)
            body = self._read_json_body()
            requested_model = body.get("model") if isinstance(body.get("model"), str) else None
            api_key, account = self._prepare_proxy_access(settings, requested_model=requested_model)
            try:
                payload = _apply_request_policy(body, api_key, settings)
            except ValueError as exc:
                self._send_openai_error(403, "forbidden", str(exc))
                raise _HandledResponse

            if path in {"/backend-api/codex/responses/compact", "/v1/responses/compact"}:
                self._forward_buffered_json("/codex/responses/compact", payload, account, settings, accept="application/json")
                return

            accept = "text/event-stream" if bool(payload.get("stream")) else "application/json"
            if accept == "text/event-stream":
                self._forward_streaming_json("/codex/responses", payload, account, settings, accept=accept)
                return
            self._forward_buffered_json("/codex/responses", payload, account, settings, accept=accept)

        def _prepare_proxy_access(
            self,
            settings: AppSettings,
            *,
            requested_model: str | None,
        ) -> tuple[ApiKeyRecord | None, AccountRecord]:
            try:
                return runtime.call(
                    runtime.controller.prepare_proxy_request,
                    self.headers.get("Authorization"),
                    requested_model=requested_model,
                )
            except PermissionError as exc:
                self._send_openai_error(401, "invalid_api_key", str(exc))
                raise _HandledResponse
            except ValueError as exc:
                self._send_openai_error(403, "forbidden", str(exc))
                raise _HandledResponse
            except RuntimeError as exc:
                self._send_openai_error(503, "no_accounts", str(exc))
                raise _HandledResponse

        def _request_models_payload(self, settings: AppSettings, account: AccountRecord) -> dict[str, Any]:
            with httpx.Client(timeout=_BUFFERED_TIMEOUT) as client:
                response, account = self._request_with_refresh(
                    client,
                    "GET",
                    "/codex/models",
                    settings,
                    account,
                    json_body=None,
                    accept="application/json",
                    stream=False,
                )
                if response.status_code >= 400:
                    raise ValueError(f"Upstream models request failed ({response.status_code}).")
                data = response.json()
            if not isinstance(data, dict):
                raise ValueError("Invalid upstream models response.")
            return data

        def _forward_buffered_json(
            self,
            upstream_path: str,
            payload: dict[str, Any],
            account: AccountRecord,
            settings: AppSettings,
            *,
            accept: str,
        ) -> None:
            with httpx.Client(timeout=_BUFFERED_TIMEOUT) as client:
                response, _ = self._request_with_refresh(
                    client,
                    "POST",
                    upstream_path,
                    settings,
                    account,
                    json_body=payload,
                    accept=accept,
                    stream=False,
                )
                self._relay_buffered_response(response)

        def _forward_streaming_json(
            self,
            upstream_path: str,
            payload: dict[str, Any],
            account: AccountRecord,
            settings: AppSettings,
            *,
            accept: str,
        ) -> None:
            with httpx.Client(timeout=_STREAM_TIMEOUT) as client:
                attempt = 0
                current_account = account
                while True:
                    with client.stream(
                        "POST",
                        _upstream_url(settings, upstream_path),
                        headers=_build_upstream_headers(
                            self.headers,
                            current_account,
                            accept=accept,
                            content_type="application/json",
                        ),
                        json=payload,
                    ) as response:
                        if response.status_code in _UPSTREAM_AUTH_ERROR_STATUSES and attempt == 0:
                            response.read()
                            current_account = runtime.call_async(
                                runtime.controller.refresh_account_tokens,
                                current_account.account_id,
                                force=True,
                            )
                            attempt += 1
                            continue
                        self._relay_stream_response(response)
                        return

        def _request_with_refresh(
            self,
            client: httpx.Client,
            method: str,
            upstream_path: str,
            settings: AppSettings,
            account: AccountRecord,
            *,
            json_body: dict[str, Any] | None,
            accept: str,
            stream: bool,
        ) -> tuple[httpx.Response, AccountRecord]:
            current_account = account
            attempt = 0
            while True:
                response = client.request(
                    method,
                    _upstream_url(settings, upstream_path),
                    headers=_build_upstream_headers(
                        self.headers,
                        current_account,
                        accept=accept,
                        content_type="application/json" if json_body is not None else None,
                    ),
                    json=json_body,
                )
                if response.status_code in _UPSTREAM_AUTH_ERROR_STATUSES and attempt == 0:
                    response.close()
                    current_account = runtime.call_async(
                        runtime.controller.refresh_account_tokens,
                        current_account.account_id,
                        force=True,
                    )
                    attempt += 1
                    continue
                return response, current_account

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            if not raw:
                return {}
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Request body must be a JSON object.")
            return data

        def _relay_buffered_response(self, response: httpx.Response) -> None:
            headers = _extract_response_headers(response.headers)
            headers.setdefault("Content-Type", "application/json; charset=utf-8")
            self._send_bytes(response.status_code, response.content, headers=headers)

        def _relay_stream_response(self, response: httpx.Response) -> None:
            self.send_response(response.status_code)
            for key, value in _extract_response_headers(response.headers).items():
                self.send_header(key, value)
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                for chunk in response.iter_bytes():
                    if not chunk:
                        continue
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):  # pragma: no cover
                return

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, raw, headers={"Content-Type": "application/json; charset=utf-8"})

        def _send_openai_error(self, status: int, code: str, message: str) -> None:
            payload = {
                "error": {
                    "message": message,
                    "type": "invalid_request_error" if status < 500 else "server_error",
                    "param": None,
                    "code": code,
                }
            }
            self._send_json(status, payload)

        def _send_bytes(self, status: int, payload: bytes, *, headers: Mapping[str, str]) -> None:
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)

    return CodexProxyHandler


class _HandledResponse(Exception):
    pass


def _upstream_url(settings: AppSettings, path: str) -> str:
    return f"{settings.upstream_base_url.rstrip('/')}{path}"


def _effective_allowed_models(api_key: ApiKeyRecord | None) -> set[str] | None:
    allowed = {item for item in (api_key.allowed_models or []) if item} if api_key else None
    if api_key and api_key.enforced_model:
        forced = {api_key.enforced_model}
        return forced if allowed is None else (allowed & forced)
    return allowed


def _apply_request_policy(
    payload: dict[str, Any],
    api_key: ApiKeyRecord | None,
    settings: AppSettings,
) -> dict[str, Any]:
    normalized = dict(payload)
    model = normalized.get("model")
    if api_key and api_key.enforced_model:
        normalized["model"] = api_key.enforced_model
        model = api_key.enforced_model
    elif not isinstance(model, str) or not model.strip():
        normalized["model"] = settings.default_model
        model = settings.default_model

    allowed_models = _effective_allowed_models(api_key)
    if allowed_models is not None and model not in allowed_models:
        raise ValueError(f"Model {model!r} is not allowed for this API key.")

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


def _build_upstream_headers(
    inbound: Mapping[str, str],
    account: AccountRecord,
    *,
    accept: str,
    content_type: str | None,
) -> dict[str, str]:
    headers: dict[str, str] = {}
    for key, value in inbound.items():
        normalized = key.lower()
        if normalized in {"authorization", "host", "content-length", "connection", "accept-encoding"}:
            continue
        if normalized.startswith("x-forwarded-"):
            continue
        headers[key] = value
    headers["Authorization"] = f"Bearer {account.tokens.access_token}"
    headers["Accept"] = accept
    if content_type is not None:
        headers["Content-Type"] = content_type
    if account.chatgpt_account_id:
        headers["chatgpt-account-id"] = account.chatgpt_account_id
    return headers


def _extract_response_headers(headers: httpx.Headers) -> dict[str, str]:
    result: dict[str, str] = {}
    for key, value in headers.items():
        if key.lower() in _HEADER_ALLOWLIST:
            result[key] = value
    return result


def _filter_codex_models(raw_models: list[Any], allowed_models: set[str] | None) -> list[dict[str, Any]]:
    filtered: list[dict[str, Any]] = []
    for item in raw_models:
        if not isinstance(item, dict):
            continue
        slug = item.get("slug")
        if not isinstance(slug, str) or not slug:
            continue
        if allowed_models is not None and slug not in allowed_models:
            continue
        filtered.append(item)
    return filtered


def _fallback_codex_models(model_names: list[str]) -> list[dict[str, Any]]:
    models: list[dict[str, Any]] = []
    for index, name in enumerate(model_names):
        models.append(
            {
                "slug": name,
                "display_name": name,
                "description": "codextui local proxy model",
                "base_instructions": "",
                "default_reasoning_level": None,
                "supported_reasoning_levels": [],
                "supported_in_api": True,
                "priority": index,
                "minimal_client_version": None,
                "supports_reasoning_summaries": False,
                "support_verbosity": False,
                "default_verbosity": None,
                "supports_parallel_tool_calls": False,
                "context_window": 0,
                "input_modalities": ["text"],
                "available_in_plans": [],
                "prefer_websockets": False,
                "visibility": "list",
            }
        )
    return models


def _to_v1_models_payload(raw_models: list[dict[str, Any]]) -> dict[str, Any]:
    created = int(time.time())
    items: list[dict[str, Any]] = []
    for item in raw_models:
        slug = item.get("slug")
        if not isinstance(slug, str) or not slug:
            continue
        supported_reasoning_levels = item.get("supported_reasoning_levels")
        reasoning_levels = supported_reasoning_levels if isinstance(supported_reasoning_levels, list) else []
        input_modalities = item.get("input_modalities")
        modalities = input_modalities if isinstance(input_modalities, list) else []
        items.append(
            {
                "id": slug,
                "object": "model",
                "created": created,
                "owned_by": "codextui",
                "metadata": {
                    "display_name": item.get("display_name") or slug,
                    "description": item.get("description") or "",
                    "context_window": item.get("context_window") or 0,
                    "input_modalities": modalities,
                    "supported_reasoning_levels": reasoning_levels,
                    "default_reasoning_level": item.get("default_reasoning_level"),
                    "supports_reasoning_summaries": bool(item.get("supports_reasoning_summaries")),
                    "support_verbosity": bool(item.get("support_verbosity")),
                    "default_verbosity": item.get("default_verbosity"),
                    "prefer_websockets": bool(item.get("prefer_websockets")),
                    "supports_parallel_tool_calls": bool(item.get("supports_parallel_tool_calls")),
                    "supported_in_api": item.get("supported_in_api", True),
                    "minimal_client_version": item.get("minimal_client_version"),
                    "priority": item.get("priority") or 0,
                },
            }
        )
    return {"object": "list", "data": items}
