"""Textual Pilot headless TUI tests on ephemeral ports.

Covers: app composition, end-to-end CRUD flows, `r` actually probing, the
ChatModal talking through the real proxy (asserting a genuine upstream reply,
NOT merely a non-empty string — a 502 body must not count as success), quit
confirmation, and the ChatModal bind-address fix.
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from _helpers import make_upstream, serve, free_port

from llmodem.endpoints import Registry
from llmodem.app import LlmodemApp, _chat_bind


def _run(coro):
    return asyncio.run(coro)


# ---- bind-address fix (pure function, no pilot) ---------------------------

def test_chat_bind_address():
    # proxy_host is a real bind address -> used directly
    assert _chat_bind("127.0.0.1") == "127.0.0.1"
    assert _chat_bind("10.1.2.3") == "10.1.2.3"
    # catch-all / empty -> loopback
    assert _chat_bind("0.0.0.0") == "127.0.0.1"
    assert _chat_bind("") == "127.0.0.1"
    assert _chat_bind(None) == "127.0.0.1"


# ---- full TUI pilot -------------------------------------------------------

def test_tui_smoke_and_r_probes_and_chat(tmp_path):
    async def go():
        # real mock upstream so probes and chat have something real to hit
        upstream, _reg = make_upstream(["model-alpha"], id_tag="mockup")
        port = free_port()

        async with serve(upstream) as (base, _runner):
            reg = Registry(path=Path(tmp_path) / "config.json")
            reg.proxy_host = "127.0.0.1"
            reg.proxy_port = port
            ep = reg.add("mockup", base + "/v1")
            ep.online = None
            ep.models = []
            reg.default_model = "model-alpha"

            app = LlmodemApp(reg)

            async with app.run_test(size=(140, 40)) as pilot:
                await pilot.pause()
                await pilot.pause(0.2)

                # endpoints table lists the seeded endpoint
                et = app.query_one("#endpoints-table")
                assert et.row_count == 1, et.row_count
                assert str(port) in app.sub_title, app.sub_title

                # ---- r actually probes: reset state, press r, state returns ----
                ep.online = None
                ep.models = []
                await pilot.press("r")
                await pilot.pause(0.8)
                assert ep.online is True, f"manual check did not probe: {ep.last_error}"
                assert "model-alpha" in ep.models, ep.models
                print("r probed endpoint: online=%s models=%s" % (ep.online, ep.models))

                # ---- add endpoint modal + autocomplete preview ----
                await pilot.press("n")
                await pilot.pause(0.2)
                modal = app.screen
                url_in = modal.query_one("#f-url")
                url_in.value = "10.20.30.40:7777"
                await pilot.pause(0.2)
                preview = modal.query_one("#f-preview").render()
                plain = preview.plain if hasattr(preview, "plain") else str(preview)
                assert "10.20.30.40:7777/v1" in plain, plain
                url_in.value = "10.20.30.40:7777"
                modal.query_one("#f-name").value = "temp-new"
                await pilot.press("enter")
                await pilot.pause(0.3)
                assert et.row_count == 2
                assert "temp-new" in [e.name for e in reg.ordered()]

                # ---- ChatModal: real proxy round-trip, NOT 502-as-success ----
                await pilot.press("c")
                await pilot.pause(0.3)
                from llmodem.app import ChatModal
                assert isinstance(app.screen, ChatModal)
                chat_in = app.screen.query_one("#chat-input")
                chat_in.value = "hello"
                await pilot.press("enter")
                await pilot.pause(1.2)
                h = app.screen.history
                assert h[0] == ("user", "hello")
                asst = h[1][1]
                assert "reply-mockup-model-alpha" in asst, f"502/error body accepted as success: {asst!r}"
                print("ChatModal got a genuine upstream reply:", asst)
                await pilot.press("escape")
                await pilot.pause(0.2)

                # ---- a non-2xx error body must NOT look like assistant success ----
                reg.unavailable_model_policy = "error"
                for e in reg.ordered():
                    if e.enabled:
                        e.online = False
                await pilot.press("c")
                await pilot.pause(0.3)
                chat2 = app.screen
                chat2.query_one("#chat-input").value = "ping"
                await pilot.press("enter")
                await pilot.pause(1.0)
                reply2 = chat2.history[1][1]
                assert reply2.startswith("(error"), \
                    f"non-2xx error body mistaken for a successful reply: {reply2!r}"
                print("ChatModal surfaced the error, not a fake success:", reply2)
                await pilot.press("escape")
                await pilot.pause(0.2)

                # ---- settings modal: single unavailable-model policy ----
                await pilot.press("s")
                await pilot.pause(0.3)
                from llmodem.app import SettingsModal
                assert isinstance(app.screen, SettingsModal)
                # legend must teach the Space-to-select control, not assume it
                foot = app.screen.query_one(".modal-foot").render().plain
                assert "space" in foot and "select" in foot, foot
                app.screen.query_one("#unav-error").value = True
                await pilot.press("enter")
                await pilot.pause(0.3)
                assert reg.unavailable_model_policy == "error"

                # ---- quit: keyboard-only, no buttons, Enter = No ----
                await pilot.press("comma")  # ignored outside quit modal
                await pilot.pause(0.1)
                assert getattr(app, "_exit", False) is False
                await pilot.press("q")
                await pilot.pause(0.3)
                from llmodem.app import ConfirmModal
                assert isinstance(app.screen, ConfirmModal)
                assert not app.screen.query("Button")
                # Embedded mode must not claim the daemon keeps running.
                assert "Embedded mode" in app.screen.message
                await pilot.press("comma")  # no-op in embedded mode
                await pilot.pause(0.2)
                assert getattr(app, "_exit", False) is False
                await pilot.press("enter")  # No -> stays alive
                await pilot.pause(0.3)
                assert getattr(app, "_exit", False) is False
                assert type(app.screen).__name__ == "Screen", type(app.screen).__name__
                await pilot.press("q")
                await pilot.pause(0.3)
                await pilot.press("y")  # Yes -> quits
                await pilot.pause(0.3)
                assert getattr(app, "_exit", False) is True

    _run(go())


def test_endpoints_window_focused_with_address_column(tmp_path):
    """At startup the ENDPOINTS window is focused, it has an address column
    showing host:port, and the address cell holds the endpoint's host:port."""
    from llmodem.app import LlmodemApp
    from _helpers import free_port

    async def go():
        reg = Registry(path=Path(tmp_path) / "config.json")
        reg.proxy_host = "127.0.0.1"
        reg.proxy_port = free_port()
        reg.add("dummy", "http://127.0.0.1:1/v1")
        app = LlmodemApp(reg)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.3)
            # startup selection is the ENDPOINTS window
            assert app.focused is app.query_one("#endpoints-table"), app.focused
            tbl = app.query_one("#endpoints-table")
            cols = [c.label.plain if hasattr(c.label, "plain") else str(c.label)
                    for c in tbl.ordered_columns]
            assert any("ADDRESS" in c for c in cols), cols
            cells = [c.plain if hasattr(c, "plain") else str(c)
                     for c in tbl.get_row_at(0)]
            assert "127.0.0.1:1" in " ".join(cells), cells
            print("endpoints window focused, address column present:", cols)
    _run(go())


def test_all_popups_have_same_size_and_centered(tmp_path):
    """Every pop-up window shares one size (80% of the screen) so they don't
    jump around, and each is centred horizontally and vertically."""
    from llmodem.app import LlmodemApp
    from _helpers import free_port

    async def go():
        screen_w, screen_h = 140, 40
        exp_w, exp_h = int(screen_w * 0.8), int(screen_h * 0.8)
        reg = Registry(path=Path(tmp_path) / "config.json")
        reg.proxy_host = "127.0.0.1"
        reg.proxy_port = free_port()
        reg.add("dummy", "http://127.0.0.1:1/v1")
        app = LlmodemApp(reg)

        def measure(key: str, sizes: dict, centers: dict) -> None:
            m = app.screen.query_one(".modal")
            sizes[key] = (m.outer_size.width, m.outer_size.height)
            # content-region centre == screen centre when perfectly centred
            centers[key] = (m.region.x + m.region.width / 2,
                            m.region.y + m.region.height / 2)

        async with app.run_test(size=(screen_w, screen_h)) as pilot:
            await pilot.pause(0.3)
            sizes: dict[str, tuple[int, int]] = {}
            centers: dict[str, tuple[float, float]] = {}
            for key in ("n", "s", "h", "c"):
                await pilot.press(key)
                await pilot.pause(0.25)
                measure(key, sizes, centers)
                await pilot.press("escape")
                await pilot.pause(0.2)
            # confirm popup is a modal too
            await pilot.press("q")
            await pilot.pause(0.25)
            measure("q", sizes, centers)
            await pilot.press("escape")
            await pilot.pause(0.2)
            assert set(sizes.values()) == {(exp_w, exp_h)}, sizes
            for key, (cx, cy) in centers.items():
                assert abs(cx - screen_w / 2) <= 1, (key, cx)
                assert abs(cy - screen_h / 2) <= 1, (key, cy)
            print("all popups are 80% and centred:", sizes, centers)
    _run(go())


def test_reorder_keys_are_bound(tmp_path):
    """The + / - reorder keys must be bound without stealing plain up/down."""
    from llmodem.app import LlmodemApp
    bindings = {b.key for b in LlmodemApp.BINDINGS}
    assert "+" in bindings and "-" in bindings
    for b in LlmodemApp.BINDINGS:
        # cursor-key selection (up/down) is owned by DataTable natively; the
        # app-level bindings must not rebind plain up/down.
        assert b.key not in ("up", "down"), b.key


