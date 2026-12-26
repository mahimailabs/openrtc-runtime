"""Typer CLI: command registration and programmatic :func:`main` entry."""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Annotated

import typer
from typer import Context

from openrtc.cli.base_cli import (
    _LIVEKIT_CLI_CONTEXT_SETTINGS,
    PANEL_ADVANCED,
    AgentsDirArg,
    ConnectParticipantArg,
    ConnectRoomArg,
    DashboardArg,
    DashboardRefreshArg,
    DefaultGreetingArg,
    DefaultLlmArg,
    DefaultSttArg,
    DefaultTtsArg,
    IsolationArg,
    LiveKitApiKeyArg,
    LiveKitApiSecretArg,
    LiveKitLogLevelArg,
    LiveKitUrlArg,
    MaxConcurrentSessionsArg,
    MetricsJsonFileArg,
    MetricsJsonlArg,
    MetricsJsonlIntervalArg,
    NoWatchArg,
    PortArg,
    SharedLiveKitWorkerOptions,
    WatchPathArg,
    agent_provider_kwargs,
    resolve_hot_reload,
)
from openrtc.cli.dashboard_cli import (
    build_list_json_payload,
    build_runtime_dashboard,
    print_list_plain,
    print_list_rich_table,
    print_resource_summary_rich,
)
from openrtc.cli.livekit_cli import (
    _delegate_discovered_pool_to_livekit,
    _discover_or_exit,
    _run_connect_handoff,
    inject_cli_positional_paths,
)
from openrtc.cli.reporter_cli import RuntimeReporter
from openrtc.core.pool import AgentPool
from openrtc.observability.jsonl_sink import DEFAULT_METRICS_JSONL_FILENAME

logger = logging.getLogger("openrtc")

_QUICKSTART_EPILOG = (
    "[bold]Typical usage[/bold]: set [code]LIVEKIT_URL[/code], [code]LIVEKIT_API_KEY[/code], "
    "and [code]LIVEKIT_API_SECRET[/code], then run "
    "[code]openrtc dev ./agents[/code] (agents dir only) or add a second path for "
    "[code]--metrics-jsonl[/code]; or use [code]--agents-dir[/code]. "
    "[code]start[/code] for production. "
    "Defaults are conservative (e.g. no dashboard, 1s refresh); tuning flags are under "
    "the [bold]Advanced[/bold] group in each command's [code]--help[/code]."
)

app = typer.Typer(
    name="openrtc",
    help=(
        "Run multiple LiveKit voice agents from one shared worker. Commands match "
        "LiveKit Agents ([code]dev[/code], [code]start[/code], [code]console[/code], "
        "[code]connect[/code], [code]download-files[/code]) plus [code]list[/code]. "
        "Most commands accept the agents directory as the first "
        "positional argument instead of [code]--agents-dir[/code]; "
        "[code]start[/code]/[code]dev[/code]/[code]console[/code] also accept a "
        "second path for [code]--metrics-jsonl[/code]; "
        "credentials use [code]LIVEKIT_*[/code] env vars by default (CLI flags optional)."
    ),
    epilog=_QUICKSTART_EPILOG,
    pretty_exceptions_show_locals=False,
    rich_markup_mode="rich",
    no_args_is_help=True,
)


@app.command("list")
def list_command(
    agents_dir: AgentsDirArg,
    resources: Annotated[
        bool,
        typer.Option(
            "--resources",
            help=(
                "Include footprint fields (with --json and --plain) or extra "
                "columns/summary (default Rich table). "
                "Memory line is OS-specific (Linux: current VmRSS; macOS: peak "
                "ru_maxrss, not live RSS, see JSON description)."
            ),
            rich_help_panel=PANEL_ADVANCED,
        ),
    ] = False,
    json_output: Annotated[
        bool,
        typer.Option(
            "--json",
            help="Emit machine-readable JSON to stdout (stable for scripts).",
        ),
    ] = False,
    plain: Annotated[
        bool,
        typer.Option(
            "--plain",
            help=(
                "Line-oriented plain text without ANSI or table borders "
                "(stable for scripts and CI)."
            ),
        ),
    ] = False,
    default_stt: DefaultSttArg = None,
    default_llm: DefaultLlmArg = None,
    default_tts: DefaultTtsArg = None,
    default_greeting: DefaultGreetingArg = None,
) -> None:
    """List discovered agents and optional resource estimates."""
    if plain and json_output:
        raise typer.BadParameter("Use only one of --plain and --json.")

    pool = AgentPool(
        **agent_provider_kwargs(default_stt, default_llm, default_tts, default_greeting)
    )
    discovered = _discover_or_exit(agents_dir, pool)

    if json_output:
        payload = build_list_json_payload(discovered, include_resources=resources)
        print(json.dumps(payload, indent=2, default=str))
        return

    if plain:
        print_list_plain(discovered, resources=resources)
        return

    print_list_rich_table(discovered, resources=resources)
    if resources:
        print_resource_summary_rich(discovered)


