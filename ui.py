"""Frameless native usage card for the tray widget.

The card is a borderless topmost window drawn with Pillow and blitted through
GDI. It deliberately uses no browser engine: a WebView2 card costs seconds of
first-open latency and hundreds of megabytes of resident memory, and none of
that is released while the window stays hidden. A 364x414 bitmap card opens
instantly and keeps the process near its tray-only footprint.

The page-style state API is preserved (``state()``), so the tray code and tests
do not care how the pixels are produced.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import math
import re
import threading
import time
import webbrowser
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont, ImageWin

from providers import ALERT_PCT, WARN_PCT

log = logging.getLogger("tokenmonitor")

CARD_WIDTH = 364
DEFAULT_DETAILS_URL = (
    "https://bailian.console.aliyun.com/cn-beijing/subscription/token-plan/personal?commonbuy=1"
)

# ----- card palette / metrics (ported from the former HTML card) -----
_BG = (32, 32, 32)
_TEXT = (245, 245, 245)
_MUTED = (166, 166, 166)
_PROVIDER = (170, 177, 189)
_HEAD = (223, 228, 236)
_LINE = (58, 58, 58)
_TRACK = (58, 58, 58)
_RESET = (200, 200, 200)
_ERROR = (241, 163, 163)
_MINT = (102, 227, 180)
_MINT_HOVER = (123, 240, 194)
_DARK = (11, 21, 18)
_WHITE = (255, 255, 255)
_AMBER = (245, 158, 11)
_RED = (239, 68, 68)
_INFO = (94, 234, 212)
# Heatmap: no-data cells, then in-coverage zero usage followed by four
# usage levels (same teal hue, rising lightness; top level is the card mint).
_HEAT_EMPTY = (33, 39, 38)
_HEAT_LEVELS = (
    (44, 54, 52),
    (33, 80, 67),
    (45, 126, 104),
    (68, 178, 145),
    _MINT,
)
_HEAT_CURSOR = (190, 200, 196)

_PAD_X = 20
_CONTENT_TOP = 75
_CONTENT_W = 324
_CONTENT_H = 120
_CONTENT_BOTTOM = _CONTENT_TOP + _CONTENT_H
_SEGMENTS = 40
_SEG_GAP = 3

# Fixed heatmap band between the scrollable content and the footer. The
# 20-week grid fills the content width exactly, so its left/right margins
# match the text column above (_PAD_X on both sides).
_HEAT_WEEKS = 20
_HEAT_CELL = 10.5
_HEAT_GAP = 6
_HEAT_STRIDE = _HEAT_CELL + _HEAT_GAP
_HEAT_GRID_W = _CONTENT_W
_HEAT_GRID_H = 110
_HEAT_X = _PAD_X
_HEAT_LINE_Y = _CONTENT_BOTTOM + 10
_HEAT_HEADER_Y = _HEAT_LINE_Y + 17
_HEAT_TOP = _HEAT_HEADER_Y + 6
_HEAT_LABELS_Y = _HEAT_TOP + _HEAT_GRID_H + 14
_FOOTER_TOP = _HEAT_LABELS_Y + 10
_FOOTER_H = 40
_DETAILS_LEFT = 70
_DETAILS_RIGHT = CARD_WIDTH - _PAD_X
CARD_HEIGHT = _FOOTER_TOP + _FOOTER_H + 14
# Measured by dragging the real window on the user's display: the window
# right/bottom sits 1px/2px past the work-area edge, so the visible card
# ends flush with the screen/taskbar edge.
ANCHOR_RIGHT_GAP = CARD_WIDTH - 1
ANCHOR_BOTTOM_GAP = CARD_HEIGHT - 2

# Shapes are drawn at 2x and downsampled, so rounded corners and 1px
# strokes stay smooth at the exact 96-DPI card size.
_S = 2

_FONT_DIR = Path("C:/Windows/Fonts")
_FONTS: dict[tuple[str, int | float], ImageFont.FreeTypeFont] = {}


def _font(weight: str, size: int | float) -> ImageFont.FreeTypeFont:
    key = (weight, size)
    cached = _FONTS.get(key)
    if cached is not None:
        return cached
    name = "seguisb.ttf" if weight == "semibold" else "segoeui.ttf"
    try:
        font = ImageFont.truetype(str(_FONT_DIR / name), size)
    except OSError:
        font = ImageFont.load_default()
    _FONTS[key] = font
    return font


# ---------- formatting ----------

def _span(seconds: float) -> str:
    if seconds <= 0:
        return "soon"
    secs = int(seconds)
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {mins}m" if mins else f"{hours}h"
    if mins:
        return f"{mins}m"
    return "soon"


def reset_in(reset_ms: float | None) -> str:
    if not reset_ms:
        return ""
    return _span(reset_ms / 1000.0 - time.time())


def reset_at(reset_ms: float | None) -> str:
    if not reset_ms:
        return ""
    try:
        return datetime.fromtimestamp(reset_ms / 1000.0).strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return ""


def _pick_snapshot(app: Any) -> tuple[str | None, Any]:
    visible = [(name, snap) for name, snap in getattr(app, "snapshots", []) if not snap.hidden]
    for name, snap in visible:
        if snap.windows:
            return name, snap
    return visible[0] if visible else (None, None)


# ---------- drawing helpers ----------

def _box(x0: float, y0: float, x1: float, y1: float) -> tuple[float, float, float, float]:
    """CSS-style box (right/bottom edge is covered) on the 2x layer."""
    return (x0 * _S, y0 * _S, x1 * _S, y1 * _S)


def _rr(draw: ImageDraw.ImageDraw, box: tuple[float, float, float, float],
        radius: float, fill: Any = None, outline: Any = None, width: int = 1) -> None:
    draw.rounded_rectangle(
        _box(*box), radius=radius * _S, fill=fill, outline=outline,
        width=max(1, int(round(width * _S))),
    )


def _ellipse(draw: ImageDraw.ImageDraw, box: tuple[float, float, float, float],
             fill: Any = None, outline: Any = None, width: int = 1) -> None:
    draw.ellipse(
        _box(*box), fill=fill, outline=outline,
        width=max(1, int(round(width * _S))),
    )


def _line(draw: ImageDraw.ImageDraw, points: list[tuple[float, float]],
          fill: Any, width: float = 1) -> None:
    draw.line([(x * _S, y * _S) for x, y in points], fill=fill,
              width=max(1, int(round(width * _S))), joint="curve")


def _state_color(pct: float, thresholds: dict[str, Any]) -> tuple[int, int, int]:
    try:
        alert = float(thresholds.get("alert", ALERT_PCT))
        warn = float(thresholds.get("warn", WARN_PCT))
    except (TypeError, ValueError):
        alert, warn = ALERT_PCT, WARN_PCT
    if pct >= alert:
        return _RED
    if pct >= warn:
        return _AMBER
    return _INFO


def _wrap(text: str, font: ImageFont.FreeTypeFont, width: int) -> list[str]:
    """Word-wrap, splitting tokens that are wider than the line."""
    lines: list[str] = []
    current = ""
    for word in str(text).split():
        trial = f"{current} {word}".strip()
        if font.getlength(trial) <= width:
            current = trial
            continue
        if current:
            lines.append(current)
            current = ""
        while font.getlength(word) > width:
            cut = len(word)
            while cut > 1 and font.getlength(word[:cut]) > width:
                cut -= 1
            lines.append(word[:cut])
            word = word[cut:]
        current = word
    if current:
        lines.append(current)
    return lines or [""]


def _paste(img: Image.Image, x: int, y: int, w: int, h: int,
           draw_fn: Any, bg: tuple[int, int, int] = _BG) -> None:
    """Draw a small shape layer at 2x and paste it back 1:1."""
    patch = Image.new("RGB", (w * _S, h * _S), bg)
    draw_fn(ImageDraw.Draw(patch))
    img.paste(patch.resize((w, h), Image.Resampling.BOX), (x, y))


def _draw_refresh(layer: ImageDraw.ImageDraw, hover: bool) -> None:
    """Circular refresh button, local 40x40 coordinates."""
    _ellipse(layer, (0, 0, 40, 40),
             fill=(44, 44, 44) if hover else None, outline=_LINE, width=1)
    color = _WHITE if hover else (201, 208, 218)
    cx = cy = 20.0
    r = 6.375
    layer.arc(
        ((cx - r) * _S, (cy - r) * _S, (cx + r) * _S, (cy + r) * _S),
        start=0, end=315, fill=color, width=max(1, int(round(1.5 * _S))),
    )
    _line(layer, [(26.4, 14.4), (26.4, 18.9), (21.9, 18.9)], color, 1.5)


def _draw_details(layer: ImageDraw.ImageDraw, hover: bool) -> None:
    """Mint details button, local 274x40 coordinates."""
    _rr(layer, (0, 0, 274, 40), radius=10, fill=_MINT_HOVER if hover else _MINT)


def _draw_bar(draw: ImageDraw.ImageDraw, y: float, pct: float,
              thresholds: dict[str, Any]) -> None:
    filled = max(0, min(_SEGMENTS, int(round(pct / 100.0 * _SEGMENTS))))
    color = _state_color(pct, thresholds)
    # Integer boxes on the 2x layer. Fractional segment widths made Pillow
    # leave 1px seams inside segments and merge others; the widths are
    # distributed (5/6px at 1x) so every gap is exactly 3px.
    total = _CONTENT_W * _S
    gap = _SEG_GAP * _S
    usable = total - (_SEGMENTS - 1) * gap
    y0 = y * _S
    y1 = (y + 12) * _S - 1
    edge = 0
    for i in range(_SEGMENTS):
        nxt = (i + 1) * usable // _SEGMENTS
        width = nxt - edge
        x0 = i * gap + edge
        x1 = x0 + width - 1
        # Plain rectangles: Pillow's rounded_rectangle drops a 1px column
        # for small segment widths (e.g. 11px at radius 4), which showed
        # through as a dark line inside each segment.
        draw.rectangle((x0, y0, x1, y1), fill=color if i < filled else _TRACK)
        edge = nxt


def _blend(bg: tuple[int, int, int], color: tuple[int, int, int],
           alpha: float) -> tuple[int, int, int]:
    return tuple(int(round(b + (c - b) * alpha)) for b, c in zip(bg, color))


def _draw_dot(layer: ImageDraw.ImageDraw, cx: float, cy: float,
              color: tuple[int, int, int]) -> None:
    """7px status dot with the former card's soft box-shadow glow."""
    _ellipse(layer, (cx - 7, cy - 7, cx + 7, cy + 7), fill=_blend(_BG, color, 14 / 255))
    _ellipse(layer, (cx - 3.5, cy - 3.5, cx + 3.5, cy + 3.5), fill=color)


