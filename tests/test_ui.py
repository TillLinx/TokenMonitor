from datetime import date, timedelta

import ui
from providers import Snapshot


class _StubApp:
    def __init__(self, snapshots):
        self.snapshots = snapshots
        self._last_reload_error = None
        self._bailian_login_running = False
        self._bailian_login_error = None
        self.provider_cfgs = [{"name": "Bailian Token Plan", "type": "bailian_token_plan"}]

    def is_stopping(self):
        return False

    def _bailian_cfg(self):
        return self.provider_cfgs[0]


def _card(app):
    card = ui.UsageWindow.__new__(ui.UsageWindow)
    card.app = app
    card._visible = False
    card._hwnd = 0
    card._destroyed = False
    card._pending_show = False
    return card


def _window(pct, reset_ms=None):
    return {"label": "Monthly", "pct": pct, "reset_ms": reset_ms, "primary": True}


def _state(ok=True, pct=34.56, windows=None, error=None, login_running=False,
           details=True, stale=False, message="", addon=None):
    if windows is None:
        windows = [{
            "label": "Monthly", "pct": pct, "primary": True,
            "resetIn": "12d 3h", "resetAt": "2026-12-16 23:59",
        }]
    return {
        "ok": ok, "stale": stale, "name": "Bailian Token Plan",
        "error": error, "message": message, "windows": windows,
        "addon": addon,
        "thresholds": {"warn": 60.0, "alert": 85.0},
        "loginRunning": login_running, "loginError": None, "hasDetails": details,
    }


def _pixels(img):
    getter = getattr(img, "get_flattened_data", None)
    return list(getter() if callable(getter) else img.getdata())


def _count_color(img, color, y, x0=20, x1=344, tol=8):
    px = img.load()
    count = 0
    for x in range(x0, x1):
        r, g, b = px[x, y]
        if abs(r - color[0]) <= tol and abs(g - color[1]) <= tol and abs(b - color[2]) <= tol:
            count += 1
    return count


# ---------- formatting ----------