def test_plus_minus_moves_model_in_models_window(tmp_path):
    """Pressing - on a model in the MODELS window moves it down in model_order.

    Also guards that + / - do NOT steal the keystroke: the gating only fires
    when the MODELS/ENDPOINTS window is focused, so ordinary input is safe.
    """
    from llmodem.app import LlmodemApp
    from _helpers import free_port

    async def go():
        reg = Registry(path=Path(tmp_path) / "config.json")
        reg.proxy_host = "127.0.0.1"
        reg.proxy_port = free_port()
        ep = reg.add("mockup", "http://127.0.0.1:1/v1")
        ep.online = False
        ep.models = ["model-a", "model-b"]
        app = LlmodemApp(reg)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.3)
            # focus the MODELS window (one Tab from ENDPOINTS)
            await pilot.press("tab")
            await pilot.pause(0.1)
            assert app.focused is app.query_one("#models-table"), app.focused
            # move to the first model and press - to move it DOWN
            await pilot.press("up")
            await pilot.pause(0.05)
            await pilot.press("-")
            await pilot.pause(0.2)
            assert reg.model_order == ["model-b", "model-a"], reg.model_order
            # pressing + moves it back up
            await pilot.press("+")
            await pilot.pause(0.2)
            assert reg.model_order == ["model-a", "model-b"], reg.model_order
    _run(go())


def test_d_disables_model_only_in_models_window(tmp_path, monkeypatch):
    """`d` grays out the highlighted model without deleting it, and only there.

    The same key turns it back on. Endpoints and access ignore `d`. The model
    stays in the list, in model order, and as the default. The endpoint stays
    up so a down host is not what grays the row.
    """
    from llmodem.app import LlmodemApp
    from _helpers import free_port

    async def fake_check(self, ep):
        return None

    monkeypatch.setattr("llmodem.checker.Checker._check", fake_check)

    cols = ("model", "service", "endpoints", "default")

    def cell_styles(tbl, model: str) -> list[str]:
        return [str(tbl.get_cell(model, col).style) for col in cols]

    async def go():
        reg = Registry(path=Path(tmp_path) / "config.json")
        reg.proxy_host = "127.0.0.1"
        reg.proxy_port = free_port()
        ep = reg.add("mockup", "http://127.0.0.1:1/v1")
        ep.online = True
        ep.park_state = "active"
        ep.models = ["model-a", "model-b"]
        reg.default_model = "model-a"
        reg.model_order = ["model-a", "model-b"]
        app = LlmodemApp(reg)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.3)
            # ENDPOINTS is focused at startup. `d` must not toggle a model.
            assert app.focused is app.query_one("#endpoints-table"), app.focused
            await pilot.press("d")
            await pilot.pause(0.2)
            assert reg.disabled_models == []
            assert ep.models == ["model-a", "model-b"]

            await pilot.press("tab")
            await pilot.pause(0.1)
            assert app.focused is app.query_one("#models-table"), app.focused
            await pilot.press("up")
            await pilot.pause(0.05)
            await pilot.press("d")
            await pilot.pause(0.2)

            tbl = app.query_one("#models-table")
            assert app._table_row_keys(tbl) == ["model-a", "model-b"]
            assert cell_styles(tbl, "model-a") == ["dim", "dim", "dim", "dim"]
            assert cell_styles(tbl, "model-b")[0] != "dim"
            assert tbl.get_cell("model-a", "model").plain == "model-a"
            assert "★" in tbl.get_cell("model-a", "default").plain
            assert reg.disabled_models == ["model-a"]
            assert reg.default_model == "model-a"
            assert reg.model_order == ["model-a", "model-b"]
            assert ep.models == ["model-a", "model-b"]
            loaded = Registry(path=reg._path)
            assert loaded.disabled_models == ["model-a"]
            assert loaded.default_model == "model-a"
            assert loaded.model_order == ["model-a", "model-b"]
            assert loaded.endpoints[0].name == "mockup"

            # ACCESS window: `d` must not re-enable the model.
            await pilot.press("tab")
            await pilot.pause(0.1)
            assert app.focused is app.query_one("#access-table"), app.focused
            await pilot.press("d")
            await pilot.pause(0.2)
            assert reg.disabled_models == ["model-a"]

            await pilot.press("shift+tab")
            await pilot.pause(0.1)
            assert app.focused is app.query_one("#models-table"), app.focused
            await pilot.press("d")
            await pilot.pause(0.2)
            assert reg.disabled_models == []
            assert reg.default_model == "model-a"
            assert reg.model_order == ["model-a", "model-b"]
            assert ep.models == ["model-a", "model-b"]
            assert app._table_row_keys(tbl) == ["model-a", "model-b"]
            assert cell_styles(tbl, "model-a")[0] != "dim"
            assert "★" in tbl.get_cell("model-a", "default").plain

            await pilot.press("h")
            await pilot.pause(0.2)
            body = app.screen.query_one(".help-body").render().plain
            assert "Enable / disable the highlighted model in the MODELS window" in body
            await pilot.press("escape")
            await pilot.pause(0.1)
    _run(go())


def test_m_clears_the_starred_default_only_in_models_window(tmp_path):
    """`m` sets a non-default model, and clears the default when that model
    is already starred. Other windows ignore `m`, same as `d` and `p`."""
    from llmodem.app import LlmodemApp
    from _helpers import free_port

    async def go():
        reg = Registry(path=Path(tmp_path) / "config.json")
        reg.proxy_host = "127.0.0.1"
        reg.proxy_port = free_port()
        ep = reg.add("mockup", "http://127.0.0.1:1/v1")
        ep.online = False
        ep.models = ["model-a", "model-b"]
        reg.default_model = "model-a"
        reg.model_order = ["model-a", "model-b"]
        reg.save()
        app = LlmodemApp(reg)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.3)
            assert app.focused is app.query_one("#endpoints-table"), app.focused
            await pilot.press("m")
            await pilot.pause(0.2)
            assert reg.default_model == "model-a"

            await pilot.press("tab")
            await pilot.pause(0.1)
            assert app.focused is app.query_one("#models-table"), app.focused
            await pilot.press("up")
            await pilot.pause(0.05)
            tbl = app.query_one("#models-table")
            assert "★" in tbl.get_cell("model-a", "default").plain
            await pilot.press("m")
            await pilot.pause(0.2)
            assert reg.default_model is None
            assert "★" not in tbl.get_cell("model-a", "default").plain
            assert "★" not in tbl.get_cell("model-b", "default").plain
            loaded = Registry(path=reg._path)
            assert loaded.default_model is None
            assert loaded.model_order == ["model-a", "model-b"]

            # The same key on a model that is not the default sets it again.
            await pilot.press("m")
            await pilot.pause(0.2)
            assert reg.default_model == "model-a"
            assert "★" in tbl.get_cell("model-a", "default").plain

            await pilot.press("down")
            await pilot.pause(0.05)
            await pilot.press("m")
            await pilot.pause(0.2)
            assert reg.default_model == "model-b"
            assert "★" not in tbl.get_cell("model-a", "default").plain
            assert "★" in tbl.get_cell("model-b", "default").plain

            await pilot.press("tab")
            await pilot.pause(0.1)
            assert app.focused is app.query_one("#access-table"), app.focused
            await pilot.press("m")
            await pilot.pause(0.2)
            assert reg.default_model == "model-b"

            await pilot.press("h")
            await pilot.pause(0.2)
            body = app.screen.query_one(".help-body").render().plain
            assert "clear it if it already is" in body
    _run(go())


def test_footer_general_legend_lists_navigation_first(tmp_path):
    """The on-screen general legend (footer) leads with Tab and the cursor
    keys, and still lists the bound commands after them."""
    from llmodem.app import LlmodemApp, GeneralFooter
    from textual.widgets._footer import FooterKey
    from textual.widgets import Footer

    async def go():
        reg = Registry(path=Path(tmp_path) / "config.json")
        reg.proxy_host = "127.0.0.1"
        reg.proxy_port = free_port()
        reg.add("dummy", "http://127.0.0.1:1/v1")
        app = LlmodemApp(reg)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.3)
            footer = app.query_one(Footer)
            assert isinstance(footer, GeneralFooter)
            items = [(k.key_display, k.description)
                     for k in footer.query(FooterKey)]
            assert items[0] == ("Tab", "window"), items
            # cursor keys grouped as one nav item with a real description
            assert items[1] == ("↑ ↓ ← →", "nav"), items
            # Shift+Tab was intentionally dropped from the general legend
            assert not any(d == "Shift+Tab" for d, _ in items), items
            # every key has a non-empty description (nothing rendered bare)
            assert all(d for _g, d in items), items
            # then the bound commands, then the palette
            texts = [d for _d, d in items]
            assert "add endpoint" in texts and "palette" in texts
    _run(go())