# ---------- heatmap ----------

def _fmt_tokens(value: float) -> str:
    if value >= 999_500:
        text = f"{value / 1_000_000:.2f}".rstrip("0").rstrip(".")
        return f"{text}M"
    if value >= 999.5:
        text = f"{value / 1000:.1f}".rstrip("0").rstrip(".")
        return f"{text}K"
    return f"{int(round(value))}"


def _heat_level(value: float, max_value: float) -> int:
    if value <= 0 or max_value <= 0:
        return 0
    # Square-root spacing keeps single small days visible next to a peak.
    ratio = math.sqrt(value / max_value)
    if ratio <= 0.25:
        return 1
    if ratio <= 0.5:
        return 2
    if ratio <= 0.75:
        return 3
    return 4


def _short_day(day: date, today: date) -> str:
    text = f"{day.strftime('%b')} {day.day}"
    if day.year != today.year:
        text += f", {day.year}"
    return text


def _cache_hit_pct(daily: dict[str, Any], today: date) -> float | None:
    first = (today - timedelta(days=29)).isoformat()
    last = today.isoformat()
    inputs = cached = 0.0
    for day, entry in daily.items():
        if not isinstance(entry, dict) or not (first <= str(day) <= last):
            continue
        inputs += float(entry.get("input") or 0.0)
        cached += float(entry.get("cached") or 0.0)
    if inputs <= 0:
        return None
    return cached / inputs * 100.0


