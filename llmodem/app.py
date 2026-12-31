"""llmodem Textual TUI — foreground control surface.

Binds the Registry, Checker, Proxy and Stats together. Provides menus to
add/remove/rename endpoints, reorder, pick a default model, plus live status
and a stats/access panel.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import deque
from typing import Optional

import httpx
from rich.cells import cell_len

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, ScrollableContainer, Container
from textual.widgets import (Header, Footer, DataTable, Static, Input, Select,
                             Label, Log, TabbedContent, TabPane,
                             RadioSet, RadioButton, Switch)
from textual.widgets._footer import FooterKey
from textual.screen import ModalScreen
from rich.text import Text

from . import __version__
from .endpoints import (Registry, Endpoint, normalize_url, expand_endpoint_urls,
                        suggest_name, get_host_ip, format_context_length,
                        format_token_count,
                        MIN_PROXY_SOCK_READ_S, MIN_PROXY_TOTAL_S)
from .stats import Stats, AccessRecord
from .backend import DaemonBackend, LocalBackend
from .control import ControlClient

log = logging.getLogger("llmodem.tui")


def _chat_bind(proxy_host: Optional[str]) -> str:
    """Resolve the ChatModal's bind address.

    The ChatModal talks to the local proxy over loopback. Use the configured
    `proxy_host` when it is a real bind address (e.g. a specific LAN IP), but
    keep `127.0.0.1` for the catch-all `0.0.0.0` bind so the request always
    reaches the local listener.
    """
    bind = proxy_host or "127.0.0.1"
    if bind in ("0.0.0.0", ""):
        return "127.0.0.1"
    return bind

# ---------------------------------------------------------------------------
# Log capture for the in-TUI debug panel
# ---------------------------------------------------------------------------
# Bounded buffer + a logging.Handler that redirects captured log records into
# the collapsible bottom window instead of (only) printing them to the
# terminal, which would otherwise overlay the TUI's top of screen.
_LOG_BUFFER_MAX = 500
_log_buffer: "deque[tuple[int, str]]" = deque(maxlen=_LOG_BUFFER_MAX)
_log_seq = 0
_log_lock = threading.Lock()


class TuiLogHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        global _log_seq
        try:
            msg = self.format(record)
        except Exception:  # noqa: BLE001
            return
        with _log_lock:
            _log_seq += 1
            _log_buffer.append((_log_seq, msg))


def _drain_log_buffer() -> "list[str]":
    with _log_lock:
        return [msg for _seq, msg in _log_buffer]


def _drain_log_since(after: int) -> "tuple[list[str], int]":
    with _log_lock:
        return [msg for seq, msg in _log_buffer if seq > after], _log_seq


def install_tui_logging() -> None:
    """Route application logs into the in-TUI debug panel (idempotent)."""
    root = logging.getLogger()
    if any(isinstance(h, TuiLogHandler) for h in root.handlers):
        return
    handler = TuiLogHandler()
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.setLevel(logging.INFO)
    root.setLevel(logging.INFO)
    root.addHandler(handler)


def _cell_text(cell) -> "Text":
    """Coerce a cell to a styled Text (used for width/alignment)."""
    return cell if isinstance(cell, Text) else Text(str(cell))


def _right_justify(rows: "list[list]", widths: "list[int] | None" = None) -> "list[list]":
    """Right-align every column except the first in each row.

    Textual's DataTable has no per-column justification in this version, so we
    pad each non-first cell with leading spaces up to the given column width
    (computed from the data when `widths` is omitted). The first column is left
    untouched (stays left-aligned).
    """
    if not rows:
        return rows
    ncols = len(rows[0])
    if ncols < 2:
        return rows
    if widths is None:
        widths = _col_widths(rows)
    out: "list[list]" = []
    for r in rows:
        nr = list(r)
        for i in range(1, ncols):
            raw = _cell_text(r[i])
            pad = widths[i] - cell_len(raw.plain)
            if pad > 0:
                nr[i] = Text(" " * pad) + raw
        out.append(nr)
    return out


def _col_widths(rows: "list[list]") -> "list[int]":
    """Per-column visual widths (all but the first column)."""
    if not rows:
        return []
    ncols = len(rows[0])
    widths = [0] * ncols
    for r in rows:
        for i in range(1, ncols):
            widths[i] = max(widths[i], cell_len(_cell_text(r[i]).plain))
    return widths


def _service_label(caps: set[str]) -> str:
    """Human label for the service a model serves, from its capabilities.

    `audio` is the whisper speech-to-text / speech service; `embedding` and
    `image` are the other non-chat services. Vision models are still chat
    models, so they read as `chat (vision)`.
    """
    labels = [c for c in ("audio", "image", "embedding") if c in caps]
    if labels:
        return "+".join(labels)
    if "vision" in caps:
        return "chat (vision)"
    return "chat"


# ---------------------------------------------------------------------------
# Modals
# ---------------------------------------------------------------------------

class AddEditModal(ModalScreen[Optional[dict]]):
    """Add or edit an endpoint. mode: 'add' | 'edit'."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, registry: Registry, mode: str,
                 endpoint: Optional[Endpoint] = None, **kw) -> None:
        super().__init__(**kw)
        self.reg = registry
        self.mode = mode
        self.ep = endpoint
        self._submitted = False
        # Track the original name in edit mode so leaving it untouched preserves
        # ep.auto_name; clearing the field resets auto_name to True.
        self._orig_name = (
            ""
            if (self.ep and self.ep.auto_name
                and self.ep.name == suggest_name(self.ep.base_url))
            else (self.ep.name if self.ep else "")
        )

    def compose(self) -> ComposeResult:
        title = "Add endpoint" if self.mode == "add" else f"Edit: {self.ep.name}"
        url = self.ep.base_url if self.ep else ""
        name = self._orig_name if self.ep else ""
        key = self.ep.api_key if self.ep else ""
        park_token = self.ep.park_token if self.ep else ""
        with Container(classes="modal"):
            yield Label(title, classes="modal-title")
            with ScrollableContainer(id="endpoint-form-body"):
                yield Label("URL (e.g. 10.10.1.101:8888 or 10.10.1.101:8888-8899)")
                yield Input(url, placeholder="host:port or host:start-end", id="f-url")
                yield Static("", id="f-preview", classes="preview")
                yield Label("Name (optional; auto-probed for single-model endpoints)")
                yield Input(name, placeholder="auto from model name", id="f-name")
                yield Label("API key (optional)")
                yield Input(key, password=True, id="f-key")
                yield Label("Park token (optional; for /admin/park and /admin/resident)")
                yield Input(park_token, password=True,
                            placeholder="falls back to TF_PARK_TOKEN",
                            id="f-park-token")
                yield Select(
                    [("scrape /metrics on", True), ("scrape /metrics off", False)],
                    value=bool(self.ep.extra.get("scrape_metrics", True)) if self.ep else True,
                    id="f-metrics", prompt="Prometheus /metrics",
                )
                yield Label("Service (auto detects from the model name)")
                yield Select(
                    [("auto (detect from name)", "auto"),
                     ("chat", "chat"),
                     ("audio (speech-to-text)", "audio"),
                     ("embedding", "embedding"),
                     ("image", "image")],
                    value=self.ep.service if self.ep else "auto",
                    allow_blank=False,
                    id="f-service", prompt="service",
                )
            yield Horizontal(
                Static("", classes="spacer"),
                Static("[b]Enter[/b] save    [dim]Esc[/dim] cancel", id="f-hint"),
                classes="modal-foot",
            )

    def on_mount(self) -> None:
        self.query_one("#endpoint-form-body", ScrollableContainer).can_focus = False
        self.query_one("#f-url", Input).focus()
        self.query_one("#f-url", Input).cursor_position = len(self.query_one("#f-url", Input).value)

    def on_input_changed(self, ev: Input.Changed) -> None:
        if ev.input.id == "f-url":
            self._preview()

    def _preview(self) -> None:
        inp = self.query_one("#f-url", Input).value
        preview = self.query_one("#f-preview", Static)
        try:
            if self.mode == "add":
                urls = expand_endpoint_urls(inp)
                if len(urls) > 1:
                    preview.update(f"[dim]{len(urls)} endpoints: {urls[0]} … {urls[-1]}[/dim]")
                else:
                    preview.update(f"[dim]{urls[0]}[/dim]")
            else:
                norm = normalize_url(inp)
                preview.update(f"[dim]{norm}[/dim]")
        except ValueError as e:
            preview.update(f"[red]{e}[/red]")

    def on_input_submitted(self, ev: Input.Submitted) -> None:
        if ev.input.id in ("f-url", "f-name", "f-key", "f-park-token"):
            self._try_save()

    def _try_save(self, *_):
        raw_url = self.query_one("#f-url", Input).value
        try:
            if self.mode == "add":
                urls = expand_endpoint_urls(raw_url)
                url = raw_url.strip() if len(urls) > 1 else urls[0]
            else:
                url = normalize_url(raw_url)
        except ValueError as e:
            self.query_one("#f-preview", Static).update(f"[red]{e}[/red]")
            return
        name = self.query_one("#f-name", Input).value.strip()
        key = self.query_one("#f-key", Input).value
        park_token = self.query_one("#f-park-token", Input).value.strip()
        scrape = self.query_one("#f-metrics", Select).value
        service = self.query_one("#f-service", Select).value
        self._submitted = True
        if self.mode == "add":
            auto_name = not name
            proposed = name or suggest_name(urls[0])
        elif not name:
            auto_name = True
            proposed = ""
        elif self.ep and name == self._orig_name:
            auto_name = self.ep.auto_name
            proposed = name
        else:
            auto_name = False
            proposed = name
        self.dismiss({"url": url, "name": proposed, "auto_name": auto_name,
                      "api_key": key, "park_token": park_token,
                      "scrape_metrics": bool(scrape),
                      "service": service if isinstance(service, str) else "auto"})

    def action_cancel(self) -> None:
        self.dismiss(None)


