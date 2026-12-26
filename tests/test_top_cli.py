"""openrtc top command helpers: refresh/key handling + fetch/render (MAH-92)."""

from __future__ import annotations

import asyncio
import io
import shutil
import socket
import tempfile
import uuid
from dataclasses import replace
from pathlib import Path

import pytest
from rich.console import Console
from typer.testing import CliRunner

from openrtc.cli import app
from openrtc.cli.top_cli import (
    STATUS_FILTERS,
    apply_key,
    fetch_top,
    next_status_filter,
    run_list,
    run_once,
    validate_refresh_hz,
)
from openrtc.observability.introspection import SessionRow, TopSnapshot
from openrtc.observability.introspection_ipc import (
    IntrospectionServer,
    _private_runtime_dir,
)
from openrtc.observability.worker_stats import SystemStats, WorkerStats


def _rows() -> list[SessionRow]:
    return [
        SessionRow("s1", "sales", "acme", 5.0, 120.0, 150.0, 42.0, "active", False),
        SessionRow("s2", "support", None, 3.0, 80.0, 90.0, 10.0, "slow", False),
    ]


def _snapshot() -> TopSnapshot:
    return TopSnapshot(
        worker=WorkerStats(
            name="wrk-01",
            uptime_s=0.0,
            active_sessions=2,
            max_sessions=200,
            started=0,
            failed=0,
            draining=False,
            system=SystemStats(),
            cpu_history=(),
        ),
        sessions=_rows(),
    )


def _short_socket() -> Path:
    return Path(tempfile.gettempdir()) / f"ortc-top-{uuid.uuid4().hex[:8]}.sock"


def _short_runtime_base() -> Path:
    path = Path(tempfile.gettempdir()) / f"ortc-list-{uuid.uuid4().hex[:8]}"
    path.mkdir()
    return path


def _snapshot_for(name: str, session_count: int) -> TopSnapshot:
    base = _snapshot()
    return TopSnapshot(
        worker=replace(base.worker, name=name, active_sessions=session_count),
        sessions=base.sessions[:session_count],
    )


def _stale_socket(path: Path) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.bind(str(path))
    # Closing leaves the socket file behind; connecting to it now fails.


def test_validate_refresh_hz_accepts_in_range() -> None:
    assert validate_refresh_hz(1.0) == 1.0
    assert validate_refresh_hz(0.5) == 0.5
    assert validate_refresh_hz(10.0) == 10.0


def test_validate_refresh_hz_rejects_out_of_range() -> None:
    with pytest.raises(ValueError, match="between"):
        validate_refresh_hz(0.4)
    with pytest.raises(ValueError, match="between"):
        validate_refresh_hz(11.0)


def test_next_status_filter_cycles_and_wraps() -> None:
    assert next_status_filter("all") == STATUS_FILTERS[1]
    assert next_status_filter(STATUS_FILTERS[-1]) == STATUS_FILTERS[0]
    assert next_status_filter("bogus") == STATUS_FILTERS[0]


def test_apply_key_quit_sort_filter_and_refresh() -> None:
    # q quits.
    assert apply_key("q", sort_key="mem_mb", status_filter="all")[2] is True
    # s cycles the sort key.
    assert apply_key("s", sort_key="mem_mb", status_filter="all") == (
        "cpu_pct",
        "all",
        False,
    )
    # f cycles the status filter.
    assert apply_key("f", sort_key="mem_mb", status_filter="all") == (
        "mem_mb",
        STATUS_FILTERS[1],
        False,
    )
    # r (refresh) and unknown keys leave state unchanged.
    assert apply_key("r", sort_key="mem_mb", status_filter="all") == (
        "mem_mb",
        "all",
        False,
    )
    assert apply_key("z", sort_key="mem_mb", status_filter="all") == (
        "mem_mb",
        "all",
        False,
    )


@pytest.mark.asyncio
async def test_fetch_top_returns_none_when_no_pool() -> None:
    assert await fetch_top(_short_socket(), timeout=0.5) is None


@pytest.mark.asyncio
async def test_run_once_renders_live_server_rows() -> None:
    socket_path = _short_socket()
    server = IntrospectionServer(snapshot_provider=_snapshot, socket_path=socket_path)
    await server.start()
    console = Console(file=io.StringIO(), width=200)
    try:
        code = await run_once(
            socket_path, sort_key="mem_mb", status_filter="all", console=console
        )
    finally:
        await server.aclose()
    assert code == 0
    text = console.file.getvalue()  # type: ignore[attr-defined]
    assert "sales" in text
    assert "support" in text


@pytest.mark.asyncio
async def test_run_once_agent_filter_narrows_rows() -> None:
    socket_path = _short_socket()
    server = IntrospectionServer(snapshot_provider=_snapshot, socket_path=socket_path)
    await server.start()
    console = Console(file=io.StringIO(), width=200)
    try:
        code = await run_once(
            socket_path,
            sort_key="mem_mb",
            status_filter="all",
            agent_filter="sales",
            console=console,
        )
    finally:
        await server.aclose()
    assert code == 0
    text = console.file.getvalue()  # type: ignore[attr-defined]
    assert "sales" in text
    assert "support" not in text