def _draw_heatmap(img: Image.Image, state: dict[str, Any],
                  hot_day: str | None) -> list[tuple[int, int, int, int, str]]:
    """Draw the fixed daily-token heatmap band; returns card-space hit rects."""
    draw = ImageDraw.Draw(img)
    daily = state.get("daily") or {}
    if not isinstance(daily, dict):
        daily = {}
    today = date.today()
    this_monday = today - timedelta(days=today.weekday())
    first_monday = this_monday - timedelta(weeks=_HEAT_WEEKS - 1)

    entries: dict[tuple[int, int], tuple[date, dict[str, Any] | None, float]] = {}
    max_total = 0.0
    for col in range(_HEAT_WEEKS):
        for row in range(7):
            day = first_monday + timedelta(days=col * 7 + row)
            entry = daily.get(day.isoformat()) if day <= today else None
            entry = entry if isinstance(entry, dict) else None
            total = float(entry.get("total") or 0.0) if entry is not None else 0.0
            entries[(col, row)] = (day, entry, total)
            if entry is not None and total > max_total:
                max_total = total

    patch = Image.new("RGB", (_HEAT_GRID_W * _S, _HEAT_GRID_H * _S), _BG)
    pd = ImageDraw.Draw(patch)
    cell2 = int(round(_HEAT_CELL * _S))
    stride2 = int(round(_HEAT_STRIDE * _S))
    cells: list[tuple[int, int, int, int, str]] = []
    for (col, row), (day, entry, total) in entries.items():
        x0 = col * stride2
        y0 = row * stride2
        color = (
            _HEAT_LEVELS[_heat_level(total, max_total)]
            if entry is not None else _HEAT_EMPTY
        )
        box = (x0, y0, x0 + cell2 - 1, y0 + cell2 - 1)
        pd.rounded_rectangle(box, radius=3 * _S, fill=color)
        iso = day.isoformat()
        if day <= today:
            cx0 = _HEAT_X + int(round(col * _HEAT_STRIDE))
            cy0 = _HEAT_TOP + int(round(row * _HEAT_STRIDE))
            cx1 = min(
                _HEAT_X + int(round((col + 1) * _HEAT_STRIDE)) - 1,
                _HEAT_X + _HEAT_GRID_W - 1,
            )
            cy1 = min(
                _HEAT_TOP + int(round((row + 1) * _HEAT_STRIDE)) - 1,
                _HEAT_TOP + _HEAT_GRID_H - 1,
            )
            cells.append((cx0, cy0, cx1, cy1, iso))
        if hot_day == iso:
            pd.rounded_rectangle(box, radius=3 * _S, outline=_HEAT_CURSOR, width=_S)
    img.paste(
        patch.resize((_HEAT_GRID_W, _HEAT_GRID_H), Image.Resampling.BOX),
        (_HEAT_X, _HEAT_TOP),
    )

    f11 = _font("regular", 11)
    f12s = _font("semibold", 12)
    draw.line(
        [(_PAD_X, _HEAT_LINE_Y), (CARD_WIDTH - _PAD_X, _HEAT_LINE_Y)],
        fill=(51, 51, 51), width=1,
    )

    if hot_day:
        try:
            day = date.fromisoformat(str(hot_day))
        except ValueError:
            day = None
        if day is not None:
            left_text = _short_day(day, today)
            iso = day.isoformat()
            entry = daily.get(iso) if isinstance(daily.get(iso), dict) else None
            if entry is None or day > today:
                right_text = "No data"
            elif float(entry.get("total") or 0.0) <= 0:
                right_text = "No usage"
            else:
                total = float(entry.get("total") or 0.0)
                right_text = f"{_fmt_tokens(total)} tokens"
                inputs = float(entry.get("input") or 0.0)
                cached = float(entry.get("cached") or 0.0)
                if inputs > 0:
                    right_text += f" · cache hit {cached / inputs * 100:.0f}%"
        else:
            hot_day = None
    if not hot_day:
        left_text = "Daily tokens"
        hit = _cache_hit_pct(daily, today)
        right_text = f"30d cache hit {hit:.0f}%" if hit is not None else "Cache hit —"
    draw.text((_PAD_X - 1, _HEAT_HEADER_Y), left_text, font=f12s, fill=_HEAD, anchor="ls")
    draw.text((CARD_WIDTH - _PAD_X, _HEAT_HEADER_Y), right_text, font=f11, fill=_MUTED, anchor="rs")

    labels: list[tuple[int, str]] = []
    seen: set[tuple[int, int]] = set()
    for col in range(_HEAT_WEEKS):
        monday = first_monday + timedelta(days=col * 7)
        for offset in range(7):
            day = monday + timedelta(days=offset)
            if day > today:
                break
            key = (day.year, day.month)
            if day.day == 1 and key not in seen:
                seen.add(key)
                labels.append((col, day.strftime("%b")))
    if not labels or labels[0][0] >= 3:
        key = (first_monday.year, first_monday.month)
        if key not in seen:
            labels.insert(0, (0, first_monday.strftime("%b")))
    for col, label in labels:
        draw.text(
            (int(round(_HEAT_X + col * _HEAT_STRIDE)), _HEAT_LABELS_Y),
            label, font=f11, fill=_MUTED, anchor="ls",
        )
    return cells


@dataclass
class CardImage:
    image: Image.Image
    content_height: int
    action_rect: tuple[int, int, int, int] | None = None
    action_kind: str | None = None
    heat_cells: list[tuple[int, int, int, int, str]] = field(default_factory=list)


