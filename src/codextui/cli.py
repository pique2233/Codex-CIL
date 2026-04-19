from __future__ import annotations

import argparse
import os
import sys

from rich.console import Console
from rich.panel import Panel

from codextui.app import CodexTuiApp
from codextui.daemon import CodexDaemon
from codextui.remote_controller import RemoteController
from codextui.shell import CodexCliShell


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Standalone local workspace for GPT account import, OAuth and API keys")
    parser.add_argument(
        "--data-dir",
        default=os.getenv("CODEXTUI_DATA_DIR", "~/.codextui"),
        help="local data directory, default: %(default)s",
    )
    parser.add_argument(
        "--mode",
        choices=("tui", "cli", "daemon"),
        help="launch mode; if omitted, an interactive chooser is shown in a real terminal",
    )
    parser.add_argument(
        "--daemon-url",
        default=os.getenv("CODEXTUI_DAEMON_URL"),
        help="connect TUI/CLI to a running codextui daemon, example: http://127.0.0.1:8099",
    )
    parser.add_argument(
        "--daemon-host",
        default=os.getenv("CODEXTUI_DAEMON_HOST", "127.0.0.1"),
        help="daemon bind host for --mode daemon, default: %(default)s",
    )
    parser.add_argument(
        "--daemon-port",
        type=int,
        default=int(os.getenv("CODEXTUI_DAEMON_PORT", "8099")),
        help="daemon bind port for --mode daemon, default: %(default)s",
    )
    parser.add_argument(
        "--oauth-redirect-uri",
        default=os.getenv("CODEXTUI_OAUTH_REDIRECT_URI"),
        help="override stored OAuth redirect URI when launching daemon",
    )
    parser.add_argument(
        "--listen-host",
        default=os.getenv("CODEXTUI_LISTEN_HOST"),
        help="override stored proxy listen host when launching daemon",
    )
    parser.add_argument(
        "--listen-port",
        type=int,
        default=int(os.getenv("CODEXTUI_LISTEN_PORT")) if os.getenv("CODEXTUI_LISTEN_PORT") else None,
        help="override stored proxy listen port when launching daemon",
    )
    parser.add_argument(
        "--oauth-callback-host",
        default=os.getenv("CODEXTUI_OAUTH_CALLBACK_HOST"),
        help="override stored OAuth callback bind host when launching daemon",
    )
    parser.add_argument(
        "--oauth-callback-port",
        type=int,
        default=int(os.getenv("CODEXTUI_OAUTH_CALLBACK_PORT")) if os.getenv("CODEXTUI_OAUTH_CALLBACK_PORT") else None,
        help="override stored OAuth callback bind port when launching daemon",
    )
    return parser


def _interactive_mode_choice() -> str:
    console = Console()
    console.print(
        Panel.fit(
            "\n".join(
                [
                    "[bold #7dd3fc]codextui[/]",
                    "[dim]Choose how to launch this workspace[/]",
                    "",
                    "[bold]1[/] CLI shell [dim](recommended for terminal-first workflow)[/]",
                    "[bold]2[/] Dashboard TUI [dim](graphical Textual interface)[/]",
                    "[bold]3[/] Daemon service [dim](24/7 background API for Docker or local host)[/]",
                    "[bold]q[/] Quit",
                ]
            ),
            title="Launch Mode",
            border_style="#3b82f6",
        )
    )
    while True:
        choice = console.input("[bold #94a3b8]Select mode[/][dim] [1/2/3/q][/]: ").strip().lower()
        if choice in {"", "1", "cli"}:
            return "cli"
        if choice in {"2", "tui"}:
            return "tui"
        if choice in {"3", "daemon"}:
            return "daemon"
        if choice in {"q", "quit", "exit"}:
            raise SystemExit(0)
        console.print("[yellow]Please enter 1, 2, 3 or q.[/]")


def _build_controller(args):
    if args.daemon_url:
        return RemoteController(args.daemon_url)
    return None


def main() -> None:
    args = build_parser().parse_args()
    mode = args.mode
    if mode is None:
        if sys.stdin.isatty() and sys.stdout.isatty():
            mode = _interactive_mode_choice()
        else:
            mode = "tui"

    if mode == "daemon":
        settings_overrides = {
            "listen_host": args.listen_host,
            "listen_port": args.listen_port,
            "oauth_redirect_uri": args.oauth_redirect_uri,
            "oauth_callback_host": args.oauth_callback_host,
            "oauth_callback_port": args.oauth_callback_port,
        }
        daemon = CodexDaemon(
            data_dir=args.data_dir,
            host=args.daemon_host,
            port=args.daemon_port,
            settings_overrides={key: value for key, value in settings_overrides.items() if value is not None},
        )
        settings = daemon.runtime.call(daemon.runtime.controller.get_settings)
        console = Console()
        console.print(
            Panel.fit(
                "\n".join(
                    [
                        "[bold #7dd3fc]codextui daemon[/]",
                        f"[bold]Bind[/] http://{args.daemon_host}:{args.daemon_port}",
                        f"[bold]Proxy[/] http://{settings.listen_host}:{settings.listen_port}",
                        f"[bold]Data[/] {args.data_dir}",
                        "[dim]Use --daemon-url from TUI/CLI on this host or another client.[/]",
                    ]
                ),
                title="Daemon",
                border_style="#3b82f6",
            )
        )
        daemon.serve_forever()
        return

    controller = _build_controller(args)
    if mode == "cli":
        if controller is not None:
            CodexCliShell(controller=controller).run()
        else:
            CodexCliShell(data_dir=args.data_dir).run()
        return

    if controller is not None:
        CodexTuiApp(controller=controller).run()
    else:
        CodexTuiApp(data_dir=args.data_dir).run()


if __name__ == "__main__":
    main()
