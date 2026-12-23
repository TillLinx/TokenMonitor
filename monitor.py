"""Token Monitor - Windows tray widget for the Bailian Token Plan quota.

Reads ``config.json`` next to this script (under %APPDATA%\\TokenMonitor when
frozen), polls the plan on an interval, and renders a native-style tray icon.
Left click toggles the usage card, a borderless window drawn with Pillow. No
browser engine is involved, so opening the card is immediate.

Dependencies: pystray, Pillow, requests.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes
import json
import logging
import logging.handlers
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pystray
from PIL import Image, ImageDraw
from pystray import MenuItem as Item

from providers import (
    ALERT_PCT,
    BAILIAN_TYPES,
    WARN_PCT,
    Snapshot,
    fetch,
    fetch_bailian_daily_usage,
    safe_err,
)
from ui import UsageWindow

log = logging.getLogger("tokenmonitor")

APP_DIR = Path(__file__).parent.resolve()
# A browser login that never completes should not hold a thread for 16 minutes.
LOGIN_TIMEOUT_S = 300.0
# Daily token totals come from the telemetry gateway; a slow cadence keeps
# the extra requests negligible. Quota polling stays on refresh_interval.
DAILY_REFRESH_S = 900.0
# Match the 20-week (140-day) heatmap window so local history can fill the
# displayed grid (~15 KB at this format, not a disk concern).
HISTORY_MAX_DAYS = 140
# Bump/mark the data source in usage-history.json so days from an older
# source (e.g. the unscoped monitor series) are not mixed with Token Plan data.
HISTORY_SOURCE = "bailian_token_plan_personal"


def _config_dir() -> Path:
    if getattr(sys, "frozen", False):
        base = Path(os.environ.get("APPDATA") or Path.home()) / "TokenMonitor"
        base.mkdir(parents=True, exist_ok=True)
        return base
    return APP_DIR


def _example_source() -> Path | None:
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass) / "config.example.json"
        return None
    return APP_DIR / "config.example.json"


CONFIG_PATH = _config_dir() / "config.json"
EXAMPLE_PATH = _example_source()


# ---------- daily usage history ----------

def _history_path() -> Path:
    return _config_dir() / "usage-history.json"


def _load_usage_history() -> dict[str, dict[str, float]]:
    """Return days keyed by "YYYY-MM-DD". Bad or missing files read as empty."""
    try:
        data = json.loads(_history_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    if data.get("source") != HISTORY_SOURCE:
        return {}
    days: dict[str, dict[str, float]] = {}
    raw_days = data.get("days")
    if isinstance(raw_days, dict):
        for day, entry in raw_days.items():
            if not isinstance(entry, dict):
                continue
            try:
                days[str(day)] = {
                    key: float(entry.get(key) or 0.0)
                    for key in ("total", "input", "output", "cached")
                }
            except (TypeError, ValueError):
                continue
    return days


def _save_usage_history(days: dict[str, dict[str, float]]) -> None:
    path = _history_path()
    try:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(
            json.dumps(
                {"source": HISTORY_SOURCE, "days": days},
                ensure_ascii=False, sort_keys=True,
            ),
            encoding="utf-8",
        )
        os.replace(tmp, path)
    except OSError:
        log.warning("usage history save failed", exc_info=True)


def _setup_logging() -> None:
    """Log to a small rotating file next to the config. Without it a failed
    fetch or a dead card leaves no trace anywhere."""
    if log.handlers:
        return
    log.setLevel(logging.INFO)
    try:
        handler = logging.handlers.RotatingFileHandler(
            _config_dir() / "tokenmonitor.log",
            maxBytes=1_000_000,
            backupCount=1,
            encoding="utf-8",
        )
    except OSError:
        return
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    log.addHandler(handler)


_MUTEX_HANDLE: Any = None


def _acquire_single_instance() -> bool:
    """False when another instance already runs, so the exe cannot stack up
    tray icons."""
    global _MUTEX_HANDLE
    k32 = ctypes.windll.kernel32
    k32.CreateMutexW.restype = ctypes.wintypes.HANDLE
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.wintypes.BOOL, ctypes.wintypes.LPCWSTR]
    handle = k32.CreateMutexW(None, False, "TokenMonitor.SingleInstance")
    if not handle:
        return True
    _MUTEX_HANDLE = handle
    return k32.GetLastError() != 183  # ERROR_ALREADY_EXISTS


def _bailian_login_args(cfg: dict[str, Any]) -> list[str]:
    args = ["auth", "login", "--console"]
    site = str(cfg.get("console_site") or "").lower()
    if site in ("domestic", "international"):
        args += ["--console-site", site]
    return args


def _bl_command(args: list[str]) -> list[str]:
    """Resolve the Bailian CLI. The Windows npm shim is a .cmd, which
    CreateProcess cannot launch without cmd.exe."""
    bl = shutil.which("bl.cmd") if os.name == "nt" else None
    if not bl and os.name == "nt":
        npm_shim = Path(os.environ.get("APPDATA", "")) / "npm" / "bl.cmd"
        if npm_shim.exists():
            bl = str(npm_shim)
    bl = bl or shutil.which("bl")
    if not bl:
        raise RuntimeError("bl not found; run: npm i -g bailian-cli")
    cmd = [bl, *args]
    if os.name == "nt" and bl.lower().endswith((".cmd", ".bat")):
        cmd = ["cmd", "/c", *cmd]
    return cmd


# ---------- config ----------

def load_config() -> dict[str, Any]:
    if not CONFIG_PATH.exists():
        if EXAMPLE_PATH is not None and EXAMPLE_PATH.exists():
            CONFIG_PATH.write_text(EXAMPLE_PATH.read_text(encoding="utf-8"), encoding="utf-8")
        else:
            raise FileNotFoundError("no config.json or config.example.json found")
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


# ---------- status ----------

def _status_of(snap: Snapshot) -> str:
    """Classify a snapshot as 'ok' | 'warn' | 'alert' | 'unknown'.

    Single source of truth for the status thresholds, shared by the tray
    icon and the card.
    """
    if not snap.ok or snap.primary is None:
        return "unknown"
    if snap.primary >= ALERT_PCT:
        return "alert"
    if snap.primary >= WARN_PCT:
        return "warn"
    return "ok"


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def _usage_fraction(snap: Snapshot) -> float | None:
    """Return the 0..1 used fraction that the tiny tray gauge should show."""
    if not snap.ok or snap.primary is None:
        return None
    return _clamp01(snap.primary / 100.0)


# ---------- tray icon ----------

def render_tray_icon(snapshots: list[tuple[str, Snapshot]]) -> Image.Image:
    """Render the worst provider as a native Windows tray glyph.

    The source art is drawn on a 16x16 transparent grid and nearest-scaled
    to 64x64. That keeps strokes aligned to tray pixels after Windows scales
    it down, avoiding the old black LED block and high-saturation green.
    """
    GLYPH = (232, 234, 237, 255)
    SOFT = (160, 166, 174, 235)
    DIM = (104, 112, 123, 215)
    WARN = (245, 158, 11, 255)
    ALERT = (239, 68, 68, 255)

    valid = [s for _, s in snapshots if s.ok and s.primary is not None]
    worst = max(valid, key=lambda s: s.primary) if valid else None
    state = _status_of(worst) if worst is not None else "unknown"
    fraction = _usage_fraction(worst) if worst is not None else None

    base = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
    draw = ImageDraw.Draw(base)
    outline = DIM if state == "unknown" else GLYPH

    # One-pixel outline, manually rounded so the 16px source remains sharp.
    draw.line([(4, 2), (12, 2)], fill=outline)
    draw.line([(4, 14), (12, 14)], fill=outline)
    draw.line([(2, 4), (2, 12)], fill=outline)
    draw.line([(14, 4), (14, 12)], fill=outline)
    draw.point([(3, 3), (13, 3), (3, 13), (13, 13)], fill=outline)

    if state == "unknown":
        draw.line([(6, 11), (11, 6)], fill=DIM)
    else:
        bar_bottom = 12
        bar_specs = [(5, 4), (8, 6), (11, 8)]
        if fraction is None:
            for x, height in [(5, 2), (8, 4), (11, 6)]:
                draw.line([(x, bar_bottom - height + 1), (x, bar_bottom)], fill=SOFT)
        else:
            for x, max_height in bar_specs:
                height = max(1, int(round(max_height * fraction))) if fraction > 0 else 0
                if height:
                    draw.line(
                        [(x, bar_bottom - height + 1), (x, bar_bottom)],
                        fill=GLYPH,
                    )
                if height < max_height:
                    draw.line(
                        [(x, bar_bottom - max_height + 1), (x, bar_bottom - height)],
                        fill=DIM,
                    )

        if state in ("warn", "alert"):
            accent = WARN if state == "warn" else ALERT
            draw.rectangle([13, 13, 14, 14], fill=accent)

    return base.resize((64, 64), Image.Resampling.NEAREST)


# ---------- menu ----------

def _short(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + "\u2026"


# ---------- application ----------

class App:
    def __init__(self):
        self.config: dict[str, Any] = {}
        self.timeout: float = 10.0
        self.interval: int = 300
        self.provider_cfgs: list[dict[str, Any]] = []
        self.snapshots: list[tuple[str, Snapshot]] = []
        self._stop = threading.Event()
        self.icon: pystray.Icon | None = None
        self.usage_window: UsageWindow | None = None
        self._refresh_lock = threading.Lock()
        self._refresh_flag_lock = threading.Lock()
        self._refreshing = False
        self._refresh_pending = False
        self._last_reload_error: str | None = None
        # Per-provider failure-throttling state, keyed by display name.
        # Each entry: {"fail_count": int, "paused_remaining": int, "last_error": str}
        self._fail_state: dict[str, dict[str, Any]] = {}
        # Last successful reading per provider, shown while a fetch fails.
        self._last_good: dict[str, Snapshot] = {}
        self._bailian_login_running = False
        self._bailian_login_error: str | None = None
        self._login_proc: subprocess.Popen[str] | None = None
        self._login_cancelled = False
        self.daily_usage: dict[str, dict[str, float]] = {}
        self._daily_fetched_at = 0.0
        self._daily_error: str | None = None
        self.daily_usage = _load_usage_history()
        self.reload_config()

    def _apply_config(self, cfg: dict[str, Any]) -> None:
        """Update the in-memory config snapshot. Used by both __init__ and
        Reload config menu item so behaviour stays identical."""
        self.config = cfg
        self.timeout = float(cfg.get("request_timeout_seconds", 10))
        self.interval = int(cfg.get("refresh_interval_seconds", 300))
        self.provider_cfgs = list(cfg.get("providers") or [])

    def reload_config(self) -> None:
        """Re-read config.json from disk. On parse error, keep the previous
        in-memory config and surface the error in the card."""
        try:
            cfg = load_config()
        except Exception as exc:
            self._last_reload_error = f"reload failed: {exc}"
            log.warning("config reload failed: %s", exc)
            self._update_tray()
            self._notify_ui()
            return
        self._last_reload_error = None
        self._apply_config(cfg)
        # State derived from the previous provider set is no longer valid if
        # providers were added, removed or reordered. Reset it so the next
        # refresh starts clean.
        self.snapshots = []
        self._fail_state = {}
        self._last_good = {}
        self._daily_fetched_at = 0.0
        self._update_tray()
        self._notify_ui()
        self.refresh_async()

    def is_stopping(self) -> bool:
        return self._stop.is_set()

    # ----- Bailian login -----
    def _bailian_cfg(self) -> dict[str, Any] | None:
        for cfg in getattr(self, "provider_cfgs", []):
            if cfg.get("disabled"):
                continue
            if str(cfg.get("type") or "").lower() in BAILIAN_TYPES:
                return cfg
        return None

    def start_bailian_login(self) -> None:
        if self._bailian_login_running:
            return
        cfg = self._bailian_cfg()
        if cfg is None:
            return
        self._bailian_login_running = True
        self._bailian_login_error = None
        self._login_cancelled = False
        self._update_tray()
        self._notify_ui()
        threading.Thread(
            target=self._bailian_login_worker, args=(cfg,), daemon=True,
        ).start()

    def cancel_bailian_login(self) -> None:
        proc = self._login_proc
        if proc is None:
            return
        self._login_cancelled = True
        try:
            proc.terminate()
        except Exception:
            log.warning("cancelling login failed", exc_info=True)

    def _bailian_login_worker(self, cfg: dict[str, Any]) -> None:
        try:
            proc = subprocess.Popen(
                _bl_command(_bailian_login_args(cfg)),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self._login_proc = proc
            try:
                stdout, stderr = proc.communicate(timeout=LOGIN_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                raise RuntimeError(f"login timed out after {int(LOGIN_TIMEOUT_S)}s")
            if self._login_cancelled:
                raise RuntimeError("login cancelled")
            if proc.returncode != 0:
                lines = []
                for line in (stdout or "").splitlines() + (stderr or "").splitlines():
                    line = line.strip()
                    if not line or "UNDICI-EHPA" in line or "trace-warnings" in line:
                        continue
                    lines.append(line)
                errors = [line for line in lines if line.lower().startswith("error:")]
                raise RuntimeError(
                    errors[-1] if errors else (lines[-1] if lines else "login failed"),
                )
        except Exception as exc:
            self._finish_login(safe_err(exc))
            return
        self._finish_login(None)
        self.reload_config()

    def _finish_login(self, error: str | None) -> None:
        self._login_proc = None
        self._bailian_login_running = False
        self._bailian_login_error = error
        if error:
            log.warning("bailian login failed: %s", error)
        self._update_tray()
        self._notify_ui()

    # ----- refresh -----
    def refresh(self):
        with self._refresh_lock:
            results: list[tuple[str, Snapshot]] = []
            new_fail_state: dict[str, dict[str, Any]] = {}
            for cfg in self.provider_cfgs:
                name = cfg.get("name") or cfg.get("type") or "provider"
                k = max(0, int(cfg.get("failure_pause_cycles", 5)))
                state = self._fail_state.get(
                    name,
                    {"fail_count": 0, "paused_remaining": 0, "last_error": "fetch failed"},
                )
                if state["paused_remaining"] > 0:
                    # Throttled: skip the fetch and decrement. The card keeps
                    # showing the last known numbers next to the error.
                    state["paused_remaining"] -= 1
                    snap = self._stale(name, state["last_error"])
                else:
                    try:
                        snap = fetch(cfg, timeout=self.timeout)
                    except Exception as exc:
                        snap = Snapshot(ok=False, error=safe_err(exc))
                    # Hidden (unconfigured) snapshots: pass through without
                    # throttling, so fixing the config takes effect on the
                    # very next refresh without a K-cycle wait.
                    if snap.hidden:
                        pass
                    elif snap.ok:
                        state["fail_count"] = 0
                        state["paused_remaining"] = 0
                        state["last_error"] = "fetch failed"
                        self._last_good[name] = snap
                    else:
                        state["fail_count"] += 1
                        state["paused_remaining"] = k
                        state["last_error"] = snap.error or "fetch failed"
                        log.warning("fetch failed for %s: %s", name, state["last_error"])
                        snap = self._stale(name, state["last_error"])
                new_fail_state[name] = state
                results.append((name, snap))
            self._fail_state = new_fail_state
            self.snapshots = results
            self._update_tray()
            self._notify_ui()

    def _stale(self, name: str, error: str) -> Snapshot:
        """A failed fetch keeps the last known numbers so the card can show
        them next to the error instead of going blank."""
        last = self._last_good.get(name)
        if last is None:
            return Snapshot(ok=False, error=error)
        return Snapshot(
            primary=last.primary,
            windows=last.windows,
            addon=last.addon,
            ok=False,
            stale=True,
            error=error,
        )

    def refresh_async(self):
        """Refresh in the background. Repeated clicks collapse into at most
        one extra pass instead of queueing a fetch each."""
        with self._refresh_flag_lock:
            if self._refreshing:
                self._refresh_pending = True
                return
            self._refreshing = True
        threading.Thread(target=self._refresh_guarded, daemon=True).start()

    def _refresh_guarded(self) -> None:
        while True:
            self._refresh_pending = False
            try:
                self.refresh()
                self._refresh_daily_if_due()
            except Exception:
                log.warning("refresh pass failed", exc_info=True)
            with self._refresh_flag_lock:
                if not self._refresh_pending:
                    self._refreshing = False
                    return

    # ----- daily usage -----
    def _refresh_daily_if_due(self) -> None:
        """Fetch daily token totals outside the quota refresh lock. Failures
        keep the previous history and never touch the quota reading."""
        now = time.time()
        if now - getattr(self, "_daily_fetched_at", 0.0) < DAILY_REFRESH_S:
            return
        cfg = self._bailian_cfg()
        if cfg is None:
            return
        self._daily_fetched_at = now
        try:
            usage = fetch_bailian_daily_usage(cfg, timeout=self.timeout)
        except Exception as exc:
            usage = None
            err = safe_err(exc)
        else:
            err = None if usage.ok else (usage.error or "daily usage unavailable")
        if usage is None or not usage.ok:
            if err != getattr(self, "_daily_error", None):
                log.warning("daily usage fetch failed: %s", err)
            self._daily_error = err
            return
        self._daily_error = None
        self._merge_daily(usage.days)
        self._notify_ui()

    def _merge_daily(self, fetched: dict[str, dict[str, float]]) -> None:
        """Server days overwrite local history; older local-only days stay.
        Zero days are stored too: a missing date means no record, not zero."""
        if not fetched:
            return
        merged = dict(getattr(self, "daily_usage", {}) or {})
        for day, entry in fetched.items():
            merged[day] = {
                key: float(entry.get(key) or 0.0)
                for key in ("total", "input", "output", "cached")
            }
        cutoff = (date.today() - timedelta(days=HISTORY_MAX_DAYS - 1)).isoformat()
        self.daily_usage = dict(
            sorted((d, v) for d, v in merged.items() if d >= cutoff)
        )
        _save_usage_history(self.daily_usage)

    def _notify_ui(self):
        ui = getattr(self, "usage_window", None)
        if ui is not None:
            ui.notify()

    def show_usage(self):
        ui = getattr(self, "usage_window", None)
        if ui is not None:
            ui.toggle()

    def _update_tray(self):
        if self.icon is None:
            return
        try:
            self.icon.icon = render_tray_icon(self.snapshots)
        except Exception:
            log.warning("tray icon render failed", exc_info=True)
        try:
            self.icon.title = "Token Monitor"
        except Exception:
            log.warning("tray title failed", exc_info=True)
        try:
            self.icon.menu = self._build_menu()
        except Exception:
            log.warning("tray menu build failed", exc_info=True)

    def _build_menu(self) -> pystray.Menu:
        items: list[Any] = [
            Item("Show usage", lambda icon, item: self.show_usage(), default=True),
            pystray.Menu.SEPARATOR,
            Item("Refresh now", lambda icon, item: self.refresh_async()),
            Item("Reload config", lambda icon, item: self.reload_config()),
        ]
        if self._bailian_cfg() is not None:
            if self._bailian_login_running:
                items.append(Item(
                    "Bailian login: waiting for browser...", None, enabled=False,
                ))
                items.append(Item(
                    "Cancel login", lambda icon, item: self.cancel_bailian_login(),
                ))
            elif self._bailian_login_error:
                items.append(Item(
                    _short(f"Bailian login failed: {self._bailian_login_error}", 60),
                    lambda icon, item: self.start_bailian_login(),
                ))
            else:
                items.append(Item(
                    "Bailian login (browser)",
                    lambda icon, item: self.start_bailian_login(),
                ))
        items.extend([
            Item("Open config folder", lambda icon, item: self.open_config_dir()),
            pystray.Menu.SEPARATOR,
            Item("Quit", lambda icon, item: self.quit()),
        ])
        return pystray.Menu(*items)

    # ----- tray lifecycle -----
    def _start_tray(self):
        img = render_tray_icon(self.snapshots)
        self.icon = pystray.Icon(
            "token_monitor", img, "Token Monitor", self._build_menu(),
        )
        run_detached = getattr(self.icon, "run_detached", None)
        if callable(run_detached):
            try:
                run_detached()
                return
            except Exception:
                log.warning("run_detached failed, falling back to a thread", exc_info=True)
        threading.Thread(target=self.icon.run, daemon=True).start()

    def _shutdown(self):
        try:
            if self.icon is not None:
                self.icon.stop()
        except Exception:
            pass

    # ----- main loop -----
    def _refresh_loop(self):
        next_refresh = time.monotonic() + self.interval
        while not self._stop.wait(max(1.0, next_refresh - time.monotonic())):
            self.refresh_async()
            next_refresh = time.monotonic() + self.interval

    def run(self):
        self.usage_window = UsageWindow(self)
        # The tray comes first so the icon shows up before the card window
        # is created; the card itself is a cheap native surface.
        self._start_tray()
        threading.Thread(target=self._refresh_loop, daemon=True).start()
        if os.environ.get("TOKENMONITOR_SHOW_CARD") == "1":
            threading.Timer(1.5, self.show_usage).start()
        try:
            self.usage_window.start()
        except KeyboardInterrupt:
            pass
        except Exception:
            # Keep the tray, the refresh loop and the toasts alive without a card.
            log.exception("usage card unavailable")
            self._stop.wait()
        finally:
            self._stop.set()
            self._shutdown()

    def quit(self):
        self._stop.set()
        ui = getattr(self, "usage_window", None)
        if ui is not None:
            ui.destroy()
        self._shutdown()

    def open_config_dir(self):
        # When frozen, CONFIG_PATH lives under %APPDATA%/TokenMonitor,
        # not next to the EXE. Open the actual config dir so the user
        # lands on the file they need to edit.
        try:
            os.startfile(str(_config_dir()))
        except Exception:
            pass


def main():
    _setup_logging()
    if not _acquire_single_instance():
        log.info("another instance is already running")
        return
    try:
        load_config()
    except Exception as exc:
        log.error("config error: %s", exc)
        print(f"config error: {exc}", file=sys.stderr)
        sys.exit(2)
    app = App()
    app.run()


if __name__ == "__main__":
    main()