# ---------- card renderer ----------

def _content(state: dict[str, Any], hover: str | None,
             scroll: int) -> tuple[Image.Image, int, tuple[int, int, int, int] | None, str | None]:
    windows = state.get("windows") or []
    primary_idx = None
    for idx, item in enumerate(windows):
        if item.get("primary"):
            primary_idx = idx
            break
    if primary_idx is None and windows:
        primary_idx = 0
    primary = windows[primary_idx] if primary_idx is not None else None
    has_data = bool(primary and (state.get("ok") or state.get("stale")))
    thresholds = state.get("thresholds") or {}

    width = _CONTENT_W
    img = Image.new("RGB", (width, 512), _BG)
    d = ImageDraw.Draw(img)

    f12 = _font("regular", 12)
    f12s = _font("semibold", 12)
    f11 = _font("regular", 11)
    f13 = _font("regular", 13)
    f13s = _font("semibold", 13)
    f32 = _font("semibold", 32)

    content_end = 16
    action_rect: tuple[int, int, int, int] | None = None
    action_kind: str | None = None

    if has_data:
        pct = float(primary.get("pct") or 0.0)
        remaining = max(0.0, 100.0 - pct)
        d.text((-1, 13), "Plan Credits", font=f12s, fill=_HEAD, anchor="ls")
        d.text((width, 13), f"Remaining {remaining:.2f}%", font=f11, fill=_MUTED, anchor="rs")
        number = f"{pct:.2f}"
        d.text((-1, 55), number, font=f32, fill=_WHITE, anchor="ls")
        unit_x = d.textlength(number, font=f32) + 3
        d.text((unit_x - 1, 55), "% used", font=f13, fill=_MUTED, anchor="ls")
        used, total = primary.get("used"), primary.get("total")
        if used is not None and total:
            d.text((width, 55), f"{used:,.0f} / {total:,.0f}",
                   font=f13, fill=_MUTED, anchor="rs")
        _paste(img, 0, 74, width, 12,
               lambda pd: _draw_bar(pd, 0.0, pct, thresholds))

        reset_in_text = primary.get("resetIn") or ""
        reset_at_text = primary.get("resetAt") or ""
        if reset_in_text:
            reset_text = f"Resets in {reset_in_text}"
            if reset_at_text:
                reset_text += f" \u00b7 {reset_at_text}"
        elif reset_at_text:
            reset_text = f"Resets {reset_at_text}"
        else:
            reset_text = "Reset time unavailable"
        d.text((-1, 107), reset_text, font=_font("regular", 11.5), fill=_RESET, anchor="ls")
        content_end = 110

        others = [w for i, w in enumerate(windows) if i != primary_idx]
        if others:
            block_top = content_end + 12
            d.line([(0, block_top), (width, block_top)], fill=(51, 51, 51), width=1)
            row_top = block_top + 10
            for i, item in enumerate(others):
                if i:
                    row_top += 6
                d.text((-1, row_top + 13), str(item.get("label") or "Quota"),
                       font=f12, fill=_TEXT, anchor="ls")
                d.text((width, row_top + 13), f"{float(item.get('pct') or 0.0):.2f}%",
                       font=f12, fill=_MUTED, anchor="rs")
                row_top += 17
            content_end = row_top
    else:
        d.text((-1, 13), "Connection", font=f12s, fill=_HEAD, anchor="ls")
        content_end = 16

    error = state.get("error")
    if error:
        err_top = content_end + 8
        lines = _wrap(str(error), f12, width)
        for i, line in enumerate(lines):
            d.text((-1, err_top + 13 + i * 17), line, font=f12, fill=_ERROR, anchor="ls")
        err_bottom = err_top + max(1, len(lines)) * 17
        action_top = err_bottom + 12
        if state.get("loginRunning"):
            d.text((-1, action_top + 13), "Waiting for browser login...",
                   font=f12, fill=_MUTED, anchor="ls")
            content_end = action_top + 17
        else:
            fill = _MINT_HOVER if hover == "action" else _MINT
            _paste(img, 0, action_top, width, 38,
                   lambda pd: _rr(pd, (0, 0, width, 38), 10, fill=fill))
            action_kind = "login" if re.search(
                r"session expired|bl auth login", str(error), re.IGNORECASE,
            ) else "retry"
            action_rect = (0, action_top, width, action_top + 38)
            content_end = action_top + 38
        if state.get("loginError"):
            login_lines = _wrap(str(state["loginError"]), f11, width)
            top = content_end + 8
            for i, line in enumerate(login_lines):
                d.text((-1, top + 12 + i * 16), line, font=f11, fill=_MUTED, anchor="ls")
            content_end = top + len(login_lines) * 16
    elif primary is None:
        message = state.get("message") or "Waiting for data..."
        err_top = content_end + 8
        lines = _wrap(str(message), f12, width)
        for i, line in enumerate(lines):
            d.text((-1, err_top + 13 + i * 17), line, font=f12, fill=_ERROR, anchor="ls")
        content_end = err_top + len(lines) * 17

    # Button labels sit on top of the shapes.
    if action_rect is not None:
        label = "Login" if action_kind == "login" else "Retry"
        d.text((width / 2, action_rect[1] + 25), label, font=f13s, fill=_DARK, anchor="ms")

    needed = max(_CONTENT_H, content_end)
    content = img.crop((0, 0, width, needed))
    visible = content.crop((0, scroll, width, scroll + _CONTENT_H))
    return visible, needed, action_rect, action_kind


def _draw_arrow(layer: ImageDraw.ImageDraw) -> None:
    """Small diagonal arrow for the details button, local 11x12."""
    _line(layer, [(0.5, 10), (9, 1)], _DARK, 1)
    _line(layer, [(9, 1), (3, 1)], _DARK, 1)
    _line(layer, [(9, 1), (9, 7)], _DARK, 1)