def test_chat_uses_selected_model_not_default(tmp_path):
    """The chat request carries the model picked in the chat window, not the
    global default model."""
    async def go():
        upstream, _reg = make_upstream(
            ["model-alpha", "model-beta"], id_tag="mockup")
        async with serve(upstream) as (base, _runner):
            reg = Registry(path=Path(tmp_path) / "config.json")
            reg.proxy_host = "127.0.0.1"
            reg.proxy_port = free_port()
            ep = reg.add("mockup", base + "/v1")
            ep.online = None
            ep.models = []
            reg.default_model = "model-alpha"  # the *wrong* one on purpose

            app = LlmodemApp(reg)
            async with app.run_test(size=(140, 40)) as pilot:
                await pilot.pause(0.4)
                await pilot.press("c")
                await pilot.pause(0.3)
                from llmodem.app import ChatModal
                assert isinstance(app.screen, ChatModal)
                picker = app.screen.query_one("#chat-model")
                # starts at the default, but is freely changeable
                assert picker.value == "model-alpha"
                # choose a different model in this window
                picker.value = "model-beta"
                await pilot.pause(0.3)
                assert app.screen._model == "model-beta"
                title = app.screen.query_one("#chat-title").render().plain
                assert "model-beta" in title and "model-alpha" not in title
                # send and confirm the selected model was routed, not default
                app.screen.query_one("#chat-input").value = "hi"
                await pilot.press("enter")
                await pilot.pause(1.2)
                reply = app.screen.history[1][1]
                assert "reply-mockup-model-beta" in reply, reply
                assert "model-alpha" not in reply, reply
                print("chat routed to selected model (not default):", reply)
    _run(go())


def test_chat_preselects_currently_selected_model(tmp_path):
    """Pressing `c` pre-selects the model currently highlighted in the MODELS
    window, not the global default."""
    async def go():
        upstream, _reg = make_upstream(
            ["model-alpha", "model-beta"], id_tag="mockup")
        async with serve(upstream) as (base, _runner):
            reg = Registry(path=Path(tmp_path) / "config.json")
            reg.proxy_host = "127.0.0.1"
            reg.proxy_port = free_port()
            ep = reg.add("mockup", base + "/v1")
            ep.online = None
            ep.models = []
            reg.default_model = "model-alpha"  # the *wrong* one on purpose

            app = LlmodemApp(reg)
            async with app.run_test(size=(140, 40)) as pilot:
                await pilot.pause(0.4)
                mt = app.query_one("#models-table")
                # wait for the checker probe to discover model-beta, then select
                # it in the MODELS window
                sel_idx = None
                for _ in range(100):
                    await pilot.pause(0.2)
                    try:
                        sel_idx = mt.get_row_index("model-beta")
                        break
                    except Exception:  # model not yet discovered
                        continue
                assert sel_idx is not None, "model-beta never appeared in MODELS window"
                mt.move_cursor(row=sel_idx)
                await pilot.pause(0.1)
                await pilot.press("c")
                await pilot.pause(0.3)
                from llmodem.app import ChatModal
                assert isinstance(app.screen, ChatModal)
                # opens on the selected model, NOT the default
                assert app.screen._model == "model-beta"
                picker = app.screen.query_one("#chat-model")
                assert picker.value == "model-beta"
                title = app.screen.query_one("#chat-title").render().plain
                assert "model-beta" in title and "model-alpha" not in title
                print("chat pre-selected the CURRENTLY SELECTED model (not default)")
    _run(go())


def test_chat_defaults_when_nothing_selected(tmp_path):
    """With no model selected in the MODELS window, `c` falls back to the
    global default rather than failing."""
    async def go():
        upstream, _reg = make_upstream(["model-alpha"], id_tag="mockup")
        async with serve(upstream) as (base, _runner):
            reg = Registry(path=Path(tmp_path) / "config.json")
            reg.proxy_host = "127.0.0.1"
            reg.proxy_port = free_port()
            ep = reg.add("mockup", base + "/v1")
            ep.online = None
            ep.models = []
            reg.default_model = "model-alpha"

            app = LlmodemApp(reg)
            async with app.run_test(size=(140, 40)) as pilot:
                await pilot.pause(0.4)
                await pilot.press("c")
                await pilot.pause(0.3)
                from llmodem.app import ChatModal
                assert isinstance(app.screen, ChatModal)
                assert app.screen._model == "model-alpha"
                assert app.screen.query_one("#chat-model").value == "model-alpha"
                print("chat fell back to default when nothing selected")
    _run(go())


def test_chat_tab_cycles_selector_and_input_only(tmp_path):
    """Tab in the chat popup alternates between the model selector and the
    message input only — never the (non-interactive) log window."""
    async def go():
        upstream, _reg = make_upstream(["model-alpha"], id_tag="mockup")
        async with serve(upstream) as (base, _runner):
            reg = Registry(path=Path(tmp_path) / "config.json")
            reg.proxy_host = "127.0.0.1"
            reg.proxy_port = free_port()
            ep = reg.add("mockup", base + "/v1")
            ep.online = None
            ep.models = []
            reg.default_model = "model-alpha"

            app = LlmodemApp(reg)
            async with app.run_test(size=(140, 40)) as pilot:
                await pilot.pause(0.4)
                await pilot.press("c")
                await pilot.pause(0.3)
                from llmodem.app import ChatModal
                assert isinstance(app.screen, ChatModal)
                # initial focus is the message input
                assert app.focused is app.screen.query_one("#chat-input")
                # first Tab -> model selector
                await pilot.press("tab")
                await pilot.pause(0.1)
                assert app.focused is app.screen.query_one("#chat-model"), app.focused
                # second Tab -> back to the message input
                await pilot.press("tab")
                await pilot.pause(0.1)
                assert app.focused is app.screen.query_one("#chat-input"), app.focused
                # the log is never focusable
                log = app.screen.query_one("#chat-log")
                assert not log.can_focus
                print("chat Tab cycles selector<->input only, never the log")
    _run(go())


def test_inspect_opens_detail_modal(tmp_path):
    """Pressing i on a selected ACCESS row opens the inspect modal with the
    prompt/answer; Esc closes it. `i` does nothing when the ACCESS window is
    not focused."""
    from llmodem.app import LlmodemApp, InspectModal
    from llmodem.stats import AccessRecord
    from _helpers import free_port

    async def go():
        reg = Registry(path=Path(tmp_path) / "config.json")
        reg.proxy_host = "127.0.0.1"
        reg.proxy_port = free_port()
        reg.add("dummy", "http://127.0.0.1:1/v1")
        app = LlmodemApp(reg)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.3)
            # inject an access record the same shape the proxy writes
            app.stats.record(AccessRecord(
                ts=time.time(), endpoint_name="dummy", requested_model="mod-a",
                served_model="mod-a", action="chat/completions", status=200,
                duration_ms=12.3, tokens_in=5, tokens_out=9,
                note="", source_ip="203.0.113.7",
                prompt="user: hello inspect", reply="this is the answer"))
            app._refresh_all()
            await pilot.pause(0.1)
            # focus the ACCESS window: Tab twice from ENDPOINTS
            await pilot.press("tab")
            await pilot.pause(0.05)
            await pilot.press("tab")
            await pilot.pause(0.05)
            assert app.focused is app.query_one("#access-table"), app.focused
            # selection defaults to the (single) top row
            await pilot.press("i")
            await pilot.pause(0.3)
            assert isinstance(app.screen, InspectModal), type(app.screen).__name__
            parts = []
            for s in app.screen.query(".inspect-content"):
                r = s.render()
                parts.append(r.plain if hasattr(r, "plain") else str(r))
            texts = " ".join(parts)
            assert "user: hello inspect" in texts
            assert "this is the answer" in texts
            # metadata rows (endpoint/model/status/latency) are present too
            row_texts = []
            for s in app.screen.query("#inspect-body Static"):
                r = s.render()
                pt = r.plain if hasattr(r, "plain") else str(r)
                row_texts.append(pt)
            joined = " ".join(row_texts)
            assert "mod-a" in joined
            assert "chat/completions" in joined
            # the source IP is one of the first fields shown, so the operator
            # can see where the request came from at a glance
            assert "203.0.113.7" in joined
            assert row_texts and row_texts[0].strip().startswith("Source"), \
                row_texts[:3]
            await pilot.press("escape")
            await pilot.pause(0.2)
            assert type(app.screen).__name__ == "Screen"
    _run(go())


