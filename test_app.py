"""Headless TUI smoke test using Textual's Pilot harness.

Verifies the app composes, the endpoint table populates from a temp registry,
and the add-endpoint modal opens with working URL autocomplete preview.
Run: .venv/bin/python test_app.py
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

tmp = Path(__file__).resolve().parent / ".test-config.json"
if tmp.exists():
    tmp.unlink()

from llmodem.endpoints import Registry  # noqa: E402
from llmodem.stats import Stats  # noqa: E402
from llmodem.checker import Checker  # noqa: E402
from llmodem.proxy import Proxy  # noqa: E402

# We reuse the real LlmodemApp but need a temp registry + proxy port.
# Build the app object manually (bypass __init__ config path) by constructing
# the registry first with a temp path and low proxy port.
from llmodem import app as appmod
from llmodem.app import LlmodemApp, AddEditModal, ModelSelectModal, ConfirmModal, ChatModal
from rich.text import Text as _T

reg = Registry(path=tmp)
reg.fallback_policy = "highest"
reg.proxy_host = "127.0.0.1"
reg.proxy_port = 18001
e_gold = reg.add("gold", "http://127.0.0.1:10001/v1")
reg.add("spark", "http://127.0.0.1:10002/v1")
reg.default_model = "model-alpha"
for ep in reg.ordered():
    ep.models = ["model-alpha", "model-beta"]


class TestApp(LlmodemApp):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)


async def main():
    # unit check: non-first columns are right-justified, first column untouched
    from llmodem.app import _right_justify
    from rich.text import Text as _TXur
    _rr = _right_justify([
        [_TXur("first"), _TXur("x"),   _TXur("ppp")],
        [_TXur("last"),  _TXur("yyyy"), _TXur("q")],
    ])
    assert _rr[0][1].plain == "   x", _rr[0][1].plain
    assert _rr[1][2].plain == "  q", _rr[1][2].plain
    assert _rr[0][0].plain == "first", _rr[0][0].plain
    print("PASS _right_justify pads all but first column")

    test_app = TestApp(reg)
    async with test_app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        await pilot.pause(0.2)
        # endpoints table should list the two seeded endpoints
        et = test_app.query_one("#endpoints-table")
        assert et.row_count == 2, f"row_count={et.row_count}"
        print("PASS endpoints table has", et.row_count, "rows")

        # static label (placeholder) — verify sub_title mentions proxy
        assert "18001" in test_app.sub_title, test_app.sub_title
        print("PASS subtitle has proxy:", test_app.sub_title)

        # open Add modal
        await pilot.press("n")
        await pilot.pause(0.2)
        modal = test_app.screen
        assert isinstance(modal, AddEditModal), f"screen is {type(modal)}"
        print("PASS add modal opened:", type(test_app.screen).__name__)

        url_in = modal.query_one("#f-url")
        preview = modal.query_one("#f-preview")
        # type a bare host:port and check autocomplete preview updates
        url_in.value = "10.20.30.40:7777"  # setting value fires Input.Changed
        await pilot.pause(0.2)
        text = preview.render()
        pln = text.plain if isinstance(text, _T) else str(text)
        assert "10.20.30.40:7777/v1" in pln, pln

        # submit the form
        url_in.value = "10.20.30.40:7777"
        name = modal.query_one("#f-name")
        name.value = "temp-new"
        await pilot.press("enter")
        await pilot.pause(0.3)
        et = test_app.query_one("#endpoints-table")
        print("PASS after submit row_count:", et.row_count)
        assert et.row_count == 3
        names = [ep.name for ep in reg.ordered()]
        assert "temp-new" in names, names
        print("PASS endpoint added to registry:", names)

        # ---- endpoint selection + edit modal (regression: row_key.value) ----
        et.focus()
        await pilot.pause(0.1)
        sel = test_app._selected()
        assert sel is not None, "_selected() returned None after focus"
        print("PASS _selected() resolves:", sel.name)
        await pilot.press("e")
        await pilot.pause(0.2)
        assert isinstance(test_app.screen, AddEditModal), type(test_app.screen).__name__
        assert test_app.screen.mode == "edit"
        assert test_app.screen.ep is not None
        print("PASS edit modal opens in edit mode for", test_app.screen.ep.name)
        await pilot.press("escape")
        await pilot.pause(0.2)
        # Enter must also open the edit popup (EndpointTable priority binding)
        await pilot.press("enter")
        await pilot.pause(0.2)
        assert isinstance(test_app.screen, AddEditModal), type(test_app.screen).__name__
        assert test_app.screen.mode == "edit"
        print("PASS enter opens edit popup for", test_app.screen.ep.name)
        await pilot.press("escape")
        await pilot.pause(0.2)
        # delete now opens a ConfirmModal instead of "select an endpoint first"
        await pilot.press("x")
        await pilot.pause(0.2)
        from textual.screen import ModalScreen
        assert isinstance(test_app.screen, ModalScreen), type(test_app.screen).__name__
        print("PASS delete confirmed via modal (no 'select an endpoint first')")
        # a real "No" button cancels the delete and leaves the endpoint intact
        count_before = len(reg.ordered())
        await pilot.click("#confirm-no")
        await pilot.pause(0.2)
        assert type(test_app.screen).__name__ == "Screen", type(test_app.screen).__name__
        assert len(reg.ordered()) == count_before, "No button should cancel the delete"
        print("PASS click No cancels delete, endpoint kept")

        # ---- model select modal (arrow-key selection, focus on option list) ----
        await pilot.press("m")
        await pilot.pause(0.3)
        assert isinstance(test_app.screen, ModelSelectModal), type(test_app.screen).__name__
        ol = test_app.screen.query_one("#f-models")
        assert ol.option_count >= 1
        # default interaction is navigation via arrow keys -> option list focused
        assert test_app.focused is ol, f"focused widget is not the option list: {test_app.focused}"
        ol.highlighted = 0
        await pilot.press("down")
        await pilot.pause(0.2)
        assert ol.highlighted == 1, ol.highlighted
        await pilot.press("enter")
        await pilot.pause(0.3)
        assert reg.default_model == "model-beta", reg.default_model
        print("PASS model select via arrow keys picks 2nd model:", reg.default_model)
        await pilot.press("escape")
        await pilot.pause(0.2)

        # ---- models table cursor preserved across refresh (regression) ----
        mt = test_app.query_one("#models-table")
        mt.focus()
        await pilot.pause(0.1)
        await pilot.press("down")
        await pilot.pause(0.2)
        before = test_app._cursor_key(mt)
        assert before == "model-beta", before
        test_app._refresh_models()   # simulate the 2s refresh tick
        await pilot.pause(0.1)
        after = test_app._cursor_key(mt)
        assert after == "model-beta", f"cursor jumped: {before} -> {after}"
        print("PASS models-table cursor preserved across refresh:", after)

        # ---- k/j reorder (regression: Registry.move was a no-op) ----
        et.focus()
        await pilot.pause(0.1)
        await pilot.press("down")     # select second endpoint
        await pilot.pause(0.1)
        await pilot.press("w")        # move it up
        await pilot.pause(0.2)
        names = [e.name for e in reg.ordered()]
        assert names[0] == "spark", names
        print("PASS reorder up via w:", names)
        await pilot.press("s")        # move it back down
        await pilot.pause(0.2)
        names = [e.name for e in reg.ordered()]
        assert names[0] == "gold", names
        print("PASS reorder down via s:", names)

        # ---- window navigation via a/d (game-style, real windows only) ----
        et.focus()
        await pilot.pause(0.1)
        assert test_app.focused is et
        await pilot.press("d")
        await pilot.pause(0.2)
        assert test_app.focused is test_app.query_one("#models-table"), test_app.focused
        print("PASS d moves focus to next window: MODELS")
        await pilot.press("d")
        await pilot.pause(0.2)
        assert test_app.focused is test_app.query_one("#access-table"), test_app.focused
        print("PASS d moves focus to next window: ACCESS")
        await pilot.press("a")
        await pilot.pause(0.2)
        assert test_app.focused is test_app.query_one("#models-table"), test_app.focused
        print("PASS a moves focus to previous window")

        # ---- log panel: usable height (multi-line) ----
        lw_h = test_app.query_one("#log-widget").size.height
        assert lw_h >= 6, f"log widget too short: {lw_h}"
        print("PASS log widget height usable:", lw_h, "rows")

        # ---- log panel: capture, display, collapse, re-expand ----
        import logging as _logging
        from llmodem.app import TuiLogHandler
        _lh = TuiLogHandler()
        _lh.setFormatter(_logging.Formatter("%(levelname)s %(message)s"))
        _lg = _logging.getLogger("llmodem.test-log")
        _lg.setLevel(_logging.INFO)
        _lg.addHandler(_lh)
        _lg.info("hello-log-panel")
        _lg.info("second-log-entry")
        test_app._refresh_logs()
        lw = test_app.query_one("#log-widget")
        joined = "\n".join(lw.lines)
        assert "hello-log-panel" in joined and "second-log-entry" in joined, lw.lines
        # entries must appear on separate lines (Log.write concatenates without
        # a trailing newline) — reject single concatenated line
        flat = "".join(lw.lines)
        assert "hello-log-panelsecond-log-entry" not in flat, lw.lines
        print("PASS log panel received captured log on separate lines")

        panel = test_app.query_one("#log-panel")
        assert not panel.has_class("collapsed"), "panel should start expanded"
        await pilot.press("l")
        await pilot.pause(0.3)
        assert panel.has_class("collapsed"), "panel not collapsed after 'l'"
        assert panel.styles.display == "none", f"panel not fully hidden: {panel.styles.display}"
        print("PASS log panel fully hidden when collapsed")
        await pilot.press("l")
        await pilot.pause(0.3)
        assert not panel.has_class("collapsed"), "panel not re-expanded after second 'l'"
        assert panel.styles.display != "none", f"panel not restored: {panel.styles.display}"
        print("PASS log panel re-expanded on second 'l'")

        # ---- access table: answered (200) dimmed, others bold (regression) ----
        import io as _io
        import time as _time
        from rich.console import Console as _C
        from llmodem.stats import AccessRecord as _AR
        _st = test_app.stats
        _st.record(_AR(ts=_time.time(), endpoint_name="gold", requested_model="m",
                       served_model="m", action="chat", status=200, duration_ms=1, note="ok"))
        _st.record(_AR(ts=_time.time(), endpoint_name="gold", requested_model="m",
                       served_model="m", action="chat", status=502, duration_ms=1, note="err"))
        test_app._refresh_access()
        await pilot.pause(0.2)
        _at = test_app.query_one("#access-table")
        rendered = []
        for rk in _at.rows:
            buf = _io.StringIO()
            _C(force_terminal=True, color_system="standard", file=buf).print(*_at.get_row(rk))
            rendered.append(buf.getvalue())
        joined = "".join(rendered)
        assert "\x1b[2m" in joined, "no dim (answered) rows"
        assert "\x1b[1m" in joined, "no bold (errored) rows"
        print("PASS access table dims answered rows, bolds errored rows")

        # ---- chat window (feature: c opens ChatModal, sends via proxy) ----
        await pilot.press("c")
        await pilot.pause(0.3)
        assert isinstance(test_app.screen, ChatModal), type(test_app.screen).__name__
        chat = test_app.screen
        chat_in = chat.query_one("#chat-input")
        assert test_app.focused is chat_in, "chat input should receive focus on open"
        chat_in.value = "hello there"
        await pilot.press("enter")
        await pilot.pause(1.0)
        # user msg queued; assistant reply arrives via the real proxy pipeline
        assert len(chat.history) == 2, chat.history
        assert chat.history[0] == ("user", "hello there")
        assert chat.history[1][0] == "assistant"
        assert len(chat.history[1][1].strip()) > 0
        print("PASS chat sent via proxy, assistant reply present (len=",
              len(chat.history[1][1]), ")")
        await pilot.press("escape")
        await pilot.pause(0.3)
        assert type(test_app.screen).__name__ == "Screen", type(test_app.screen).__name__
        print("PASS escape closes ChatModal")

        # ---- quit approval (feature: q defaults to No) ----
        await pilot.press("q")
        await pilot.pause(0.3)
        assert isinstance(test_app.screen, ConfirmModal), type(test_app.screen).__name__
        cm = test_app.screen
        assert cm.default_focus == "no", cm.default_focus
        confirm_no = cm.query_one("#confirm-no")
        assert test_app.focused is confirm_no, f"q should focus No, got {test_app.focused}"
        # Enter activates the default-focused No -> app must keep running
        await pilot.press("enter")
        await pilot.pause(0.3)
        assert type(test_app.screen).__name__ == "Screen", type(test_app.screen).__name__
        assert getattr(test_app, "_exit", False) is False
        print("PASS q asks for confirmation, Enter on default No keeps app alive")
        # y confirms -> app exits
        await pilot.press("q")
        await pilot.pause(0.3)
        assert isinstance(test_app.screen, ConfirmModal)
        await pilot.press("y")
        await pilot.pause(0.3)
        assert getattr(test_app, "_exit", False) is True
        print("PASS y confirms quit -> app exits")

    if tmp.exists():
        tmp.unlink()
    print("\nTUI smoke tests passed")


asyncio.run(main())
