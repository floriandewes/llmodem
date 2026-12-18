"""Headless llmodem daemon: proxy + checker + management API.

The daemon owns the single writable ``Registry`` and all network listeners.
The TUI and (later) the web UI are clients of the management API.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import sys
import time
from pathlib import Path
from typing import Optional

from . import __version__
from .checker import Checker
from .control_service import ControlService
from .endpoints import APP_DIR, Registry
from .logbuf import LogBuffer, LogBufferHandler
from .management import ManagementServer
from .proxy import Proxy
from .stats import Stats
from .web import WebServer

log = logging.getLogger("llmodem.daemon")

PID_PATH = APP_DIR / "llmodem-daemon.json"


def _atomic_write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False))
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:  # pragma: no cover - non-POSIX
        pass


def write_pid_file(reg: Registry, management_host: str,
                   management_port: int, web_host: str,
                   web_port: int) -> dict:
    data = {
        "pid": os.getpid(),
        "version": __version__,
        "started": time.time(),
        "config_path": str(reg._path),
        "proxy": {"host": reg.proxy_host, "port": reg.proxy_port},
        "management": {"host": management_host, "port": management_port},
        "web": {"host": web_host, "port": web_port},
    }
    _atomic_write(PID_PATH, data)
    return data


def read_pid_file() -> Optional[dict]:
    try:
        return json.loads(PID_PATH.read_text())
    except Exception:  # noqa: BLE001 - missing/corrupt pid file
        return None


def remove_pid_file() -> None:
    try:
        PID_PATH.unlink()
    except FileNotFoundError:
        pass
    except OSError:  # pragma: no cover
        pass


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def setup_logging(log_buffer: Optional[LogBuffer] = None) -> LogBuffer:
    """Configure daemon logging to stdout + the in-memory control-plane buffer."""
    if log_buffer is None:
        log_buffer = LogBuffer()
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    # Avoid duplicate handlers if called twice in one process (tests).
    if not any(isinstance(h, logging.StreamHandler) and
               getattr(h, "_llmodem_stream", False) for h in root.handlers):
        stream = logging.StreamHandler(sys.stdout)
        stream.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s: %(message)s"))
        stream._llmodem_stream = True  # type: ignore[attr-defined]
        root.addHandler(stream)
    if not any(isinstance(h, LogBufferHandler) for h in root.handlers):
        root.addHandler(LogBufferHandler(log_buffer, logging.INFO))
    return log_buffer


class Daemon:
    def __init__(self, registry: Registry, log_buffer: LogBuffer) -> None:
        self.registry = registry
        self.log_buffer = log_buffer
        self.stats = Stats()
        self.proxy: Optional[Proxy] = None
        self.checker: Optional[Checker] = None
        self.management: Optional[ManagementServer] = None
        self.web: Optional[WebServer] = None
        self.service: Optional[ControlService] = None
        self.shutdown_event = asyncio.Event()

    async def run(self) -> None:
        reg = self.registry
        ports = {"proxy": int(reg.proxy_port),
                 "management": int(reg.management_port),
                 "web": int(reg.web_port)}
        if len(set(ports.values())) != len(ports):
            raise RuntimeError(
                "proxy.port, management.port and web.port must all differ "
                f"(got {ports})")

        log.info("starting llmodem daemon %s (config %s)",
                 __version__, reg._path)
        self.proxy = Proxy(reg, self.stats, reg.proxy_host, reg.proxy_port)
        await self.proxy.start()
        try:
            self.checker = Checker(reg)
            self.proxy.on_park_activity = self.checker.trigger_park_refresh
            await self.checker.start()
            self.service = ControlService(
                reg, self.stats, self.proxy, self.checker, self.log_buffer,
                self.shutdown_event)
            self.management = ManagementServer(self.service)
            await self.management.start()
            self.web = WebServer(self.service)
            await self.web.start()

            write_pid_file(reg, self.management.host, self.management.port,
                           self.web.host, self.web.port)
            log.info("daemon ready: proxy http://%s:%s/v1, management "
                     "http://%s:%s/api/v1, web http://%s:%s/",
                     reg.proxy_host, reg.proxy_port,
                     self.management.host, self.management.port,
                     self.web.host, self.web.port)

            loop = asyncio.get_running_loop()
            for sig in (signal.SIGTERM, signal.SIGINT):
                try:
                    loop.add_signal_handler(sig, self.shutdown_event.set)
                except (NotImplementedError, RuntimeError):  # pragma: no cover
                    signal.signal(sig, lambda *_: self.shutdown_event.set())

            await self.shutdown_event.wait()
        finally:
            log.info("stopping llmodem daemon")
            if self.web is not None:
                await self.web.stop()
            if self.management is not None:
                await self.management.stop()
            if self.checker is not None:
                await self.checker.stop()
            if self.proxy is not None:
                await self.proxy.stop()
            remove_pid_file()
            log.info("llmodem daemon stopped")


def main() -> None:
    """Run the daemon in the foreground (Docker/systemd/tests)."""
    log_buffer = setup_logging()
    try:
        reg = Registry()
        asyncio.run(Daemon(reg, log_buffer).run())
    except KeyboardInterrupt:
        pass
    except Exception as e:  # noqa: BLE001 - startup failure should be visible
        log.exception("daemon failed: %s", e)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