def test_access_window_newest_first_clipped_and_half_width(tmp_path):
    """STATS / ACCESS lists the newest request first, shows Berlin day/month
    and hour/minute, clips requested and served to about 20 characters, and
    takes half the window width."""
    from datetime import datetime, timezone

    from llmodem.app import LlmodemApp
    from llmodem.stats import AccessRecord, _MODEL_CELL_CHARS
    from _helpers import free_port

    older = datetime(2026, 12, 4, 5, 2, 45, tzinfo=timezone.utc).timestamp()
    newer = datetime(2026, 12, 4, 6, 11, 59, tzinfo=timezone.utc).timestamp()
    summer = datetime(2026, 7, 15, 12, 5, 30, tzinfo=timezone.utc).timestamp()
    long_req = "unsloth/gemma-4-12b-it-GGUF"
    long_served = "served-model-name-that-runs-past-twenty"
    assert len(long_req) > _MODEL_CELL_CHARS
    assert len(long_served) > _MODEL_CELL_CHARS

    def plain(cell) -> str:
        return cell.plain if hasattr(cell, "plain") else str(cell)

    async def go():
        reg = Registry(path=Path(tmp_path) / "config.json")
        reg.proxy_host = "127.0.0.1"
        reg.proxy_port = free_port()
        reg.add("dummy", "http://127.0.0.1:1/v1")
        app = LlmodemApp(reg)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.3)
            body = app.query_one("#body")
            left = app.query_one("#left")
            right = app.query_one("#right")
            half = body.region.width / 2
            assert abs(left.region.width - half) <= 1, (
                left.region.width, body.region.width)
            assert abs(right.region.width - half) <= 1, (
                right.region.width, body.region.width)
            assert abs(left.region.width - right.region.width) <= 1

            app.stats.record(AccessRecord(
                ts=older, endpoint_name="dummy", requested_model="mod-old",
                served_model="served-old", action="chat/completions",
                status=200, duration_ms=10, source_ip="203.0.113.7"))
            app.stats.record(AccessRecord(
                ts=0.0, endpoint_name="dummy", requested_model="",
                served_model="", action="models", status=200, duration_ms=1))
            app.stats.record(AccessRecord(
                ts=newer, endpoint_name="dummy", requested_model=long_req,
                served_model=long_served, action="chat/completions",
                status=500, duration_ms=20, source_ip="198.51.100.8"))
            app.stats.record(AccessRecord(
                ts=summer, endpoint_name="dummy", requested_model="mod-summer",
                served_model="mod-summer", action="chat/completions",
                status=200, duration_ms=5, source_ip="192.0.2.1"))
            app._refresh_access()
            await pilot.pause(0.1)

            tbl = app.query_one("#access-table")
            cols = [plain(c.label).strip() for c in tbl.ordered_columns]
            assert cols[:4] == ["TIME", "SOURCE", "REQUESTED", "SERVED"], cols
            # the empty request is dropped; summer is newest, then December,
            # then the older December row
            assert tbl.row_count == 3, tbl.row_count
            rows = [[plain(c) for c in tbl.get_row_at(i)] for i in range(3)]
            assert rows[0][0] == "15 Jul 14:05", rows[0]
            assert rows[0][1] == "192.0.2.1"
            assert rows[0][2] == "mod-summer"
            assert rows[1][0] == "4 Dec 07:11", rows[1]
            assert rows[1][1] == "198.51.100.8"
            assert rows[1][2] == long_req[:_MODEL_CELL_CHARS - 1] + "…"
            assert rows[1][3] == long_served[:_MODEL_CELL_CHARS - 1] + "…"
            assert len(rows[1][2]) == _MODEL_CELL_CHARS
            assert long_req not in rows[1][2]
            assert rows[2][0] == "4 Dec 06:02", rows[2]
            assert rows[2][2] == "mod-old"
            assert "mod-old" not in " ".join(rows[0])
    _run(go())


def test_access_window_live_row_updates_in_place_then_grays(tmp_path):
    """A request is bright white while it runs, and the same row turns gray
    when it completes. A model change rewrites that row; it does not add one.
    """
    from llmodem.app import LlmodemApp
    from llmodem.stats import AccessRecord
    from _helpers import free_port

    def plain(cell) -> str:
        return cell.plain if hasattr(cell, "plain") else str(cell)

    async def go():
        reg = Registry(path=Path(tmp_path) / "config.json")
        reg.proxy_host = "127.0.0.1"
        reg.proxy_port = free_port()
        reg.add("dummy", "http://127.0.0.1:1/v1")
        app = LlmodemApp(reg)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.3)
            # No model yet: an in-flight request is still listed.
            app.stats.begin(AccessRecord(
                ts=1_700_000_000, endpoint_name="", requested_model="",
                served_model="", action="chat/completions", status=0,
                duration_ms=0, source_ip="203.0.113.9", id="blank"))
            app._refresh_access()
            await pilot.pause(0.05)
            tbl = app.query_one("#access-table")
            assert app._table_row_keys(tbl) == ["blank"]
            assert str(tbl.get_row_at(0)[0].style) == "bold bright_white"

            app.stats.finish("blank", status=200)
            app._refresh_access()
            # A finished row that never named a model stays hidden.
            assert tbl.row_count == 0, tbl.row_count

            app.stats.begin(AccessRecord(
                ts=1_700_000_060, endpoint_name="dummy",
                requested_model="mod-live", served_model="mod-live",
                action="chat/completions", status=0, duration_ms=0,
                source_ip="203.0.113.7", id="live-1"))
            app._refresh_access()
            await pilot.pause(0.05)
            assert app._table_row_keys(tbl) == ["live-1"]
            assert tbl.row_count == 1
            assert [plain(c) for c in tbl.get_row_at(0)][2] == "mod-live"
            for cell in tbl.get_row_at(0):
                assert str(cell.style) == "bold bright_white", cell.style

            # Same request, different served model: one row, still bright.
            app.stats.update("live-1", served_model="mod-fallback")
            app._refresh_access()
            await pilot.pause(0.05)
            assert app._table_row_keys(tbl) == ["live-1"]
            assert tbl.row_count == 1
            assert plain(tbl.get_row_at(0)[3]) == "mod-fallback"
            assert str(tbl.get_row_at(0)[0].style) == "bold bright_white"

            app.stats.finish("live-1", status=200, served_model="mod-fallback")
            app._refresh_access()
            await pilot.pause(0.05)
            assert app._table_row_keys(tbl) == ["live-1"]
            assert tbl.row_count == 1
            assert plain(tbl.get_row_at(0)[3]) == "mod-fallback"
            for cell in tbl.get_row_at(0):
                assert str(cell.style) == "dim", cell.style

            # A finished error is gray too: brightness means "still running".
            app.stats.begin(AccessRecord(
                ts=1_700_000_120, endpoint_name="dummy",
                requested_model="mod-err", served_model="mod-err",
                action="chat/completions", status=0, duration_ms=0,
                source_ip="198.51.100.8", id="err-1"))
            app.stats.finish("err-1", status=500)
            app._refresh_access()
            await pilot.pause(0.05)
            assert app._table_row_keys(tbl) == ["err-1", "live-1"]
            err = tbl.get_row_at(0)
            assert plain(err[2]) == "mod-err"
            for cell in err:
                assert str(cell.style) == "dim", cell.style
    _run(go())


def test_access_window_keeps_scroll_position(tmp_path):
    """Refreshing STATS / ACCESS must not throw the viewport to either end.

    The table is rebuilt on a timer. That used to zero the scroll offset and
    then scroll the cursor back into view, so the window flipped between the
    top and the bottom instead of staying where the user had scrolled.
    """
    from llmodem.app import LlmodemApp
    from llmodem.stats import AccessRecord
    from _helpers import free_port

    async def go():
        reg = Registry(path=Path(tmp_path) / "config.json")
        reg.proxy_host = "127.0.0.1"
        reg.proxy_port = free_port()
        reg.add("dummy", "http://127.0.0.1:1/v1")
        app = LlmodemApp(reg)
        async with app.run_test(size=(140, 40)) as pilot:
            for i in range(80):
                app.stats.record(AccessRecord(
                    ts=1_700_000_000 + i * 60,
                    endpoint_name="dummy",
                    requested_model=f"model-{i:03d}",
                    served_model=f"served-{i:03d}",
                    action="chat/completions",
                    status=200,
                    duration_ms=10,
                    source_ip="203.0.113.7",
                    id=f"rec-{i:03d}"))
            app._refresh_access()
            await pilot.pause(0.3)
            tbl = app.query_one("#access-table")
            tbl.focus()
            for _ in range(3):
                await pilot.press("pagedown")
                await pilot.pause(0.05)
            saved_y = tbl.scroll_y
            saved_row = tbl.cursor_row
            saved_key = app._cursor_key(tbl)
            assert saved_y > 0, saved_y
            assert saved_row not in (0, tbl.row_count - 1)

            # Unchanged log: the viewport must not move at all, not even for
            # a frame (that frame was the visible flip).
            app._refresh_access()
            assert tbl.scroll_y == saved_y, (tbl.scroll_y, saved_y)
            assert tbl.cursor_row == saved_row
            await pilot.pause(0.2)
            assert tbl.scroll_y == saved_y, (tbl.scroll_y, saved_y)
            assert app._cursor_key(tbl) == saved_key

            # A new request arrives while the user is reading further down.
            # The lines they had in view stay; the window does not jump to
            # the new top row or to the last row.
            app.stats.record(AccessRecord(
                ts=1_800_000_000,
                endpoint_name="dummy",
                requested_model="model-new",
                served_model="served-new",
                action="chat/completions",
                status=500,
                duration_ms=10,
                source_ip="198.51.100.8",
                id="rec-new"))
            app._refresh_access()
            await pilot.pause(0.2)
            assert tbl.scroll_y == saved_y + 1, (tbl.scroll_y, saved_y)
            assert app._cursor_key(tbl) == saved_key
            assert tbl.scroll_y not in (0, tbl.max_scroll_y)
    _run(go())


def test_suggest_name_includes_host_and_port():
    from llmodem.endpoints import suggest_name
    assert suggest_name("192.168.1.10:8000") == "192.168.1.10:8000"
    assert suggest_name("10.10.1.11:8000/v1") == "10.10.1.11:8000"
    assert suggest_name("http://10.0.0.5/v1") == "10.0.0.5"
    assert suggest_name("https://x.ai/v1") == "x.ai"