@app.command("logs")
def logs_command(
    log_file: Annotated[
        Path,
        typer.Argument(
            help="Path to a JSONL log file (openrtc JsonLogFormatter output).",
        ),
    ],
    session: Annotated[
        str | None,
        typer.Option(
            "--session",
            help="Filter to one session_id (omit to print every record).",
        ),
    ] = None,
) -> None:
    """Filter a structured JSONL log file by session_id (MAH-91)."""
    from openrtc.observability.log_scoping import iter_session_log_records

    if not log_file.exists():
        raise typer.BadParameter(f"Log file does not exist: {log_file}")
    with log_file.open(encoding="utf-8") as handle:
        for record in iter_session_log_records(handle, session):
            print(json.dumps(record))


@app.command("top")
def top_command(
    socket: Annotated[
        Path | None,
        typer.Option(
            "--socket",
            help="Worker introspection socket (default: the per-user socket).",
        ),
    ] = None,
    list_workers: Annotated[
        bool,
        typer.Option(
            "--list",
            help=(
                "List every worker that answers in the per-user runtime directory, "
                "with its worker name and session count, then exit."
            ),
        ),
    ] = False,
    once: Annotated[
        bool,
        typer.Option(
            "--once",
            help="Print a single snapshot and exit (no live loop; scripts/CI).",
        ),
    ] = False,
    refresh_rate: Annotated[
        float,
        typer.Option(
            "--refresh-rate",
            help="Live refresh rate in Hz (0.5-10). Ignored with --once.",
        ),
    ] = 1.0,
    sort: Annotated[
        str,
        typer.Option("--sort", help="Initial sort column (cycle live with 's')."),
    ] = "mem_mb",
    status: Annotated[
        str,
        typer.Option(
            "--status", help="Status filter (cycle live with 'f'): all/active/slow/…"
        ),
    ] = "all",
    agent: Annotated[
        str | None,
        typer.Option(
            "--agent",
            help="Show only one agent's sessions (omit for all). Group with --sort agent_name.",
        ),
    ] = None,
    tenant: Annotated[
        str | None,
        typer.Option(
            "--tenant",
            help="Show only one tenant's sessions (omit for all).",
        ),
    ] = None,
) -> None:
    """htop-style live inspector for the shared-worker session pool (MAH-92).

    Connects to a running coroutine-mode worker over its local Unix socket. Keys:
    [code]q[/code] quit, [code]r[/code] refresh, [code]s[/code] cycle sort,
    [code]f[/code] cycle status filter. Filter to one agent with [code]--agent[/code].
    """
    import asyncio

    from rich.console import Console

    from openrtc.cli.top_cli import (
        SORT_KEYS,
        STATUS_FILTERS,
        run_list,
        run_live,
        run_once,
        validate_refresh_hz,
    )
    from openrtc.observability.introspection_ipc import default_socket_path

    console = Console()
    if list_workers:
        raise typer.Exit(asyncio.run(run_list(console=console)))

    if sort not in SORT_KEYS:
        raise typer.BadParameter(f"--sort must be one of {', '.join(SORT_KEYS)}.")
    if status not in STATUS_FILTERS:
        raise typer.BadParameter(
            f"--status must be one of {', '.join(STATUS_FILTERS)}."
        )
    try:
        validate_refresh_hz(refresh_rate)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc

    socket_path = socket or default_socket_path()
    if once:
        code = asyncio.run(
            run_once(
                socket_path,
                sort_key=sort,
                status_filter=status,
                agent_filter=agent,
                tenant_filter=tenant,
                console=console,
            )
        )
        raise typer.Exit(code)
    asyncio.run(  # pragma: no cover - interactive TTY loop
        run_live(
            socket_path,
            sort_key=sort,
            status_filter=status,
            agent_filter=agent,
            tenant_filter=tenant,
            refresh_hz=refresh_rate,
            console=console,
        )
    )


