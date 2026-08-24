"""llmodem Textual TUI — foreground control surface.

Binds the Registry, Checker, Proxy and Stats together. Provides menus to
add/remove/rename endpoints, reorder, pick a default model, plus live status
and a stats/access panel.
"""

from __future__ import annotations

import logging
import threading
from collections import deque
from typing import Optional

import httpx
from rich.cells import cell_len

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, ScrollableContainer, Container
from textual.widgets import (Header, Footer, DataTable, Static, Input, Select,
                             Label, OptionList, Log, TabbedContent, TabPane,
                             RadioSet, RadioButton)
from textual.screen import ModalScreen
from rich.text import Text

# `Option` is a valid public content item for `OptionList`, but in some
# Textual versions it is not re-exported from `textual.widgets` — import it
# from the internal module as a fallback. Do NOT pass `(prompt, value)` tuples
# to OptionList here: current Textual treats the whole tuple as the prompt.
try:  # pragma: no cover - import-path fallback
    from textual.widgets import Option
except ImportError:  # pragma: no cover - version-dependent
    from textual.widgets._option_list import Option

from .endpoints import Registry, Endpoint, normalize_url
from .stats import Stats
from .checker import Checker
from .proxy import Proxy

log = logging.getLogger("llmodem.tui")

# ---------------------------------------------------------------------------
# Log capture for the in-TUI debug panel
# ---------------------------------------------------------------------------
# Bounded buffer + a logging.Handler that redirects captured log records into
# the collapsible bottom window instead of (only) printing them to the
# terminal, which would otherwise overlay the TUI's top of screen.
_LOG_BUFFER_MAX = 500
_log_buffer: "deque[str]" = deque(maxlen=_LOG_BUFFER_MAX)
_log_lock = threading.Lock()


class TuiLogHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
        except Exception:  # noqa: BLE001
            return
        with _log_lock:
            _log_buffer.append(msg)


def _drain_log_buffer() -> "list[str]":
    with _log_lock:
        return list(_log_buffer)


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

    def compose(self) -> ComposeResult:
        title = "Add endpoint" if self.mode == "add" else f"Edit: {self.ep.name}"
        url = self.ep.base_url if self.ep else ""
        name = self.ep.name if self.ep else ""
        key = self.ep.api_key if self.ep else ""
        yield Container(
            Label(title, classes="modal-title"),
            Label("URL (e.g. 10.10.1.11:8000 — /v1 added automatically)"),
            Input(url, placeholder="host:port or url", id="f-url"),
            Static("", id="f-preview", classes="preview"),
            Label("Name (optional; defaults to host)"),
            Input(name, placeholder="endpoint name", id="f-name"),
            Label("API key (optional)"),
            Input(key, password=True, id="f-key"),
            Select(
                [("scrape /metrics on", True), ("scrape /metrics off", False)],
                value=bool(self.ep.extra.get("scrape_metrics", True)) if self.ep else True,
                id="f-metrics", prompt="Prometheus /metrics",
            ),
            Horizontal(
                Static("", classes="spacer"),
                Static("[b]Enter[/b] save    [dim]Esc[/dim] cancel", id="f-hint"),
                classes="modal-foot",
            ),
            classes="modal",
        )

    def on_mount(self) -> None:
        self.query_one("#f-url", Input).focus()
        self.query_one("#f-url", Input).cursor_position = len(self.query_one("#f-url", Input).value)

    def on_input_changed(self, ev: Input.Changed) -> None:
        if ev.input.id == "f-url":
            self._preview()

    def _preview(self) -> None:
        inp = self.query_one("#f-url", Input).value
        preview = self.query_one("#f-preview", Static)
        name_inp = self.query_one("#f-name", Input)
        try:
            norm = normalize_url(inp)
            preview.update(f"[dim]{norm}[/dim]")
            if self.mode == "add" and not name_inp.value and "//" in norm:
                host = norm.split("//")[1].split(":")[0]
                name_inp.value = host
        except ValueError as e:
            preview.update(f"[red]{e}[/red]")

    def on_input_submitted(self, ev: Input.Submitted) -> None:
        if ev.input.id in ("f-url", "f-name", "f-key"):
            self._try_save()

    def _try_save(self, *_):
        try:
            url = normalize_url(self.query_one("#f-url", Input).value)
        except ValueError as e:
            self.query_one("#f-preview", Static).update(f"[red]{e}[/red]")
            return
        name = self.query_one("#f-name", Input).value.strip()
        key = self.query_one("#f-key", Input).value
        scrape = self.query_one("#f-metrics", Select).value
        self._submitted = True
        self.dismiss({"url": url, "name": name or url.split("//")[1].split(":")[0],
                      "api_key": key, "scrape_metrics": bool(scrape)})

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