class ConfirmModal(ModalScreen[bool]):
    """Keyboard-only confirmation. No buttons.

    `y` = yes, `n` / `enter` / `esc` = no. Enter is deliberately routed to *no*
    so a stray Enter never triggers the destructive/quit action.
    """

    BINDINGS = [Binding("y", "yes", "Yes"),
                Binding("n", "no", "No"),
                Binding("enter", "no", "No"),
                Binding("escape", "no", "No")]

    def __init__(self, message: str, **kw) -> None:
        super().__init__(**kw)
        self.message = message

    def compose(self) -> ComposeResult:
        yield Container(
            Label(self.message),
            Static("[b]y[/b] = yes    [b]n[/b] / [b]enter[/b] / [b]esc[/b] = no",
                   classes="modal-foot"),
            classes="modal confirm",
        )

    def action_yes(self) -> None:
        self.dismiss(True)

    def action_no(self) -> None:
        self.dismiss(False)


class QuitModal(ConfirmModal):
    """Quit confirmation; `,` stops both TUI and daemon when daemon-backed."""

    BINDINGS = ConfirmModal.BINDINGS + [
        Binding("comma", "yes_all", "Quit TUI and daemon"),
    ]

    def __init__(self, message: str, *, allow_daemon_stop: bool = False,
                 **kw) -> None:
        super().__init__(message, **kw)
        self.allow_daemon_stop = allow_daemon_stop

    def compose(self) -> ComposeResult:
        foot = (
            "[b]y[/b] = quit TUI    "
            "[b],[/b] = quit TUI + daemon    "
            "[b]n[/b] / [b]enter[/b] / [b]esc[/b] = cancel"
            if self.allow_daemon_stop else
            "[b]y[/b] = yes    [b]n[/b] / [b]enter[/b] / [b]esc[/b] = no"
        )
        yield Container(
            Label(self.message),
            Static(foot, classes="modal-foot"),
            classes="modal confirm",
        )

    def action_yes(self) -> None:
        self.dismiss("tui")

    def action_no(self) -> None:
        self.dismiss(None)

    def action_yes_all(self) -> None:
        if self.allow_daemon_stop:
            self.dismiss("all")


class ChatModal(ModalScreen):
    """Small in-app chat window to talk to an LLM through the proxy.

    Sends a keep-context conversation to the router's OpenAI-compatible
    `/v1/chat/completions` endpoint on the loopback listener, so traffic flows
    through the real routing/fallback/statistics path (it shows up in the
    access table). The request uses the model picked in this window — it starts
    at the configured default, but is never silently forced to it.
    """

    BINDINGS = [Binding("escape", "close", "Close")]

    def __init__(self, registry: Registry, model: Optional[str] = None, **kw) -> None:
        super().__init__(**kw)
        self.reg = registry
        self.history: list[tuple[str, str]] = []  # (role, content)
        # Open on the model the user has selected in the MODELS window (passed
        # in), not the global default — but fall back to the default when no
        # selection was made (e.g. the table was never focused).
        self._model: Optional[str] = model or registry.default_model

    def _model_options(self) -> "list[tuple[str, str]]":
        options: "list[tuple[str, str]]" = []
        seen: set[str] = set()
        all_models = self.reg.all_models()
        for model in self.reg.ordered_models():
            eps = all_models.get(model, [])
            seen.add(model)
            suffix = f"  [dim]({', '.join(eps)})[/dim]" if eps else ""
            options.append((f"{model}{suffix}", model))
        # Keep the current window selection reachable even if no endpoint
        # currently advertises it, so a running chat keeps its model.
        if self._model and self._model not in seen:
            options.append((self._model, self._model))
        return options

    def compose(self) -> ComposeResult:
        model = self._model or "(none)"
        yield Container(
            Label(f"CHAT — via proxy, model: {model}", id="chat-title",
                  classes="modal-title"),
            Horizontal(
                Label("Model: ", classes="chat-model-label"),
                Select(
                    self._model_options(),
                    # No model configured -> use the blank sentinel; passing
                    # None raises InvalidSelectValueError in Textual.
                    value=self._model if self._model else Select.NULL,
                    allow_blank=True,
                    prompt="model",
                    id="chat-model",
                ),
                classes="chat-model-row",
            ),
            Log(id="chat-log", highlight=True, max_lines=300, auto_scroll=True),
            Input(placeholder="message… (Enter to send)", id="chat-input"),
            Static(
                "[b]space[/b] on the picker changes model    "
                "[b]Enter[/b] send    [dim]Esc[/dim] close",
                classes="modal-foot",
            ),
            classes="modal chat-modal",
        )

    def on_mount(self) -> None:
        self.query_one("#chat-input", Input).focus()
        # The log is display-only: keep it out of the Tab focus chain so Tab
        # alternates only between the model selector and the message input.
        self.query_one("#chat-log", Log).can_focus = False

    def on_select_changed(self, ev: Select.Changed) -> None:
        if ev.select.id == "chat-model":
            value = ev.value
            self._model = value if isinstance(value, str) else None
            self._refresh_title()

    def _refresh_title(self) -> None:
        model = self._model or "(none)"
        self.query_one("#chat-title", Label).update(
            f"CHAT — via proxy, model: {model}")

    def _chat_log(self) -> Log:
        return self.query_one("#chat-log", Log)

    def _refresh(self) -> None:
        log = self._chat_log()
        log.clear()
        for role, content in self.history:
            who = "you" if role == "user" else "llm"
            log.write(f"[{who}] {content}")
            log.write("\n")

    def on_input_submitted(self, ev: Input.Submitted) -> None:
        text = ev.input.value.strip()
        if not text:
            return
        ev.input.value = ""
        self.history.append(("user", text))
        self._refresh()
        self._chat_log().write("… (waiting for the model)…\n")
        self.run_worker(self._send(), group="chat")

    async def _send(self) -> None:
        url = f"http://{_chat_bind(self.reg.proxy_host)}:{self.reg.proxy_port}/v1/chat/completions"
        payload: dict = {
            "messages": [{"role": role, "content": content}
                         for role, content in self.history],
            "stream": False,
        }
        # Use the model selected in this window — not the global default.
        model = self.query_one("#chat-model", Select).value
        if isinstance(model, str) and model:
            payload["model"] = model
        headers: dict[str, str] = {}
        if self.reg.proxy_token:
            headers["Authorization"] = f"Bearer {self.reg.proxy_token}"
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(120.0)) as client:
                r = await client.post(url, json=payload, headers=headers)
            if r.status_code == 200:
                reply = r.json()["choices"][0]["message"]["content"].strip()
            else:
                try:
                    err = r.json().get("error", {}).get("message", r.text[:200])
                except Exception:  # noqa: BLE001
                    err = r.text[:200]
                reply = f"(error {r.status_code}) {err}"
        except Exception as e:  # noqa: BLE001
            reply = f"(error) {e}"
        self.history.append(("assistant", reply))
        self._refresh()

    def action_close(self) -> None:
        self.dismiss()



