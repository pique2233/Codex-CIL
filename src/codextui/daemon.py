from __future__ import annotations

import asyncio
import base64
from concurrent.futures import Future
from datetime import datetime, timezone
import json
from pathlib import Path
import threading
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from pydantic import BaseModel

from codextui.controller import LocalController
from codextui.models import AppSettings
from codextui.oauth import OAuthError
from codextui.proxy_server import CodexProxyServer


def _json_ready(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return json.loads(value.model_dump_json())
    if isinstance(value, tuple):
        return [_json_ready(item) for item in value]
    if isinstance(value, list):
        return [_json_ready(item) for item in value]
    if isinstance(value, dict):
        return {key: _json_ready(item) for key, item in value.items()}
    return value


def _normalize_api_key_payload(payload: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(payload)
    expires_at = normalized.get("expires_at", ...)
    if isinstance(expires_at, str):
        if expires_at == "":
            normalized["expires_at"] = None
        else:
            parsed = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
            normalized["expires_at"] = parsed if parsed.tzinfo is None else parsed.astimezone(timezone.utc).replace(
                tzinfo=None
            )
    return normalized


class ControllerRuntime:
    def __init__(self, data_dir: str | Path) -> None:
        self.controller = LocalController(Path(data_dir))
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, name="codextui-daemon-loop", daemon=True)
        self._thread.start()

    @property
    def data_dir(self) -> Path:
        return self.controller.data_dir

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def call(self, fn, *args, **kwargs):
        future: Future[Any] = Future()

        def runner() -> None:
            try:
                future.set_result(fn(*args, **kwargs))
            except Exception as exc:  # pragma: no cover
                future.set_exception(exc)

        self._loop.call_soon_threadsafe(runner)
        return future.result()

    def call_async(self, coro_fn, *args, **kwargs):
        coroutine = coro_fn(*args, **kwargs)
        return asyncio.run_coroutine_threadsafe(coroutine, self._loop).result()

    def shutdown(self) -> None:
        try:
            self.call_async(self.controller.cancel_browser_oauth)
        except Exception:
            pass
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5)


class _CodexDaemonHttpServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, request_handler_class, runtime: ControllerRuntime, settings_update_callback) -> None:
        super().__init__(server_address, request_handler_class)
        self.runtime = runtime
        self.settings_update_callback = settings_update_callback