@pytest.mark.asyncio
async def test_run_once_reports_missing_pool() -> None:
    console = Console(file=io.StringIO(), width=200)
    code = await run_once(
        _short_socket(),
        sort_key="mem_mb",
        status_filter="all",
        console=console,
        timeout=0.5,
    )
    assert code == 1
    assert "No running openrtc pool" in console.file.getvalue()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_run_list_prints_two_workers_and_skips_dead_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = _short_runtime_base()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(base))
    runtime_dir = _private_runtime_dir()
    alpha = runtime_dir / "alpha.sock"
    beta = runtime_dir / "beta.sock"
    _stale_socket(runtime_dir / "stale.sock")
    (runtime_dir / "notes.txt").write_text("ignored")
    servers = [
        IntrospectionServer(
            snapshot_provider=lambda: _snapshot_for("wrk-alpha", 2),
            socket_path=alpha,
        ),
        IntrospectionServer(
            snapshot_provider=lambda: _snapshot_for("wrk-beta", 1),
            socket_path=beta,
        ),
    ]
    for server in servers:
        await server.start()
    console = Console(file=io.StringIO(), width=200)
    try:
        code = await run_list(console=console)
    finally:
        for server in servers:
            await server.aclose()
        shutil.rmtree(base, ignore_errors=True)
    assert code == 0
    text = console.file.getvalue()  # type: ignore[attr-defined]
    assert "wrk-alpha" in text
    assert "wrk-beta" in text
    assert "2 session(s)" in text
    assert "1 session(s)" in text
    assert str(alpha) in text
    assert str(beta) in text
    assert "stale.sock" not in text


@pytest.mark.asyncio
async def test_run_list_skips_socket_without_worker_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = _short_runtime_base()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(base))
    runtime_dir = _private_runtime_dir()
    socket_path = runtime_dir / "empty.sock"

    async def _handler(
        _reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        writer.write(b'{"sessions": []}\n')
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_unix_server(_handler, path=str(socket_path))
    console = Console(file=io.StringIO(), width=200)
    try:
        code = await run_list(console=console, timeout=0.5)
    finally:
        server.close()
        await server.wait_closed()
        shutil.rmtree(base, ignore_errors=True)
    assert code == 1
    assert "No running openrtc workers" in console.file.getvalue()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_top_command_list_prints_answering_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = _short_runtime_base()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(base))
    runtime_dir = _private_runtime_dir()
    alpha = runtime_dir / "alpha.sock"
    beta = runtime_dir / "beta.sock"
    _stale_socket(runtime_dir / "stale.sock")
    servers = [
        IntrospectionServer(
            snapshot_provider=lambda: _snapshot_for("wrk-alpha", 2),
            socket_path=alpha,
        ),
        IntrospectionServer(
            snapshot_provider=lambda: _snapshot_for("wrk-beta", 1),
            socket_path=beta,
        ),
    ]
    for server in servers:
        await server.start()
    try:
        result = await asyncio.to_thread(CliRunner().invoke, app, ["top", "--list"])
    finally:
        for server in servers:
            await server.aclose()
        shutil.rmtree(base, ignore_errors=True)
    assert result.exit_code == 0, result.output
    assert "wrk-alpha" in result.output
    assert "wrk-beta" in result.output
    assert str(alpha) in result.output
    assert str(beta) in result.output
    assert "stale.sock" not in result.output


def test_top_command_list_reports_no_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = _short_runtime_base()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(base))
    try:
        result = CliRunner().invoke(app, ["top", "--list"])
    finally:
        shutil.rmtree(base, ignore_errors=True)
    assert result.exit_code == 1
    assert "No running openrtc workers" in result.output


def test_top_command_once_missing_pool_exits_nonzero() -> None:
    result = CliRunner().invoke(
        app, ["top", "--once", "--socket", str(_short_socket())]
    )
    assert result.exit_code == 1, result.output
    assert "No running openrtc pool" in result.output


def test_top_command_once_with_agent_flag() -> None:
    # Exercises the --agent plumbing through top_command (no pool -> exit 1).
    result = CliRunner().invoke(
        app, ["top", "--once", "--agent", "sales", "--socket", str(_short_socket())]
    )
    assert result.exit_code == 1, result.output


def test_top_command_rejects_bad_sort() -> None:
    result = CliRunner().invoke(app, ["top", "--once", "--sort", "bogus"])
    assert result.exit_code != 0
    assert "sort" in result.output.lower()


def test_top_command_rejects_bad_status() -> None:
    result = CliRunner().invoke(app, ["top", "--once", "--status", "bogus"])
    assert result.exit_code != 0
    assert "status" in result.output.lower()


def test_top_command_rejects_bad_refresh_rate() -> None:
    result = CliRunner().invoke(app, ["top", "--refresh-rate", "99"])
    assert result.exit_code != 0
    assert "between" in result.output.lower()