# (key, description) pairs shown in HelpModal. Order matches the legend: Tab
# (window switch) first, then in-window arrows, then every bound function key,
# then the command palette and the confirm-popup convention.
_HELP_ROWS: "list[tuple[str, str]]" = [
    ("Tab", "Switch to the next window"),
    ("Shift+Tab", "Switch to the previous window"),
    ("↑ / ↓", "Move selection up / down within the window"),
    ("← / →", "Move left / right within the window"),
    ("+ / -", "Move selected item up / down (endpoint or model)"),
    ("n", "Add endpoint"),
    ("e", "Edit / rename selected endpoint"),
    ("space", "Enable / disable selected endpoint"),
    ("x", "Delete selected endpoint"),
    ("m", "Set the highlighted model as default, or clear it if it already is (MODELS window)"),
    ("d", "Enable / disable the highlighted model in the MODELS window"),
    ("p", "Park the selected model (MODELS window)"),
    ("t", "Reset token counter for the selected endpoint or model"),
    ("g", "Open token generation statistics (per min / hour / day / month)"),
    ("s", "Settings"),
    ("i", "Inspect the selected record in the ACCESS window"),
    ("c", "Open chat window"),
    ("h", "Show this keyboard reference"),
    ("r", "Check all endpoints now (probe)"),
    ("l", "Collapse / expand the debug log"),
    ("q", "Close the TUI (asks for confirmation)"),
    ("Ctrl+P", "Command palette (switch screens / run commands)"),
    ("Enter", "Edit selected endpoint (ENDPOINTS window)"),
    ("y", "Confirm in validation popups"),
    ("n / Esc", "Cancel in validation popups"),
]


def _help_rows(remote: bool) -> "list[tuple[str, str]]":
    """Return the key reference with a mode-aware `q` description.

    In daemon mode closing the TUI is not the same as stopping llmodem; the
    embedded mode is the historical single-process mode where it is.
    """
    rows = list(_HELP_ROWS)
    if remote:
        quit_desc = "Close TUI (y) or quit TUI + daemon (,) after pressing q"
    else:
        quit_desc = "Quit llmodem (embedded proxy stops too)"
    return [(k, quit_desc if k == "q" else d) for k, d in rows]


class HelpModal(ModalScreen[None]):
    """Keyboard-only help: every function key with a one-line description.

    Reached via `h`; closes with `h`, `Esc`, or `Enter`. Lists the full key
    map including the command palette, plus a mode-aware note explaining that
    closing the TUI does not stop a daemon-backed llmodem. No buttons and no
    mouse requirement.
    """

    BINDINGS = [
        Binding("escape", "close", "Close"),
        Binding("h", "close", "Close"),
        Binding("enter", "close", "Close"),
    ]

    def __init__(self, remote: bool = False, **kw) -> None:
        super().__init__(**kw)
        self.remote = remote

    def compose(self) -> ComposeResult:
        rows = _help_rows(self.remote)
        width = max((len(k) for k, _ in rows), default=0)
        lines = "\n".join(f"{k:<{width}}   {d}" for k, d in rows)
        if self.remote:
            note = (
                "This is only the terminal UI. Closing it with `q` -> `y` "
                "does not stop llmodem: the daemon, proxy, checker, and web UI "
                "keep running. Press `q` then `,` (or run `llmodem stop`) to "
                "shut the daemon down."
            )
        else:
            note = (
                "Embedded mode: the proxy and checker run in this process, "
                "so quitting also stops them."
            )
        with Container(classes="modal help-modal"):
            yield Label("KEYBOARD REFERENCE", classes="modal-title")
            with ScrollableContainer(id="help-body"):
                yield Static(lines, classes="help-body")
                yield Static(note, classes="help-note")
            yield Static("[b]h[/b] / [b]Esc[/b] / [b]Enter[/b] close",
                         classes="modal-foot")

    def action_close(self) -> None:
        self.dismiss()



class InspectModal(ModalScreen[None]):
    """Inspect a recorded access entry: prompt, answer, latency, details.

    Reached with `i` on a selected row in the ACCESS window. Content is shown
    as plain Text so model/user text can't be misread as rich markup. Scrolls
    when the prompt or answer is long.
    """

    BINDINGS = [
        Binding("escape", "close", "Close"),
        Binding("q", "close", "Close"),
        Binding("enter", "close", "Close"),
    ]

    def __init__(self, rec: AccessRecord, **kw) -> None:
        super().__init__(**kw)
        self.rec = rec

    def compose(self) -> ComposeResult:
        r = self.rec
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r.ts))
        rows = [
            ("Source", r.source_ip or "-"),
            ("When", when),
            ("Endpoint", r.endpoint_name or "-"),
            ("Action", r.action or "-"),
            ("Requested model", r.requested_model or "-"),
            ("Served model", r.served_model or "-"),
            ("Status", "in progress" if not r.done else str(r.status)),
            ("Latency (total)", f"{r.duration_ms:.0f} ms"),
            ("Tokens in / out", f"{r.tokens_in} / {r.tokens_out}"),
            ("Note", r.note or "-"),
        ]
        with Container(classes="modal inspect-modal"):
            yield Label("RECORD INSPECTION", classes="modal-title")
            with ScrollableContainer(id="inspect-body"):
                for k, v in rows:
                    t = Text(f"{k}: ", style="bold") + Text(str(v))
                    yield Static(t)
                if r.prompt:
                    yield Static(Text("Prompt", style="bold"),
                                 classes="inspect-label")
                    yield Static(Text(r.prompt), classes="inspect-content")
                if r.reply:
                    yield Static(Text("Answer", style="bold"),
                                 classes="inspect-label")
                    yield Static(Text(r.reply), classes="inspect-content")
            yield Static("[b]Esc[/b] / [b]q[/b] close", classes="modal-foot")

    def action_close(self) -> None:
        self.dismiss()


def _render_ascii_series(points: list[dict], *, bar_width: int = 28) -> str:
    """Render a compact horizontal bar chart for a token time series."""
    if not points:
        return "(no data)"
    max_val = max((int(p.get("tokens") or 0) for p in points), default=0)
    lines: list[str] = []
    # Show newest first so recent activity is immediately visible without scrolling.
    for p in reversed(points):
        val = int(p.get("tokens") or 0)
        label = str(p.get("label") or p.get("key") or "")
        filled = int(round((val / max_val) * bar_width)) if max_val > 0 and val > 0 else 0
        if val > 0 and filled == 0:
            filled = 1
        bar = ("█" * filled) + ("·" * (bar_width - filled))
        lines.append(f"{label:<8}  {bar}  {format_token_count(val):>6}  ({val:,})")
    return "\n".join(lines)


def _render_model_breakdown(models: list[dict]) -> str:
    if not models:
        return "(no models recorded yet)"
    headers = ("MODEL", "1M", "1H", "24H", "7D", "30D", "TOTAL")
    rows = [
        (
            str(m.get("model") or ""),
            format_token_count(m.get("last_1m")),
            format_token_count(m.get("last_1h")),
            format_token_count(m.get("last_24h")),
            format_token_count(m.get("last_7d")),
            format_token_count(m.get("last_30d")),
            format_token_count(m.get("total")),
        )
        for m in models
    ]
    w0 = max(len(headers[0]), max(len(r[0]) for r in rows))
    w0 = min(w0, 42)
    num_w = [max(len(headers[i]), max(len(r[i]) for r in rows)) for i in range(1, 7)]
    head = f"{headers[0]:<{w0}}  " + "  ".join(
        f"{headers[i]:>{num_w[i - 1]}}" for i in range(1, 7)
    )
    sep = "-" * len(head)
    body = [
        f"{(r[0][:w0 - 1] + '…' if len(r[0]) > w0 else r[0]):<{w0}}  "
        + "  ".join(f"{r[i]:>{num_w[i - 1]}}" for i in range(1, 7))
        for r in rows
    ]
    return "\n".join([head, sep, *body])