_WORKER_POSITIONAL_HELP = (
    " Use [code]openrtc {name} ./agents[/code] or [code]--agents-dir ./agents[/code]; "
    "add a second path only when you want JSONL metrics "
    f"([code]--metrics-jsonl[/code], e.g. [code]./{DEFAULT_METRICS_JSONL_FILENAME}[/code] to "
    "tail or script the stream)."
)

_STANDARD_LIVEKIT_WORKER_SPECS: tuple[tuple[str, str], ...] = (
    (
        "start",
        "Run the worker (same role as [code]python agent.py start[/code] with LiveKit)."
        + _WORKER_POSITIONAL_HELP.format(name="start"),
    ),
    (
        "dev",
        "Development worker with reload (same role as [code]python agent.py dev[/code])."
        + _WORKER_POSITIONAL_HELP.format(name="dev"),
    ),
    (
        "console",
        "Local console session (same role as [code]python agent.py console[/code])."
        + _WORKER_POSITIONAL_HELP.format(name="console"),
    ),
)


def _make_standard_livekit_worker_handler(subcommand: str) -> Callable[..., None]:
    """Build a Typer command that shares one option signature for start/dev/console."""

    def handler(
        _ctx: Context,
        agents_dir: AgentsDirArg,
        default_stt: DefaultSttArg = None,
        default_llm: DefaultLlmArg = None,
        default_tts: DefaultTtsArg = None,
        default_greeting: DefaultGreetingArg = None,
        url: LiveKitUrlArg = None,
        api_key: LiveKitApiKeyArg = None,
        api_secret: LiveKitApiSecretArg = None,
        log_level: LiveKitLogLevelArg = None,
        dashboard: DashboardArg = False,
        dashboard_refresh: DashboardRefreshArg = 1.0,
        metrics_json_file: MetricsJsonFileArg = None,
        metrics_jsonl: MetricsJsonlArg = None,
        metrics_jsonl_interval: MetricsJsonlIntervalArg = None,
        isolation: IsolationArg = "coroutine",
        max_concurrent_sessions: MaxConcurrentSessionsArg = 50,
        port: PortArg = None,
        no_watch: NoWatchArg = False,
        watch_path: WatchPathArg = None,
    ) -> None:
        enable_hot_reload = resolve_hot_reload(
            subcommand, no_watch=no_watch, isolation=isolation
        )
        _delegate_discovered_pool_to_livekit(
            subcommand,
            SharedLiveKitWorkerOptions.from_cli(
                agents_dir,
                default_stt=default_stt,
                default_llm=default_llm,
                default_tts=default_tts,
                default_greeting=default_greeting,
                url=url,
                api_key=api_key,
                api_secret=api_secret,
                log_level=log_level,
                dashboard=dashboard,
                dashboard_refresh=dashboard_refresh,
                metrics_json_file=metrics_json_file,
                metrics_jsonl=metrics_jsonl,
                metrics_jsonl_interval=metrics_jsonl_interval,
                isolation=isolation,
                max_concurrent_sessions=max_concurrent_sessions,
                port=port,
                enable_hot_reload=enable_hot_reload,
                watch_paths=tuple(watch_path) if watch_path else None,
            ),
        )

    handler.__name__ = f"{subcommand}_command"
    return handler


for _subcommand, _doc in _STANDARD_LIVEKIT_WORKER_SPECS:
    _handler = _make_standard_livekit_worker_handler(_subcommand)
    _handler.__doc__ = _doc
    app.command(_subcommand, context_settings=_LIVEKIT_CLI_CONTEXT_SETTINGS)(_handler)