def render_card(state: dict[str, Any], hover: str | None = None,
                scroll: int = 0, hot_day: str | None = None) -> CardImage:
    """Render the card to an RGB image plus the scrollable layout metadata."""
    img = Image.new("RGB", (CARD_WIDTH, CARD_HEIGHT), _BG)
    d = ImageDraw.Draw(img)

    windows = state.get("windows") or []
    primary = next((w for w in windows if w.get("primary")), windows[0] if windows else None)
    pct = float(primary.get("pct") or 0.0) if primary else 0.0
    dot_color = _state_color(pct, state.get("thresholds") or {}) if state.get("ok") else _RED
    _paste(img, 9, 38, 30, 30, lambda pd: _draw_dot(pd, 14.5, 15.0, dot_color))
    _paste(img, 20, _FOOTER_TOP, 40, 40,
           lambda pd: _draw_refresh(pd, hover == "refresh"))

    details_label = None
    details_start = 0.0
    if state.get("hasDetails"):
        _paste(img, _DETAILS_LEFT, _FOOTER_TOP, 274, 40,
               lambda pd: _draw_details(pd, hover == "details"))
        details_label = "View details"
        text_w = _font("semibold", 13).getlength(details_label)
        arrow_w, gap = 9, 6
        details_start = (_DETAILS_LEFT + _DETAILS_RIGHT) / 2 - (text_w + gap + arrow_w) / 2
        ax = int(round(details_start + text_w + gap))
        _paste(img, ax, _FOOTER_TOP + 15, 11, 12, _draw_arrow,
               bg=_MINT_HOVER if hover == "details" else _MINT)

    # Header and provider row.
    d.text((_PAD_X, 34), "My usage", font=_font("semibold", 15), fill=_TEXT, anchor="ls")
    name = str(state.get("name") or "Token Monitor")
    d.text((33, 58), name, font=_font("regular", 12), fill=_PROVIDER, anchor="ls")
    addon = state.get("addon")
    if addon:
        f11 = _font("regular", 11)
        left_pct = float(addon.get("leftPct") or 0.0)
        remaining = float(addon.get("remaining") or 0.0)
        text = f"Add-on {remaining:,.2f} left · {left_pct:.2f}%"
        if 33 + _font("regular", 12).getlength(name) + 12 + f11.getlength(text) > _DETAILS_RIGHT:
            text = f"Add-on {left_pct:.2f}% left"
        d.text((_DETAILS_RIGHT, 58), text, font=f11, fill=_MUTED, anchor="rs")

    # Scrollable content.
    content, needed, action_rect, action_kind = _content(state, hover, scroll)
    img.paste(content, (_PAD_X, _CONTENT_TOP))

    heat_cells = _draw_heatmap(img, state, hot_day)

    # Footer label.
    if details_label is not None:
        d.text((details_start, _FOOTER_TOP + 26), details_label, font=_font("semibold", 13),
               fill=_DARK, anchor="ls")

    action_rect_card = None
    if action_rect is not None:
        top = _CONTENT_TOP + action_rect[1] - scroll
        action_rect_card = (_PAD_X, top, _PAD_X + action_rect[2], top + (action_rect[3] - action_rect[1]))

    return CardImage(img, needed, action_rect_card, action_kind, heat_cells)


# ---------- Win32 window ----------

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_WM_DESTROY = 0x0002
_WM_PAINT = 0x000F
_WM_CLOSE = 0x0010
_WM_KEYDOWN = 0x0100
_WM_MOUSEMOVE = 0x0200
_WM_LBUTTONUP = 0x0202
_WM_MOUSEWHEEL = 0x020A
_WM_MOUSELEAVE = 0x02A3
_WM_SETCURSOR = 0x0020
_WM_ERASEBKGND = 0x0014
_WM_TIMER = 0x0113
_WM_APP_SHOW = 0x8001
_WM_APP_HIDE = 0x8002
_WM_APP_RENDER = 0x8003

_WS_POPUP = 0x80000000
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_TOPMOST = 0x00000008
_SW_HIDE = 0
_SW_SHOW = 5
_SWP_NOACTIVATE = 0x0010
_HWND_TOPMOST = wt.HWND(-1)
_IDC_HAND = 32649
_VK_ESCAPE = 0x1B
_HTCLIENT = 1
_TIMER_REFRESH = 1

_WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, ctypes.c_uint, wt.WPARAM, wt.LPARAM)


class _WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", ctypes.c_uint),
        ("lpfnWndProc", _WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wt.HINSTANCE),
        ("hIcon", wt.HICON),
        ("hCursor", wt.HANDLE),
        ("hbrBackground", wt.HBRUSH),
        ("lpszMenuName", wt.LPCWSTR),
        ("lpszClassName", wt.LPCWSTR),
    ]


class _PAINTSTRUCT(ctypes.Structure):
    _fields_ = [
        ("hdc", wt.HDC),
        ("fErase", wt.BOOL),
        ("rcPaint", wt.RECT),
        ("fRestore", wt.BOOL),
        ("fIncUpdate", wt.BOOL),
        ("rgbReserved", ctypes.c_byte * 32),
    ]


class _TRACKMOUSEEVENT(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("dwFlags", wt.DWORD),
        ("hwndTrack", wt.HWND),
        ("dwHoverTime", wt.DWORD),
    ]


_TME_LEAVE = 0x00000002

_user32.CreateWindowExW.restype = wt.HWND
_user32.CreateWindowExW.argtypes = [
    wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wt.HWND, wt.HMENU, wt.HINSTANCE, ctypes.c_void_p,
]
_user32.DefWindowProcW.restype = ctypes.c_ssize_t
_user32.DefWindowProcW.argtypes = [wt.HWND, ctypes.c_uint, wt.WPARAM, wt.LPARAM]
_user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, ctypes.c_uint, ctypes.c_uint]
_user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
_user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
_user32.PostMessageW.argtypes = [wt.HWND, ctypes.c_uint, wt.WPARAM, wt.LPARAM]
_user32.BeginPaint.argtypes = [wt.HWND, ctypes.POINTER(_PAINTSTRUCT)]
_user32.BeginPaint.restype = wt.HDC
_user32.EndPaint.argtypes = [wt.HWND, ctypes.POINTER(_PAINTSTRUCT)]
_user32.InvalidateRect.argtypes = [wt.HWND, ctypes.c_void_p, wt.BOOL]
_user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
_user32.SetForegroundWindow.argtypes = [wt.HWND]
_user32.SetFocus.argtypes = [wt.HWND]
_user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int,
                                 ctypes.c_int, ctypes.c_int, ctypes.c_uint]