class TokenStatsModal(ModalScreen[None]):
    """Token generation statistics modal (per minute, hour, day, month, model)."""

    BINDINGS = [
        Binding("escape", "close", "Close"),
        Binding("q", "close", "Close"),
        Binding("g", "close", "Close"),
        Binding("r", "refresh_stats", "Refresh"),
        Binding("t", "reset_all", "Reset all"),
    ]

    def __init__(self, backend, **kw) -> None:
        super().__init__(**kw)
        self.backend = backend

    def compose(self) -> ComposeResult:
        with Container(classes="modal stats-modal"):
            yield Label("TOKEN STATISTICS", classes="modal-title")
            yield Static("", id="stats-summary", classes="stats-summary")
            with TabbedContent(initial="tab-minute", id="stats-tabs"):
                with TabPane("Per Min (60m)", id="tab-minute"):
                    with ScrollableContainer(classes="stats-scroll"):
                        yield Static("", id="stats-minute")
                with TabPane("Per Hour (24h)", id="tab-hour"):
                    with ScrollableContainer(classes="stats-scroll"):
                        yield Static("", id="stats-hour")
                with TabPane("Per Day (30d)", id="tab-day"):
                    with ScrollableContainer(classes="stats-scroll"):
                        yield Static("", id="stats-day")
                with TabPane("Per Month (12m)", id="tab-month"):
                    with ScrollableContainer(classes="stats-scroll"):
                        yield Static("", id="stats-month")
                with TabPane("By Model", id="tab-models"):
                    with ScrollableContainer(classes="stats-scroll"):
                        yield Static("", id="stats-models")
            yield Static(
                "[b]←/→[/b] switch tab    [b]r[/b] refresh    "
                "[b]t[/b] reset all    [dim]Esc[/dim] / [b]g[/b] close",
                classes="modal-foot",
            )

    def on_mount(self) -> None:
        self._load_stats()

    def _load_stats(self) -> None:
        try:
            snap = self.backend.token_stats()
        except Exception as e:  # noqa: BLE001
            self.query_one("#stats-summary", Static).update(
                f"[red]Failed to load token stats: {e}[/red]"
            )
            return
        totals = snap.get("totals") or {}
        series = snap.get("series") or {}
        models = snap.get("models") or []
        summary = (
            f"1m: [b]{format_token_count(totals.get('last_1m'))}[/b]   "
            f"1h: [b]{format_token_count(totals.get('last_1h'))}[/b]   "
            f"24h: [b]{format_token_count(totals.get('last_24h'))}[/b]   "
            f"7d: [b]{format_token_count(totals.get('last_7d'))}[/b]   "
            f"30d: [b]{format_token_count(totals.get('last_30d'))}[/b]   "
            f"All-time: [b]{format_token_count(totals.get('all_time'))}[/b] "
            f"[dim]({int(totals.get('all_time') or 0):,})[/dim]\n"
            f"[dim]Avg: {format_token_count(int(round(totals.get('avg_per_min') or 0)))}/min · "
            f"{format_token_count(int(round(totals.get('avg_per_hour') or 0)))}/hr · "
            f"{format_token_count(int(round(totals.get('avg_per_day') or 0)))}/day[/dim]"
        )
        self.query_one("#stats-summary", Static).update(summary)
        self.query_one("#stats-minute", Static).update(
            _render_ascii_series(series.get("minute") or []))
        self.query_one("#stats-hour", Static).update(
            _render_ascii_series(series.get("hour") or []))
        self.query_one("#stats-day", Static).update(
            _render_ascii_series(series.get("day") or []))
        self.query_one("#stats-month", Static).update(
            _render_ascii_series(series.get("month") or []))
        self.query_one("#stats-models", Static).update(
            _render_model_breakdown(models))

    def action_refresh_stats(self) -> None:
        self._load_stats()

    def action_reset_all(self) -> None:
        def _done(ok: Optional[bool]) -> None:
            if ok:
                self.backend.reset_all_tokens()
                self._load_stats()
                if hasattr(self.app, "_refresh_all"):
                    self.app._refresh_all()
                self.app.notify("all token counters reset")

        self.app.push_screen(
            ConfirmModal(
                "Reset ALL generated token counters and history across every endpoint?"
            ),
            _done,
        )

    def action_close(self) -> None:
        self.dismiss()


_UNAVAILABLE_BTN = {
    "error": "unav-error",
    "fallback": "unav-fallback",
}
_UNAVAILABLE_FROM_BTN = {v: k for k, v in _UNAVAILABLE_BTN.items()}


class SettingsModal(ModalScreen[Optional[dict]]):
    """App settings.

    Enter saves, Esc cancels. The single radio set is the only remaining
    routing choice: what to do when the requested model is not available.
    Fallback, when chosen, uses the default model only. If no default is set,
    or the default cannot serve the request, nothing else is substituted.
    (The default model itself is selected in the MODELS window with `m`.)
    """

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
        Binding("enter", "save", "Save", priority=True),
    ]

    def __init__(self, registry: Registry, **kw) -> None:
        super().__init__(**kw)
        self.reg = registry

    def compose(self) -> ComposeResult:
        unav = self.reg.unavailable_model_policy
        with Container(classes="modal settings-modal"):
            yield Label("Settings", classes="modal-title")
            with TabbedContent(initial="general", id="settings-tabs"):
                with TabPane("General", id="general"):
                    yield Label("When the requested model is not available")
                    yield RadioSet(
                        RadioButton(
                            "HTTP 404: model not found",
                            value=(unav == "error"), id="unav-error"),
                        RadioButton(
                            "Fall back to the default model",
                            value=(unav == "fallback"), id="unav-fallback"),
                        id="unavailable-policy",
                    )
                    yield Label(
                        "Default model: " + (self.reg.default_model or "(none set)"),
                        classes="settings-hint")
                with TabPane("Security", id="security"):
                    yield Label("Require a token to connect to the proxy")
                    yield Switch(value=self.reg.proxy_token_required,
                                 id="f-require-token")
                    yield Label("Proxy access token")
                    yield Input(
                        self.reg.proxy_token, password=True,
                        placeholder="proxy token (optional)", id="f-token")
                with TabPane("Audio", id="audio"):
                    yield Label("Cap the size of a proxied request body")
                    yield Switch(value=self.reg.body_cap_enabled,
                                 id="f-body-cap")
                    yield Label("Maximum upload size (MB)")
                    yield Input(value=str(self.reg.max_body_mb),
                                placeholder="512", id="f-max-mb")
                    yield Label("Max concurrent audio jobs")
                    yield Input(value=str(self.reg.max_concurrent_audio),
                                placeholder="1", id="f-max-audio")
                    yield Label(
                        "Whisper uploads can be large: raise the cap or switch "
                        "it off for multi-GB files. Audio jobs are serialised "
                        "so the worker is not overloaded.",
                        classes="settings-hint")
                with TabPane("Upstream", id="upstream"):
                    yield Label("Upstream read timeout (seconds)")
                    yield Input(value=str(self.reg.proxy_sock_read_s),
                                placeholder="600", id="f-sock-read")
                    yield Label("Whole-request timeout (seconds)")
                    yield Input(value=str(self.reg.proxy_total_s),
                                placeholder="1800", id="f-total")
                    yield Label(
                        "A request queued behind a long cold prefill can be "
                        "silent for minutes. Keep the read timeout above your "
                        "client's patience; the minimum is "
                        f"{MIN_PROXY_SOCK_READ_S:g}s.",
                        classes="settings-hint")
            yield Static(
                "[b]space[/b] select option    "
                "[b]Enter[/b] save    [dim]Esc[/dim] cancel",
                classes="modal-foot",
            )

    def on_mount(self) -> None:
        self.query_one("#unavailable-policy", RadioSet).focus()

    def _pressed(self, set_id: str, mapping: dict[str, str], current: str) -> str:
        btn = self.query_one(f"#{set_id}", RadioSet).pressed_button
        if btn is None or btn.id is None:
            return current
        return mapping.get(btn.id, current)

    def action_save(self) -> None:
        self.dismiss({
            "unavailable_model_policy": self._pressed(
                "unavailable-policy", _UNAVAILABLE_FROM_BTN,
                self.reg.unavailable_model_policy),
            "proxy_token": self.query_one("#f-token", Input).value.strip(),
            "proxy_token_required": bool(
                self.query_one("#f-require-token", Switch).value),
            "body_cap_enabled": bool(
                self.query_one("#f-body-cap", Switch).value),
            "max_body_mb": self._mb_value(),
            "max_concurrent_audio": self._int_value(
                "#f-max-audio", self.reg.max_concurrent_audio),
            "proxy_sock_read_s": self._seconds_value(
                "#f-sock-read", self.reg.proxy_sock_read_s,
                MIN_PROXY_SOCK_READ_S),
            "proxy_total_s": self._seconds_value(
                "#f-total", self.reg.proxy_total_s, MIN_PROXY_TOTAL_S),
        })

    def _mb_value(self) -> float:
        raw = self.query_one("#f-max-mb", Input).value.strip()
        try:
            return max(float(raw), 0.0)
        except (TypeError, ValueError):
            return self.reg.max_body_mb

    def _int_value(self, selector: str, default: int) -> int:
        raw = self.query_one(selector, Input).value.strip()
        try:
            return max(int(raw), 1)
        except (TypeError, ValueError):
            return default

    def _seconds_value(self, selector: str, default: float,
                       minimum: float) -> float:
        raw = self.query_one(selector, Input).value.strip()
        try:
            return max(float(raw), minimum)
        except (TypeError, ValueError):
            return default

    def action_cancel(self) -> None:
        self.dismiss(None)


# ---------------------------------------------------------------------------
# Main App
# ---------------------------------------------------------------------------