def test_add_modal_auto_names_with_host_and_port(tmp_path):
    """The add-endpoint form proposes `host:port` and keeps the suggestion in
    sync while the URL is edited; a manual name wins, and a blank name falls
    back to `host:port` on save."""
    from llmodem.app import LlmodemApp
    from _helpers import free_port

    async def go():
        reg = Registry(path=Path(tmp_path) / "config.json")
        reg.proxy_host = "127.0.0.1"
        reg.proxy_port = free_port()
        reg.add("dummy", "http://127.0.0.1:1/v1")
        app = LlmodemApp(reg)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.3)
            await pilot.press("n")
            await pilot.pause(0.2)
            modal = app.screen
            # typing host:port leaves Name blank so single-model auto-probing applies
            modal.query_one("#f-url").value = "192.168.5.9:9000"
            await pilot.pause(0.2)
            assert modal.query_one("#f-name").value == "", \
                modal.query_one("#f-name").value
            assert "http://192.168.5.9:9000/v1" in str(modal.query_one("#f-preview").render())
            # a manual name sticks and disables auto_name
            modal.query_one("#f-name").value = "my-box"
            await pilot.pause(0.1)
            await pilot.press("enter")
            await pilot.pause(0.3)
            assert [e.name for e in reg.ordered()] == ["dummy", "my-box"]
            assert reg.ordered()[1].auto_name is False
            # next add: leaving Name blank marks auto_name=True and displays "—" until 1 model is probed
            await pilot.press("n")
            await pilot.pause(0.2)
            modal = app.screen
            modal.query_one("#f-url").value = "192.168.7.7:7000"
            await pilot.pause(0.2)
            modal.query_one("#f-name").value = ""
            await pilot.pause(0.1)
            await pilot.press("enter")
            await pilot.pause(0.3)
            last_ep = reg.ordered()[-1]
            assert last_ep.auto_name is True
            assert last_ep.name == "192.168.7.7:7000"
            et = app.query_one("#endpoints-table")
            assert et.get_cell(last_ep.id, "name").plain == "—"
            assert et.get_cell(last_ep.id, "address").plain == "192.168.7.7:7000"
            print("add modal auto-name defaults to probe")
    _run(go())


def test_settings_persists_proxy_token(tmp_path):
    """The Settings window can set the proxy access token, and it is saved."""
    from llmodem.app import LlmodemApp, SettingsModal
    from _helpers import free_port

    async def go():
        cfg = Path(tmp_path) / "config.json"
        reg = Registry(path=cfg)
        reg.proxy_host = "127.0.0.1"
        reg.proxy_port = free_port()
        reg.add("dummy", "http://127.0.0.1:1/v1")
        app = LlmodemApp(reg)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.3)
            await pilot.press("s")
            await pilot.pause(0.3)
            assert isinstance(app.screen, SettingsModal)
            # field starts at the (empty) configured token
            token_in = app.screen.query_one("#f-token")
            assert token_in.value == ""
            token_in.value = "abc123"
            await pilot.press("enter")
            await pilot.pause(0.3)
            assert reg.proxy_token == "abc123"
            # persisted to disk and survives a reload
            assert Registry(path=cfg).proxy_token == "abc123"
            print("settings saved proxy token")
    _run(go())


def test_settings_security_tab_holds_token_widgets(tmp_path):
    """The token field and its on/off switch live on a dedicated Security tab,
    not on the General tab."""
    from llmodem.app import LlmodemApp, SettingsModal
    from textual.widgets import TabPane
    from _helpers import free_port

    async def go():
        reg = Registry(path=Path(tmp_path) / "config.json")
        reg.proxy_host = "127.0.0.1"
        reg.proxy_port = free_port()
        reg.add("dummy", "http://127.0.0.1:1/v1")
        app = LlmodemApp(reg)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.3)
            await pilot.press("s")
            await pilot.pause(0.3)
            assert isinstance(app.screen, SettingsModal)
            security = app.screen.query_one("#security", TabPane)
            general = app.screen.query_one("#general", TabPane)
            assert len(security.query("#f-token")) == 1
            assert len(security.query("#f-require-token")) == 1
            # token widgets were moved *out* of General
            assert len(general.query("#f-token")) == 0
            assert len(general.query("#f-require-token")) == 0
            print("token widgets live on the Security tab")
    _run(go())


def test_settings_token_switch_toggles_enforcement(tmp_path):
    """The Settings switch turns token enforcement on/off; the stored token is
    kept either way so it can be re-enabled later."""
    from llmodem.app import LlmodemApp, SettingsModal
    from textual.widgets import Switch
    from _helpers import free_port

    async def go():
        cfg = Path(tmp_path) / "config.json"
        reg = Registry(path=cfg)
        reg.proxy_host = "127.0.0.1"
        reg.proxy_port = free_port()
        reg.add("dummy", "http://127.0.0.1:1/v1")
        app = LlmodemApp(reg)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.3)
            await pilot.press("s")
            await pilot.pause(0.3)
            assert isinstance(app.screen, SettingsModal)
            switch = app.screen.query_one("#f-require-token", Switch)
            # off by default (listener open)
            assert switch.value is False
            app.screen.query_one("#f-token").value = "abc"
            switch.value = True
            await pilot.press("enter")
            await pilot.pause(0.3)
            assert reg.proxy_token_required is True
            assert reg.proxy_token == "abc"
            # reopen: switch reflects the saved state; turn enforcement off but
            # keep the token stored
            await pilot.press("s")
            await pilot.pause(0.3)
            switch = app.screen.query_one("#f-require-token", Switch)
            assert switch.value is True
            switch.value = False
            await pilot.press("enter")
            await pilot.pause(0.3)
            assert reg.proxy_token_required is False
            assert reg.proxy_token == "abc"
            assert Registry(path=cfg).proxy_token_required is False
            print("settings token switch toggled")
    _run(go())


def test_chat_sends_proxy_token(tmp_path):
    """When a proxy token is configured, the in-app chat still reaches the
    proxy because ChatModal presents it."""
    async def go():
        upstream, _reg = make_upstream(["model-alpha"], id_tag="mockup")
        async with serve(upstream) as (base, _runner):
            reg = Registry(path=Path(tmp_path) / "config.json")
            reg.proxy_host = "127.0.0.1"
            reg.proxy_port = free_port()
            reg.proxy_token = "tk"
            reg.proxy_token_required = True
            ep = reg.add("mockup", base + "/v1")
            ep.online = True
            ep.models = ["model-alpha"]
            reg.default_model = "model-alpha"

            app = LlmodemApp(reg)
            async with app.run_test(size=(140, 40)) as pilot:
                await pilot.pause(0.4)
                await pilot.press("c")
                await pilot.pause(0.3)
                app.screen.query_one("#chat-input").value = "hi"
                await pilot.press("enter")
                await pilot.pause(1.2)
                reply = app.screen.history[1][1]
                assert "reply-mockup-model-alpha" in reply, reply
                print("chat presented the proxy token:", reply)
    _run(go())


def test_help_screen_lists_all_keys_incl_palette(tmp_path):
    """`h` opens the keyboard reference listing every key incl. the palette.

    Also guards that the command palette (Ctrl+P) is actually wired up, since
    the user relies on it — a regression here would re-break discoverability.
    """
    from llmodem.app import LlmodemApp, HelpModal, _HELP_ROWS
    from _helpers import free_port
    from textual.command import CommandPalette

    async def go():
        reg = Registry(path=Path(tmp_path) / "config.json")
        reg.proxy_host = "127.0.0.1"
        reg.proxy_port = free_port()
        reg.add("dummy", "http://127.0.0.1:1/v1")
        app = LlmodemApp(reg)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.3)
            # palette key must be bound (Textual auto-adds it)
            assert any(
                getattr(b[1] if isinstance(b, tuple) else b, "action", None)
                == "command_palette" for b in app._bindings)
            # h opens the reference
            await pilot.press("h")
            await pilot.pause(0.3)
            assert isinstance(app.screen, HelpModal), type(app.screen).__name__
            body = app.screen.query_one(".help-body").render().plain
            for key, _desc in _HELP_ROWS:
                assert key in body, f"{key!r} missing from help"
            assert "Ctrl+P" in body and "Command palette" in body
            assert "space" in body and "Enable / disable" in body
            assert "Embedded mode" in app.screen.query_one(".help-note").render().plain
            # close via h
            await pilot.press("h")
            await pilot.pause(0.2)
            assert type(app.screen).__name__ == "Screen"
            # reopen, close via Esc
            await pilot.press("h")
            await pilot.pause(0.2)
            assert isinstance(app.screen, HelpModal)
            await pilot.press("escape")
            await pilot.pause(0.2)
            assert type(app.screen).__name__ == "Screen"
            # Ctrl+P still opens the real command palette (not swallowed by h)
            await pilot.press("ctrl+p")
            await pilot.pause(0.4)
            assert isinstance(app.screen, CommandPalette), type(app.screen).__name__
    _run(go())


