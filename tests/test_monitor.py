import json
import threading
from datetime import date, timedelta

import monitor
from providers import DailyUsage, Snapshot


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
    app._refresh_flag_lock = threading.Lock()
    app._stop = threading.Event()
    app.icon = None
    app.usage_window = None
    app._last_reload_error = None
    app._bailian_login_running = False
    app._bailian_login_error = None
    app.daily_usage = {}
    app._daily_fetched_at = 0.0
    app._daily_error = None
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


# ---------- daily usage history ----------

def _zeros():
    return {"total": 0.0, "input": 0.0, "output": 0.0, "cached": 0.0}


def test_merge_daily_keeps_older_days_and_stores_zero_days(monkeypatch):
    saved = []
    monkeypatch.setattr(monitor, "_save_usage_history", lambda days: saved.append(days))
    today = date.today()
    old_day = (today - timedelta(days=45)).isoformat()
    stale_day = (today - timedelta(days=3)).isoformat()
    zero_day = (today - timedelta(days=2)).isoformat()
    app = _app(daily_usage={
        old_day: {"total": 10.0, "input": 4.0, "output": 6.0, "cached": 0.0},
        stale_day: {"total": 999.0, "input": 1.0, "output": 1.0, "cached": 0.0},
    })
    app._merge_daily({
        stale_day: {"total": 50.0, "input": 20.0, "output": 30.0, "cached": 5.0},
        zero_day: _zeros(),
    })
    assert app.daily_usage[old_day]["total"] == 10.0
    assert app.daily_usage[stale_day]["total"] == 50.0
    assert app.daily_usage[zero_day] == _zeros()
    assert saved and saved[-1] == app.daily_usage


def test_merge_daily_drops_days_past_the_history_cap(monkeypatch):
    monkeypatch.setattr(monitor, "_save_usage_history", lambda days: None)
    today = date.today()
    expired = (today - timedelta(days=monitor.HISTORY_MAX_DAYS)).isoformat()
    kept_edge = (today - timedelta(days=monitor.HISTORY_MAX_DAYS - 1)).isoformat()
    recent = (today - timedelta(days=1)).isoformat()
    app = _app(daily_usage={expired: {"total": 9.0, "input": 9.0, "output": 0.0, "cached": 0.0}})
    app._merge_daily({
        kept_edge: {"total": 2.0, "input": 2.0, "output": 0.0, "cached": 0.0},
        recent: {"total": 1.0, "input": 1.0, "output": 0.0, "cached": 0.0},
    })
    assert expired not in app.daily_usage
    assert kept_edge in app.daily_usage
    assert recent in app.daily_usage


def test_merge_daily_ignores_empty_fetch(monkeypatch):
    saved = []
    monkeypatch.setattr(monitor, "_save_usage_history", lambda days: saved.append(days))
    day = date.today().isoformat()
    app = _app(daily_usage={day: {"total": 7.0, "input": 3.0, "output": 4.0, "cached": 0.0}})
    app._merge_daily({})
    assert app.daily_usage[day]["total"] == 7.0
    assert not saved


def test_usage_history_roundtrip_and_bad_file(monkeypatch, tmp_path):
    monkeypatch.setattr(monitor, "_config_dir", lambda: tmp_path)
    assert monitor._load_usage_history() == {}
    day = date.today().isoformat()
    zero_day = (date.today() - timedelta(days=1)).isoformat()
    monitor._save_usage_history({
        day: {"total": 12.0, "input": 5.0, "output": 7.0, "cached": 1.0},
        zero_day: _zeros(),
    })
    days = monitor._load_usage_history()
    assert days[day]["total"] == 12.0
    assert days[zero_day] == _zeros()
    (tmp_path / "usage-history.json").write_text("{not json", encoding="utf-8")
    assert monitor._load_usage_history() == {}


def test_usage_history_ignores_days_from_another_source(monkeypatch, tmp_path):
    monkeypatch.setattr(monitor, "_config_dir", lambda: tmp_path)
    day = date.today().isoformat()
    stale = {day: {"total": 100.0, "input": 40.0, "output": 60.0, "cached": 10.0}}
    (tmp_path / "usage-history.json").write_text(
        json.dumps({"days": stale}), encoding="utf-8",
    )
    assert monitor._load_usage_history() == {}
    (tmp_path / "usage-history.json").write_text(
        json.dumps({"source": "other", "days": stale}), encoding="utf-8",
    )
    assert monitor._load_usage_history() == {}
    (tmp_path / "usage-history.json").write_text(
        json.dumps({"source": monitor.HISTORY_SOURCE, "days": stale}), encoding="utf-8",
    )
    assert monitor._load_usage_history()[day]["total"] == 100.0


def test_refresh_daily_if_due_is_throttled_and_keeps_history_on_failure(monkeypatch):
    saved = []
    monkeypatch.setattr(monitor, "_save_usage_history", lambda days: saved.append(days))
    calls = []
    today = date.today().isoformat()

    def fake_daily(cfg, timeout):
        calls.append(1)
        return DailyUsage(ok=True, days={
            today: {"total": 100.0, "input": 40.0, "output": 60.0, "cached": 10.0},
        })

    monkeypatch.setattr(monitor, "fetch_bailian_daily_usage", fake_daily)
    app = _app()
    app._refresh_daily_if_due()
    assert len(calls) == 1
    assert app.daily_usage[today]["total"] == 100.0
    app._refresh_daily_if_due()
    assert len(calls) == 1  # within DAILY_REFRESH_S

    monkeypatch.setattr(monitor, "fetch_bailian_daily_usage",
                        lambda cfg, timeout: DailyUsage(error="boom"))
    app._daily_fetched_at = 0.0
    app._refresh_daily_if_due()
    assert app.daily_usage[today]["total"] == 100.0
    assert app._daily_error == "boom"
    assert len(saved) == 1


def test_refresh_guarded_runs_daily_fetch_after_quota(monkeypatch):
    order = []
    app = _app()
    monkeypatch.setattr(app, "refresh", lambda: order.append("quota"))
    monkeypatch.setattr(app, "_refresh_daily_if_due", lambda: order.append("daily"))
    app._refreshing = True
    app._refresh_pending = False
    app._refresh_guarded()
    assert order == ["quota", "daily"]
    assert app._refreshing is False