class ModelSelectModal(ModalScreen[Optional[str]]):
    """Pick the default model from the union of available models."""
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, registry: Registry, **kw) -> None:
        super().__init__(**kw)
        self.reg = registry

    def compose(self) -> ComposeResult:
        options = []
        for m, eps in sorted(self.reg.all_models().items()):
            options.append(Option(f"{m}  [dim]({', '.join(eps)})[/dim]", id=m))
        yield Container(
            Label("Select default model (or type one)"),
            Input(placeholder="type a model id to override / filter the list", id="f-model"),
            OptionList(*options, id="f-models"),
            Static("[b]Enter[/b] select    [dim]Esc[/dim] cancel", classes="modal-foot"),
            classes="modal select-modal",
        )

    def on_mount(self) -> None:
        ol = self.query_one("#f-models", OptionList)
        if ol.option_count:
            ol.highlighted = 0
        # Default selection is navigation via the arrow keys, so focus the
        # option list (not the input). Typing a name still works to override.
        self.set_focus(ol)

    def on_input_submitted(self, ev: Input.Submitted) -> None:
        v = ev.input.value.strip()
        if v:
            self.dismiss(v)

    def on_option_list_option_selected(self, ev) -> None:  # noqa: ANN001
        self.dismiss(ev.option_id)

    def action_cancel(self) -> None:
        self.dismiss(None)


class ChatModal(ModalScreen):
    """Small in-app chat window to talk to an LLM through the proxy.

    Sends a keep-context conversation to the router's OpenAI-compatible
    `/v1/chat/completions` endpoint on the loopback listener, so traffic flows
    through the real routing/fallback/statistics path (it shows up in the
    access table). For "quick chit chat" only — no model picker, uses the
    configured default model.
    """

    BINDINGS = [Binding("escape", "close", "Close")]

    def __init__(self, registry: Registry, **kw) -> None:
        super().__init__(**kw)
        self.reg = registry
        self.history: list[tuple[str, str]] = []  # (role, content)

    def compose(self) -> ComposeResult:
        default_model = self.reg.default_model or "(default)"
        yield Container(
            Label(f"CHAT — via proxy, model: {default_model}", classes="modal-title"),
            Log(id="chat-log", highlight=True, max_lines=300, auto_scroll=True),
            Input(placeholder="message… (Enter to send)", id="chat-input"),
            Static("[b]Enter[/b] send    [dim]Esc[/dim] close", classes="modal-foot"),
            classes="modal chat-modal",
        )

    def on_mount(self) -> None:
        self.query_one("#chat-input", Input).focus()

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
        url = f"http://127.0.0.1:{self.reg.proxy_port}/v1/chat/completions"
        payload: dict = {
            "messages": [{"role": role, "content": content}
                         for role, content in self.history],
            "stream": False,
        }
        if self.reg.default_model:
            payload["model"] = self.reg.default_model
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(120.0)) as client:
                r = await client.post(url, json=payload)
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