@app.command("connect", context_settings=_LIVEKIT_CLI_CONTEXT_SETTINGS)
def connect_command(
    _ctx: Context,
    agents_dir: AgentsDirArg,
    room: ConnectRoomArg,
    default_stt: DefaultSttArg = None,
    default_llm: DefaultLlmArg = None,
    default_tts: DefaultTtsArg = None,
    default_greeting: DefaultGreetingArg = None,
    participant_identity: ConnectParticipantArg = None,
    log_level: LiveKitLogLevelArg = None,
    url: LiveKitUrlArg = None,
    api_key: LiveKitApiKeyArg = None,
    api_secret: LiveKitApiSecretArg = None,
    dashboard: DashboardArg = False,
    dashboard_refresh: DashboardRefreshArg = 1.0,
    metrics_json_file: MetricsJsonFileArg = None,
    metrics_jsonl: MetricsJsonlArg = None,
    metrics_jsonl_interval: MetricsJsonlIntervalArg = None,
) -> None:
    """Connect the worker to an existing room (LiveKit [code]connect[/code])."""
    _run_connect_handoff(
        SharedLiveKitWorkerOptions.from_cli(
            agents_dir,
            default_stt=default_stt,
            default_llm=default_llm,
            default_tts=default_tts,
            default_greeting=default_greeting,
            url=url,
            api_key=api_key,
            api_secret=api_secret,
            log_level=log_level,
            dashboard=dashboard,
            dashboard_refresh=dashboard_refresh,
            metrics_json_file=metrics_json_file,
            metrics_jsonl=metrics_jsonl,
            metrics_jsonl_interval=metrics_jsonl_interval,
        ),
        room=room,
        participant_identity=participant_identity,
    )


@app.command("download-files")
def download_files_command(
    agents_dir: AgentsDirArg,
    url: LiveKitUrlArg = None,
    api_key: LiveKitApiKeyArg = None,
    api_secret: LiveKitApiSecretArg = None,
    log_level: LiveKitLogLevelArg = None,
) -> None:
    """Download plugin assets (LiveKit [code]download-files[/code]).

    Uses the same discovery path as other commands so the worker entrypoint is
    valid; provider defaults are not needed for this subcommand.
    """
    _delegate_discovered_pool_to_livekit(
        "download-files",
        SharedLiveKitWorkerOptions.for_download_files(
            agents_dir,
            url=url,
            api_key=api_key,
            api_secret=api_secret,
            log_level=log_level,
        ),
    )


def main(argv: list[str] | None = None) -> int:
    """Run the CLI via Typer's underlying Click command (programmatic API).

    Uses :func:`typer.main.get_command` and :meth:`click.core.Command.main` so
    production code does not rely on :class:`typer.testing.CliRunner` (tests may
    still use CliRunner). Pass ``args`` without the program name when invoking
    programmatically; ``prog_name`` matches the ``openrtc`` console script.

    Worker subcommands (``start``, ``dev``, ``console``, ``connect``,
    ``download-files``) mutate :data:`sys.argv` before ``pool.run()``; we restore
    the previous argv list after the command finishes so programmatic callers
    are not polluted.
    """
    from typer.main import get_command

    cli = get_command(app)
    previous_argv = sys.argv
    try:
        if argv is not None:
            injected_args = inject_cli_positional_paths(list(argv))
            # Mirror a real CLI invocation so LiveKit handoff logic that
            # inspects sys.argv sees the injected arguments (e.g. --reload).
            sys.argv = [previous_argv[0], *injected_args]
            cli.main(
                args=injected_args,
                prog_name="openrtc",
                standalone_mode=True,
            )
        else:
            if len(sys.argv) >= 2:
                tail = inject_cli_positional_paths(list(sys.argv[1:]))
                sys.argv = [sys.argv[0], *tail]
            cli.main(args=None, prog_name="openrtc", standalone_mode=True)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        return code if isinstance(code, int) else 1
    finally:
        sys.argv = previous_argv
    return 0


__all__ = [
    "RuntimeReporter",
    "app",
    "build_runtime_dashboard",
    "main",
]