def test_reset_in(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr(ui.time, "time", lambda: now)
    assert ui.reset_in(None) == ""
    assert ui.reset_in((now - 10) * 1000) == "soon"
    assert ui.reset_in((now + 3 * 86400 + 7200) * 1000) == "3d 2h"
    assert ui.reset_in((now + 2 * 3600 + 600) * 1000) == "2h 10m"
    assert ui.reset_in((now + 300) * 1000) == "5m"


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


# ---------- lifecycle ----------

def test_show_before_the_window_exists_defers_to_start():
    card = _card(_StubApp([]))
    card.show()
    assert card._visible is True
    assert card._pending_show is True


def test_low_and_high_words_are_signed():
    assert ui._lo(0xFFFF) == -1
    assert ui._hi(0xFFFF0000) == -1
    assert ui._lo(123) == 123


# ---------- rendering ----------

def test_render_card_has_the_expected_size_and_background():
    res = ui.render_card(_state())
    assert res.image.size == (ui.CARD_WIDTH, ui.CARD_HEIGHT)
    assert res.image.getpixel((0, 0)) == (32, 32, 32)
    assert res.image.getpixel((ui.CARD_WIDTH - 1, ui.CARD_HEIGHT - 1)) == (32, 32, 32)


def test_state_formats_the_active_addon_package():
    snap = Snapshot(
        primary=100.0, ok=True, windows=[_window(100.0)],
        addon={
            "count": 1, "total": 20000.0, "remaining": 14743.84,
            "expires_ms": 1799942400000,
        },
    )
    state = _card(_StubApp([("Bailian Token Plan", snap)])).state()
    addon = state["addon"]
    assert addon["count"] == 1
    assert addon["remaining"] == 14743.84
    assert addon["leftPct"] == 73.72
    assert addon["expiresAt"]


def test_render_card_includes_the_addon_badge():
    addon = {
        "count": 1, "total": 20000.0, "remaining": 14743.84, "leftPct": 73.72,
        "expiresIn": "32d", "expiresAt": "2027-01-15 00:00",
    }
    res = ui.render_card(_state(pct=100.0, addon=addon))
    assert res.image.size == (ui.CARD_WIDTH, ui.CARD_HEIGHT)
    px = res.image.load()
    ink = sum(1 for x in range(180, 344) for y in range(48, 61)
              if max(px[x, y]) > 90)
    assert ink > 40


def test_render_card_bar_follows_the_used_percentage():
    empty = ui.render_card(_state(pct=0.0)).image
    half = ui.render_card(_state(pct=50.0)).image
    near_full = ui.render_card(_state(pct=58.0)).image
    teal = ui._INFO
    counts = [_count_color(img, teal, 155) for img in (empty, half, near_full)]
    assert counts[0] == 0
    assert 0 < counts[1] < counts[2]
    assert counts[2] > 95
    warm = ui.render_card(_state(pct=70.0)).image
    assert _count_color(warm, ui._AMBER, 155) > 100


def test_bar_has_no_internal_seams():
    # Pillow's rounded_rectangle drops a 1px column at some small widths;
    # every filled segment must be solid red, with the dark gap only between
    # segments (a red-half-red-red pattern means an internal seam).
    img = ui.render_card(_state(pct=93.88)).image
    px = img.load()
    y = 155
    def red(p):
        return p[0] > 150 and p[1] < 120 and p[2] < 120
    def dark(p):
        return max(p) < 90
    for x in range(21, 343):
        if red(px[x - 1, y]) and red(px[x + 1, y]) and not red(px[x, y]) and not dark(px[x, y]):
            raise AssertionError(f"internal seam at x={x}: {px[x, y]}")


def test_error_state_offers_login_and_reports_the_action_rect():
    res = ui.render_card(_state(
        ok=False, windows=[], error="console session expired; run: bl auth login --console",
    ))
    assert res.action_kind == "login"
    assert res.action_rect is not None
    x0, y0, x1, y1 = res.action_rect
    assert y0 == 128 and y1 == 166
    assert _count_color(res.image, ui._MINT, (y0 + y1) // 2, x0, x1) > 250


def test_login_in_progress_shows_no_action_button():
    res = ui.render_card(_state(
        ok=False, windows=[], error="console session expired", login_running=True,
    ))
    assert res.action_rect is None
    # Only the footer details button may carry mint pixels.
    assert _count_color(res.image, ui._MINT, 160) == 0


def test_provider_without_details_hides_the_mint_button():
    res = ui.render_card(_state(details=False))
    assert _count_color(res.image, ui._MINT, ui._FOOTER_TOP + 20) == 0


def test_scroll_only_moves_the_content_area():
    windows = [
        {"label": "5-hour", "pct": 12.34, "primary": False, "resetIn": "3h", "resetAt": ""},
        {"label": "Daily", "pct": 28.9, "primary": False, "resetIn": "8h", "resetAt": ""},
        {"label": "Monthly", "pct": 34.56, "primary": True, "resetIn": "12d", "resetAt": ""},
    ]
    top = ui.render_card(_state(windows=windows))
    down = ui.render_card(_state(windows=windows), scroll=60)
    assert top.content_height > ui._CONTENT_H
    footer_top = top.image.crop((0, ui._FOOTER_TOP, ui.CARD_WIDTH, ui.CARD_HEIGHT))
    footer_down = down.image.crop((0, ui._FOOTER_TOP, ui.CARD_WIDTH, ui.CARD_HEIGHT))
    assert list(_pixels(footer_top)) == list(_pixels(footer_down))
    content_top = top.image.crop((ui._PAD_X, ui._CONTENT_TOP, ui._PAD_X + ui._CONTENT_W, ui._CONTENT_BOTTOM))
    content_down = down.image.crop((ui._PAD_X, ui._CONTENT_TOP, ui._PAD_X + ui._CONTENT_W, ui._CONTENT_BOTTOM))
    assert list(_pixels(content_top)) != list(_pixels(content_down))


# ---------- details ----------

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


# ---------- heatmap ----------

def _heat_state(daily):
    state = _state(pct=10.0)
    state["daily"] = daily
    return state


def test_state_carries_daily_usage():
    snap = Snapshot(primary=20.0, ok=True, windows=[_window(20.0)])
    app = _StubApp([("Bailian Token Plan", snap)])
    app.daily_usage = {"2026-12-23": {"total": 1.0, "input": 1.0, "output": 0.0, "cached": 0.0}}
    state = _card(app).state()
    assert state["daily"] == app.daily_usage


def test_fmt_tokens_and_cache_hit():
    assert ui._fmt_tokens(450) == "450"
    assert ui._fmt_tokens(999.6) == "1K"
    assert ui._fmt_tokens(29500) == "29.5K"
    assert ui._fmt_tokens(394508) == "394.5K"
    assert ui._fmt_tokens(999_600) == "1M"
    assert ui._fmt_tokens(1_500_000) == "1.5M"
    today = date(2026, 12, 23)
    daily = {
        "2026-12-23": {"total": 100, "input": 100, "output": 0, "cached": 25},
        "2026-12-22": {"total": 100, "input": 0, "output": 100, "cached": 0},
        "2026-10-01": {"total": 100, "input": 100, "output": 0, "cached": 100},
    }
    assert ui._cache_hit_pct(daily, today) == 25.0
    assert ui._cache_hit_pct({}, today) is None
    assert ui._heat_level(0, 100) == 0
    assert ui._heat_level(100, 100) == 4


def test_heatmap_renders_levels_no_data_and_zero_usage():
    today = date.today()
    yesterday = today - timedelta(days=1)
    zero_day = today - timedelta(days=2)
    uncovered_day = today - timedelta(days=60)
    daily = {
        today.isoformat(): {"total": 100000.0, "input": 40000.0,
                            "output": 60000.0, "cached": 20000.0},
        yesterday.isoformat(): {"total": 1000.0, "input": 500.0,
                                "output": 500.0, "cached": 0.0},
        zero_day.isoformat(): {"total": 0.0, "input": 0.0,
                               "output": 0.0, "cached": 0.0},
    }
    res = ui.render_card(_heat_state(daily))
    by_day = {day: (x0, y0, x1, y1) for x0, y0, x1, y1, day in res.heat_cells}
    assert today.isoformat() in by_day
    assert uncovered_day.isoformat() in by_day
    px = res.image.load()

    def center(day):
        x0, y0, _x1, _y1 = by_day[day]
        return px[x0 + 5, y0 + 5]

    assert center(today.isoformat()) == ui._MINT
    assert center(yesterday.isoformat()) == ui._HEAT_LEVELS[1]
    assert center(zero_day.isoformat()) == ui._HEAT_LEVELS[0]
    assert center(uncovered_day.isoformat()) == ui._HEAT_EMPTY


def test_heatmap_hover_swaps_header_detail():
    today = date.today()
    day = today.isoformat()
    state = _heat_state(
        {day: {"total": 188744.0, "input": 62081.0, "output": 126215.0, "cached": 25856.0}},
    )
    normal = ui.render_card(state).image
    hovered = ui.render_card(state, hot_day=day).image
    header = (ui._PAD_X, ui._HEAT_HEADER_Y - 16, ui.CARD_WIDTH - ui._PAD_X, ui._HEAT_HEADER_Y)
    assert _pixels(normal.crop(header)) != _pixels(hovered.crop(header))


def test_heatmap_without_history_draws_an_empty_grid():
    res = ui.render_card(_state())
    assert len(res.heat_cells) > 100
    px = res.image.load()
    x0, y0, _x1, _y1, _day = res.heat_cells[0]
    assert px[x0 + 5, y0 + 5] == ui._HEAT_EMPTY


def test_heat_day_hit_test_and_footer_hover_coordinates():
    today = date.today()
    res = ui.render_card(_heat_state({
        today.isoformat(): {"total": 10.0, "input": 10.0, "output": 0.0, "cached": 0.0},
    }))
    card = _card(_StubApp([]))
    card._heat_cells = res.heat_cells
    card._action_rect = None
    card._has_details = True
    x0, y0, _x1, _y1, day = next(c for c in res.heat_cells if c[4] == today.isoformat())
    assert card._heat_day_at(x0 + 2, y0 + 2) == day
    assert card._heat_day_at(0, 0) is None
    assert card._hover_at(ui._PAD_X + 10, ui._FOOTER_TOP + 20) == "refresh"
    assert card._hover_at(ui._DETAILS_LEFT + 10, ui._FOOTER_TOP + 20) == "details"