_user32.SetTimer.argtypes = [wt.HWND, ctypes.c_size_t, ctypes.c_uint, ctypes.c_void_p]
_user32.KillTimer.argtypes = [wt.HWND, ctypes.c_size_t]
_user32.LoadCursorW.argtypes = [wt.HINSTANCE, ctypes.c_void_p]
_user32.LoadCursorW.restype = wt.HANDLE
_user32.SetCursor.argtypes = [wt.HANDLE]
_user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
_user32.MonitorFromPoint.restype = wt.HANDLE
_user32.MonitorFromPoint.argtypes = [wt.POINT, wt.DWORD]
_user32.GetMonitorInfoW.argtypes = [wt.HANDLE, ctypes.c_void_p]
_user32.ScreenToClient.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
_user32.RegisterClassW.argtypes = [ctypes.POINTER(_WNDCLASSW)]
_user32.RegisterClassW.restype = ctypes.c_ushort
_user32.GetForegroundWindow.restype = wt.HWND
_user32.GetAncestor.restype = wt.HWND
_user32.GetAncestor.argtypes = [wt.HWND, ctypes.c_uint]
_user32.DestroyWindow.argtypes = [wt.HWND]
_user32.PostQuitMessage.argtypes = [ctypes.c_int]
_user32.TrackMouseEvent.argtypes = [ctypes.POINTER(_TRACKMOUSEEVENT)]
_user32.SystemParametersInfoW.argtypes = [ctypes.c_uint, ctypes.c_uint,
                                           ctypes.c_void_p, ctypes.c_uint]
_user32.GetSystemMetrics.restype = ctypes.c_int
_user32.GetSystemMetrics.argtypes = [ctypes.c_int]
_kernel32.GetModuleHandleW.restype = wt.HANDLE
_kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]


def _lo(value: int) -> int:
    return ctypes.c_short(value & 0xFFFF).value


def _hi(value: int) -> int:
    return ctypes.c_short((value >> 16) & 0xFFFF).value