def test_tab_advances_one_window_per_press(tmp_path):
    """Tab must move to the next real window in ONE press (no wrapper detour).

    The ScrollableContainer wrappers around each window are layout boxes, not
    windows; they must not be focusable, otherwise Tab lands on them first and
    the user has to press Tab twice (or more) to reach the next window.
    """
    from llmodem.app import LlmodemApp
    from _helpers import free_port

    async def go():
        reg = Registry(path=Path(tmp_path) / "config.json")
        reg.proxy_host = "127.0.0.1"
        reg.proxy_port = free_port()
        reg.add("dummy", "http://127.0.0.1:1/v1")
        app = LlmodemApp(reg)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.3)
            # focus starts on the first real window, not a wrapper
            assert app.focused is app.query_one("#endpoints-table"), app.focused
            # In-window navigation: arrows must stay inside the window, NOT
            # switch windows — only Tab switches windows (per design).
            await pilot.press("right")
            await pilot.pause(0.05)
            assert app.focused is app.query_one("#endpoints-table"), \
                f"right arrow switched window: {app.focused}"
            await pilot.press("down")
            await pilot.pause(0.05)
            assert app.focused is app.query_one("#endpoints-table"), \
                f"down arrow switched window: {app.focused}"
            # one Tab = directly to the next real window
            await pilot.press("tab")
            await pilot.pause(0.1)
            assert app.focused is app.query_one("#models-table"), \
                f"Tab landed on {app.focused} (wrapper detour?)"
            await pilot.press("tab")
            await pilot.pause(0.1)
            assert app.focused is app.query_one("#access-table"), app.focused
            await pilot.press("shift+tab")
            await pilot.pause(0.1)
            assert app.focused is app.query_one("#models-table"), app.focused
            # Tab cycles back through the three windows only — the debug log at
            # the bottom must never be focused, and access wraps directly to
            # endpoints (it does NOT stop on the log widget).
            await pilot.press("tab")
            await pilot.pause(0.1)
            assert app.focused is app.query_one("#access-table"), app.focused
            await pilot.press("tab")
            await pilot.pause(0.1)
            assert app.focused is app.query_one("#endpoints-table"), \
                f"Tab landed on the debug log: {app.focused}"
            await pilot.press("shift+tab")
            await pilot.pause(0.1)
            assert app.focused is app.query_one("#access-table"), app.focused
            # the debug log widget itself is never focusable
            assert not app.query_one("#log-widget").can_focus
            # no wrapper is ever focused
            wrappers = {"endpoints", "models", "access"}
            assert app.focused.id not in wrappers, app.focused
    _run(go())


def test_models_window_shows_audio_service_for_whisper(tmp_path):
    """The MODELS window labels a whisper checkpoint as the `audio` service, so
    speech-to-text is visible as a first-class service alongside chat."""
    from llmodem.app import LlmodemApp

    async def go():
        upstream, _reg = make_upstream(["whisper-1", "chat-model"], id_tag="w")
        async with serve(upstream) as (base, _runner):
            reg = Registry(path=Path(tmp_path) / "config.json")
            reg.proxy_host = "127.0.0.1"
            reg.proxy_port = free_port()
            ep = reg.add("mockup", base + "/v1")
            ep.online = None
            ep.models = []
            app = LlmodemApp(reg)
            async with app.run_test(size=(140, 40)) as pilot:
                # let the checker discover models + capability heuristics
                mt = app.query_one("#models-table")
                idx = None
                for _ in range(100):
                    await pilot.pause(0.2)
                    try:
                        idx = mt.get_row_index("whisper-1")
                        break
                    except Exception:  # not discovered yet
                        continue
                assert idx is not None, "whisper-1 never appeared in MODELS"
                cols = [c.label.plain if hasattr(c.label, "plain") else str(c.label)
                        for c in mt.ordered_columns]
                assert any("SERVICE" in c for c in cols), cols
                cells = [c.plain if hasattr(c, "plain") else str(c)
                         for c in mt.get_row_at(idx)]
                assert "audio" in " ".join(cells), cells
                print("MODELS window shows whisper as audio service:", cells)
    _run(go())


def test_settings_audio_tab_holds_body_cap_widgets(tmp_path):
    """The body-size cap switch + max-MB/concurrency fields live on a dedicated
    Audio tab, not on General/Security."""
    from llmodem.app import LlmodemApp, SettingsModal
    from textual.widgets import TabPane

    async def go():
        reg = Registry(path=Path(tmp_path) / "config.json")
        reg.proxy_host = "127.0.0.1"
        reg.proxy_port = free_port()
        reg.add("dummy", "http://127.0.0.1:1/v1")
        app = LlmodemApp(reg)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.3)
            await pilot.press("s")
            await pilot.pause(0.3)
            assert isinstance(app.screen, SettingsModal)
            audio = app.screen.query_one("#audio", TabPane)
            general = app.screen.query_one("#general", TabPane)
            assert len(audio.query("#f-body-cap")) == 1
            assert len(audio.query("#f-max-mb")) == 1
            assert len(audio.query("#f-max-audio")) == 1
            assert len(general.query("#f-body-cap")) == 0
            print("Audio tab holds the body-cap widgets")
    _run(go())


def test_settings_audio_saves_cap_and_concurrency(tmp_path):
    from llmodem.app import LlmodemApp, SettingsModal
    from textual.widgets import Switch

    async def go():
        cfg = Path(tmp_path) / "config.json"
        reg = Registry(path=cfg)
        reg.proxy_host = "127.0.0.1"
        reg.proxy_port = free_port()
        reg.add("dummy", "http://127.0.0.1:1/v1")
        app = LlmodemApp(reg)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.3)
            await pilot.press("s")
            await pilot.pause(0.3)
            assert isinstance(app.screen, SettingsModal)
            cap = app.screen.query_one("#f-body-cap", Switch)
            assert cap.value is True  # default: on
            cap.value = False
            app.screen.query_one("#f-max-mb").value = "1024"
            app.screen.query_one("#f-max-audio").value = "3"
            await pilot.press("enter")
            await pilot.pause(0.3)
            assert reg.body_cap_enabled is False
            assert reg.max_body_mb == 1024.0
            assert reg.max_concurrent_audio == 3
            # applied live to the running listener (cap off -> 0 = no limit)
            assert app.proxy._app._client_max_size == 0
            reloaded = Registry(path=cfg)
            assert reloaded.body_cap_enabled is False
            assert reloaded.max_body_mb == 1024.0
            assert reloaded.max_concurrent_audio == 3
            print("Audio settings saved and applied")
    _run(go())


def test_settings_upstream_timeouts_saved(tmp_path):
    """The Upstream tab controls the read/whole-request timeouts and persists
    them with the documented floor applied."""
    from llmodem.app import LlmodemApp, SettingsModal
    from textual.widgets import TabPane

    async def go():
        cfg = Path(tmp_path) / "config.json"
        reg = Registry(path=cfg)
        reg.proxy_host = "127.0.0.1"
        reg.proxy_port = free_port()
        reg.add("dummy", "http://127.0.0.1:1/v1")
        app = LlmodemApp(reg)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.3)
            await pilot.press("s")
            await pilot.pause(0.3)
            assert isinstance(app.screen, SettingsModal)
            upstream = app.screen.query_one("#upstream", TabPane)
            assert len(upstream.query("#f-sock-read")) == 1
            assert len(upstream.query("#f-total")) == 1
            app.screen.query_one("#f-sock-read").value = "300"
            app.screen.query_one("#f-total").value = "2400"
            await pilot.press("enter")
            await pilot.pause(0.3)
            assert reg.proxy_sock_read_s == 300.0
            assert reg.proxy_total_s == 2400.0
            reloaded = Registry(path=cfg)
            assert reloaded.proxy_sock_read_s == 300.0
            assert reloaded.proxy_total_s == 2400.0
    _run(go())


def test_add_modal_service_select_saves(tmp_path):
    """The add/edit form can declare an endpoint's service explicitly."""
    from llmodem.app import LlmodemApp
    from textual.widgets import Select

    async def go():
        reg = Registry(path=Path(tmp_path) / "config.json")
        reg.proxy_host = "127.0.0.1"
        reg.proxy_port = free_port()
        reg.add("dummy", "http://127.0.0.1:1/v1")
        app = LlmodemApp(reg)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.3)
            await pilot.press("n")
            await pilot.pause(0.2)
            modal = app.screen
            modal.query_one("#f-url").value = "10.0.0.9:9000"
            await pilot.pause(0.15)  # let the auto-name proposal settle
            modal.query_one("#f-name").value = "my-whisper"
            modal.query_one("#f-service", Select).value = "audio"
            await pilot.pause(0.1)
            await pilot.press("enter")
            await pilot.pause(0.3)
            ep = next(e for e in reg.ordered() if e.name == "my-whisper")
            assert ep.service == "audio", ep.service
            assert Registry(path=Path(tmp_path) / "config.json").get(ep.id).service == "audio"
            print("endpoint service declaration saved")
    _run(go())


def test_p_parks_only_in_models_window_and_keeps_the_model(tmp_path, monkeypatch):
    """`p` sheds the selected model only while MODELS is focused, and does not
    delete it."""
    from llmodem.app import LlmodemApp, _HELP_ROWS

    seen: list[str] = []

    def fake(registry, model, **_kwargs):
        seen.append(model)
        assert registry.find_endpoints_with_model(model)
        return {"model": model, "parked": []}

    monkeypatch.setattr("llmodem.backend.run_park", fake)

    async def go():
        reg = Registry(path=Path(tmp_path) / "config.json")
        reg.proxy_host = "127.0.0.1"
        reg.proxy_port = free_port()
        ep = reg.add("glm", "http://10.10.1.101:8888/v1")
        ep.online = True
        ep.models = ["model-a", "model-b"]
        app = LlmodemApp(reg)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.3)
            assert app.focused is app.query_one("#endpoints-table")
            await pilot.press("p")
            await pilot.pause(0.3)
            assert seen == [], "p must not park while ENDPOINTS is focused"
            assert ep.models == ["model-a", "model-b"]

            await pilot.press("tab")
            await pilot.pause(0.1)
            assert app.focused is app.query_one("#models-table")
            await pilot.press("p")
            await pilot.pause(0.4)
            assert seen == ["model-a"], seen
            assert ep.models == ["model-a", "model-b"]
            assert reg.get(ep.id) is ep
            keys = [str(getattr(row.key, "value", ""))
                    for row in app.query_one("#models-table").ordered_rows]
            assert "model-a" in keys and "model-b" in keys

            await pilot.press("h")
            await pilot.pause(0.2)
            body = app.screen.query_one(".help-body").render().plain
            assert ("p", "Park the selected model (MODELS window)") in _HELP_ROWS
            assert "p" in body and "Park the selected model (MODELS window)" in body
    _run(go())