_OFFLINE_BTN = {
    "error": "off-error",
    "message": "off-message",
    "fallback": "off-fallback",
}
_OFFLINE_FROM_BTN = {v: k for k, v in _OFFLINE_BTN.items()}
_UNKNOWN_BTN = {
    "fallback": "unk-fallback",
    "fallback_notice": "unk-notice",
    "error": "unk-error",
}
_UNKNOWN_FROM_BTN = {v: k for k, v in _UNKNOWN_BTN.items()}


class SettingsModal(ModalScreen[Optional[dict]]):
    """App settings. Tabbed; only General is populated for now.

    Enter saves, Esc cancels. Radio sets are the exclusive choices for the
    two routing policies (down endpoints / unknown model).
    """

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
        Binding("enter", "save", "Save", priority=True),
    ]

    def __init__(self, registry: Registry, **kw) -> None:
        super().__init__(**kw)
        self.reg = registry

    def compose(self) -> ComposeResult:
        off = self.reg.offline_policy
        unk = self.reg.unknown_model_policy
        with Container(classes="modal settings-modal"):
            yield Label("Settings", classes="modal-title")
            with TabbedContent(initial="general", id="settings-tabs"):
                with TabPane("General", id="general"):
                    yield Label("When every endpoint for the requested model is down")
                    yield RadioSet(
                        RadioButton(
                            "HTTP 503 error",
                            value=(off == "error"), id="off-error"),
                        RadioButton(
                            "Chat text: endpoints are down",
                            value=(off == "message"), id="off-message"),
                        RadioButton(
                            "Reroute to default model",
                            value=(off == "fallback"), id="off-fallback"),
                        id="offline-policy",
                    )
                    yield Label("When the requested model is unknown")
                    yield RadioSet(
                        RadioButton(
                            "Fall back to default model",
                            value=(unk == "fallback"), id="unk-fallback"),
                        RadioButton(
                            "Fall back, and insert a notice for the agent",
                            value=(unk == "fallback_notice"), id="unk-notice"),
                        RadioButton(
                            "HTTP 404 error",
                            value=(unk == "error"), id="unk-error"),
                        id="unknown-policy",
                    )
            yield Static("[b]Enter[/b] save    [dim]Esc[/dim] cancel",
                         classes="modal-foot")

    def on_mount(self) -> None:
        self.query_one("#offline-policy", RadioSet).focus()

    def _pressed(self, set_id: str, mapping: dict[str, str], current: str) -> str:
        btn = self.query_one(f"#{set_id}", RadioSet).pressed_button
        if btn is None or btn.id is None:
            return current
        return mapping.get(btn.id, current)

    def action_save(self) -> None:
        self.dismiss({
            "offline_policy": self._pressed(
                "offline-policy", _OFFLINE_FROM_BTN, self.reg.offline_policy),
            "unknown_model_policy": self._pressed(
                "unknown-policy", _UNKNOWN_FROM_BTN, self.reg.unknown_model_policy),
        })

    def action_cancel(self) -> None:
        self.dismiss(None)


