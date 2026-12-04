import threading
import time

import ui
from providers import Snapshot


class _StubApp:
    def __init__(self, snapshots):
        self.snapshots = snapshots
        self._last_reload_error = None
        self._bailian_login_running = False
        self._bailian_login_error = None
        self.provider_cfgs = [{"name": "Bailian Token Plan", "type": "bailian_token_plan"}]

    def _bailian_cfg(self):
        return self.provider_cfgs[0]


def _card(app):
    card = ui.UsageWindow.__new__(ui.UsageWindow)
    card.app = app
    card._visible = False
    card._window = None
    return card


def _window(pct, reset_ms=None):
    return {"label": "Monthly", "pct": pct, "reset_ms": reset_ms, "primary": True}


# ---------- formatting ----------

def test_reset_in():
    assert ui.reset_in(None) == ""
    assert ui.reset_in((time.time() - 10) * 1000) == "soon"
    assert ui.reset_in((time.time() + 3 * 86400 + 7200) * 1000) == "3d 2h"
    assert ui.reset_in((time.time() + 2 * 3600 + 600) * 1000) == "2h 10m"
    assert ui.reset_in((time.time() + 300) * 1000) == "5m"


def test_reset_at():
    assert ui.reset_at(None) == ""
    stamp = ui.reset_at(1_700_000_000_000)
    assert len(stamp) == 16 and stamp[4] == "-" and stamp[10] == " "


# ---------- card state ----------

def test_state_reports_thresholds():
    snap = Snapshot(primary=20.0, ok=True, windows=[_window(20.0)])
    state = _card(_StubApp([("Bailian Token Plan", snap)])).state()
    assert state["thresholds"] == {"warn": 60.0, "alert": 85.0}
    assert "eta" not in state


def test_state_surfaces_the_reason_a_provider_is_hidden():
    snap = Snapshot(
        ok=False,
        hidden=True,
        error="no Bailian console session; run: bl auth login --console",
    )
    state = _card(_StubApp([("Bailian Token Plan", snap)])).state()
    assert state["ok"] is False
    assert state["stale"] is False
    assert "bl auth login" in state["error"]
    assert state["name"] == "Bailian Token Plan"
    assert state["windows"] == []


def test_state_keeps_windows_when_the_reading_is_stale():
    snap = Snapshot(
        primary=23.45, ok=False, stale=True, error="boom", windows=[_window(23.45)],
    )
    state = _card(_StubApp([("Bailian Token Plan", snap)])).state()
    assert state["ok"] is False
    assert state["stale"] is True
    assert state["windows"][0]["label"] == "Monthly"
    assert state["error"] == "boom"


def test_state_reports_no_provider():
    state = _card(_StubApp([])).state()
    assert state["ok"] is False
    assert state["message"] == "No provider configured"
    assert state["windows"] == []


# ---------- card behaviour ----------

def test_show_before_ready_defers_to_the_main_thread():
    card = ui.UsageWindow.__new__(ui.UsageWindow)
    card._ready = False
    card._visible = False
    card._window = None
    card._want_show = threading.Event()

    card.show()

    assert card._want_show.is_set()
    assert card._window is None


def test_details_url_override(monkeypatch):
    opened = []
    monkeypatch.setattr(ui.webbrowser, "open", lambda url: opened.append(url))
    app = _StubApp([])
    app.provider_cfgs = [{
        "name": "Bailian Token Plan",
        "type": "bailian_token_plan",
        "details_url": "https://example.test/plan",
    }]

    _card(app).open_details()

    assert opened == ["https://example.test/plan"]


def test_default_details_url_points_at_the_bailian_console():
    assert ui.DEFAULT_DETAILS_URL.startswith("https://bailian.console.aliyun.com/")