def test_add_and_edit_modal_park_token_saves(tmp_path):
    """The TUI add/edit endpoint modal creates and updates per-endpoint park_token."""
    from llmodem.app import AddEditModal, LlmodemApp

    async def go():
        cfg = Path(tmp_path) / "config.json"
        reg = Registry(path=cfg)
        reg.proxy_host = "127.0.0.1"
        reg.proxy_port = free_port()
        app = LlmodemApp(reg)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.3)
            await pilot.press("n")
            await pilot.pause(0.2)
            modal = app.screen
            assert isinstance(modal, AddEditModal)
            modal.query_one("#f-url").value = "10.0.0.10:8888"
            await pilot.pause(0.15)
            modal.query_one("#f-name").value = "spark-glm"
            park_in = modal.query_one("#f-park-token")
            park_in.value = "  ep-park-1  "
            park_in.focus()
            await pilot.pause(0.1)
            await pilot.press("enter")
            await pilot.pause(0.3)

            ep = reg.get_by_name("spark-glm")
            assert ep is not None
            assert ep.park_token == "ep-park-1"
            assert Registry(path=cfg).get(ep.id).park_token == "ep-park-1"

            # Edit the endpoint and verify the existing park token is populated
            # and can be updated.
            await pilot.press("e")
            await pilot.pause(0.2)
            edit_modal = app.screen
            assert isinstance(edit_modal, AddEditModal)
            edit_park = edit_modal.query_one("#f-park-token")
            assert edit_park.value == "ep-park-1"
            edit_park.value = "ep-park-2"
            edit_park.focus()
            await pilot.pause(0.1)
            await pilot.press("enter")
            await pilot.pause(0.3)

            assert reg.get(ep.id).park_token == "ep-park-2"
            assert Registry(path=cfg).get(ep.id).park_token == "ep-park-2"
    _run(go())


def test_models_window_shows_park_state(tmp_path, monkeypatch):
    """MODELS shows active/parked/offline/disabled; ENDPOINTS always shows UP/DOWN."""
    from llmodem.app import LlmodemApp

    def fake_park(registry, model, **_kwargs):
        for ep in registry.find_endpoints_with_model(model):
            ep.park_state = "parked"
        return {"model": model, "parked": []}

    async def fake_check(self, ep):
        return None

    monkeypatch.setattr("llmodem.backend.run_park", fake_park)
    monkeypatch.setattr("llmodem.checker.Checker._check", fake_check)

    async def go():
        reg = Registry(path=Path(tmp_path) / "config.json")
        reg.proxy_host = "127.0.0.1"
        reg.proxy_port = free_port()
        e1 = reg.add("glm-1", "http://127.0.0.1:18888/v1")
        e2 = reg.add("glm-2", "http://127.0.0.1:18890/v1")
        e1.online = True
        e2.online = True
        e1.models = ["GLM-5.3"]
        e2.models = ["GLM-5.3"]
        app = LlmodemApp(reg)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.3)
            mt = app.query_one("#models-table")
            et = app.query_one("#endpoints-table")
            cols = [c.label.plain.strip() if hasattr(c.label, "plain") else str(c.label).strip()
                    for c in mt.ordered_columns]
            assert [c for c in cols if "STATE" in c or "ENDPOINTS" in c] == ["STATE", "ENDPOINTS"], cols

            def row_text(tbl, key):
                idx = tbl.get_row_index(key)
                return " ".join(c.plain if hasattr(c, "plain") else str(c)
                                for c in tbl.get_row_at(idx))

            # Online endpoints default to active in MODELS and UP in ENDPOINTS.
            assert "active" in row_text(mt, "GLM-5.3")
            assert "UP" in row_text(et, e1.id)
            assert "UP" in row_text(et, e2.id)

            # Partial park (1 of 2 online endpoints); ENDPOINTS still says UP.
            e1.park_state = "parked"
            app._refresh_all()
            await pilot.pause(0.1)
            assert "parked (1/2)" in row_text(mt, "GLM-5.3")
            assert "UP" in row_text(et, e1.id)
            assert "parked" not in row_text(et, e1.id)

            # Pressing p in MODELS parks all endpoints serving the model
            await pilot.press("tab")
            await pilot.pause(0.1)
            await pilot.press("p")
            await pilot.pause(0.3)
            assert "parked" in row_text(mt, "GLM-5.3")
            assert "parked (1/2)" not in row_text(mt, "GLM-5.3")
            assert "UP" in row_text(et, e2.id)

            # Loading state in backend still displays as parked in MODELS (never loading).
            e1.park_state = "loading"
            e2.park_state = "loading"
            app._refresh_all()
            await pilot.pause(0.1)
            assert "parked" in row_text(mt, "GLM-5.3")
            assert "loading" not in row_text(mt, "GLM-5.3")
            assert "UP" in row_text(et, e1.id)
            assert "loading" not in row_text(et, e1.id)

            # Both endpoints down while model is known -> ENDPOINTS DOWN, MODELS offline.
            e1.online = False
            e2.online = False
            app._refresh_all()
            await pilot.pause(0.1)
            assert "DOWN" in row_text(et, e1.id)
            assert "DOWN" in row_text(et, e2.id)
            assert "offline" in row_text(mt, "GLM-5.3")

            # Disabling takes precedence and shows disabled
            await pilot.press("d")
            await pilot.pause(0.2)
            assert "disabled" in row_text(mt, "GLM-5.3")
    _run(go())


def test_models_window_state_follows_endpoint_health(tmp_path, monkeypatch):
    """The models-window state column follows endpoint health.

    An available model on an online endpoint is shown as active even when
    park state was never set. A model on a down endpoint stays listed and
    is shown inactive (same dim treatment as a disabled model), including
    when that endpoint's last park state was still "active". It is active
    again only once an endpoint that serves it is up.
    """
    from llmodem.app import LlmodemApp

    async def fake_check(self, ep):
        return None

    monkeypatch.setattr("llmodem.checker.Checker._check", fake_check)

    cols = ("model", "service", "state", "endpoints", "default")

    def cell_styles(tbl, model: str) -> list[str]:
        return [str(tbl.get_cell(model, col).style) for col in cols]

    def state_plain(tbl, model: str) -> str:
        return tbl.get_cell(model, "state").plain.strip()

    async def go():
        reg = Registry(path=Path(tmp_path) / "config.json")
        reg.proxy_host = "127.0.0.1"
        reg.proxy_port = free_port()
        up = reg.add("up", "http://127.0.0.1:18888/v1")
        down = reg.add("down", "http://127.0.0.1:18890/v1")
        up.online = True
        down.online = False
        # No resident flag: being listed on an up endpoint is what makes it active.
        up.park_state = None
        # Stale flag from before the health check marked this host down.
        down.park_state = "active"
        up.models = ["only-up", "shared"]
        down.models = ["only-down", "shared"]
        app = LlmodemApp(reg)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.3)
            mt = app.query_one("#models-table")

            assert set(app._table_row_keys(mt)) == {"only-down", "only-up", "shared"}
            assert down.models == ["only-down", "shared"]
            assert up.models == ["only-up", "shared"]

            assert state_plain(mt, "only-down") == "offline"
            assert state_plain(mt, "only-down") != "active"
            assert cell_styles(mt, "only-down") == ["dim", "dim", "dim", "dim", "dim"]
            assert mt.get_cell("only-down", "model").plain == "only-down"

            assert state_plain(mt, "only-up") == "active"
            assert cell_styles(mt, "only-up")[0] != "dim"
            assert "green" in str(mt.get_cell("only-up", "state").style) or any(
                "green" in str(span.style) for span in mt.get_cell("only-up", "state").spans)
            # Shared is still served by the endpoint that is up.
            assert state_plain(mt, "shared") == "active"
            assert cell_styles(mt, "shared")[0] != "dim"

            down.park_state = None
            down.online = True
            app._refresh_all()
            await pilot.pause(0.1)
            assert state_plain(mt, "only-down") == "active"
            assert cell_styles(mt, "only-down")[0] != "dim"
            assert "green" in str(mt.get_cell("only-down", "state").style) or any(
                "green" in str(span.style)
                for span in mt.get_cell("only-down", "state").spans)
            assert set(app._table_row_keys(mt)) == {"only-down", "only-up", "shared"}
            assert down.models == ["only-down", "shared"]

            down.online = False
            up.online = False
            app._refresh_all()
            await pilot.pause(0.1)
            for model in ("only-down", "only-up", "shared"):
                assert state_plain(mt, model) == "offline", model
                assert state_plain(mt, model) != "active"
                assert cell_styles(mt, model) == ["dim"] * 5
            assert set(app._table_row_keys(mt)) == {"only-down", "only-up", "shared"}

            up.online = True
            app._refresh_all()
            await pilot.pause(0.1)
            assert state_plain(mt, "only-up") == "active"
            assert state_plain(mt, "shared") == "active"
            assert state_plain(mt, "only-down") == "offline"
            assert cell_styles(mt, "only-down")[0] == "dim"
            assert cell_styles(mt, "only-up")[0] != "dim"
    _run(go())