# ---------------------------------------------------------------------------
# Main App
# ---------------------------------------------------------------------------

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
    TITLE = "llmodem — endpoint switch"
    CSS = """
    Screen { background: #171717; }
    #root { height: 1fr; }
    #body { height: 1fr; }
    #left { width: 62%; }
    #right { width: 38%; border-left: solid #2a2a2a; }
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
    .modal {
        width: 64;
        padding: 1 2;
        border: round $accent;
        background: $surface;
    }
    .select-modal { height: 20; }
    .chat-modal { width: 78; height: 28; }
    .settings-modal { width: 78; height: 26; }
    #settings-tabs { height: 1fr; }
    #chat-log { height: 1fr; border: round #3a3a3a; }
    .modal-title { text-style: bold; margin-bottom: 1; }
    .confirm { width: 52; }
    .modal-btn { margin: 1 1 0 0; }
    .modal-foot { height: 1; margin-top: 1; color: $text-muted; }
    .preview { height: 1; color: $text-muted; }
    .spacer { width: 1fr; }
    """

    BINDINGS = [
        # Cursor-key-only navigation, uniform across every window: ←/→ switch
        # window, ↑/↓ move the selection (handled natively by DataTable). These
        # are priority so they preempt DataTable's own horizontal scrolling —
        # consistency across windows matters more here. macOS Terminal doesn't
        # transmit Ctrl+arrows, and the game-style WASD keys were dropped.
        Binding("left", "focus_window_prev", "window ←", priority=True),
        Binding("right", "focus_window_next", "window →", priority=True),
        Binding("n", "add", "add endpoint"),
        Binding("e", "edit", "edit"),
        Binding("space", "toggle", "enable/disable"),
        Binding("x", "del", "delete"),
        Binding("m", "default_model", "default model"),
        Binding("s", "settings", "settings"),
        Binding("c", "chat", "chat"),
        Binding("r", "refresh", "check now"),
        Binding("l", "toggle_log", "log"),
        Binding("q", "quit", "quit"),
    ]

    def __init__(self, registry: Registry, **kw) -> None:
        super().__init__(**kw)
        self.reg = registry
        self.stats = Stats()
        self.proxy = Proxy(registry, self.stats, registry.proxy_host, registry.proxy_port)
        self.checker = Checker(registry)
        self._refresh_task = None
        self._log_expanded = True
        self._log_shown = 0
        self._endpoints_cols = ["name", "status", "lat", "models", "caps", "load"]
        self._models_cols = ["model", "endpoints", "caps", "sel"]
        self._access_cols = ["time", "ep", "requested", "served", "action", "st", "dur", "note"]
        self._table_cols: dict[str, list[str]] = {}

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
                Log(id="log-widget", highlight=True, max_lines=300, auto_scroll=True),
                id="log-panel",
            ),
            id="root",
        )
        yield Footer()

    # ---- lifecycle ----
    async def on_mount(self) -> None:
        self._setup_table("#endpoints-table", self._endpoints_cols)
        self._setup_table("#models-table", self._models_cols)
        self._setup_table("#access-table", self._access_cols)
        self._log_widget = self.query_one("#log-widget", Log)
        self._log_widget.clear()
        self._log_shown = 0
        self._refresh_task = self.set_interval(2.0, self._refresh_all)
        await self.proxy.start()
        await self.checker.start()
        self._refresh_all()
        self.sub_title = (f"proxy http://{self.reg.proxy_host}:{self.reg.proxy_port}/v1"
                          f"   default_model={self.reg.default_model or '-'}")

    async def on_unmount(self) -> None:
        if self._refresh_task:
            self._refresh_task.stop()
        await self.checker.stop()
        await self.proxy.stop()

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
    def _refresh_all(self) -> None:
        self._refresh_endpoints()
        self._refresh_models()
        self._refresh_access()
        self._refresh_logs()

    def _refresh_logs(self) -> None:
        if not getattr(self, "_log_widget", None):
            return
        buf = _drain_log_buffer()
        if self._log_shown > len(buf):
            self._log_shown = 0  # buffer was overwritten; restart at the tail
        for m in buf[self._log_shown:]:
            # Log.write() appends to the current line unless the entry ends in
            # a newline, which would concatenate all entries onto one line.
            # Terminate each entry so it lands on its own line.
            self._log_widget.write(m + "\n")
        self._log_shown = len(buf)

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
        tbl = self.query_one("#endpoints-table", DataTable)
        sel_key = self._cursor_key(tbl)
        tbl.clear()
        rows = []
        for ep in self.reg.ordered():
            rows.append([
                Text(f"{ep.name}", style="bold"),
                self._status_text(ep),
                Text(f"{ep.latency_ms:.0f}ms" if ep.latency_ms is not None else "—",
                     style="dim"),
                Text(str(len(ep.models))),
                Text(",".join(sorted(ep.capabilities.keys())) or "—", style="dim"),
                self._load_text(ep),
            ])
        widths = self._target_widths("#endpoints-table", rows)
        rows = _right_justify(rows, widths)
        for ep, cells in zip(self.reg.ordered(), rows):
            tbl.add_row(*cells, key=ep.id)
        self._align_headers(tbl, "#endpoints-table", widths)
        if sel_key:
            try:
                tbl.move_cursor(row=tbl.get_row_index(sel_key))
            except Exception:  # noqa: BLE001 - selected row may no longer exist
                pass

    def _status_text(self, ep: Endpoint) -> Text:
        if not ep.enabled:
            return Text("disabled", style="dim")
        if ep.online is None:
            return Text("checking…", style="yellow")
        if ep.online:
            if ep.metrics.get("ok"):
                return Text("UP", style="bold green")
            return Text("online", style="green")
        return Text("DOWN", style="bold red")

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
        tbl = self.query_one("#models-table", DataTable)
        sel_key = self._cursor_key(tbl)
        tbl.clear()
        all_models = self.reg.all_models()
        rows, ids = [], []
        for m, eps in sorted(all_models.items())[:300]:
            caps = ",".join(sorted(self._caps_for(m))) or "—"
            sel = "★" if m == self.reg.default_model else ""
            rows.append([Text(m), Text(",".join(eps), style="dim"),
                         Text(caps, style="dim"), Text(sel, style="bold yellow")])
            ids.append(m)
        widths = self._target_widths("#models-table", rows)
        rows = _right_justify(rows, widths)
        for m, cells in zip(ids, rows):
            tbl.add_row(*cells, key=m)
        self._align_headers(tbl, "#models-table", widths)
        # preserve the cursor across the refresh, else it would snap back to
        # the first model on every 2s update
        if sel_key:
            try:
                tbl.move_cursor(row=tbl.get_row_index(sel_key))
            except Exception:  # noqa: BLE001 - selected row may no longer exist
                pass

    def _caps_for(self, model: str) -> list[str]:
        caps: set[str] = set()
        for ep in self.reg.enabled_ordered():
            for c, models in ep.capabilities.items():
                if model in models:
                    caps.add(c)
        return sorted(caps)

    def _refresh_access(self) -> None:
        tbl = self.query_one("#access-table", DataTable)
        tbl.clear()
        for rec in reversed(self.stats.recent(200)):
            # A request that has been answered (completed back to the client)
            # is de-emphasised; anything unresolved or errored stays at full
            # brightness so it stands out.
            style = "dim" if rec.status == 200 else "bold"
            tbl.add_row(*(Text(str(v), style=style) for v in rec.as_row()))

    # ---- actions ----
    def _window_widgets(self) -> "list[object]":
        wins = []
        for wid in ("endpoints-table", "models-table", "access-table", "log-widget"):
            try:
                wins.append(self.query_one(f"#{wid}"))
            except Exception:  # noqa: BLE001
                pass
        return wins

    def _current_window(self, wins: "list[object]") -> int:
        """Index of the currently focused window, or -1 if none / outside a window."""
        cur = self.focused
        if cur is None:
            return -1
        for i, w in enumerate(wins):
            if w is cur:
                return i
        # focus may have landed on a wrapper of one of our windows
        node = cur
        for _ in range(20):
            for i, w in enumerate(wins):
                if node is w:
                    return i
            node = getattr(node, "parent", None)
            if node is None:
                break
        return -1

    def _focus_window(self, delta: int) -> None:
        """Cycle focus among the real windows (endpoints/models/access/log)."""
        wins = self._window_widgets()
        if not wins:
            return
        idx = self._current_window(wins)
        if idx == -1:
            idx = 0
        wins[(idx + delta) % len(wins)].focus()

    def action_focus_window_prev(self) -> None:
        self._focus_window(-1)

    def action_focus_window_next(self) -> None:
        self._focus_window(1)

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
            ep = self.reg.add(res["name"], res["url"], res["api_key"])
            ep.extra["scrape_metrics"] = res["scrape_metrics"]
            self.reg.save()
            self.checker.on_endpoints_changed()
            self._refresh_all()
            self.notify(f"added {ep.name}")
        self.push_screen(AddEditModal(self.reg, "add"), done)

    def action_edit(self) -> None:
        ep = self._selected()
        if not ep:
            self.notify("select an endpoint first", severity="warning")
            return
        def done(res: Optional[dict]) -> None:
            if not res:
                return
            self.reg.rename(ep.id, res["name"])
            ep.base_url = res["url"]
            ep.api_key = res["api_key"]
            ep.extra["scrape_metrics"] = res["scrape_metrics"]
            self.reg.save()
            self.checker.on_endpoints_changed()
            self._refresh_all()
        self.push_screen(AddEditModal(self.reg, "edit", ep), done)

    def action_del(self) -> None:
        ep = self._selected()
        if not ep:
            self.notify("select an endpoint first", severity="warning")
            return
        def done(ok: Optional[bool]) -> None:
            if ok:
                self.reg.remove(ep.id)
                self.checker.on_endpoints_changed()
                self._refresh_all()
                self.notify(f"removed {ep.name}")
        self.push_screen(ConfirmModal(f"Delete endpoint '{ep.name}'?\n"
                                      f"[dim]{ep.base_url}[/dim]"), done)

    def action_default_model(self) -> None:
        def done(m: Optional[str]) -> None:
            if m:
                self.reg.default_model = m
                self.reg.save()
                self.sub_title = (f"proxy http://{self.reg.proxy_host}:{self.reg.proxy_port}/v1"
                                  f"   default_model={m}")
                self._refresh_all()
        self.push_screen(ModelSelectModal(self.reg), done)

    def action_settings(self) -> None:
        def done(res: Optional[dict]) -> None:
            if not res:
                return
            self.reg.offline_policy = res["offline_policy"]
            self.reg.unknown_model_policy = res["unknown_model_policy"]
            self.reg.save()
            self.notify(
                f"offline={self.reg.offline_policy}  "
                f"unknown={self.reg.unknown_model_policy}")
        self.push_screen(SettingsModal(self.reg), done)

    def action_toggle(self) -> None:
        ep = self._selected()
        if not ep:
            self.notify("select an endpoint first", severity="warning")
            return
        self.reg.set_enabled(ep.id, not ep.enabled)
        self.checker.on_endpoints_changed()
        self._refresh_all()

    def action_move_up(self) -> None:
        self._move(-1)

    def action_move_down(self) -> None:
        self._move(1)

    def _move(self, delta: int) -> None:
        ep = self._selected()
        if not ep:
            return
        self.reg.move(ep.id, delta)
        self._refresh_endpoints()

    def action_refresh(self) -> None:
        self.checker.on_endpoints_changed()
        self._refresh_all()
        self.notify("check cycle triggered")

    def action_toggle_log(self) -> None:
        try:
            panel = self.query_one("#log-panel")
        except Exception:  # noqa: BLE001
            return
        self._log_expanded = not self._log_expanded
        panel.set_class(not self._log_expanded, "collapsed")

    def action_chat(self) -> None:
        self.push_screen(ChatModal(self.reg))

    async def action_quit(self) -> None:  # noqa: D102
        def _done(ok: Optional[bool]) -> None:
            if ok:
                self.exit()

        # Quit confirmation is keyboard-only and defaults to *No* (Enter = no),
        # so a stray q won't tear the app down; confirm with y.
        self.push_screen(ConfirmModal("Quit llmodem?"), _done)


def main() -> None:
    # Route captured log records to the in-TUI debug panel rather than to
    # stderr, so they don't overlay the top of the terminal screen.
    handler = TuiLogHandler()
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.setLevel(logging.INFO)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    from .endpoints import Registry
    reg = Registry()
    LlmodemApp(reg).run()


if __name__ == "__main__":
    main()