class GeneralFooter(Footer):
    """The general legend.

    Textual's stock Footer only shows bindings that win their key in the
    keyed `active_bindings` map, so already-claimed keys like `Tab` and the
    cursor arrows never appear. This subclass prepends them as first items
    (most concise possible: a bare key) and then renders the normal bound
    keys. Purely presentational — the extra entries are non-priority no-ops,
    so real key handling is unchanged.
    """

    NAV: "list[tuple[str, str, str]]" = [
        ("tab", "Tab", "window"),
        # cursor keys grouped as one item (keeps the legend compact): the
        # key_display shows all four glyphs, the description labels the nav.
        ("nav", "↑ ↓ ← →", "nav"),
    ]

    def compose(self) -> ComposeResult:
        if not self._bindings_ready:
            return
        nav = [(k, d, desc, "noop") for k, d, desc in self.NAV]
        items: "list[tuple[str, str, str, str, bool, str]]" = []
        for _key, binding, enabled, tooltip in self.screen.active_bindings.values():
            if binding.show and binding.action != "command_palette":
                items.append((binding.key, self.app.get_key_display(binding),
                              binding.description, binding.action,
                              enabled, tooltip or ""))
        try:
            pk = self.app.COMMAND_PALETTE_BINDING
            _node, binding, enabled, tooltip = self.screen.active_bindings[pk]
            palette = (binding.key, self.app.get_key_display(binding),
                       binding.description, binding.action, enabled,
                       binding.tooltip or binding.description)
        except KeyError:
            palette = None
        self.styles.grid_size_columns = len(nav) + len(items) + (1 if palette else 0)
        keys: "list[FooterKey]" = []
        for key, disp, description, action in nav:
            keys.append(FooterKey(key, disp, description, action))
        for key, disp, description, action, enabled, tooltip in items:
            keys.append(FooterKey(key, disp, description, action,
                                  disabled=not enabled, tooltip=tooltip))
        if palette:
            key, disp, description, action, enabled, tooltip = palette
            keys.append(FooterKey(key, disp, description, action,
                                  classes="-command-palette", disabled=not enabled,
                                  tooltip=tooltip))
        # Keyboard-only footer keys jam keys and descriptions together when
        # compacted; the non-compact style adds the spacing between a key and
        # its label so the legend is readable.
        for key in keys:
            key.compact = False
        for key in keys:
            yield key

class EndpointTable(DataTable):
    """Endpoints table where Enter opens the edit popup for the selected row.

    Plain `DataTable` consumes Enter for cursor selection and never bubbles it
    to the app, so Enter is bound here with priority instead. This also keeps
    the tag-along models/access tables from triggering edit unexpectedly.
    """

    BINDINGS = DataTable.BINDINGS + [
        # Enter-to-edit is intentionally kept off the legend — it's intuitive.
        # All windows therefore share an identical legend.
        Binding("enter", "edit_endpoint", "Edit selected", priority=True, show=False),
    ]

    def action_edit_endpoint(self) -> None:
        self.app.action_edit()