def test_debug_log_newest_first_and_keeps_scroll_position(tmp_path):
    """DEBUG LOG shows newest entries at the top and preserves scroll offset."""
    import logging
    from llmodem.app import LlmodemApp

    async def go():
        reg = Registry(path=Path(tmp_path) / "config.json")
        reg.proxy_host = "127.0.0.1"
        reg.proxy_port = free_port()
        app = LlmodemApp(reg)
        test_log = logging.getLogger("llmodem.test.debug_log")
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.2)
            log_w = app.query_one("#log-widget")

            for i in range(60):
                test_log.info("entry-%03d", i)
            app._refresh_logs()
            await pilot.pause(0.1)

            # Newest entries are at the top; older entries are at the bottom.
            idx_59 = next(i for i, l in enumerate(log_w.lines) if "entry-059" in l)
            idx_00 = next(i for i, l in enumerate(log_w.lines) if "entry-000" in l)
            assert idx_59 < idx_00
            assert log_w.scroll_y == 0

            # Multi-line entry keeps its internal lines top-to-bottom while newer than prior entries.
            test_log.info("trace-head\ntrace-tail")
            app._refresh_logs()
            await pilot.pause(0.1)
            idx_head = next(i for i, l in enumerate(log_w.lines) if "trace-head" in l)
            idx_tail = next(i for i, l in enumerate(log_w.lines) if "trace-tail" in l)
            idx_59 = next(i for i, l in enumerate(log_w.lines) if "entry-059" in l)
            assert idx_head < idx_tail < idx_59
            assert log_w.scroll_y == 0

            # Scroll down to read earlier entries.
            log_w.scroll_to(0, 20, animate=False, immediate=True)
            await pilot.pause(0.1)
            saved_y = log_w.scroll_y
            assert saved_y > 0

            # No new logs -> viewport does not move.
            app._refresh_logs()
            await pilot.pause(0.1)
            assert log_w.scroll_y == saved_y

            # New logs arrive while scrolled down -> viewport shifts by prepended lines
            # so earlier messages stay pinned in view instead of jumping to top/bottom.
            for j in range(5):
                test_log.info("newer-%02d", j)
            app._refresh_logs()
            await pilot.pause(0.1)
            assert log_w.scroll_y == saved_y + 5, (log_w.scroll_y, saved_y)
    _run(go())


def test_add_modal_port_range_and_auto_probe_name(tmp_path, monkeypatch):
    """Entering host:start-end in Add spawns one endpoint per port and hides
    host:port in NAME until a single model is discovered."""
    from llmodem.app import LlmodemApp

    async def fake_check(self, ep):
        return None

    monkeypatch.setattr("llmodem.checker.Checker._check", fake_check)

    async def go():
        reg = Registry(path=Path(tmp_path) / "config.json")
        reg.proxy_host = "127.0.0.1"
        reg.proxy_port = free_port()
        app = LlmodemApp(reg)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.2)
            await pilot.press("n")
            await pilot.pause(0.2)
            modal = app.screen
            modal.query_one("#f-url").value = "10.10.1.101:8888-8890"
            await pilot.pause(0.2)
            preview = str(modal.query_one("#f-preview").render())
            assert "3 endpoints" in preview
            assert modal.query_one("#f-name").value == ""
            await pilot.press("enter")
            await pilot.pause(0.3)

            eps = reg.ordered()
            assert [e.base_url for e in eps] == [
                "http://10.10.1.101:8888/v1",
                "http://10.10.1.101:8889/v1",
                "http://10.10.1.101:8890/v1",
            ]
            assert all(e.auto_name is True for e in eps)

            et = app.query_one("#endpoints-table")
            assert et.get_cell(eps[0].id, "name").plain == "—"
            assert et.get_cell(eps[0].id, "address").plain == "10.10.1.101:8888"

            # Single-model probe resolves the displayed NAME to the model name.
            eps[0].online = True
            eps[0].models = ["Qwen3-Next"]
            assert eps[0].sync_auto_name() is True
            app._refresh_all()
            await pilot.pause(0.1)
            assert et.get_cell(eps[0].id, "name").plain == "Qwen3-Next"
            assert et.get_cell(eps[0].id, "address").plain == "10.10.1.101:8888"

            # Multi-model probe reverts NAME to "—" instead of showing the IP.
            eps[0].models = ["Qwen3-Next", "Other-Model"]
            assert eps[0].sync_auto_name() is True
            app._refresh_all()
            await pilot.pause(0.1)
            assert et.get_cell(eps[0].id, "name").plain == "—"

            # Edit modal leaves #f-name blank for unresolved auto_name, and setting
            # a custom name pins auto_name=False; clearing it resets auto_name=True.
            await pilot.press("e")
            await pilot.pause(0.2)
            edit_modal = app.screen
            assert edit_modal.query_one("#f-name").value == ""
            edit_modal.query_one("#f-name").value = "custom-ep"
            await pilot.press("enter")
            await pilot.pause(0.2)
            assert eps[0].auto_name is False
            assert eps[0].name == "custom-ep"

            await pilot.press("e")
            await pilot.pause(0.2)
            edit_modal = app.screen
            edit_modal.query_one("#f-name").value = ""
            await pilot.press("enter")
            await pilot.pause(0.2)
            assert eps[0].auto_name is True
    _run(go())


def test_models_table_displays_context_size(tmp_path, monkeypatch):
    """MODELS table renders formatted context length (`128k`, `32k`, `—`) and dims offline rows."""
    from llmodem.app import LlmodemApp

    async def fake_check(self, ep):
        return None

    monkeypatch.setattr("llmodem.checker.Checker._check", fake_check)

    async def go():
        reg = Registry(path=Path(tmp_path) / "config.json")
        reg.proxy_host = "127.0.0.1"
        reg.proxy_port = free_port()
        up = reg.add("up", "http://127.0.0.1:18888/v1")
        up.online = True
        up.models = ["m-vllm", "m-llama", "m-unknown"]
        up.model_meta = {
            "m-vllm": {"max_model_len": 131072},
            "m-llama": {"meta": {"n_ctx": 32768}},
        }
        down = reg.add("down", "http://127.0.0.1:18890/v1")
        down.online = False
        down.models = ["m-down"]
        down.model_meta = {"m-down": {"context_length": 65536}}

        app = LlmodemApp(reg)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.3)
            mt = app.query_one("#models-table")
            assert mt.get_cell("m-vllm", "ctx").plain.strip() == "128k"
            assert mt.get_cell("m-llama", "ctx").plain.strip() == "32k"
            assert mt.get_cell("m-unknown", "ctx").plain.strip() == "—"
            assert mt.get_cell("m-down", "ctx").plain.strip() == "64k"
            assert str(mt.get_cell("m-down", "ctx").style) == "dim"
    _run(go())


def test_endpoints_and_models_windows_keep_scroll_and_cursor_on_updates(tmp_path, monkeypatch):
    """ENDPOINTS and MODELS stay at their relative scroll position when values
    change or rows are inserted above the viewport."""
    from llmodem.app import LlmodemApp

    async def fake_check(self, ep):
        return None

    monkeypatch.setattr("llmodem.checker.Checker._check", fake_check)

    async def go():
        reg = Registry(path=Path(tmp_path) / "config.json")
        reg.proxy_host = "127.0.0.1"
        reg.proxy_port = free_port()
        eps = []
        for i in range(35):
            ep = reg.add(f"ep-{i:02d}", f"http://127.0.0.1:{9000 + i}/v1")
            ep.online = True
            ep.latency_ms = 5.0
            ep.models = [f"m-{i:02d}"]
            ep.model_meta = {f"m-{i:02d}": {"max_model_len": 32768}}
            eps.append(ep)

        app = LlmodemApp(reg)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.3)
            et = app.query_one("#endpoints-table")
            mt = app.query_one("#models-table")

            # Keep cursor at row 0 while scrolling both tables down into the middle.
            et.scroll_to(0, 14, animate=False, immediate=True)
            mt.scroll_to(0, 12, animate=False, immediate=True)
            await pilot.pause(0.1)
            ep_saved_y = et.scroll_y
            m_saved_y = mt.scroll_y
            assert ep_saved_y > 0 and et.cursor_row == 0
            assert m_saved_y > 0 and mt.cursor_row == 0

            # Mutate cell values (wider latency, live load, parked state, new ctx)
            # across all rows — scroll offsets and cursors must not jump.
            eps[15].latency_ms = 1234.0
            eps[15].metrics = {"metrics": {"tokens_s": 88.0, "queue": 2.0, "running": 1.0}}
            eps[15].park_state = "parked"
            eps[15].model_meta["m-15"] = {"max_model_len": 131072}
            app._refresh_all()
            await pilot.pause(0.2)
            assert et.scroll_y == ep_saved_y, (et.scroll_y, ep_saved_y)
            assert mt.scroll_y == m_saved_y, (mt.scroll_y, m_saved_y)
            assert et.cursor_row == 0
            assert mt.cursor_row == 0
            assert mt.get_cell("m-15", "ctx").plain.strip() == "128k"

            # A new model appears alphabetically above the scrolled MODELS viewport ->
            # scroll shifts by +1 so the same model rows stay in place.
            eps[0].models = ["a-00", "m-00"]
            app._refresh_all()
            await pilot.pause(0.2)
            assert mt.scroll_y == m_saved_y + 1, (mt.scroll_y, m_saved_y)
            assert mt.cursor_row == 1
    _run(go())