def _make_handler(runtime: ControllerRuntime):
    class CodexDaemonHandler(BaseHTTPRequestHandler):
        server_version = "codextui-daemon/0.1"

        def do_GET(self) -> None:  # noqa: N802
            try:
                self._dispatch("GET")
            except Exception as exc:  # pragma: no cover
                self._send_error_json(500, "internal_error", str(exc))

        def do_POST(self) -> None:  # noqa: N802
            try:
                self._dispatch("POST")
            except Exception as exc:  # pragma: no cover
                self._send_error_json(500, "internal_error", str(exc))

        def do_PUT(self) -> None:  # noqa: N802
            try:
                self._dispatch("PUT")
            except Exception as exc:  # pragma: no cover
                self._send_error_json(500, "internal_error", str(exc))

        def do_PATCH(self) -> None:  # noqa: N802
            try:
                self._dispatch("PATCH")
            except Exception as exc:  # pragma: no cover
                self._send_error_json(500, "internal_error", str(exc))

        def log_message(self, format: str, *args) -> None:  # noqa: A003
            return

        def _dispatch(self, method: str) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            query = parse_qs(parsed.query)
            body = self._read_json_body()
            segments = [segment for segment in path.split("/") if segment]

            try:
                data = self._route(method, segments, body, query)
            except FileNotFoundError as exc:
                self._send_error_json(404, "not_found", str(exc))
                return
            except KeyError as exc:
                self._send_error_json(404, "not_found", str(exc))
                return
            except ValueError as exc:
                self._send_error_json(400, "invalid_request", str(exc))
                return
            except OAuthError as exc:
                self._send_error_json(exc.status_code or 400, exc.code, exc.message)
                return
            except TimeoutError as exc:
                self._send_error_json(408, "timeout", str(exc))
                return

            self._send_json(200, {"ok": True, "data": _json_ready(data)})

        def _route(self, method: str, segments: list[str], body: dict[str, Any], query: dict[str, list[str]]):
            if segments == ["v1", "health"] and method == "GET":
                return {"status": "ok"}
            if segments == ["v1", "meta"] and method == "GET":
                return {
                    "data_dir": str(runtime.data_dir),
                    "browser_oauth": _json_ready(runtime.call(runtime.controller.get_browser_oauth_state)),
                    "device_oauth": _json_ready(runtime.call(runtime.controller.get_device_oauth_state)),
                }
            if segments == ["v1", "overview"] and method == "GET":
                return runtime.call(runtime.controller.overview)
            if segments == ["v1", "accounts"] and method == "GET":
                return runtime.call(runtime.controller.list_accounts)
            if segments == ["v1", "api-keys"] and method == "GET":
                return runtime.call(runtime.controller.list_api_keys)
            if segments == ["v1", "settings"] and method == "GET":
                return runtime.call(runtime.controller.get_settings)
            if segments == ["v1", "settings"] and method == "PUT":
                settings = AppSettings.model_validate(body)
                runtime.call(runtime.controller.update_settings, settings)
                callback = getattr(self.server, "settings_update_callback", None)
                if callable(callback):
                    callback()
                return runtime.call(runtime.controller.get_settings)
            if segments == ["v1", "save"] and method == "POST":
                runtime.call(runtime.controller.save)
                return {"saved": True}
            if segments == ["v1", "reload"] and method == "POST":
                runtime.call(runtime.controller.reload)
                return {"reloaded": True}
            if segments == ["v1", "imports", "account"] and method == "POST":
                content_b64 = body.get("content_b64")
                if not isinstance(content_b64, str):
                    raise ValueError("content_b64 is required.")
                source = body.get("source", "auth_json")
                if not isinstance(source, str):
                    raise ValueError("source must be a string.")
                raw = base64.b64decode(content_b64.encode("ascii"))
                return runtime.call(runtime.controller.import_account_payload, raw, source=source)
            if segments[:2] == ["v1", "accounts"] and len(segments) == 4 and method == "POST":
                account_id = unquote(segments[2])
                action = segments[3]
                if action == "pause":
                    runtime.call(runtime.controller.pause_account, account_id)
                    return {"account_id": account_id, "status": "paused"}
                if action == "resume":
                    runtime.call(runtime.controller.reactivate_account, account_id)
                    return {"account_id": account_id, "status": "active"}
                if action == "delete":
                    runtime.call(runtime.controller.delete_account, account_id)
                    return {"account_id": account_id, "deleted": True}
            if segments == ["v1", "oauth", "browser"] and method == "GET":
                return runtime.call(runtime.controller.get_browser_oauth_state)
            if segments == ["v1", "oauth", "browser", "start"] and method == "POST":
                return runtime.call_async(runtime.controller.start_browser_oauth)
            if segments == ["v1", "oauth", "browser", "wait"] and method == "GET":
                timeout = query.get("timeout", [None])[0]
                return runtime.call_async(_wait_for_browser_oauth, runtime.controller, timeout)
            if segments == ["v1", "oauth", "browser", "cancel"] and method == "POST":
                runtime.call_async(runtime.controller.cancel_browser_oauth)
                return runtime.call(runtime.controller.get_browser_oauth_state)
            if segments == ["v1", "oauth", "browser", "manual-callback"] and method == "POST":
                callback_url = body.get("callback_url")
                if not isinstance(callback_url, str) or not callback_url.strip():
                    raise ValueError("callback_url is required.")
                return runtime.call_async(runtime.controller.submit_manual_callback, callback_url.strip())
            if segments == ["v1", "oauth", "device"] and method == "GET":
                return runtime.call(runtime.controller.get_device_oauth_state)
            if segments == ["v1", "oauth", "device", "start"] and method == "POST":
                return runtime.call_async(runtime.controller.start_device_oauth)
            if segments == ["v1", "oauth", "device", "poll"] and method == "POST":
                return runtime.call_async(runtime.controller.poll_device_oauth)
            if segments == ["v1", "api-keys"] and method == "POST":
                payload = _normalize_api_key_payload(body)
                return runtime.call(
                    runtime.controller.create_api_key,
                    name=payload.get("name"),
                    allowed_models=payload.get("allowed_models"),
                    enforced_model=payload.get("enforced_model"),
                    enforced_reasoning_effort=payload.get("enforced_reasoning_effort"),
                    enforced_service_tier=payload.get("enforced_service_tier"),
                    assigned_account_ids=payload.get("assigned_account_ids"),
                    expires_at=payload.get("expires_at"),
                )
            if segments[:2] == ["v1", "api-keys"] and len(segments) == 3 and method == "PATCH":
                key_id = unquote(segments[2])
                return runtime.call(runtime.controller.update_api_key, key_id, **_normalize_api_key_payload(body))
            if segments[:2] == ["v1", "api-keys"] and len(segments) == 4 and method == "POST":
                key_id = unquote(segments[2])
                action = segments[3]
                if action == "regenerate":
                    return runtime.call(runtime.controller.regenerate_api_key, key_id)
                if action == "delete":
                    runtime.call(runtime.controller.delete_api_key, key_id)
                    return {"id": key_id, "deleted": True}
            raise FileNotFoundError(f"Unknown route: {method} /{'/'.join(segments)}")

        def _read_json_body(self) -> dict[str, Any]:
            if self.command in {"GET"}:
                return {}
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            if not raw:
                return {}
            return json.loads(raw.decode("utf-8"))

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_error_json(self, status: int, code: str, message: str) -> None:
            self._send_json(status, {"ok": False, "error": {"code": code, "message": message}})

    return CodexDaemonHandler


async def _wait_for_browser_oauth(controller: LocalController, timeout: str | None):
    if timeout is None:
        return await controller.wait_for_browser_oauth()
    timeout_seconds = float(timeout)
    return await asyncio.wait_for(controller.wait_for_browser_oauth(), timeout_seconds)


class CodexDaemon:
    def __init__(
        self,
        *,
        data_dir: str,
        host: str = "127.0.0.1",
        port: int = 8099,
        settings_overrides: dict[str, Any] | None = None,
    ) -> None:
        self.runtime = ControllerRuntime(data_dir)
        if settings_overrides:
            self._apply_settings_overrides(settings_overrides)
        self.host = host
        self.port = port
        self._proxy_server = CodexProxyServer(self.runtime)
        self._server = _CodexDaemonHttpServer(
            (host, port),
            _make_handler(self.runtime),
            self.runtime,
            self._restart_proxy_from_settings,
        )

    def _apply_settings_overrides(self, overrides: dict[str, Any]) -> None:
        settings = self.runtime.call(self.runtime.controller.get_settings)
        updated = settings.model_copy()
        for field_name, value in overrides.items():
            setattr(updated, field_name, value)
        self.runtime.call(self.runtime.controller.update_settings, updated)

    def _restart_proxy_from_settings(self) -> None:
        self._proxy_server.restart_from_settings()

    def serve_forever(self) -> None:
        try:
            self._proxy_server.start_from_settings()
            self._server.serve_forever()
        finally:
            self._proxy_server.shutdown()
            self._server.server_close()
            self.runtime.shutdown()

    def shutdown(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._proxy_server.shutdown()
        self.runtime.shutdown()
