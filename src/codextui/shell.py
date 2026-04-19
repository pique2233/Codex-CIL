from __future__ import annotations

import asyncio
from collections.abc import Iterable
from datetime import datetime
import hashlib
from pathlib import Path
import shlex
import sys
import webbrowser

try:
    import readline
except ImportError:  # pragma: no cover
    readline = None

try:
    from prompt_toolkit import PromptSession
    from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
    from prompt_toolkit.completion import Completer, Completion
    from prompt_toolkit.document import Document
    from prompt_toolkit.formatted_text import HTML
    from prompt_toolkit.history import FileHistory
    from prompt_toolkit.shortcuts import CompleteStyle
    from prompt_toolkit.styles import Style as PromptStyle
except ImportError:  # pragma: no cover
    AutoSuggestFromHistory = None
    CompleteStyle = None
    Completion = None
    Completer = object
    Document = None
    FileHistory = None
    HTML = None
    PromptSession = None
    PromptStyle = None

from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from codextui.controller import LocalController
from codextui.models import AccountRecord, ApiKeyRecord


def _format_dt(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M") if value else "-"


def _parse_csv(value: str) -> list[str] | None:
    items = [item.strip() for item in value.split(",") if item.strip()]
    return items or None


def _parse_optional_csv(value: str) -> tuple[bool, list[str] | None]:
    raw = value.strip()
    if not raw:
        return False, None
    if raw == "-":
        return True, None
    return True, _parse_csv(raw)


def _parse_optional_token(value: str) -> tuple[bool, str | None]:
    raw = value.strip()
    if not raw:
        return False, None
    if raw == "-":
        return True, None
    return True, raw


def _parse_optional_dt(value: str) -> tuple[bool, datetime | None]:
    raw = value.strip()
    if not raw:
        return False, None
    if raw == "-":
        return True, None
    return True, datetime.fromisoformat(raw.replace("Z", "+00:00"))


def _parse_bool(value: str) -> bool:
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "y", "on"}:
        return True
    if normalized in {"0", "false", "no", "n", "off"}:
        return False
    raise ValueError(f"Invalid boolean value: {value}")


TOP_LEVEL_COMMANDS: dict[str, str] = {
    "/help": "Show command list",
    "/overview": "Show workspace summary",
    "/accounts": "List imported accounts",
    "/account": "Show, pause, resume or delete an account",
    "/import": "Import auth.json file or batch import a directory",
    "/oauth": "Start browser or device OAuth",
    "/keys": "List API keys",
    "/key": "Create, update, regenerate or delete an API key",
    "/settings": "Show or update local settings",
    "/save": "Save local data to disk",
    "/reload": "Reload local data from disk",
    "/clear": "Clear the terminal and redraw intro",
    "/exit": "Exit the shell",
}

ACCOUNT_ACTIONS: dict[str, str] = {
    "show": "Show one account",
    "pause": "Pause account",
    "resume": "Resume account",
    "delete": "Delete account",
}

OAUTH_ACTIONS: dict[str, str] = {
    "browser": "Start browser OAuth",
    "device": "Use device OAuth helpers",
}

OAUTH_DEVICE_ACTIONS: dict[str, str] = {
    "start": "Request device code",
    "poll": "Poll device OAuth result",
}

KEY_ACTIONS: dict[str, str] = {
    "create": "Interactive API key creation",
    "show": "Show one API key",
    "update": "Interactive API key update",
    "toggle": "Enable or disable an API key",
    "regenerate": "Regenerate and reveal a new key value",
    "delete": "Delete an API key",
    "reveal": "Re-show a key from this shell session",
}

SETTINGS_ACTIONS: dict[str, str] = {
    "set": "Update one setting",
}

BOOLEAN_SETTING_VALUES: dict[str, str] = {
    "true": "Enable setting",
    "false": "Disable setting",
}

ROOT_ACTIONS: tuple[str, ...] = (
    "help",
    "overview",
    "accounts",
    "account",
    "import",
    "oauth",
    "keys",
    "key",
    "settings",
    "save",
    "reload",
    "clear",
    "exit",
)