class LlmodemApp(App):
    TITLE = f"llmodem v{__version__}"
    CSS = """
    Screen { background: #171717; }
    #root { height: 1fr; }
    #body { height: 1fr; }
    #left { width: 50%; }
    #right { width: 50%; border-left: solid #2a2a2a; }
    #endpoints { height: 55%; border: round #3a3a3a; }
    #models { height: 45%; border: round #3a3a3a; }
    #access { height: 100%; border: round #3a3a3a; }
    DataTable { height: 1fr; }
    Label.section-title { background: #222; color: #9aa; padding: 0 1; text-style: bold; }
    #log-panel { height: 42%; min-height: 9; border: round #3a3a3a; margin-top: 1; }
    #log-widget { height: 1fr; }
    .log-bar { height: 1; }
    .log-hint { color: $text-muted; padding: 0 1; }
    #log-panel.collapsed { display: none; }
    /* One shared size for every pop-up window so they all match: 80% of the
       screen, centred both horizontally and vertically. */
    ModalScreen { align: center middle; }
    .modal {
        width: 80%;
        height: 80%;
        padding: 1 2;
        border: round $accent;
        background: $surface;
    }
    .chat-model-row { height: 3; align-vertical: middle; }
    .chat-model-label { content-align: left middle; margin-right: 1; }
    .chat-modal #chat-model { max-width: 60; }
    .help-body { color: $text; }
    #help-body { height: 1fr; }
    #endpoint-form-body { height: 1fr; }
    .help-note { color: $text-muted; margin-top: 1; }
    #inspect-body { height: 1fr; }
    .inspect-label { margin-top: 1; color: #9aa; }
    .inspect-content { width: 100%; color: $text; }
    #settings-tabs { height: 1fr; }
    #stats-tabs { height: 1fr; }
    .stats-summary { margin-bottom: 1; }
    .stats-scroll { height: 1fr; }
    #chat-log { height: 1fr; border: round #3a3a3a; }
    .modal-title { text-style: bold; margin-bottom: 1; }
    .modal-btn { margin: 1 1 0 0; }
    .modal-foot { height: 1; margin-top: 1; color: $text-muted; }
    .preview { height: 1; color: $text-muted; }
    .spacer { width: 1fr; }
    """

    BINDINGS = [
        # Window navigation is Tab-only (the screen's native focus_next) and
        # arrows are owned by each window for in-window navigation — neither
        # needs an app-level binding here. The footer legend (GeneralFooter)
        # lists Tab and the cursor keys on its own.
        Binding("n", "add", "add endpoint"),
        Binding("e", "edit", "edit"),
        Binding("space", "toggle", "enable/disable"),
        Binding("x", "del", "delete"),
        Binding("m", "default_model", "set/clear default"),
        Binding("d", "toggle_model", "disable model"),
        Binding("p", "park", "park model"),
        Binding("t", "reset_tokens", "reset tokens"),
        Binding("g", "token_stats", "token stats"),
        Binding("s", "settings", "settings"),
        Binding("i", "inspect", "inspect"),
        Binding("c", "chat", "chat"),
        Binding("h", "help", "help"),
        Binding("r", "refresh", "check now"),
        Binding("+", "move_up", "move up"),
        Binding("-", "move_down", "move down"),
        Binding("l", "toggle_log", "log"),
        Binding("q", "quit", "quit TUI"),
    ]

    def __init__(self, registry: Optional[Registry] = None, *,
                 client: Optional[ControlClient] = None, **kw) -> None:
        super().__init__(**kw)
        # Production path: the TUI is a client of a separate daemon. Passing a
        # Registry keeps the historical in-process mode for tests/--embedded.
        if client is not None:
            self.backend = DaemonBackend(client)
        elif registry is not None:
            self.backend = LocalBackend(registry)
        else:
            raise ValueError("LlmodemApp requires a registry or a control client")
        self.reg = self.backend.reg
        self.stats = self.backend.stats
        self.proxy = self.backend.proxy
        self.checker = self.backend.checker
        self._daemon_log_seq = 0
        self._refresh_task = None
        self._log_expanded = True
        self._log_shown = 0
        self._log_entries: "deque[str]" = deque(maxlen=500)
        self._endpoints_cols = ["name", "address", "status", "lat", "models", "load", "tokens"]
        self._models_cols = ["model", "service", "ctx", "tokens", "state", "endpoints", "default"]
        self._access_cols = ["time", "source", "requested", "served"]
        self._table_cols: dict[str, list[str]] = {}
        # access-table row key -> AccessRecord, rebuilt on each refresh so `i`
        # can look up the exact record for the selected row.
        self._access_by_key: dict[str, AccessRecord] = {}

    def compose(self) -> ComposeResult:
        yield Header()
        yield Vertical(
            Horizontal(
                Vertical(
                    Label("ENDPOINTS", classes="section-title"),
                    ScrollableContainer(EndpointTable(id="endpoints-table", cursor_type="row",
                                                      zebra_stripes=True), id="endpoints"),
                    Label("MODELS", classes="section-title"),
                    ScrollableContainer(DataTable(id="models-table", cursor_type="row",
                                                  zebra_stripes=True), id="models"),
                    id="left",
                ),
                Vertical(
                    Label("STATS / ACCESS", classes="section-title"),
                    ScrollableContainer(DataTable(id="access-table", cursor_type="row",
                                                  zebra_stripes=True), id="access"),
                    id="right",
                ),
                id="body",
            ),
            Vertical(
                Horizontal(
                    Label("DEBUG LOG", classes="section-title", id="log-title"),
                    Static("", classes="spacer"),
                    Label("[b]l[/b] collapse", id="log-toggle-hint", classes="log-hint"),
                    classes="log-bar",
                ),
                Log(id="log-widget", highlight=True, max_lines=None, auto_scroll=False),
                id="log-panel",
            ),
            id="root",
        )
        yield GeneralFooter()

    # ---- lifecycle ----
    async def on_mount(self) -> None:
        install_tui_logging()
        # The ScrollableContainer wrappers are layout boxes, not windows.
        # Keep them out of the focus order so Tab advances directly to the
        # next real window in one press instead of landing on a wrapper first.
        for wid in ("endpoints", "models", "access"):
            self.query_one(f"#{wid}").can_focus = False
        self._setup_table("#endpoints-table", self._endpoints_cols)
        self._setup_table("#models-table", self._models_cols)
        self._setup_table("#access-table", self._access_cols)
        # Open on the ENDPOINTS window so startup selection is deterministic
        # (the first window the user expects to interact with).
        self.query_one("#endpoints-table", DataTable).focus()
        self._log_widget = self.query_one("#log-widget", Log)
        # The debug log is display-only: keep it out of the focus chain so Tab
        # / Shift+Tab cycle only through the three real windows (ENDPOINTS,
        # MODELS, STATS/ACCESS) and never land on the log at the bottom.
        self._log_widget.can_focus = False
        self._log_widget.clear()
        self._log_shown = 0
        self._log_entries.clear()
        self._refresh_task = self.set_interval(2.0, self._refresh_all)
        await self.backend.start()
        self._refresh_all()
        self._update_subtitle()

    async def on_unmount(self) -> None:
        if self._refresh_task:
            self._refresh_task.stop()
        # In daemon mode this is a no-op: quitting the TUI must not stop the
        # proxy. In embedded/local mode it stops the in-process listeners.
        await self.backend.stop()

    def _setup_table(self, selector: str, columns: list[str]) -> None:
        tbl = self.query_one(selector, DataTable)
        self._table_cols[selector] = list(columns)
        tbl.clear(columns=True)
        for c in columns:
            tbl.add_column(c.upper(), key=c)

    def _align_headers(self, tbl: DataTable, selector: str, widths: list[int]) -> None:
        """Right-align all column headings except the first to match the data.

        DataTable exposes no column justification, so the header label (a Text
        rendered verbatim) is left-padded up to the column's content width. The
        first column stays left-aligned, as does its heading.
        """
        base = self._table_cols.get(selector) or []
        cols = list(tbl.ordered_columns)
        for i in range(1, len(cols)):
            if i >= len(base):
                break
            heading = base[i].upper()
            w = widths[i] if i < len(widths) else cell_len(heading)
            pad = w - cell_len(heading)
            cols[i].label = Text(" " * max(pad, 0)) + Text(heading)

    def _target_widths(self, selector: str, rows: "list[list]") -> "list[int]":
        """Per-column right-justify targets, including the header width.

        Both data cells and the heading must pad to the *same* width so their
        right edges line up. That width is the larger of the widest data cell
        and the heading itself.
        """
        widths = _col_widths(rows)
        base = self._table_cols.get(selector) or []
        for i in range(1, len(widths)):
            if i < len(base):
                widths[i] = max(widths[i], cell_len(base[i].upper()))
        return widths

    # ---- refresh ----
    def _proxy_display_host(self) -> str:
        """The host address to advertise, not the bind address.

        Showing ``0.0.0.0`` (the external-access bind) is useless to anyone
        else, so when the proxy binds the catch-all we publish the host's real
        reachable IP instead.
        """
        bind = self.reg.proxy_host or ""
        if bind in ("0.0.0.0", ""):
            return get_host_ip()
        return bind

    def _update_subtitle(self) -> None:
        """Refresh the top-bar proxy address and default model."""
        self.sub_title = (
            f"proxy http://{self._proxy_display_host()}:{self.reg.proxy_port}/v1")

    def _refresh_all(self) -> None:
        # Pull a fresh snapshot first in daemon mode; local mode is a no-op.
        self.backend.refresh()
        self.reg = self.backend.reg
        self.stats = self.backend.stats
        self._update_subtitle()
        self._refresh_endpoints()
        self._refresh_models()
        self._refresh_access()
        self._refresh_logs()

    def _refresh_logs(self) -> None:
        log_w = getattr(self, "_log_widget", None)
        if not log_w:
            return
        new_entries, self._log_shown = _drain_log_since(self._log_shown)
        # In daemon mode, also collect the daemon's own log stream (proxy/checker
        # errors) so the debug panel has parity with the old single process.
        if getattr(self.backend, "is_remote", False):
            entries, last_seq = self.backend.daemon_logs_since(
                self._daemon_log_seq)
            self._daemon_log_seq = last_seq
            for e in entries:
                when = time.strftime("%Y-%m-%d %H:%M:%S",
                                     time.localtime(e.get("ts", time.time())))
                new_entries.append(
                    f"{when} {e.get('level', 'INFO')} "
                    f"{e.get('logger', 'daemon')}: {e.get('message', '')}"
                )
        if not new_entries:
            return

        scroll_x = log_w.scroll_target_x
        scroll_y = log_w.scroll_target_y
        self._log_entries.extend(new_entries)
        added_lines = sum(len(m.splitlines()) for m in new_entries)
        # Newer entries are rendered at the top. If the user has scrolled down
        # to read earlier messages, shift by the prepended lines so the lines
        # in view stay put; if at the top, stay at 0 to show the newest logs.
        target_y = (scroll_y + added_lines) if scroll_y > 0 else 0
        log_w.clear()
        log_w.write_lines(reversed(self._log_entries), scroll_end=False)

        def _pin() -> None:
            log_w.scroll_to(scroll_x, target_y, animate=False, immediate=True)

        _pin()
        log_w.call_after_refresh(_pin)

    def _cursor_key(self, tbl: DataTable) -> Optional[str]:
        try:
            ck = tbl.coordinate_to_cell_key(tbl.cursor_coordinate)
        except Exception:  # noqa: BLE001
            return None
        if ck is None or ck.row_key is None:
            return None
        # ck.row_key is an opaque RowKey object; the id we stored per-row lives
        # in its `.value` — str(row_key) would only give the object repr.
        value = getattr(ck.row_key, "value", None)
        return str(value) if value is not None else None

    def _refresh_endpoints(self) -> None:
        eps = self.reg.ordered()
        rows = []
        for ep in eps:
            if ep.auto_name and ep.name == suggest_name(ep.base_url):
                name_cell = Text("—", style="dim")
            else:
                name_cell = Text(f"{ep.name}", style="bold")
            tok_str = format_token_count(ep.tokens_generated)
            rows.append([
                name_cell,
                Text(suggest_name(ep.base_url)),
                self._status_text(ep),
                Text(f"{ep.latency_ms:.0f}ms" if ep.latency_ms is not None else "—",
                     style="dim"),
                Text(str(len(ep.models))),
                self._load_text(ep),
                Text(tok_str, style="dim" if tok_str == "0" else ""),
            ])
        widths = self._target_widths("#endpoints-table", rows)
        rows = _right_justify(rows, widths)
        self._sync_table(
            "#endpoints-table",
            self._endpoints_cols,
            [ep.id for ep in eps],
            rows,
            widths=widths,
        )

    def _status_text(self, ep: Endpoint) -> Text:
        if not ep.enabled:
            return Text("disabled", style="dim")
        if ep.online is None:
            return Text("checking…", style="yellow")
        if ep.online:
            return Text("UP", style="bold green")
        return Text("DOWN", style="bold red")

    def _model_state_text(self, model: str) -> Text:
        # Health (`online`) decides whether a listed model can be active.
        # A down endpoint keeps its last models; those rows stay, in gray.
        state = self.reg.model_window_state(model)
        if state in ("disabled", "offline"):
            return Text(state, style="dim")
        if state and state.startswith("parked"):
            return Text(state, style="bold yellow")
        if state == "active":
            return Text("active", style="green")
        return Text("—", style="dim")

    def _load_text(self, ep: Endpoint) -> Text:
        m = (ep.metrics.get("metrics") or {})
        parts = []
        ts = m.get("tokens_s")
        if ts is not None:
            parts.append(f"{ts:.0f}t/s")
        q = m.get("queue")
        if q is not None:
            parts.append(f"q{q:.0f}")
        r = m.get("running")
        if r is not None:
            parts.append(f"run{r:.0f}")
        gu = m.get("gpu_util")
        if gu is not None:
            parts.append(f"gpu{gu:.0f}%")
        return Text(" ".join(parts), style="cyan") if parts else Text("—", style="dim")

    def _refresh_models(self) -> None:
        all_models = self.reg.all_models()
        rows, ids = [], []
        for m in self.reg.ordered_models()[:300]:
            eps = all_models.get(m, [])
            sel = "★" if m == self.reg.default_model else ""
            service = _service_label(
                self.reg.model_capabilities(m, online_only=False))
            ctx = format_context_length(self.reg.model_context_length(m))
            tok_str = format_token_count(self.reg.model_tokens_generated(m))
            rows.append([Text(m), Text(service, style="cyan"),
                         Text(ctx, style="dim" if ctx == "—" else ""),
                         Text(tok_str, style="dim" if tok_str == "0" else ""),
                         self._model_state_text(m),
                         Text(",".join(eps), style="dim"),
                         Text(sel, style="bold yellow")])
            ids.append(m)
        widths = self._target_widths("#models-table", rows)
        rows = _right_justify(rows, widths)
        rendered: list[list[Text]] = []
        for m, cells in zip(ids, rows):
            if self.reg.model_window_state(m) in ("disabled", "offline"):
                # Same gray the ACCESS window uses for a finished request:
                # the row stays, and every cell is dimmer than an active model.
                # A down endpoint cannot leave its models looking active.
                cells = [Text(_cell_text(c).plain, style="dim") for c in cells]
            rendered.append(cells)
        self._sync_table(
            "#models-table",
            self._models_cols,
            ids,
            rendered,
            widths=widths,
        )

    def _access_visible(self) -> list[AccessRecord]:
        """Newest request first.

        An in-flight request is shown as soon as it starts, even before a
        model is known. A finished row that named no model is omitted.
        """
        visible = [
            rec for rec in self.stats.recent(200)
            if not rec.done or rec.requested_model or rec.served_model
        ]
        visible.reverse()
        return visible

    def _access_cells(self, rec: AccessRecord) -> list[Text]:
        # Live requests are bright white. The same row turns gray once the
        # request has been fulfilled, success or error.
        style = "bold bright_white" if not rec.done else "dim"
        return [Text(str(v), style=style) for v in rec.as_row()]

    def _table_row_keys(self, tbl: DataTable) -> list[str]:
        keys: list[str] = []
        for row in tbl.ordered_rows:
            value = getattr(row.key, "value", None)
            if value is not None:
                keys.append(str(value))
        return keys

    def _settle_datatable(self, tbl: DataTable) -> None:
        """Apply pending row measurements now, so the scroll limit is real.

        DataTable defers this to the next idle. Restoring a scroll offset
        before that clamps it to zero and the window snaps to the top.
        """
        if tbl._updated_cells:
            updated = tbl._updated_cells.copy()
            tbl._updated_cells.clear()
            tbl._update_column_widths(updated)
        if tbl._require_update_dimensions:
            tbl._require_update_dimensions = False
            new_rows = tbl._new_rows.copy()
            tbl._new_rows.clear()
            tbl._update_dimensions(new_rows)

    def _pin_table_scroll(self, tbl: DataTable, x: float, y: float) -> None:
        """Put the viewport back, including after the cursor's own scroll.

        Moving the cursor scrolls it into view on the next refresh. That
        callback is already queued; pinning again afterwards is what keeps
        the position the user chose.
        """
        def pin() -> None:
            tbl.scroll_to(x, y, animate=False, immediate=True)

        pin()
        tbl.call_after_refresh(pin)

    @staticmethod
    def _cell_equals(a: object, b: Text) -> bool:
        return (
            isinstance(a, Text)
            and a.plain == b.plain
            and a.style == b.style
            and a.spans == b.spans
        )

    @staticmethod
    def _anchor_scroll_y(old_keys: list[str], new_keys: list[str], scroll_y: float) -> float:
        """Adjust ``scroll_y`` when rows are added/removed so visible rows stay put."""
        if scroll_y <= 0 or not old_keys or not new_keys:
            return scroll_y
        if set(old_keys) == set(new_keys):
            return scroll_y
        anchor_idx = min(int(scroll_y), len(old_keys) - 1)
        new_pos = {k: i for i, k in enumerate(new_keys)}
        for offset in range(len(old_keys)):
            for cand_idx in (anchor_idx + offset, anchor_idx - offset):
                if 0 <= cand_idx < len(old_keys):
                    cand = old_keys[cand_idx]
                    if cand in new_pos:
                        return max(0.0, scroll_y + (new_pos[cand] - cand_idx))
        return scroll_y

    def _sync_table(
        self,
        selector: str,
        columns: list[str],
        keys: list[str],
        rows: list[list[Text]],
        *,
        widths: Optional[list[int]] = None,
    ) -> None:
        """Update a DataTable without jumping its scroll offset or cursor."""
        tbl = self.query_one(selector, DataTable)
        old_keys = self._table_row_keys(tbl)
        scroll_x = tbl.scroll_target_x
        scroll_y = tbl.scroll_target_y

        if keys == old_keys:
            if not keys:
                return
            changed = False
            for key, cells in zip(keys, rows):
                for col, cell in zip(columns, cells):
                    try:
                        prev = tbl.get_cell(key, col)
                    except Exception:  # noqa: BLE001
                        prev = None
                    if not self._cell_equals(prev, cell):
                        tbl.update_cell(key, col, cell, update_width=True)
                        changed = True
            if changed:
                if widths is not None:
                    self._align_headers(tbl, selector, widths)
                self._settle_datatable(tbl)
                if scroll_x > 0 or scroll_y > 0:
                    self._pin_table_scroll(tbl, scroll_x, scroll_y)
            return

        sel_key = self._cursor_key(tbl)
        old_row = tbl.cursor_coordinate.row
        old_col = tbl.cursor_coordinate.column
        target_y = self._anchor_scroll_y(old_keys, keys, scroll_y)

        tbl.clear()
        for key, cells in zip(keys, rows):
            tbl.add_row(*cells, key=key)
        if widths is not None:
            self._align_headers(tbl, selector, widths)
        if keys:
            new_pos = {k: i for i, k in enumerate(keys)}
            target_row = (
                new_pos[sel_key]
                if sel_key and sel_key in new_pos
                else min(old_row, len(keys) - 1)
            )
            target_col = min(old_col, max(len(columns) - 1, 0))
            try:
                tbl.move_cursor(row=target_row, column=target_col, scroll=False)
            except Exception:  # noqa: BLE001
                pass
        self._settle_datatable(tbl)
        self._pin_table_scroll(tbl, scroll_x, target_y)

    def _refresh_access(self) -> None:
        visible = self._access_visible()
        self._access_by_key = {rec.id: rec for rec in visible}
        self._sync_table(
            "#access-table",
            self._access_cols,
            [rec.id for rec in visible],
            [self._access_cells(rec) for rec in visible],
        )

    # ---- actions ----
    def _selected(self) -> Optional[Endpoint]:
        tbl = self.query_one("#endpoints-table", DataTable)
        key = self._cursor_key(tbl)
        if not key:
            return None
        return self.reg.get(key)

    def action_add(self) -> None:
        def done(res: Optional[dict]) -> None:
            if not res:
                return
            created = self.backend.add_endpoint(
                name=res["name"], url=res["url"], api_key=res["api_key"],
                park_token=res.get("park_token", ""),
                scrape_metrics=res["scrape_metrics"],
                service=res.get("service", "auto"),
                auto_name=res.get("auto_name"))
            self._refresh_all()
            if isinstance(created, list):
                self.notify(f"added {len(created)} endpoints")
            else:
                label = (created.name if created else res["name"])
                self.notify(f"added {label}")
        self.push_screen(AddEditModal(self.reg, "add"), done)

    def action_edit(self) -> None:
        ep = self._selected()
        if not ep:
            self.notify("select an endpoint first", severity="warning")
            return
        def done(res: Optional[dict]) -> None:
            if not res:
                return
            self.backend.update_endpoint(
                ep.id, name=res["name"], url=res["url"],
                api_key=res["api_key"],
                park_token=res.get("park_token", ""),
                scrape_metrics=res["scrape_metrics"],
                service=res.get("service", ep.service),
                auto_name=res.get("auto_name"))
            self._refresh_all()
        self.push_screen(AddEditModal(self.reg, "edit", ep), done)

    def action_del(self) -> None:
        ep = self._selected()
        if not ep:
            self.notify("select an endpoint first", severity="warning")
            return
        def done(ok: Optional[bool]) -> None:
            if ok:
                self.backend.delete_endpoint(ep.id)
                self._refresh_all()
                self.notify(f"removed {ep.name}")
        self.push_screen(ConfirmModal(f"Delete endpoint '{ep.name}'?\n"
                                      f"[dim]{ep.base_url}[/dim]"), done)

    def action_default_model(self) -> None:
        """Set or clear the default from the highlighted MODELS row.

        Same window gate as `d` and `p`: `m` does nothing unless the MODELS
        window is focused. On the starred model it clears the default so no
        model is the default. On any other highlighted model it sets that
        model as the default. Nothing happens when no model is highlighted.
        """
        if not self._models_focused():
            return
        m = self._cursor_key(self.query_one("#models-table", DataTable))
        if not m:
            self.notify("select a model first", severity="warning")
            return
        if m == self.reg.default_model:
            self.backend.set_default_model(None)
            self._update_subtitle()
            self._refresh_all()
            self.notify("default model cleared")
            return
        self.backend.set_default_model(m)
        self._update_subtitle()
        self._refresh_all()
        self.notify(f"default model set to {m}")

    def action_park(self) -> None:
        """Park the highlighted model by shedding its TensorFold ranks.

        Only the MODELS window, the same early-return gate model moves use:
        elsewhere ``p`` is ignored. The model stays in the list.
        """
        if not self._models_focused():
            return
        model = self._cursor_key(self.query_one("#models-table", DataTable))
        if not model:
            self.notify("select a model first", severity="warning")
            return

        async def _park() -> None:
            try:
                await asyncio.to_thread(self.backend.park_model, model)
            except Exception as e:  # noqa: BLE001
                log.exception("park failed for %s", model)
                await asyncio.to_thread(self.backend.refresh)
                self._refresh_all()
                self.notify(f"park failed: {e}", severity="error")
                return
            self._refresh_all()
            self.notify(f"parked {model}")

        for ep in self.reg.find_endpoints_with_model(model):
            if ep.online is True:
                ep.park_state = "parking"
        self._refresh_all()
        self.notify(f"parking {model}")
        self.run_worker(_park(), group="park", exclusive=True)

    def action_toggle_model(self) -> None:
        """Enable or disable the highlighted model. MODELS window only.

        The model stays in the list and in config. The same key turns it
        back on. Elsewhere `d` is an ordinary keystroke.
        """
        if not self._models_focused():
            return
        m = self._cursor_key(self.query_one("#models-table", DataTable))
        if not m:
            self.notify("select a model first", severity="warning")
            return
        enabled = self.reg.model_disabled(m)
        self.backend.set_model_enabled(m, enabled)
        self._refresh_all()
        self.notify(f"{m} {'enabled' if enabled else 'disabled'}")

    def action_reset_tokens(self) -> None:
        """Reset the persisted token counter for the highlighted endpoint or model."""
        if self._endpoints_focused():
            ep = self._selected()
            if not ep:
                self.notify("select an endpoint first", severity="warning")
                return

            def done_ep(ok: Optional[bool]) -> None:
                if ok:
                    self.backend.reset_endpoint_tokens(ep.id)
                    self._refresh_all()
                    self.notify(f"reset tokens for {ep.name}")

            self.push_screen(
                ConfirmModal(
                    f"Reset generated token counter for endpoint '{ep.name}'?\n"
                    f"[dim]Current: {ep.tokens_generated:,} "
                    f"({format_token_count(ep.tokens_generated)}) tokens[/dim]"
                ),
                done_ep,
            )
            return

        if self._models_focused():
            m = self._cursor_key(self.query_one("#models-table", DataTable))
            if not m:
                self.notify("select a model first", severity="warning")
                return
            cur = self.reg.model_tokens_generated(m)

            def done_m(ok: Optional[bool]) -> None:
                if ok:
                    self.backend.reset_model_tokens(m)
                    self._refresh_all()
                    self.notify(f"reset tokens for {m}")

            self.push_screen(
                ConfirmModal(
                    f"Reset generated token counter for model '{m}'?\n"
                    f"[dim]Current: {cur:,} ({format_token_count(cur)}) tokens[/dim]"
                ),
                done_m,
            )

    def action_token_stats(self) -> None:
        """Open the token generation statistics modal."""
        self.push_screen(TokenStatsModal(self.backend))

    def action_settings(self) -> None:
        def done(res: Optional[dict]) -> None:
            if not res:
                return
            self.backend.update_settings(res)
            self._refresh_all()
            if self.reg.proxy_token_required:
                tok = "token required"
            else:
                tok = "token not required (listener open)"
            if self.reg.body_cap_enabled:
                cap = f"body cap {self.reg.max_body_mb:g} MB"
            else:
                cap = "body cap off"
            self.notify(
                f"unavailable model: {self.reg.unavailable_model_policy}; "
                f"{tok}; {cap}")
        self.push_screen(SettingsModal(self.reg), done)

    def action_inspect(self) -> None:
        """Open the inspect modal for the selected ACCESS-window record."""
        tbl = self.query_one("#access-table", DataTable)
        try:
            focused = self.focused
        except Exception:  # noqa: BLE001
            focused = None
        # Only act when the ACCESS window is focused; elsewhere `i` is an
        # ordinary keystroke (typing in inputs).
        if focused is not tbl:
            return
        key = self._cursor_key(tbl)
        rec = self._access_by_key.get(key) if key else None
        if rec is None:
            self.notify("nothing to inspect on the selected row",
                        severity="warning")
            return
        # The state snapshot carries summaries; fetch the full prompt/reply on
        # demand (works for both the daemon and local backends).
        full = self.backend.access_detail(rec.id)
        if full is None:
            self.notify("access record is no longer available",
                        severity="warning")
            return
        self.push_screen(InspectModal(full))

    def action_toggle(self) -> None:
        ep = self._selected()
        if not ep:
            self.notify("select an endpoint first", severity="warning")
            return
        self.backend.set_endpoint_enabled(ep.id, not ep.enabled)
        self._refresh_all()

    def action_move_up(self) -> None:
        self._move(-1)

    def action_move_down(self) -> None:
        self._move(1)

    def _models_focused(self) -> bool:
        try:
            focused = self.focused
        except Exception:  # noqa: BLE001
            return False
        return focused is self.query_one("#models-table", DataTable)

    def _endpoints_focused(self) -> bool:
        try:
            focused = self.focused
        except Exception:  # noqa: BLE001
            return False
        return focused is self.query_one("#endpoints-table", DataTable)

    def _move(self, delta: int) -> None:
        # + / - moves whichever list has focus: the selected endpoint in the
        # ENDPOINTS window, or the selected model in the MODELS window. Gated on
        # a table having focus so + / - never steal keystrokes from inputs or
        # modals (where they are ordinary text).
        if self._models_focused():
            self._move_model(delta)
        elif self._endpoints_focused():
            self._move_endpoint(delta)

    def _move_endpoint(self, delta: int) -> None:
        ep = self._selected()
        if not ep:
            return
        self.backend.move_endpoint(ep.id, delta)
        self._refresh_all()

    def _move_model(self, delta: int) -> None:
        tbl = self.query_one("#models-table", DataTable)
        key = self._cursor_key(tbl)
        if not key:
            return
        self.backend.move_model(key, delta)
        self._refresh_all()

    def action_refresh(self) -> None:
        # r must *probe* now. In daemon mode this is an API call; in embedded
        # mode it runs the checker directly. Either way the TUI only asks the
        # backend, never the checker/proxy internals.
        async def _probe_now() -> None:
            try:
                await self.backend.check_now()
                self._refresh_all()
                self.notify("check cycle run")
            except Exception as e:  # noqa: BLE001
                log.exception("manual check failed")
                self.notify(f"check failed: {e}", severity="error")

        self.run_worker(_probe_now(), group="refresh", exclusive=True)
        self._refresh_all()

    def action_toggle_log(self) -> None:
        try:
            panel = self.query_one("#log-panel")
        except Exception:  # noqa: BLE001
            return
        self._log_expanded = not self._log_expanded
        panel.set_class(not self._log_expanded, "collapsed")

    def action_chat(self) -> None:
        # Pre-select the model the user currently has highlighted in the MODELS
        # window (the chat modal's "currently selected model"), so `c` opens a
        # chat on that model instead of the global default. Falls back to the
        # default inside ChatModal when nothing is selected.
        sel = self._cursor_key(self.query_one("#models-table", DataTable))
        self.push_screen(ChatModal(self.reg, model=sel))

    def action_help(self) -> None:
        self.push_screen(HelpModal(
            remote=getattr(self.backend, "is_remote", False)))

    def action_noop(self) -> None:
        """No-op sink for legend-only bindings (never reached in practice)."""

    async def action_quit(self) -> None:  # noqa: D102
        is_remote = bool(getattr(self.backend, "is_remote", False))

        def _done(choice: Optional[str]) -> None:
            if choice == "tui":
                self.exit()
            elif choice == "all":
                async def _stop_both() -> None:
                    try:
                        await asyncio.to_thread(self.backend.shutdown_daemon)
                    except Exception as e:  # noqa: BLE001
                        log.exception("daemon shutdown failed")
                        self.notify(f"daemon stop failed: {e}", severity="error")
                        return
                    self.exit()

                self.run_worker(_stop_both(), group="quit", exclusive=True)

        # Be explicit about what `q` closes: in the production daemon-backed
        # mode `y` only detaches this terminal UI (the proxy/checker/web UI
        # stay running), while `,` stops both the TUI and the daemon.
        if is_remote:
            message = (
                "Close the llmodem terminal UI?\n\n"
                "[dim]The llmodem daemon keeps running: proxy, checker, "
                "and web UI stay available.[/dim]\n\n"
                "Press [b]y[/b] to close only the TUI, or [b],[/b] (comma) "
                "to shut down both the TUI and the daemon (same as `llmodem stop`)."
            )
        else:
            message = (
                "Quit llmodem?\n\n"
                "[dim]Embedded mode: the in-process proxy and checker stop "
                "as well.[/dim]"
            )

        # Quit confirmation is keyboard-only and defaults to *No* (Enter = no),
        # so a stray q won't tear the app down; confirm with y (or `,` for both).
        self.push_screen(
            QuitModal(message, allow_daemon_stop=is_remote), _done)


def main() -> None:
    # Route captured log records to the in-TUI debug panel rather than to
    # stderr, so they don't overlay the top of the terminal screen.
    install_tui_logging()
    from .endpoints import Registry
    reg = Registry()
    LlmodemApp(reg).run()


if __name__ == "__main__":
    main()
