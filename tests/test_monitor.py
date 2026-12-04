import threading

import monitor
from providers import Snapshot


def _app(**over):
    """An App without __init__, so no config read and no background thread."""
    app = monitor.App.__new__(monitor.App)
    app.timeout = 5.0
    app.interval = 300
    app.provider_cfgs = [{"name": "Bailian Token Plan", "type": "bailian_token_plan"}]
    app.snapshots = []
    app._fail_state = {}
    app._last_good = {}
    app._refresh_lock = threading.Lock()
    app._stop = threading.Event()
    app.icon = None
    app.usage_window = None
    app._last_reload_error = None
    app._bailian_login_running = False
    app._bailian_login_error = None
    for key, value in over.items():
        setattr(app, key, value)
    return app


def _pixels(img):
    getter = getattr(img, "get_flattened_data", None)
    return list(getter() if callable(getter) else img.getdata())


def _window(pct, label="Monthly"):
    return {"label": label, "pct": pct, "reset_ms": None, "primary": True}


# ---------- status ----------

def test_status_thresholds():
    assert monitor._status_of(Snapshot(primary=30.0, ok=True)) == "ok"
    assert monitor._status_of(Snapshot(primary=70.0, ok=True)) == "warn"
    assert monitor._status_of(Snapshot(primary=92.0, ok=True)) == "alert"
    assert monitor._status_of(Snapshot(ok=False)) == "unknown"
    assert monitor._status_of(Snapshot(primary=70.0, ok=False, stale=True)) == "unknown"


def test_usage_fraction_clamps():
    assert monitor._usage_fraction(Snapshot(primary=42.5, ok=True)) == 0.425
    assert monitor._usage_fraction(Snapshot(primary=140.0, ok=True)) == 1.0
    assert monitor._usage_fraction(Snapshot(primary=-5.0, ok=True)) == 0.0
    assert monitor._usage_fraction(Snapshot(ok=False)) is None


# ---------- tray icon ----------

def test_icon_is_64x64_with_transparent_corners():
    img = monitor.render_tray_icon([("X", Snapshot(primary=30.0, ok=True))])
    assert img.size == (64, 64)
    assert img.getpixel((1, 1))[3] == 0
    assert img.getpixel((62, 62))[3] == 0


def test_ok_icon_is_neutral_only():
    img = monitor.render_tray_icon([("X", Snapshot(primary=30.0, ok=True))])
    visible = [p for p in _pixels(img) if p[3] > 0]
    assert visible
    assert all(abs(p[0] - p[1]) <= 16 and abs(p[1] - p[2]) <= 16 for p in visible)


def test_warn_and_alert_icons_carry_a_small_accent():
    warn = monitor.render_tray_icon([("X", Snapshot(primary=70.0, ok=True))])
    amber = [p for p in _pixels(warn) if p[3] > 0 and p[0] > p[1] > p[2] and p[0] - p[2] > 80]
    assert 1 <= len(amber) <= 80

    alert = monitor.render_tray_icon([("X", Snapshot(primary=92.0, ok=True))])
    red = [p for p in _pixels(alert) if p[3] > 0 and p[0] > 180 and p[1] < 120 and p[2] < 120]
    assert 1 <= len(red) <= 80


def test_icon_picks_the_worst_provider_and_handles_no_data():
    img = monitor.render_tray_icon([
        ("low", Snapshot(primary=10.0, ok=True)),
        ("high", Snapshot(primary=95.0, ok=True)),
    ])
    red = [p for p in _pixels(img) if p[3] > 0 and p[0] > 180 and p[1] < 120 and p[2] < 120]
    assert red

    empty = monitor.render_tray_icon([])
    assert empty.size == (64, 64)
    assert not [p for p in _pixels(empty) if p[3] > 0 and p[0] > 180 and p[1] < 120]


# ---------- menu ----------

def _menu_texts(menu):
    return [getattr(item, "text", "") or "" for item in menu.items]


def test_menu_without_bailian_has_no_login_item():
    app = _app(provider_cfgs=[])
    texts = _menu_texts(app._build_menu())
    assert not any("Bailian login" in text for text in texts)
    assert "Show usage" in texts
    assert not any("Bailian Token Plan" in text for text in texts)


def test_menu_offers_login_and_cancel():
    app = _app()
    texts = _menu_texts(app._build_menu())
    assert "Bailian login (browser)" in texts

    app._bailian_login_running = True
    texts = _menu_texts(app._build_menu())
    assert "Cancel login" in texts
    assert not any("Bailian login (browser)" == text for text in texts)


def test_login_args_carry_the_console_site():
    assert monitor._bailian_login_args({}) == ["auth", "login", "--console"]
    assert monitor._bailian_login_args({"console_site": "international"}) == [
        "auth", "login", "--console", "--console-site", "international",
    ]


# ---------- refresh ----------

def test_failed_refresh_keeps_the_last_good_reading(monkeypatch):
    good = Snapshot(primary=23.45, ok=True, windows=[_window(23.45)])
    replies = [good, Snapshot(ok=False, error="boom")]
    monkeypatch.setattr(monitor, "fetch", lambda cfg, timeout: replies.pop(0))

    app = _app()
    app.refresh()
    assert app.snapshots[0][1].ok

    app.refresh()
    snap = app.snapshots[0][1]
    assert not snap.ok
    assert snap.stale
    assert snap.primary == 23.45
    assert snap.windows == good.windows
    assert snap.error == "boom"


def test_repeated_failures_are_throttled(monkeypatch):
    calls = []

    def fake_fetch(cfg, timeout):
        calls.append(1)
        return Snapshot(ok=False, error="boom")

    monkeypatch.setattr(monitor, "fetch", fake_fetch)
    app = _app(provider_cfgs=[{
        "name": "Bailian", "type": "bailian_token_plan", "failure_pause_cycles": 2,
    }])
    for _ in range(4):
        app.refresh()
    assert len(calls) == 2