class UsageWindow:
    def __init__(self, app: Any):
        self.app = app
        self._visible = False
        self._destroyed = False
        self._pending_show = False
        self._hwnd = 0
        self._ignore_until = 0.0
        self._watch_stop = threading.Event()
        self._scroll = 0
        self._hover: str | None = None
        self._img: Image.Image | None = None
        self._needed = 0
        self._action_rect: tuple[int, int, int, int] | None = None
        self._action_kind: str | None = None
        self._tracking = False
        self._has_details = False
        self._hot_day: str | None = None
        self._heat_cells: list[tuple[int, int, int, int, str]] = []
        self._hand = _user32.LoadCursorW(None, ctypes.c_void_p(_IDC_HAND))
        self._wndproc = _WNDPROC(self._on_message)
        self._class_name = "TokenMonitorCard"

    # ----- lifecycle -----
    def start(self) -> None:
        """Create the hidden card window and run its message loop.

        The window is a plain GDI surface, so creating it costs a few
        milliseconds and does not load a browser engine.
        """
        if self.app.is_stopping() or self._destroyed:
            return
        self._create_window()
        threading.Thread(target=self._focus_watch, daemon=True).start()
        if self._pending_show:
            self._pending_show = False
            self.show()
        msg = wt.MSG()
        while not self._destroyed:
            ret = _user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if ret <= 0:
                break
            _user32.TranslateMessage(ctypes.byref(msg))
            _user32.DispatchMessageW(ctypes.byref(msg))

    def _create_window(self) -> None:
        hinst = _kernel32.GetModuleHandleW(None)
        wc = _WNDCLASSW()
        wc.style = 0x0002 | 0x0001  # CS_HREDRAW | CS_VREDRAW
        wc.lpfnWndProc = self._wndproc
        wc.hInstance = hinst
        wc.hCursor = _user32.LoadCursorW(None, ctypes.c_void_p(32512))  # IDC_ARROW
        wc.lpszClassName = self._class_name
        if not _user32.RegisterClassW(ctypes.byref(wc)):
            err = ctypes.get_last_error()
            if err != 1410:  # ERROR_CLASS_ALREADY_EXISTS
                raise ctypes.WinError(err)
        hwnd = _user32.CreateWindowExW(
            _WS_EX_TOOLWINDOW | _WS_EX_TOPMOST,
            self._class_name, "Token Monitor", _WS_POPUP,
            0, 0, CARD_WIDTH, CARD_HEIGHT,
            None, None, hinst, None,
        )
        if not hwnd:
            raise ctypes.WinError(ctypes.get_last_error())
        self._hwnd = hwnd

    def show(self) -> None:
        if self._destroyed or self.app.is_stopping():
            return
        # Start the click-outside grace period before the message loop sees
        # the show request; otherwise the watcher can hide the window in the
        # gap between _visible = True and _show().
        self._visible = True
        self._ignore_until = time.time() + 0.5
        if self._hwnd:
            _user32.PostMessageW(self._hwnd, _WM_APP_SHOW, 0, 0)
        else:
            self._pending_show = True

    def _show(self) -> None:
        if not self._hwnd or self._destroyed:
            return
        self._scroll = 0
        self._hover = None
        self._hot_day = None
        self._tracking = False
        self._img = self._render()
        self._position()
        _user32.ShowWindow(self._hwnd, _SW_SHOW)
        self._ignore_until = time.time() + 0.5
        try:
            _user32.SetForegroundWindow(self._hwnd)
            _user32.SetFocus(self._hwnd)
        except Exception:
            pass
        _user32.SetTimer(self._hwnd, _TIMER_REFRESH, 30000, None)
        _user32.InvalidateRect(self._hwnd, None, True)

    def hide(self) -> None:
        self._visible = False
        if self._hwnd:
            _user32.PostMessageW(self._hwnd, _WM_APP_HIDE, 0, 0)

    def _hide(self) -> None:
        if not self._hwnd:
            return
        try:
            _user32.KillTimer(self._hwnd, _TIMER_REFRESH)
            _user32.ShowWindow(self._hwnd, _SW_HIDE)
        except Exception:
            log.warning("hide card failed", exc_info=True)

    def toggle(self) -> None:
        if self._visible:
            self.hide()
        else:
            self.show()

    def destroy(self) -> None:
        self._visible = False
        self._destroyed = True
        self._watch_stop.set()
        if self._hwnd:
            try:
                _user32.PostMessageW(self._hwnd, _WM_CLOSE, 0, 0)
            except Exception:
                pass

    def notify(self) -> None:
        if self._visible and self._hwnd:
            _user32.PostMessageW(self._hwnd, _WM_APP_RENDER, 0, 0)

    def _focus_watch(self) -> None:
        """Hide when another window becomes foreground, mirroring a Windows
        tray flyout's click-outside behavior. The short grace period lets
        _show() take focus before the first check."""
        user32 = _user32
        while not self._watch_stop.wait(0.15 if self._visible else 1.0):
            if not (self._visible and self._hwnd):
                continue
            if time.time() < self._ignore_until:
                continue
            try:
                foreground = user32.GetForegroundWindow()
                root = user32.GetAncestor(foreground, 2) if foreground else 0
            except Exception:
                continue
            if root != self._hwnd:
                self.hide()

    # ----- positioning -----
    def _position(self) -> None:
        """Anchor to the bottom-right of the monitor containing the cursor."""
        user32 = _user32
        point = wt.POINT()
        if not user32.GetCursorPos(ctypes.byref(point)):
            return
        work = wt.RECT()
        placed = False
        try:
            monitor = user32.MonitorFromPoint(point, 2)  # MONITOR_DEFAULTTONEAREST
            info = _MONITORINFO()
            info.cbSize = ctypes.sizeof(_MONITORINFO)
            if monitor and user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
                work = info.rcWork
                placed = True
        except Exception:
            placed = False
        if not placed and not user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(work), 0):
            work.left = 0
            work.top = 0
            work.right = user32.GetSystemMetrics(0)
            work.bottom = user32.GetSystemMetrics(1)
        x = max(work.left, work.right - ANCHOR_RIGHT_GAP)
        y = max(work.top, work.bottom - ANCHOR_BOTTOM_GAP)
        _user32.SetWindowPos(
            self._hwnd, _HWND_TOPMOST, x, y, CARD_WIDTH, CARD_HEIGHT, _SWP_NOACTIVATE,
        )

    # ----- rendering -----
    def _render(self) -> Image.Image:
        state = self.state()
        result = render_card(state, self._hover, self._scroll, self._hot_day)
        max_scroll = max(0, result.content_height - _CONTENT_H)
        if self._scroll > max_scroll:
            self._scroll = max_scroll
            result = render_card(state, self._hover, self._scroll, self._hot_day)
        self._needed = result.content_height
        self._action_rect = result.action_rect
        self._action_kind = result.action_kind
        self._heat_cells = result.heat_cells
        self._has_details = bool(state.get("hasDetails"))
        return result.image

    def _invalidate(self) -> None:
        self._img = None
        if self._hwnd:
            _user32.InvalidateRect(self._hwnd, None, True)

    def _hover_at(self, x: int, y: int) -> str | None:
        if 16 <= x <= 64 and _FOOTER_TOP - 4 <= y <= _FOOTER_TOP + 44:
            return "refresh"
        if self._has_details and _DETAILS_LEFT <= x <= _DETAILS_RIGHT \
                and _FOOTER_TOP <= y <= _FOOTER_TOP + _FOOTER_H:
            return "details"
        rect = self._action_rect
        if rect is not None and rect[0] <= x <= rect[2] and rect[1] <= y <= rect[3] \
                and _CONTENT_TOP <= y <= _CONTENT_BOTTOM:
            return "action"
        return None

    def _heat_day_at(self, x: int, y: int) -> str | None:
        for x0, y0, x1, y1, day in self._heat_cells:
            if x0 <= x <= x1 and y0 <= y <= y1:
                return day
        return None

    # ----- actions -----
    def refresh(self) -> None:
        try:
            self.app.refresh_async()
        except Exception:
            pass

    def login(self) -> None:
        self.hide()
        try:
            self.app.start_bailian_login()
        except Exception:
            pass

    def open_details(self) -> None:
        url = self._details_url()
        if not url:
            return
        self.hide()
        try:
            webbrowser.open(url)
        except Exception:
            pass

    def _details_url(self) -> str:
        cfg = None
        if hasattr(self.app, "_bailian_cfg"):
            try:
                cfg = self.app._bailian_cfg()
            except Exception:
                cfg = None
        if cfg is None:
            return ""
        return str(cfg.get("details_url") or DEFAULT_DETAILS_URL)

    def state(self) -> dict[str, Any]:
        app = self.app
        name, snap = _pick_snapshot(app)
        error = None
        if snap is None:
            # A hidden provider still carries the reason it is hidden, and
            # that reason is what the user needs to act on.
            reasons = [s.error for _, s in getattr(app, "snapshots", []) if s.error]
            error = reasons[0] if reasons else None
            if name is None:
                name = self._configured_name()
        elif not snap.ok:
            error = snap.error or "Unavailable"
        if error is None:
            error = getattr(app, "_last_reload_error", None)

        windows: list[dict[str, Any]] = []
        if snap is not None:
            for item in snap.windows or []:
                reset_ms = item.get("reset_ms")
                windows.append({
                    "label": str(item.get("label") or "Quota"),
                    "pct": round(float(item.get("pct") or 0.0), 2),
                    "primary": bool(item.get("primary")),
                    "resetIn": reset_in(reset_ms),
                    "resetAt": reset_at(reset_ms),
                    "total": item.get("total"),
                    "used": item.get("used"),
                })

        addon = None
        raw_addon = getattr(snap, "addon", None) if snap is not None else None
        if raw_addon:
            total = float(raw_addon.get("total") or 0.0)
            remaining = float(raw_addon.get("remaining") or 0.0)
            if total > 0:
                addon = {
                    "count": int(raw_addon.get("count") or 0),
                    "total": round(total, 2),
                    "remaining": round(remaining, 2),
                    "leftPct": round(max(0.0, min(100.0, remaining / total * 100.0)), 2),
                    "expiresIn": reset_in(raw_addon.get("expires_ms")),
                    "expiresAt": reset_at(raw_addon.get("expires_ms")),
                }

        return {
            "ok": bool(snap is not None and snap.ok),
            "stale": bool(snap is not None and snap.stale),
            "name": name or "Token Monitor",
            "error": error,
            "message": "No provider configured" if snap is None and not error else "",
            "windows": windows,
            "addon": addon,
            "thresholds": {"warn": WARN_PCT, "alert": ALERT_PCT},
            "loginRunning": bool(getattr(app, "_bailian_login_running", False)),
            "loginError": getattr(app, "_bailian_login_error", None),
            "hasDetails": bool(self._details_url()),
            "daily": getattr(app, "daily_usage", None) or {},
        }

    def _configured_name(self) -> str | None:
        if not hasattr(self.app, "_bailian_cfg"):
            return None
        try:
            cfg = self.app._bailian_cfg()
        except Exception:
            return None
        if cfg is None:
            return None
        return str(cfg.get("name") or "Bailian Token Plan")

    # ----- window procedure -----
    def _on_message(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        try:
            if msg == _WM_PAINT:
                self._paint(hwnd)
                return 0
            if msg == _WM_ERASEBKGND:
                return 1
            if msg == _WM_APP_SHOW:
                self._show()
                return 0
            if msg == _WM_APP_HIDE:
                self._hide()
                return 0
            if msg == _WM_APP_RENDER:
                self._invalidate()
                return 0
            if msg == _WM_TIMER and wparam == _TIMER_REFRESH:
                self._invalidate()
                return 0
            if msg == _WM_MOUSEMOVE:
                x, y = _lo(lparam), _hi(lparam)
                hover = self._hover_at(x, y)
                hot = None if hover is not None else self._heat_day_at(x, y)
                if not self._tracking:
                    track = _TRACKMOUSEEVENT()
                    track.cbSize = ctypes.sizeof(_TRACKMOUSEEVENT)
                    track.dwFlags = _TME_LEAVE
                    track.hwndTrack = hwnd
                    _user32.TrackMouseEvent(ctypes.byref(track))
                    self._tracking = True
                if hover != self._hover or hot != self._hot_day:
                    self._hover = hover
                    self._hot_day = hot
                    self._invalidate()
                return 0
            if msg == _WM_MOUSELEAVE:
                self._tracking = False
                if self._hover is not None or self._hot_day is not None:
                    self._hover = None
                    self._hot_day = None
                    self._invalidate()
                return 0
            if msg == _WM_SETCURSOR:
                if (lparam & 0xFFFF) == _HTCLIENT and self._hover:
                    _user32.SetCursor(self._hand)
                    return 1
                return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)
            if msg == _WM_LBUTTONUP:
                hover = self._hover_at(_lo(lparam), _hi(lparam))
                if hover == "refresh":
                    self.refresh()
                elif hover == "details":
                    self.open_details()
                elif hover == "action":
                    if self._action_kind == "login":
                        self.login()
                    else:
                        self.refresh()
                return 0
            if msg == _WM_MOUSEWHEEL:
                self._wheel(wparam, lparam)
                return 0
            if msg == _WM_KEYDOWN and wparam == _VK_ESCAPE:
                self.hide()
                return 0
            if msg == _WM_CLOSE:
                _user32.DestroyWindow(hwnd)
                return 0
            if msg == _WM_DESTROY:
                self._hwnd = 0
                _user32.PostQuitMessage(0)
                return 0
        except Exception:
            log.warning("card message %#x failed", msg, exc_info=True)
        return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _wheel(self, wparam: int, lparam: int) -> None:
        if self._needed <= _CONTENT_H or not self._hwnd:
            return
        point = wt.POINT(_lo(lparam), _hi(lparam))
        _user32.ScreenToClient(self._hwnd, ctypes.byref(point))
        if not (_PAD_X <= point.x < _PAD_X + _CONTENT_W
                and _CONTENT_TOP <= point.y < _CONTENT_BOTTOM):
            return
        steps = _hi(wparam) // 120
        if not steps:
            return
        maximum = self._needed - _CONTENT_H
        self._scroll = max(0, min(maximum, self._scroll - steps * 40))
        self._invalidate()

    def _paint(self, hwnd: int) -> None:
        ps = _PAINTSTRUCT()
        hdc = _user32.BeginPaint(hwnd, ctypes.byref(ps))
        try:
            if self._img is None:
                self._img = self._render()
            ImageWin.Dib(self._img).draw(hdc, (0, 0, CARD_WIDTH, CARD_HEIGHT))
        except Exception:
            log.warning("card paint failed", exc_info=True)
        finally:
            _user32.EndPaint(hwnd, ctypes.byref(ps))


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_ulong),
        ("rcMonitor", _RECT),
        ("rcWork", _RECT),
        ("dwFlags", ctypes.c_ulong),
    ]