if PromptStyle is not None:
    PROMPT_STYLE = PromptStyle.from_dict(
        {
            "prompt": "bold #7dd3fc",
            "muted": "#94a3b8",
            "completion-menu.completion": "bg:#0f172a #cbd5e1",
            "completion-menu.completion.current": "bg:#2563eb #f8fafc",
            "completion-menu.meta.completion": "bg:#0f172a #64748b",
            "completion-menu.meta.completion.current": "bg:#2563eb #e2e8f0",
            "scrollbar.background": "bg:#0f172a",
            "scrollbar.button": "bg:#334155",
        }
    )
else:  # pragma: no cover
    PROMPT_STYLE = None


class _ShellCompleter(Completer):
    def __init__(self, shell: "CodexCliShell") -> None:
        self._shell = shell

    def get_completions(self, document: Document, complete_event):
        text = document.text_before_cursor
        stripped = text.lstrip()
        if not stripped.startswith("/"):
            return

        parts = stripped.split()
        if stripped.endswith(" "):
            parts.append("")

        if not parts:
            return

        if len(parts) == 1:
            yield from self._yield_matches(TOP_LEVEL_COMMANDS, parts[0])
            return

        root = parts[0].lower()
        fragment = parts[-1]
        if root == "/account":
            if len(parts) == 2:
                yield from self._yield_matches(ACCOUNT_ACTIONS, fragment)
                return
            if len(parts) == 3 and parts[1].lower() in ACCOUNT_ACTIONS:
                yield from self._yield_matches(self._account_targets(), fragment)
                return
        if root == "/oauth":
            if len(parts) == 2:
                yield from self._yield_matches(OAUTH_ACTIONS, fragment)
                return
            if len(parts) == 3 and parts[1].lower() == "device":
                yield from self._yield_matches(OAUTH_DEVICE_ACTIONS, fragment)
                return
        if root == "/key":
            if len(parts) == 2:
                yield from self._yield_matches(KEY_ACTIONS, fragment)
                return
            if len(parts) == 3 and parts[1].lower() in {"show", "update", "toggle", "regenerate", "delete", "reveal"}:
                yield from self._yield_matches(self._key_targets(), fragment)
                return
        if root == "/settings":
            if len(parts) == 2:
                yield from self._yield_matches(SETTINGS_ACTIONS, fragment)
                return
            if len(parts) == 3 and parts[1].lower() == "set":
                yield from self._yield_matches(self._setting_fields(), fragment)
                return
            if len(parts) == 4 and parts[1].lower() == "set":
                setting_name = parts[2]
                if setting_name in self._boolean_setting_names():
                    yield from self._yield_matches(BOOLEAN_SETTING_VALUES, fragment)
                return

    def _yield_matches(self, options: dict[str, str] | Iterable[str], fragment: str):
        if isinstance(options, dict):
            items = options.items()
        else:
            items = ((value, "") for value in options)
        for value, meta in items:
            if fragment and not value.startswith(fragment):
                continue
            yield Completion(value, start_position=-len(fragment), display_meta=meta)

    def _account_targets(self) -> dict[str, str]:
        entries: dict[str, str] = {}
        for account in self._shell.controller.list_accounts():
            entries[account.account_id] = account.email
            entries[account.email] = account.account_id
        return entries

    def _key_targets(self) -> dict[str, str]:
        entries: dict[str, str] = {}
        for api_key in self._shell.controller.list_api_keys():
            entries[api_key.id] = api_key.name
            entries[api_key.name] = api_key.key_prefix
            entries[api_key.key_prefix] = api_key.name
        return entries

    def _setting_fields(self) -> dict[str, str]:
        entries: dict[str, str] = {}
        settings_type = type(self._shell.controller.get_settings())
        for field_name, field in settings_type.model_fields.items():
            annotation = getattr(field.annotation, "__name__", str(field.annotation))
            entries[field_name] = annotation
        return entries

    def _boolean_setting_names(self) -> set[str]:
        settings = self._shell.controller.get_settings()
        settings_type = type(settings)
        return {
            field_name
            for field_name in settings_type.model_fields
            if isinstance(getattr(settings, field_name), bool)
        }


