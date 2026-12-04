"""Command-line entry point for llmodem.

Default invocation ensures a daemon is running and then starts the TUI.
``daemon`` runs the headless service in the foreground; ``start``/``stop``/
``status`` manage a detached daemon.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

from . import __version__
from .control import ControlClient, ControlError
from .endpoints import APP_DIR, Registry

DAEMON_LOG = APP_DIR / "llmodem-daemon.log"
PACKAGE_ROOT = Path(__file__).resolve().parent.parent


def _load_registry() -> Registry:
    return Registry()


def _client(reg: Registry, timeout: float = 2.0) -> ControlClient:
    return ControlClient.from_registry(reg, timeout=timeout)


def _is_healthy(client: ControlClient) -> bool:
    try:
        client.health()
        return True
    except ControlError:
        return False


def _log_tail(path: Path, lines: int = 40) -> str:
    try:
        data = path.read_text(errors="replace").splitlines()
        return "\n".join(data[-lines:])
    except OSError:
        return "(no daemon log yet)"


def ensure_daemon(reg: Optional[Registry] = None,
                  timeout: float = 20.0) -> ControlClient:
    """Return a healthy control client, starting a detached daemon if needed."""
    reg = reg or _load_registry()
    client = _client(reg, timeout=2.0)
    if _is_healthy(client):
        return client

    # Spawn a detached daemon with the same config directory as this CLI. The
    # daemon writes its own log buffer; stdout/stderr also go to a file so
    # startup failures are diagnosable.
    env = os.environ.copy()
    env["LLMODEM_DIR"] = str(reg._path.parent)
    # Keep the package importable when the config lives elsewhere (e.g. a
    # temp dir or a Docker volume) and the package is not pip-installed.
    old_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (str(PACKAGE_ROOT) + (os.pathsep + old_pp if old_pp else ""))
    DAEMON_LOG.parent.mkdir(parents=True, exist_ok=True)
    log_file = open(DAEMON_LOG, "ab")
    try:
        proc = subprocess.Popen(
            [sys.executable, "-m", "llmodem", "daemon"],
            cwd=str(PACKAGE_ROOT),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
    finally:
        log_file.close()

    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(
                "llmodem daemon exited during startup\n" +
                _log_tail(DAEMON_LOG))
        try:
            client = _client(reg, timeout=2.0)
            if _is_healthy(client):
                return client
        except ControlError:
            pass
        time.sleep(0.2)
    raise RuntimeError(
        f"llmodem daemon did not become healthy within {timeout:g}s\n" +
        _log_tail(DAEMON_LOG))


def cmd_tui(args: argparse.Namespace) -> int:
    try:
        from .app import LlmodemApp
    except ModuleNotFoundError as exc:
        missing = exc.name or "textual"
        print(
            "llmodem tui needs Textual and rich "
            f"(missing {missing!r}).\n"
            "Reinstall llmodem so they are pulled in:\n"
            "  uv pip install --python .venv/bin/python -e .",
            file=sys.stderr,
        )
        return 1
    reg = _load_registry()
    if getattr(args, "embedded", False):
        # Historical single-process mode: useful for debugging, and what the
        # pytest suite uses. The proxy stops when this TUI exits.
        LlmodemApp(reg).run()
        return 0
    if args.no_start:
        client = _client(reg, timeout=10.0)
        if not _is_healthy(client):
            print("llmodem daemon is not running (use `llmodem start`)",
                  file=sys.stderr)
            return 1
    else:
        try:
            client = ensure_daemon(reg)
        except Exception as e:  # noqa: BLE001
            print(f"llmodem: {e}", file=sys.stderr)
            return 1
    LlmodemApp(client=client).run()
    return 0


def cmd_daemon(args: argparse.Namespace) -> int:
    from .daemon import main as daemon_main
    daemon_main()
    return 0


def cmd_start(args: argparse.Namespace) -> int:
    try:
        client = ensure_daemon()
    except Exception as e:  # noqa: BLE001
        print(f"llmodem: {e}", file=sys.stderr)
        return 1
    health = client.health()
    print(f"llmodem daemon running (pid {health.get('pid')})")
    print(f"proxy:      {health.get('proxy', {}).get('url')}")
    print(f"management: {health.get('management', {}).get('url')}")
    print(f"web:        {health.get('web', {}).get('url')}")
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    reg = _load_registry()
    client = _client(reg, timeout=2.0)
    from .daemon import PID_PATH, pid_alive, read_pid_file
    stopped = False
    if _is_healthy(client):
        try:
            client.shutdown()
            stopped = True
        except ControlError:
            pass
    pid_info = read_pid_file() or {}
    pid = int(pid_info.get("pid", 0) or 0)
    if pid and pid_alive(pid):
        deadline = time.time() + 10.0
        while time.time() < deadline and pid_alive(pid):
            time.sleep(0.1)
        if pid_alive(pid):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
            stopped = True
    # Give the daemon a moment to remove its PID file.
    for _ in range(50):
        if not PID_PATH.exists():
            break
        time.sleep(0.1)
    if stopped or not pid_alive(pid):
        print("llmodem daemon stopped")
        return 0
    print("llmodem daemon is not running")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    reg = _load_registry()
    client = _client(reg, timeout=2.0)
    try:
        health = client.health()
    except ControlError as e:
        print(f"llmodem daemon is not running: {e}", file=sys.stderr)
        return 1
    print(json.dumps(health, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="llmodem",
        description="llmodem — OpenAI-compatible endpoint switch/router")
    parser.add_argument("--version", action="version",
                        version=f"llmodem {__version__}")
    sub = parser.add_subparsers(dest="command")

    p_tui = sub.add_parser("tui", help="start the Textual TUI (default)")
    p_tui.add_argument("--no-start", action="store_true",
                       help="attach to an existing daemon, do not auto-start")
    p_tui.add_argument("--embedded", action="store_true",
                       help="run TUI + proxy in one process (no daemon)")
    p_tui.set_defaults(func=cmd_tui)

    p_daemon = sub.add_parser("daemon", help="run the headless daemon")
    p_daemon.set_defaults(func=cmd_daemon)

    p_start = sub.add_parser("start", help="start a detached daemon")
    p_start.set_defaults(func=cmd_start)

    p_stop = sub.add_parser("stop", help="stop the daemon")
    p_stop.set_defaults(func=cmd_stop)

    p_status = sub.add_parser("status", help="show daemon health")
    p_status.set_defaults(func=cmd_status)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        args = parser.parse_args(["tui"])
    return int(args.func(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
