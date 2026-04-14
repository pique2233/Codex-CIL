from __future__ import annotations

from datetime import datetime
from pathlib import Path
import webbrowser

from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, DataTable, Footer, Header, Input, RichLog, Static, Switch, TabbedContent, TabPane, TextArea

from codextui.controller import LocalController
from codextui.models import AccountRecord, ApiKeyRecord, AppSettings


def _format_dt(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M") if value else "-"


def _parse_csv(value: str) -> list[str] | None:
    items = [item.strip() for item in value.split(",") if item.strip()]
    return items or None


def _parse_optional_token(value: str) -> tuple[bool, str | None]:
    raw = value.strip()
    if not raw:
        return False, None
    if raw == "-":
        return True, None
    return True, raw


def _parse_optional_csv(value: str) -> tuple[bool, list[str] | None]:
    raw = value.strip()
    if not raw:
        return False, None
    if raw == "-":
        return True, None
    return True, _parse_csv(raw)


def _parse_optional_dt(value: str):
    raw = value.strip()
    if not raw:
        return False, None
    if raw == "-":
        return True, None
    return True, datetime.fromisoformat(raw.replace("Z", "+00:00"))


class CodexTuiApp(App[None]):
    CSS = """
    Screen { layout: vertical; }
    #app-layout { height: 1fr; }
    #sidebar { width: 34; min-width: 34; border: round $surface; padding: 1; }
    #content { width: 1fr; padding: 0 1; }
    #sidebar-title { text-style: bold; margin-bottom: 1; }
    .field-label { margin-top: 1; text-style: bold; }
    Button { margin: 0 1 1 0; }
    Input { margin-bottom: 1; }
    .detail { height: 10; border: round $surface; padding: 1; margin-top: 1; }
    .copybox { height: 4; border: round $surface; margin-top: 1; }
    #activity-log { height: 1fr; border: round $surface; }
    #main-tabs { height: 1fr; }
    DataTable { height: 1fr; margin-top: 1; }
    .toggle-row { height: auto; margin-bottom: 1; }
    #api-actions { height: auto; margin: 1 0; }
    .action-row { height: 3; width: auto; }
    .action-row Button { min-width: 18; height: 3; width: auto; content-align: center middle; }
    """

    BINDINGS = [("ctrl+c", "quit", "Quit"), ("ctrl+r", "refresh_current", "Refresh")]

    def __init__(self, *, data_dir: str | None = None, controller=None) -> None:
        super().__init__()
        if controller is None:
            if data_dir is None:
                raise ValueError("data_dir is required when controller is not provided.")
            controller = LocalController(Path(data_dir))
        self.controller = controller
        self.account_ids: list[str] = []
        self.api_key_ids: list[str] = []
        self._browser_oauth_waiter = None
        self._revealed_api_keys: dict[str, str] = {}

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Horizontal(id="app-layout"):
            with Vertical(id="sidebar"):
                yield Static("codextui", id="sidebar-title")
                yield Static("Data directory", classes="field-label")
                yield Static(str(self.controller.data_dir), id="data-dir")
                yield Button("Reload", id="reload", variant="primary")
                yield Button("Save", id="save")
                yield Static("", id="summary")
                yield Static("Activity", classes="field-label")
                yield RichLog(id="activity-log", wrap=True, markup=False)
            with Vertical(id="content"):
                with TabbedContent(id="main-tabs"):
                    with TabPane("Overview"):
                        with VerticalScroll():
                            yield Static("", id="overview-summary", classes="detail")
                            yield DataTable(id="overview-table")
                    with TabPane("Accounts"):
                        with VerticalScroll():
                            yield Static("Import auth.json", classes="field-label")
                            yield Input(placeholder="/path/to/auth.json or directory", id="account-path")
                            with Horizontal():
                                yield Button("Import File", id="import-file", variant="primary")
                                yield Button("Batch Import Dir", id="import-dir")
                                yield Button("Refresh Accounts", id="refresh-accounts")
                            yield Static("OAuth helpers", classes="field-label")
                            with Horizontal():
                                yield Button("OAuth Browser", id="oauth-browser")
                                yield Button("OAuth Device", id="oauth-device")
                                yield Button("Poll Device", id="oauth-poll")
                            yield Input(placeholder="Manual callback URL", id="oauth-callback-url")
                            with Horizontal():
                                yield Button("Submit Callback", id="oauth-callback")
                                yield Button("Use Selected", id="account-use-selected")
                                yield Button("Pause", id="account-pause")
                                yield Button("Resume", id="account-resume")
                                yield Button("Delete", id="account-delete", variant="error")
                            yield DataTable(id="accounts-table")
                            yield Static("", id="account-detail", classes="detail")
                    with TabPane("API Keys"):
                        with VerticalScroll():
                            yield Input(placeholder="Name (required on create)", id="api-name")
                            yield Input(placeholder="Allowed models, comma-separated or '-' to clear", id="api-allowed-models")
                            yield Input(placeholder="Enforced model or '-' to clear", id="api-enforced-model")
                            yield Input(placeholder="Reasoning effort", id="api-reasoning")
                            yield Input(placeholder="Service tier", id="api-service-tier")
                            yield Input(placeholder="Expires at ISO8601 or '-' to clear", id="api-expires-at")
                            yield Input(placeholder="Assigned account ids, comma-separated or '-' to clear", id="api-account-ids")
                            with Vertical(id="api-actions"):
                                with Horizontal(classes="action-row"):
                                    yield Button("Create", id="api-create", variant="primary")
                                    yield Button("Use Selected", id="api-use-selected")
                                    yield Button("Update Selected", id="api-update")
                                with Horizontal(classes="action-row"):
                                    yield Button("Toggle Active", id="api-toggle-active")
                                    yield Button("Regenerate", id="api-regenerate")
                                    yield Button("Copy Key", id="api-copy-key")
                                with Horizontal(classes="action-row"):
                                    yield Button("Delete", id="api-delete", variant="error")
                                    yield Button("Clear Form", id="api-clear")
                                    yield Button("Refresh Keys", id="refresh-api")
                            yield DataTable(id="api-table")
                            yield Static("", id="api-detail", classes="detail")
                            yield Static("Revealed plain key", classes="field-label")
                            yield TextArea("", id="api-plain-key", read_only=True, classes="copybox")
                    with TabPane("Settings"):
                        with VerticalScroll():
                            yield Input(placeholder="Listen host", id="setting-listen-host")
                            yield Input(placeholder="Listen port", id="setting-listen-port")
                            yield Input(placeholder="Default model", id="setting-default-model")
                            yield Input(placeholder="Auth base URL", id="setting-auth-base-url")
                            yield Input(placeholder="OAuth redirect URI", id="setting-oauth-redirect-uri")
                            yield Input(placeholder="OAuth callback bind host", id="setting-oauth-callback-host")
                            yield Input(placeholder="OAuth callback bind port", id="setting-oauth-callback-port")
                            with Horizontal(classes="toggle-row"):
                                yield Static("API key auth")
                                yield Switch(id="setting-api-key-auth")
                            with Horizontal(classes="toggle-row"):
                                yield Static("Import without overwrite")
                                yield Switch(id="setting-import-without-overwrite")
                            with Horizontal(classes="toggle-row"):
                                yield Static("Sticky threads")
                                yield Switch(id="setting-sticky-threads")
                            with Horizontal():
                                yield Button("Load Settings", id="settings-load")
                                yield Button("Save Settings", id="settings-save", variant="primary")
                            yield Static("", id="settings-detail", classes="detail")
        yield Footer()

    async def on_mount(self) -> None:
        self.sub_title = f"local store: {self.controller.data_dir}"
        self._configure_tables()
        self._render_all()

    async def on_unmount(self) -> None:
        if hasattr(self.controller, "aclose"):
            await self.controller.aclose()
            return
        if hasattr(self.controller, "close"):
            self.controller.close()

    def _configure_tables(self) -> None:
        overview = self.query_one("#overview-table", DataTable)
        overview.cursor_type = "row"
        overview.add_columns("Account", "Email", "Plan", "Status", "Updated")

        accounts = self.query_one("#accounts-table", DataTable)
        accounts.cursor_type = "row"
        accounts.add_columns("Account", "Email", "Plan", "Status", "Source", "Refresh")

        api_table = self.query_one("#api-table", DataTable)
        api_table.cursor_type = "row"
        api_table.add_columns("Name", "Prefix", "Active", "Models", "Expires", "Accounts")

    def _log(self, message: str) -> None:
        self.query_one("#activity-log", RichLog).write(message)

    def _notify_error(self, message: str) -> None:
        self.notify(message, severity="error")
        self._log(f"ERROR: {message}")

    def _render_all(self) -> None:
        self._render_overview()
        self._render_accounts()
        self._render_api_keys()
        self._render_settings()
        overview = self.controller.overview()
        self.query_one("#summary", Static).update(
            "\n".join(
                [
                    f"Accounts: {overview.account_count}",
                    f"API keys: {overview.api_key_count}",
                    f"Listen: {overview.listen_address}",
                    f"Model: {overview.default_model}",
                ]
            )
        )

    def _render_overview(self) -> None:
        overview = self.controller.overview()
        self.query_one("#overview-summary", Static).update(
            "\n".join(
                [
                    f"Accounts: {overview.account_count}",
                    f"Active accounts: {overview.active_accounts}",
                    f"Paused accounts: {overview.paused_accounts}",
                    f"API keys: {overview.api_key_count}",
                    f"Active API keys: {overview.active_api_keys}",
                    f"Default model: {overview.default_model}",
                    f"Listen: {overview.listen_address}",
                ]
            )
        )
        table = self.query_one("#overview-table", DataTable)
        table.clear(columns=False)
        for account in self.controller.list_accounts():
            table.add_row(
                account.account_id,
                account.email,
                account.plan_type,
                account.status,
                _format_dt(account.updated_at),
            )

    def _render_accounts(self) -> None:
        table = self.query_one("#accounts-table", DataTable)
        table.clear(columns=False)
        self.account_ids = []
        for account in self.controller.list_accounts():
            self.account_ids.append(account.account_id)
            table.add_row(
                account.account_id,
                account.email,
                account.plan_type,
                account.status,
                account.source,
                _format_dt(account.last_refresh_at),
            )
        if self.controller.list_accounts():
            self._show_account_detail(self.controller.list_accounts()[0])
        else:
            self.query_one("#account-detail", Static).update("No accounts imported.")

    def _render_api_keys(self) -> None:
        table = self.query_one("#api-table", DataTable)
        table.clear(columns=False)
        self.api_key_ids = []
        for api_key in self.controller.list_api_keys():
            self.api_key_ids.append(api_key.id)
            account_scope = self._format_account_scope(api_key)
            table.add_row(
                api_key.name,
                api_key.key_prefix,
                "yes" if api_key.is_active else "no",
                str(len(api_key.allowed_models or [])) if api_key.allowed_models is not None else "all",
                _format_dt(api_key.expires_at),
                account_scope,
            )
        if self.controller.list_api_keys():
            self._show_api_detail(self.controller.list_api_keys()[0])
        else:
            self.query_one("#api-detail", Static).update("No API keys created.")
            self.query_one("#api-plain-key", TextArea).text = ""

    def _render_settings(self) -> None:
        settings = self.controller.get_settings()
        self.query_one("#setting-listen-host", Input).value = settings.listen_host
        self.query_one("#setting-listen-port", Input).value = str(settings.listen_port)
        self.query_one("#setting-default-model", Input).value = settings.default_model
        self.query_one("#setting-auth-base-url", Input).value = settings.auth_base_url
        self.query_one("#setting-oauth-redirect-uri", Input).value = settings.oauth_redirect_uri
        self.query_one("#setting-oauth-callback-host", Input).value = settings.oauth_callback_host
        self.query_one("#setting-oauth-callback-port", Input).value = str(settings.oauth_callback_port)
        self.query_one("#setting-api-key-auth", Switch).value = settings.api_key_auth_enabled
        self.query_one("#setting-import-without-overwrite", Switch).value = settings.import_without_overwrite
        self.query_one("#setting-sticky-threads", Switch).value = settings.sticky_threads_enabled
        self.query_one("#settings-detail", Static).update(
            "\n".join(
                [
                    f"Auth base: {settings.auth_base_url}",
                    f"OAuth redirect: {settings.oauth_redirect_uri}",
                    f"OAuth bind: {settings.oauth_callback_host}:{settings.oauth_callback_port}",
                    f"Listen: http://{settings.listen_host}:{settings.listen_port}",
                ]
            )
        )

    def _selected_account(self) -> AccountRecord | None:
        if not self.account_ids:
            return None
        row = self.query_one("#accounts-table", DataTable).cursor_row
        if row is None or row < 0 or row >= len(self.account_ids):
            return self.controller.list_accounts()[0]
        selected_id = self.account_ids[row]
        return next((item for item in self.controller.list_accounts() if item.account_id == selected_id), None)

    def _selected_api_key(self) -> ApiKeyRecord | None:
        if not self.api_key_ids:
            return None
        row = self.query_one("#api-table", DataTable).cursor_row
        if row is None or row < 0 or row >= len(self.api_key_ids):
            return self.controller.list_api_keys()[0]
        selected_id = self.api_key_ids[row]
        return next((item for item in self.controller.list_api_keys() if item.id == selected_id), None)

    def _show_account_detail(self, account: AccountRecord) -> None:
        self.query_one("#account-detail", Static).update(
            "\n".join(
                [
                    f"Account: {account.account_id}",
                    f"Email: {account.email}",
                    f"Plan: {account.plan_type}",
                    f"Status: {account.status}",
                    f"Source: {account.source}",
                    f"ChatGPT account id: {account.chatgpt_account_id or '-'}",
                    f"Updated: {_format_dt(account.updated_at)}",
                ]
            )
        )

    def _show_api_detail(self, api_key: ApiKeyRecord, *, reveal_key: str | None = None) -> None:
        effective_reveal_key = reveal_key if reveal_key is not None else self._revealed_api_keys.get(api_key.id)
        account_scope = self._format_account_scope(api_key, detailed=True)
        self.query_one("#api-detail", Static).update(
            "\n".join(
                [
                    f"ID: {api_key.id}",
                    f"Name: {api_key.name}",
                    f"Prefix: {api_key.key_prefix}",
                    f"Active: {'yes' if api_key.is_active else 'no'}",
                    f"Allowed models: {', '.join(api_key.allowed_models or []) or 'all'}",
                    f"Enforced model: {api_key.enforced_model or '-'}",
                    f"Assigned accounts: {account_scope}",
                    f"Expires: {_format_dt(api_key.expires_at)}",
                ]
            )
        )
        plain_key_area = self.query_one("#api-plain-key", TextArea)
        plain_key_area.text = effective_reveal_key or ""

    def _load_selected_key_into_form(self, api_key: ApiKeyRecord) -> None:
        self.query_one("#api-name", Input).value = api_key.name
        self.query_one("#api-allowed-models", Input).value = ",".join(api_key.allowed_models or [])
        self.query_one("#api-enforced-model", Input).value = api_key.enforced_model or ""
        self.query_one("#api-reasoning", Input).value = api_key.enforced_reasoning_effort or ""
        self.query_one("#api-service-tier", Input).value = api_key.enforced_service_tier or ""
        self.query_one("#api-expires-at", Input).value = api_key.expires_at.isoformat() if api_key.expires_at else ""
        self.query_one("#api-account-ids", Input).value = ",".join(api_key.assigned_account_ids)

    def _clear_api_form(self) -> None:
        for widget_id in (
            "#api-name",
            "#api-allowed-models",
            "#api-enforced-model",
            "#api-reasoning",
            "#api-service-tier",
            "#api-expires-at",
            "#api-account-ids",
        ):
            self.query_one(widget_id, Input).value = ""

    def _format_account_scope(self, api_key: ApiKeyRecord, *, detailed: bool = False) -> str:
        if not api_key.assigned_account_ids:
            total = len(self.controller.list_accounts())
            return f"all ({total})" if detailed else "all"
        if detailed:
            return ", ".join(api_key.assigned_account_ids)
        return str(len(api_key.assigned_account_ids))

    async def action_refresh_current(self) -> None:
        self.controller.reload()
        self._render_all()
        self._log("Data reloaded from disk")

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        try:
            await self._handle_button(event.button.id)
        except Exception as exc:
            self._notify_error(str(exc))

    async def _handle_button(self, button_id: str | None) -> None:
        if button_id == "reload":
            await self.action_refresh_current()
            return
        if button_id == "save":
            self.controller.save()
            self._log("Data saved")
            return
        if button_id == "import-file":
            path = Path(self.query_one("#account-path", Input).value).expanduser()
            account = self.controller.import_account_file(path)
            self._log(f"Imported account {account.account_id} from {path}")
            self._render_all()
            return
        if button_id == "import-dir":
            imported, failed = self.controller.batch_import_directory(self.query_one("#account-path", Input).value)
            self._log(f"Batch import: {len(imported)} imported, {len(failed)} failed")
            for file_path, reason in failed[:20]:
                self._log(f"ERR {file_path}: {reason}")
            self._render_all()
            return
        if button_id == "refresh-accounts":
            self._render_accounts()
            return
        if button_id == "oauth-browser":
            state = await self.controller.start_browser_oauth()
            self._log(f"Browser OAuth started: {state.authorization_url}")
            self._log(f"Listening for callback on {state.callback_url}")
            if state.authorization_url:
                webbrowser.open(state.authorization_url)
            if self._browser_oauth_waiter is not None:
                self._browser_oauth_waiter.cancel()
            self._browser_oauth_waiter = self.run_worker(
                self._wait_for_browser_oauth_completion(),
                exclusive=False,
                group="browser-oauth",
            )
            return
        if button_id == "oauth-device":
            state = await self.controller.start_device_oauth()
            self._log(f"Device OAuth started: {state.verification_url}")
            self._log(f"Code: {state.user_code}")
            return
        if button_id == "oauth-poll":
            account = await self.controller.poll_device_oauth()
            if account is None:
                self._log("Device OAuth still pending")
            else:
                self._log(f"Device OAuth imported account {account.account_id}")
                self._render_all()
            return
        if button_id == "oauth-callback":
            callback_url = self.query_one("#oauth-callback-url", Input).value.strip()
            account = await self.controller.submit_manual_callback(callback_url)
            self._log(f"Browser OAuth imported account {account.account_id}")
            self._render_all()
            return
        if button_id == "account-use-selected":
            account = self._selected_account()
            if account:
                self._show_account_detail(account)
            return
        if button_id == "account-pause":
            account = self._selected_account()
            if account:
                self.controller.pause_account(account.account_id)
                self._log(f"Paused account {account.account_id}")
                self._render_all()
            return
        if button_id == "account-resume":
            account = self._selected_account()
            if account:
                self.controller.reactivate_account(account.account_id)
                self._log(f"Reactivated account {account.account_id}")
                self._render_all()
            return
        if button_id == "account-delete":
            account = self._selected_account()
            if account:
                self.controller.delete_account(account.account_id)
                self._log(f"Deleted account {account.account_id}")
                self._render_all()
            return
        if button_id == "api-create":
            name = self.query_one("#api-name", Input).value.strip()
            if not name:
                raise ValueError("Name is required.")
            _, allowed_models = _parse_optional_csv(self.query_one("#api-allowed-models", Input).value)
            _, enforced_model = _parse_optional_token(self.query_one("#api-enforced-model", Input).value)
            _, reasoning = _parse_optional_token(self.query_one("#api-reasoning", Input).value)
            _, service_tier = _parse_optional_token(self.query_one("#api-service-tier", Input).value)
            expires_set, expires_at = _parse_optional_dt(self.query_one("#api-expires-at", Input).value)
            _, assigned = _parse_optional_csv(self.query_one("#api-account-ids", Input).value)
            record, plain_key = self.controller.create_api_key(
                name=name,
                allowed_models=allowed_models,
                enforced_model=enforced_model,
                enforced_reasoning_effort=reasoning,
                enforced_service_tier=service_tier,
                assigned_account_ids=assigned,
                expires_at=expires_at if expires_set else None,
            )
            self._revealed_api_keys[record.id] = plain_key
            self._show_api_detail(record, reveal_key=plain_key)
            self._log(f"Created API key {record.name}")
            self._render_all()
            return
        if button_id == "api-use-selected":
            api_key = self._selected_api_key()
            if api_key:
                self._load_selected_key_into_form(api_key)
                self._show_api_detail(api_key)
            return
        if button_id == "api-update":
            api_key = self._selected_api_key()
            if api_key is None:
                raise ValueError("No API key selected.")
            payload: dict = {}
            name = self.query_one("#api-name", Input).value.strip()
            if name:
                payload["name"] = name
            allowed_set, allowed_models = _parse_optional_csv(self.query_one("#api-allowed-models", Input).value)
            if allowed_set:
                payload["allowed_models"] = allowed_models
            enforced_set, enforced_model = _parse_optional_token(self.query_one("#api-enforced-model", Input).value)
            if enforced_set:
                payload["enforced_model"] = enforced_model
            reasoning_set, reasoning = _parse_optional_token(self.query_one("#api-reasoning", Input).value)
            if reasoning_set:
                payload["enforced_reasoning_effort"] = reasoning
            tier_set, service_tier = _parse_optional_token(self.query_one("#api-service-tier", Input).value)
            if tier_set:
                payload["enforced_service_tier"] = service_tier
            expires_set, expires_at = _parse_optional_dt(self.query_one("#api-expires-at", Input).value)
            if expires_set:
                payload["expires_at"] = expires_at
            assigned_set, assigned = _parse_optional_csv(self.query_one("#api-account-ids", Input).value)
            if assigned_set:
                payload["assigned_account_ids"] = assigned
            updated = self.controller.update_api_key(api_key.id, **payload)
            self._log(f"Updated API key {updated.name}")
            self._render_all()
            return
        if button_id == "api-toggle-active":
            api_key = self._selected_api_key()
            if api_key is None:
                raise ValueError("No API key selected.")
            updated = self.controller.update_api_key(api_key.id, is_active=not api_key.is_active)
            self._log(f"API key {updated.name} active={updated.is_active}")
            self._render_all()
            return
        if button_id == "api-regenerate":
            api_key = self._selected_api_key()
            if api_key is None:
                raise ValueError("No API key selected.")
            updated, plain_key = self.controller.regenerate_api_key(api_key.id)
            self._revealed_api_keys[updated.id] = plain_key
            self._show_api_detail(updated, reveal_key=plain_key)
            self._log(f"Regenerated API key {updated.name}")
            self._render_all()
            return
        if button_id == "api-copy-key":
            api_key = self._selected_api_key()
            if api_key is None:
                raise ValueError("No API key selected.")
            plain_key = self._revealed_api_keys.get(api_key.id)
            if not plain_key:
                raise ValueError("This key's full value is only available right after create/regenerate in the current session.")
            self.copy_to_clipboard(plain_key)
            self.notify("API key copied to clipboard.")
            self._log(f"Copied plain key for {api_key.name}")
            return
        if button_id == "api-delete":
            api_key = self._selected_api_key()
            if api_key is None:
                raise ValueError("No API key selected.")
            self._revealed_api_keys.pop(api_key.id, None)
            self.controller.delete_api_key(api_key.id)
            self._log(f"Deleted API key {api_key.name}")
            self._render_all()
            return
        if button_id == "api-clear":
            self._clear_api_form()
            return
        if button_id == "refresh-api":
            self._render_api_keys()
            return
        if button_id == "settings-load":
            self._render_settings()
            return
        if button_id == "settings-save":
            settings = AppSettings(
                listen_host=self.query_one("#setting-listen-host", Input).value.strip() or "127.0.0.1",
                listen_port=int(self.query_one("#setting-listen-port", Input).value.strip() or "8088"),
                default_model=self.query_one("#setting-default-model", Input).value.strip() or "gpt-5.4",
                auth_base_url=self.query_one("#setting-auth-base-url", Input).value.strip() or "https://auth.openai.com",
                oauth_redirect_uri=self.query_one("#setting-oauth-redirect-uri", Input).value.strip()
                or "http://localhost:1455/auth/callback",
                oauth_callback_host=self.query_one("#setting-oauth-callback-host", Input).value.strip() or "127.0.0.1",
                oauth_callback_port=int(
                    self.query_one("#setting-oauth-callback-port", Input).value.strip() or "1455"
                ),
                api_key_auth_enabled=self.query_one("#setting-api-key-auth", Switch).value,
                import_without_overwrite=self.query_one("#setting-import-without-overwrite", Switch).value,
                sticky_threads_enabled=self.query_one("#setting-sticky-threads", Switch).value,
                oauth_client_id=self.controller.get_settings().oauth_client_id,
                oauth_originator=self.controller.get_settings().oauth_originator,
                oauth_scope=self.controller.get_settings().oauth_scope,
            )
            self.controller.update_settings(settings)
            self._log("Settings updated")
            self._render_all()
            return

    async def _wait_for_browser_oauth_completion(self) -> None:
        try:
            account = await self.controller.wait_for_browser_oauth()
        except Exception as exc:
            self._notify_error(f"Browser OAuth failed: {exc}")
            return
        self._log(f"Browser OAuth imported account {account.account_id}")
        self.notify(f"Browser OAuth imported {account.email}")
        self._render_all()