class CodexCliShell:
    def __init__(self, *, data_dir: str | None = None, controller=None) -> None:
        if controller is None:
            if data_dir is None:
                raise ValueError("data_dir is required when controller is not provided.")
            controller = LocalController(Path(data_dir))
        self.controller = controller
        self.console = Console(highlight=False, soft_wrap=True)
        self._revealed_api_keys: dict[str, str] = {}
        history_key = hashlib.sha1(str(self.controller.data_dir).encode("utf-8")).hexdigest()[:12]
        self._history_path = Path.home() / ".codextui" / f".cli_history_{history_key}"
        self._completer = _ShellCompleter(self)
        self._session = None
        if (
            PromptSession is not None
            and FileHistory is not None
            and AutoSuggestFromHistory is not None
            and HTML is not None
            and CompleteStyle is not None
            and sys.stdin.isatty()
            and sys.stdout.isatty()
        ):
            self._history_path.parent.mkdir(parents=True, exist_ok=True)
            self._session = PromptSession(
                history=FileHistory(str(self._history_path)),
                auto_suggest=AutoSuggestFromHistory(),
                style=PROMPT_STYLE,
            )

    def run(self) -> None:
        self._setup_history()
        self._render_intro()
        try:
            while True:
                try:
                    raw = self._read_command().strip()
                except EOFError:
                    self.console.print("\n[dim]exit[/]")
                    break
                except KeyboardInterrupt:
                    self.console.print()
                    continue

                if not raw:
                    continue

                try:
                    should_continue = self._dispatch(raw)
                except KeyboardInterrupt:
                    self.console.print("[yellow]Cancelled.[/]")
                    continue
                except Exception as exc:
                    self._error(str(exc))
                    continue

                if not should_continue:
                    break
        finally:
            if hasattr(self.controller, "aclose"):
                asyncio.run(self.controller.aclose())
            elif hasattr(self.controller, "close"):
                self.controller.close()

    def _setup_history(self) -> None:
        if self._session is not None or readline is None:
            return
        try:
            self._history_path.parent.mkdir(parents=True, exist_ok=True)
            if self._history_path.exists():
                readline.read_history_file(self._history_path)
        except Exception:
            return
        readline.set_history_length(500)
        import atexit

        atexit.register(self._save_history)

    def _save_history(self) -> None:
        if readline is None:
            return
        try:
            readline.write_history_file(self._history_path)
        except Exception:
            return

    def _render_intro(self) -> None:
        overview = self.controller.overview()
        self.console.print(
            Panel.fit(
                "\n".join(
                    [
                        "[bold #7dd3fc]codextui cli[/]",
                        "[dim]pure terminal workspace for accounts, OAuth and API keys[/]",
                        "",
                        f"[bold]Data[/] {self.controller.data_dir}",
                        f"[bold]Listen[/] {overview.listen_address}",
                        f"[bold]Model[/] {overview.default_model}",
                        "",
                        "[dim]Commands: /help  /accounts  /keys  /oauth browser  /exit[/]",
                    ]
                ),
                border_style="#3b82f6",
            )
        )

    def _dispatch(self, raw: str) -> bool:
        parts = shlex.split(raw)
        if not parts:
            return True
        command = self._resolve_root_command(parts[0].lstrip("/").lower())
        args = parts[1:]

        if command == "exit":
            self.console.print("[dim]Bye.[/]")
            return False
        if command == "help":
            self._print_help()
            return True
        if command == "clear":
            self.console.clear()
            self._render_intro()
            return True
        if command == "overview":
            self._print_overview()
            return True
        if command == "accounts":
            self._print_accounts()
            return True
        if command == "account":
            self._handle_account(args)
            return True
        if command == "import":
            self._handle_import(args)
            return True
        if command == "oauth":
            self._handle_oauth(args)
            return True
        if command in {"keys", "api-keys", "api_keys"}:
            self._print_keys()
            return True
        if command == "key":
            self._handle_key(args)
            return True
        if command == "settings":
            self._handle_settings(args)
            return True
        if command == "reload":
            self.controller.reload()
            self._ok("Reloaded local data from disk.")
            return True
        if command == "save":
            self.controller.save()
            self._ok("Saved local data.")
            return True

        raise ValueError(f"Unknown command: {parts[0]}. Use /help.")

    def _print_help(self) -> None:
        help_text = "\n".join(
            [
                "[bold]/overview[/]                Show workspace summary",
                "[bold]/accounts[/]                List imported accounts",
                "[bold]/account show <id>[/]       Show one account",
                "[bold]/account pause <id>[/]      Pause account",
                "[bold]/account resume <id>[/]     Resume account",
                "[bold]/account delete <id>[/]     Delete account",
                "[bold]/import <path>[/]           Import auth.json file or batch import a directory",
                "[bold]/oauth browser[/]           Start browser OAuth and wait for callback",
                "[bold]/oauth device start[/]      Start device OAuth",
                "[bold]/oauth device poll[/]       Poll device OAuth result",
                "[bold]/keys[/]                    List API keys",
                "[bold]/key create[/]              Interactive API key creation",
                "[bold]/key show <id>[/]           Show one API key",
                "[bold]/key update <id>[/]         Interactive API key update",
                "[bold]/key toggle <id>[/]         Enable or disable an API key",
                "[bold]/key regenerate <id>[/]     Regenerate and reveal a new key value",
                "[bold]/key delete <id>[/]         Delete an API key",
                "[bold]/key reveal <id>[/]         Re-show a key created/regenerated in this session",
                "[bold]/settings[/]                Show settings",
                "[bold]/settings set <field> <value>[/]  Update one setting",
                "[bold]/save[/]  [bold]/reload[/]  [bold]/clear[/]  [bold]/exit[/]",
            ]
        )
        self.console.print(Panel(help_text, title="Commands", border_style="#475569"))

    def _print_overview(self) -> None:
        overview = self.controller.overview()
        self.console.print(
            Panel.fit(
                "\n".join(
                    [
                        f"[bold]Accounts[/] {overview.account_count}",
                        f"[bold]Active accounts[/] {overview.active_accounts}",
                        f"[bold]Paused accounts[/] {overview.paused_accounts}",
                        f"[bold]API keys[/] {overview.api_key_count}",
                        f"[bold]Active API keys[/] {overview.active_api_keys}",
                        f"[bold]Listen[/] {overview.listen_address}",
                        f"[bold]Default model[/] {overview.default_model}",
                    ]
                ),
                title="Overview",
                border_style="#334155",
            )
        )

    def _print_accounts(self) -> None:
        accounts = self.controller.list_accounts()
        if not accounts:
            self.console.print("[yellow]No accounts imported.[/]")
            return
        table = Table(show_header=True, header_style="bold #93c5fd")
        table.add_column("Account")
        table.add_column("Email")
        table.add_column("Plan")
        table.add_column("Status")
        table.add_column("Source")
        table.add_column("Refresh")
        for account in accounts:
            status_style = "#22c55e" if account.status == "active" else "#f59e0b"
            table.add_row(
                account.account_id,
                account.email,
                account.plan_type,
                Text(account.status, style=status_style),
                account.source,
                _format_dt(account.last_refresh_at),
            )
        self.console.print(table)

    def _handle_account(self, args: list[str]) -> None:
        if not args:
            raise ValueError("Usage: /account show|pause|resume|delete <account>")
        action = self._match_choice(args[0].lower(), ACCOUNT_ACTIONS, label="account action")
        if action == "show":
            account = self._require_account(args[1:])
            self._print_account_detail(account)
            return
        if action == "pause":
            account = self._require_account(args[1:])
            self.controller.pause_account(account.account_id)
            self._ok(f"Paused account {account.account_id}.")
            return
        if action == "resume":
            account = self._require_account(args[1:])
            self.controller.reactivate_account(account.account_id)
            self._ok(f"Resumed account {account.account_id}.")
            return
        if action == "delete":
            account = self._require_account(args[1:])
            self.controller.delete_account(account.account_id)
            self._ok(f"Deleted account {account.account_id}.")
            return
        raise ValueError("Usage: /account show|pause|resume|delete <account>")

    def _print_account_detail(self, account: AccountRecord) -> None:
        body = "\n".join(
            [
                f"[bold]Account[/] {account.account_id}",
                f"[bold]Email[/] {account.email}",
                f"[bold]Plan[/] {account.plan_type}",
                f"[bold]Status[/] {account.status}",
                f"[bold]Source[/] {account.source}",
                f"[bold]ChatGPT account id[/] {account.chatgpt_account_id or '-'}",
                f"[bold]Updated[/] {_format_dt(account.updated_at)}",
                f"[bold]Last refresh[/] {_format_dt(account.last_refresh_at)}",
            ]
        )
        self.console.print(Panel(body, title="Account", border_style="#1d4ed8"))

    def _handle_import(self, args: list[str]) -> None:
        if not args:
            raise ValueError("Usage: /import <auth.json-or-directory>")
        path = Path(args[0]).expanduser()
        if path.is_dir():
            imported, failed = self.controller.batch_import_directory(str(path))
            self._ok(f"Imported {len(imported)} account files from {path}.")
            if failed:
                self.console.print(f"[yellow]{len(failed)} files failed:[/]")
                for file_path, reason in failed[:20]:
                    self.console.print(f"[dim]- {file_path}: {reason}[/]")
            return
        account = self.controller.import_account_file(path)
        self._ok(f"Imported account {account.account_id} from {path}.")

    def _handle_oauth(self, args: list[str]) -> None:
        if not args:
            raise ValueError("Usage: /oauth browser | /oauth device start | /oauth device poll")
        flow = self._match_choice(args[0].lower(), OAUTH_ACTIONS, label="oauth flow")
        if flow == "browser":
            account = asyncio.run(self._browser_oauth_flow())
            self._ok(f"Browser OAuth imported {account.email} ({account.account_id}).")
            return
        if flow == "device":
            if len(args) < 2:
                raise ValueError("Usage: /oauth device start | /oauth device poll")
            action = self._match_choice(args[1].lower(), OAUTH_DEVICE_ACTIONS, label="oauth device action")
            if action == "start":
                state = asyncio.run(self.controller.start_device_oauth())
                body = "\n".join(
                    [
                        f"[bold]Verification URL[/] {state.verification_url}",
                        f"[bold]User code[/] {state.user_code}",
                        f"[bold]Poll interval[/] {state.interval_seconds}s",
                        f"[bold]Expires[/] {state.expires_in_seconds}s",
                    ]
                )
                self.console.print(Panel(body, title="Device OAuth", border_style="#0f766e"))
                return
            if action == "poll":
                account = asyncio.run(self.controller.poll_device_oauth())
                if account is None:
                    self.console.print("[yellow]Device OAuth is still pending.[/]")
                    return
                self._ok(f"Device OAuth imported {account.email} ({account.account_id}).")
                return
        raise ValueError("Usage: /oauth browser | /oauth device start | /oauth device poll")

    async def _browser_oauth_flow(self) -> AccountRecord:
        started = False
        try:
            state = await self.controller.start_browser_oauth()
            started = True
            self.console.print(
                Panel(
                    "\n".join(
                        [
                            f"[bold]Open this URL[/] {state.authorization_url}",
                            f"[bold]Callback[/] {state.callback_url}",
                            "",
                            "[dim]The shell is waiting for the local OAuth callback now.[/]",
                        ]
                    ),
                    title="Browser OAuth",
                    border_style="#2563eb",
                )
            )
            webbrowser.open(state.authorization_url)
            return await self.controller.wait_for_browser_oauth()
        except asyncio.CancelledError:
            if started:
                await self.controller.cancel_browser_oauth()
            raise
        except KeyboardInterrupt:
            if started:
                await self.controller.cancel_browser_oauth()
            raise

    def _print_keys(self) -> None:
        keys = self.controller.list_api_keys()
        if not keys:
            self.console.print("[yellow]No API keys created.[/]")
            return
        table = Table(show_header=True, header_style="bold #93c5fd")
        table.add_column("Name")
        table.add_column("Prefix")
        table.add_column("Active")
        table.add_column("Models")
        table.add_column("Expires")
        table.add_column("Accounts")
        for api_key in keys:
            table.add_row(
                api_key.name,
                api_key.key_prefix,
                Text("yes" if api_key.is_active else "no", style="#22c55e" if api_key.is_active else "#f59e0b"),
                ", ".join(api_key.allowed_models or []) or "all",
                _format_dt(api_key.expires_at),
                self._format_account_scope(api_key),
            )
        self.console.print(table)

    def _handle_key(self, args: list[str]) -> None:
        if not args:
            raise ValueError("Usage: /key create|show|update|toggle|regenerate|delete|reveal <key>")
        action = self._match_choice(args[0].lower(), KEY_ACTIONS, label="key action")
        if action == "create":
            self._create_key_interactive()
            return
        if action == "show":
            api_key = self._require_api_key(args[1:])
            self._print_key_detail(api_key)
            return
        if action == "update":
            api_key = self._require_api_key(args[1:])
            self._update_key_interactive(api_key)
            return
        if action == "toggle":
            api_key = self._require_api_key(args[1:])
            updated = self.controller.update_api_key(api_key.id, is_active=not api_key.is_active)
            self._ok(f"API key {updated.name} active={updated.is_active}.")
            return
        if action == "regenerate":
            api_key = self._require_api_key(args[1:])
            updated, plain_key = self.controller.regenerate_api_key(api_key.id)
            self._revealed_api_keys[updated.id] = plain_key
            self._print_key_detail(updated, reveal_key=plain_key)
            self._print_revealed_key(updated, plain_key, title="Regenerated API Key")
            return
        if action == "delete":
            api_key = self._require_api_key(args[1:])
            self._revealed_api_keys.pop(api_key.id, None)
            self.controller.delete_api_key(api_key.id)
            self._ok(f"Deleted API key {api_key.name}.")
            return
        if action == "reveal":
            api_key = self._require_api_key(args[1:])
            plain_key = self._revealed_api_keys.get(api_key.id)
            if not plain_key:
                raise ValueError("This key value is only available right after create/regenerate in the current session.")
            self._print_revealed_key(api_key, plain_key, title="Revealed API Key")
            return
        raise ValueError("Usage: /key create|show|update|toggle|regenerate|delete|reveal <key>")

    def _create_key_interactive(self) -> None:
        self.console.print("[bold #7dd3fc]Create API key[/]")
        name = self._prompt("Name")
        if not name:
            raise ValueError("Name is required.")
        allowed_models = _parse_csv(self._prompt("Allowed models (comma-separated, blank for all)")) or None
        _, enforced_model = _parse_optional_token(self._prompt("Enforced model (blank for none)"))
        _, reasoning = _parse_optional_token(self._prompt("Reasoning effort (blank for none)"))
        _, service_tier = _parse_optional_token(self._prompt("Service tier (blank for none)"))
        _, expires_at = _parse_optional_dt(self._prompt("Expires at ISO8601 (blank for none)"))
        assigned_ids = _parse_csv(self._prompt("Assigned account ids (comma-separated, blank for all)")) or None
        record, plain_key = self.controller.create_api_key(
            name=name,
            allowed_models=allowed_models,
            enforced_model=enforced_model,
            enforced_reasoning_effort=reasoning,
            enforced_service_tier=service_tier,
            assigned_account_ids=assigned_ids,
            expires_at=expires_at,
        )
        self._revealed_api_keys[record.id] = plain_key
        self._print_key_detail(record, reveal_key=plain_key)
        self._print_revealed_key(record, plain_key, title="Created API Key")

    def _update_key_interactive(self, api_key: ApiKeyRecord) -> None:
        self._print_key_detail(api_key)
        self.console.print("[bold #7dd3fc]Update API key[/] [dim](blank keeps current value, '-' clears a field)[/]")

        payload: dict[str, object] = {}
        name = self._prompt(f"Name [{api_key.name}]")
        if name:
            payload["name"] = name

        allowed_value = self._prompt(
            f"Allowed models [{', '.join(api_key.allowed_models or []) or 'all'}]"
        )
        allowed_set, allowed_models = _parse_optional_csv(allowed_value)
        if allowed_set:
            payload["allowed_models"] = allowed_models

        enforced_value = self._prompt(f"Enforced model [{api_key.enforced_model or '-'}]")
        enforced_set, enforced_model = _parse_optional_token(enforced_value)
        if enforced_set:
            payload["enforced_model"] = enforced_model

        reasoning_value = self._prompt(f"Reasoning effort [{api_key.enforced_reasoning_effort or '-'}]")
        reasoning_set, reasoning = _parse_optional_token(reasoning_value)
        if reasoning_set:
            payload["enforced_reasoning_effort"] = reasoning

        tier_value = self._prompt(f"Service tier [{api_key.enforced_service_tier or '-'}]")
        tier_set, service_tier = _parse_optional_token(tier_value)
        if tier_set:
            payload["enforced_service_tier"] = service_tier

        expires_value = self._prompt(f"Expires at [{api_key.expires_at.isoformat() if api_key.expires_at else '-'}]")
        expires_set, expires_at = _parse_optional_dt(expires_value)
        if expires_set:
            payload["expires_at"] = expires_at

        assigned_value = self._prompt(
            f"Assigned account ids [{', '.join(api_key.assigned_account_ids) or 'all'}]"
        )
        assigned_set, assigned_ids = _parse_optional_csv(assigned_value)
        if assigned_set:
            payload["assigned_account_ids"] = assigned_ids

        if not payload:
            self.console.print("[yellow]No changes entered.[/]")
            return

        updated = self.controller.update_api_key(api_key.id, **payload)
        self._ok(f"Updated API key {updated.name}.")
        self._print_key_detail(updated)

    def _print_key_detail(self, api_key: ApiKeyRecord, *, reveal_key: str | None = None) -> None:
        plain_key = reveal_key if reveal_key is not None else self._revealed_api_keys.get(api_key.id)
        body = "\n".join(
            [
                f"[bold]ID[/] {api_key.id}",
                f"[bold]Name[/] {api_key.name}",
                f"[bold]Prefix[/] {api_key.key_prefix}",
                f"[bold]Active[/] {'yes' if api_key.is_active else 'no'}",
                f"[bold]Allowed models[/] {', '.join(api_key.allowed_models or []) or 'all'}",
                f"[bold]Enforced model[/] {api_key.enforced_model or '-'}",
                f"[bold]Reasoning[/] {api_key.enforced_reasoning_effort or '-'}",
                f"[bold]Service tier[/] {api_key.enforced_service_tier or '-'}",
                f"[bold]Assigned accounts[/] {self._format_account_scope(api_key, detailed=True)}",
                f"[bold]Expires[/] {_format_dt(api_key.expires_at)}",
                f"[bold]Plain key in session[/] {'available' if plain_key else 'not available'}",
            ]
        )
        self.console.print(Panel(body, title="API Key", border_style="#1d4ed8"))

    def _print_revealed_key(self, api_key: ApiKeyRecord, plain_key: str, *, title: str) -> None:
        body = "\n".join(
            [
                f"[bold]Name[/] {api_key.name}",
                f"[bold]Prefix[/] {api_key.key_prefix}",
                "",
                f"[bold #f8fafc]{plain_key}[/]",
                "",
                "[dim]Copy it now. The full value is only kept for this shell session.[/]",
            ]
        )
        self.console.print(Panel(body, title=title, border_style="#16a34a"))

    def _handle_settings(self, args: list[str]) -> None:
        if not args:
            self._print_settings()
            return
        if len(args) < 3 or self._match_choice(args[0].lower(), SETTINGS_ACTIONS, label="settings action") != "set":
            raise ValueError("Usage: /settings or /settings set <field> <value>")
        field = args[1]
        value = " ".join(args[2:])
        current = self.controller.get_settings()
        if not hasattr(current, field):
            raise ValueError(f"Unknown setting: {field}")
        updated = current.model_copy()
        current_value = getattr(current, field)
        if isinstance(current_value, bool):
            parsed_value = _parse_bool(value)
        elif isinstance(current_value, int):
            parsed_value = int(value)
        else:
            parsed_value = value
        setattr(updated, field, parsed_value)
        self.controller.update_settings(updated)
        self._ok(f"Updated setting {field}={parsed_value}.")
        self._print_settings()

    def _print_settings(self) -> None:
        settings = self.controller.get_settings()
        body = "\n".join(
            [
                f"[bold]listen_host[/] {settings.listen_host}",
                f"[bold]listen_port[/] {settings.listen_port}",
                f"[bold]default_model[/] {settings.default_model}",
                f"[bold]upstream_base_url[/] {settings.upstream_base_url}",
                f"[bold]api_key_auth_enabled[/] {settings.api_key_auth_enabled}",
                f"[bold]import_without_overwrite[/] {settings.import_without_overwrite}",
                f"[bold]sticky_threads_enabled[/] {settings.sticky_threads_enabled}",
                f"[bold]auth_base_url[/] {settings.auth_base_url}",
                f"[bold]oauth_client_id[/] {settings.oauth_client_id}",
                f"[bold]oauth_originator[/] {settings.oauth_originator}",
                f"[bold]oauth_scope[/] {settings.oauth_scope}",
                f"[bold]oauth_redirect_uri[/] {settings.oauth_redirect_uri}",
                f"[bold]oauth_callback_host[/] {settings.oauth_callback_host}",
                f"[bold]oauth_callback_port[/] {settings.oauth_callback_port}",
            ]
        )
        self.console.print(Panel(body, title="Settings", border_style="#475569"))

    def _read_command(self) -> str:
        if self._session is not None and HTML is not None and CompleteStyle is not None:
            return self._session.prompt(
                HTML("<prompt>codextui</prompt><muted> cli &gt; </muted>"),
                completer=self._completer,
                complete_while_typing=True,
                complete_style=CompleteStyle.COLUMN,
                reserve_space_for_menu=8,
            )
        return self.console.input("[bold #7dd3fc]codextui[/][dim] cli > [/]")

    def _prompt(self, label: str) -> str:
        if self._session is not None:
            return self._session.prompt(f"{label}: ").strip()
        return self.console.input(f"[bold #94a3b8]{label}[/][dim]: [/]").strip()

    def _resolve_root_command(self, value: str) -> str:
        if value in {"q", "quit"}:
            return "exit"
        if value in {"h", "?"}:
            return "help"
        return self._match_choice(value, ROOT_ACTIONS, label="command")

    def _match_choice(self, value: str, options: dict[str, str] | Iterable[str], *, label: str) -> str:
        choices = list(options.keys()) if isinstance(options, dict) else list(options)
        if value in choices:
            return value
        matches = [choice for choice in choices if choice.startswith(value)]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise ValueError(f"Ambiguous {label}: {value}")
        return value

    def _require_account(self, args: list[str]) -> AccountRecord:
        if not args:
            raise ValueError("Account target is required.")
        target = " ".join(args)
        return self._resolve_account(target)

    def _resolve_account(self, target: str) -> AccountRecord:
        accounts = self.controller.list_accounts()
        exact = [item for item in accounts if item.account_id == target or item.email == target]
        if len(exact) == 1:
            return exact[0]
        partial = [
            item
            for item in accounts
            if item.account_id.startswith(target) or item.email.startswith(target)
        ]
        if len(partial) == 1:
            return partial[0]
        if not partial and not exact:
            raise ValueError(f"Unknown account: {target}")
        raise ValueError(f"Ambiguous account target: {target}")

    def _require_api_key(self, args: list[str]) -> ApiKeyRecord:
        if not args:
            raise ValueError("API key target is required.")
        target = " ".join(args)
        return self._resolve_api_key(target)

    def _resolve_api_key(self, target: str) -> ApiKeyRecord:
        keys = self.controller.list_api_keys()
        exact = [
            item
            for item in keys
            if item.id == target or item.name == target or item.key_prefix == target
        ]
        if len(exact) == 1:
            return exact[0]
        partial = [
            item
            for item in keys
            if item.id.startswith(target) or item.name.startswith(target) or item.key_prefix.startswith(target)
        ]
        if len(partial) == 1:
            return partial[0]
        if not partial and not exact:
            raise ValueError(f"Unknown API key: {target}")
        raise ValueError(f"Ambiguous API key target: {target}")

    def _format_account_scope(self, api_key: ApiKeyRecord, *, detailed: bool = False) -> str:
        if not api_key.assigned_account_ids:
            total = len(self.controller.list_accounts())
            return f"all ({total})" if detailed else "all"
        if detailed:
            return ", ".join(api_key.assigned_account_ids)
        return str(len(api_key.assigned_account_ids))

    def _ok(self, message: str) -> None:
        self.console.print(f"[#22c55e]{message}[/]")

    def _error(self, message: str) -> None:
        self.console.print(f"[#ef4444]Error:[/] {message}")
