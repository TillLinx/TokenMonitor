"""Alibaba Cloud Bailian Token Plan quota fetcher.

The plan has no API-key quota endpoint: ``sk-sp-`` keys only serve inference.
The usage figure lives behind the same Console gateway that
``bl usage token-plan`` calls, so this module mints a Console token from the
configured AccessKey (or reuses the session written by
``bl auth login --console``) and reads the quota windows from there.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

# Status thresholds in percent of quota used. One source for the tray icon,
# the card, and the toast notifier.
WARN_PCT = 60.0
ALERT_PCT = 85.0

BAILIAN_TYPES = {"bailian", "bailian_token_plan"}

log = logging.getLogger("tokenmonitor")


# ---------- data model ----------

@dataclass
class Snapshot:
    """One reading of the plan. ``primary`` is percent of quota used, 0-100."""

    primary: float | None = None
    ok: bool = False
    error: str | None = None
    # Not configured: the card ignores the provider entirely.
    hidden: bool = False
    # Fetch failed but the last known values are carried over for display.
    stale: bool = False
    # Quota windows: label, pct (0-100), reset_ms (epoch ms), primary.
    windows: list[dict[str, Any]] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)
    # Active personal add-on package (用量包), when one exists.
    addon: dict[str, Any] | None = None


@dataclass
class DailyUsage:
    """Token usage per local calendar day.

    ``days`` maps "YYYY-MM-DD" to {"total", "input", "output", "cached"}.
    The monitor gateway keeps at most the last 30 days.
    """

    ok: bool = False
    error: str | None = None
    days: dict[str, dict[str, float]] = field(default_factory=dict)


# ---------- helpers ----------

def _to_float(v: Any) -> float | None:
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        m = re.search(r"-?\d+(\.\d+)?", v)
        if m:
            try:
                return float(m.group(0))
            except ValueError:
                return None
    return None


_PLACEHOLDER_TOKENS = ("REPLACE_ME", "REPLACE", "YOUR_TOKEN", "YOUR_KEY")

_PLACEHOLDER_BOUNDARY = re.compile(
    r"(?:^|[\s/=:,;])(" + "|".join(re.escape(t) for t in _PLACEHOLDER_TOKENS) + r")(?:$|[\s,;])"
)


def _looks_like_placeholder(s: object) -> bool:
    """True if s is a known placeholder (or contains one as a separate token).

    Matches either the bare token (``"YOUR_TOKEN"``), the common
    example-config suffix pattern (``"sk-cp-REPLACE_ME"``), or an
    embedded token like ``"Bearer YOUR_TOKEN"``. Embedded substrings
    inside a real key (e.g. ``"sk-abcYOUR_TOKENdef"``) are ignored.
    """
    if not isinstance(s, str):
        return False
    s = s.strip()
    if not s:
        return True
    if s in _PLACEHOLDER_TOKENS:
        return True
    for tok in _PLACEHOLDER_TOKENS:
        if s.endswith("-" + tok) or s.endswith("_" + tok):
            return True
    if _PLACEHOLDER_BOUNDARY.search(s):
        return True
    return False


def _unconfigured_snapshot(why: str) -> Snapshot:
    return Snapshot(ok=False, hidden=True, error=why)


def safe_err(exc: BaseException) -> str:
    """Render an exception as a short, safe string for the tray UI.

    Strips query strings and fragments from any URLs in the message, and
    redacts common auth-style ``key=value`` pairs, so API keys and signed
    URLs never appear in tooltips or context menus.
    """
    raw = str(exc) or exc.__class__.__name__
    # Collapse newlines so the redacted string stays a single line;
    # the tooltip and menu both render this on one row.
    raw = raw.replace("\r", " ").replace("\n", " ")
    # Drop query string and fragment from full URLs.
    raw = re.sub(r"(https?://[^\s?#]+)\?[^)\s]*", r"\1", raw)
    raw = re.sub(r"(https?://[^\s?#]+)#[^\s)]*", r"\1", raw)
    # Drop path/query from "url: /path?query" style fragments.
    raw = re.sub(r"(url:\s*)(?!https?://)[^\s)]+", r"\1(redacted)", raw, flags=re.IGNORECASE)
    # Redact common auth-style query parameters.
    raw = re.sub(
        r"(?i)\b(api[_-]?key|access[_-]?token|secret|signature|sig|password|passwd|pwd|token)\b\s*=\s*([^&\s]*)",
        r"\1=***",
        raw,
    )
    if len(raw) > 160:
        # Keep both ends so the host (head) and errno/cause (tail)
        # survive long urllib3 messages. Middle repeats (object
        # reprs, frame dumps) are noise on a single tray line.
        head_n = 90
        tail_n = 69  # 90 + 1 ellipsis + 69 = 160
        raw = raw[:head_n] + "\u2026" + raw[-tail_n:]
    return raw


# ---------- Alibaba Cloud Bailian Token Plan ----------

# Token Plan quota has no public API-key endpoint: sk-sp keys only serve
# inference. The usage figure lives behind the same Console gateway that
# ``bl usage token-plan`` calls. These constants mirror bailian-cli 2.10.x.
_BAILIAN_USAGE_API = "zeldaHttp.apikeyMgr./tokenplan/personal/api/v2/usage"
_BAILIAN_GATEWAY = {
    ("cn-beijing", "domestic"): ("bailian-cs.console.aliyun.com", "BroadScopeAspnGateway"),
    ("cn-beijing", "international"): ("bailian-cs.console.alibabacloud.com", "BroadScopeAspnGateway"),
    ("ap-southeast-1", "domestic"): ("modelstudio-cs.console.aliyun.com", "IntlBroadScopeAspnGateway"),
    ("ap-southeast-1", "international"): ("bailian-singapore-cs.alibabacloud.com", "IntlBroadScopeAspnGateway"),
}
_BAILIAN_WINDOW_RE = re.compile(
    r"^per(\d+)(Hour|Day|Week|Month)(Percentage|ResetTime|TotalCredits|UsedCredits)$"
)
_BAILIAN_WINDOW_HOURS = {"Hour": 1, "Day": 24, "Week": 168, "Month": 720}
_BAILIAN_ACS_ACTION = "GenerateCLIAccessToken"
_BAILIAN_ACS_VERSION = "2026-02-10"
_BAILIAN_ACS_PATH = "/modelstudio/cli/generateAccessToken"
_BAILIAN_ADDON_API = "zeldaHttp.apikeyMgr./tokenplan/personal/api/v2/addon/summary"
_BAILIAN_ADDON_COMMODITY = {
    "domestic": "sfm_tokenplansoloaddon_public_cn",
    "international": "sfm_tokenplansoloaddon_public_intl",
}
_BAILIAN_MONITOR_API = (
    "zeldaEasy.bailian-telemetry.platform-model.getModelMonitorDataWithOss"
)
# The console Token Plan usage-detail page calls the same monitor API with
# this product mode; it scopes the series to Token Plan subscription traffic
# (workspace_id="token-plan") and leaves out pay-as-you-go API-key usage.
_BAILIAN_TP_PRODUCT_MODE = "TokenPlanPersonal"
_BAILIAN_USAGE_FIELDS = {
    "total_tokens": "total",
    "input_tokens": "input",
    "output_tokens": "output",
    "cached_tokens": "cached",
}
# The telemetry gateway returns no series for ranges older than 30 days.
_BAILIAN_DAILY_DAYS = 30
_BAILIAN_DAILY_STEP_S = 86400
_BAILIAN_MINT_HOST = {
    "cn-beijing": "modelstudio.cn-beijing.aliyuncs.com",
    "ap-southeast-1": "modelstudio.ap-southeast-1.aliyuncs.com",
}
# Minted console tokens live about 20 minutes; refresh before that so a
# refresh interval never races the expiry.
_BAILIAN_TOKEN_TTL_S = 15 * 60
_BAILIAN_TOKEN_CACHE: dict[tuple[str, str], tuple[float, str]] = {}


def _bailian_stored_config(cfg: dict[str, Any]) -> dict[str, Any]:
    path = cfg.get("bailian_config") or (Path.home() / ".bailian" / "config.json")
    try:
        data = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _bailian_console_call(
    api: str,
    data: dict[str, Any],
    token: str,
    region: str,
    site: str,
    switch_agent: Any,
    timeout: float,
) -> dict[str, Any]:
    import requests  # lazy: urllib3 + ssl cost ~2s of process startup

    host, action = _BAILIAN_GATEWAY.get(
        (region, site), _BAILIAN_GATEWAY[("cn-beijing", "domestic")],
    )
    cornerstone: dict[str, Any] = {
        "protocol": "V2",
        "console": "ONE_CONSOLE",
        "productCode": "p_efm",
        "switchUserType": 3,
        "consoleSite": "BAILIAN_ALIYUN",
    }
    if switch_agent is not None:
        cornerstone["switchAgent"] = switch_agent
    params = json.dumps(
        {"Api": api, "V": "1.0", "Data": {**data, "cornerstoneParam": cornerstone}},
        separators=(",", ":"),
    )
    resp = requests.post(
        f"https://{host}/cli/api.json",
        params={"action": action, "product": "sfm_bailian", "api": api},
        data={"params": params, "region": region},
        headers={"Accept": "*/*", "Authorization": f"Bearer {token}"},
        timeout=timeout,
    )
    resp.raise_for_status()
    return resp.json()


def _bailian_acs_headers(
    ak: str,
    sk: str,
    host: str,
    action: str,
    version: str,
    security_token: str | None = None,
) -> dict[str, str]:
    """ACS3-HMAC-SHA256 headers for the control-plane RPC action.

    Matches Alibaba's own client: POST, no query, no body, signed headers
    sorted, content-type included. The canonical headers block ends with a
    newline and the canonical request adds one more, as the ACS3 spec and
    the official SDKs do.
    """
    payload_hash = hashlib.sha256(b"").hexdigest()
    headers = {
        "host": host,
        "x-acs-action": action,
        "x-acs-version": version,
        "x-acs-date": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "x-acs-signature-nonce": secrets.token_hex(16),
        "x-acs-content-sha256": payload_hash,
        "content-type": "application/json",
    }
    if security_token:
        headers["x-acs-security-token"] = security_token
    keys = sorted(headers)
    canonical_headers = "".join(f"{k}:{headers[k]}\n" for k in keys)
    signed = ";".join(keys)
    canonical = "\n".join(
        ["POST", _BAILIAN_ACS_PATH, "", canonical_headers, signed, payload_hash],
    )
    to_sign = "ACS3-HMAC-SHA256\n" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    signature = hmac.new(
        sk.encode("utf-8"), to_sign.encode("utf-8"), hashlib.sha256,
    ).hexdigest()
    headers["authorization"] = (
        f"ACS3-HMAC-SHA256 Credential={ak},SignedHeaders={signed},Signature={signature}"
    )
    return headers


def _bailian_mint_token(
    ak: str,
    sk: str,
    region: str,
    security_token: str | None,
    timeout: float,
) -> str:
    import requests  # lazy: see _bailian_console_call

    host = _BAILIAN_MINT_HOST.get(region, _BAILIAN_MINT_HOST["cn-beijing"])
    headers = _bailian_acs_headers(
        ak, sk, host, _BAILIAN_ACS_ACTION, _BAILIAN_ACS_VERSION, security_token,
    )
    headers.pop("host", None)  # requests sets Host from the URL
    resp = requests.post(
        f"https://{host}{_BAILIAN_ACS_PATH}", headers=headers, timeout=timeout,
    )
    try:
        data = resp.json()
    except ValueError:
        data = {}
    token = str(data.get("cliAccessToken") or "").strip() if isinstance(data, dict) else ""
    if resp.status_code < 300 and token:
        return token

    code = str(data.get("Code") or data.get("code") or f"HTTP {resp.status_code}")
    message = str(data.get("Message") or data.get("message") or "")
    message = message.replace(ak, "***")
    if "NotAuthorised" in code or "NotAuthorized" in code or "Forbidden" in code:
        message += (
            "; the AccessKey needs Token Plan read permission"
            " (main account, or a RAM user with AliyunTokenPlanReadOnlyAccess,"
            " AliyunBSSReadOnlyAccess, a custom policy for"
            " modelstudio:GenerateCLIAccessToken, and Model Studio subscription access)"
        )
    detail = f"{code} {message}".strip()
    raise RuntimeError(f"Alibaba Cloud {_BAILIAN_ACS_ACTION} failed: {detail}")


def _bailian_minted_token(
    ak: str,
    sk: str,
    region: str,
    security_token: str | None,
    timeout: float,
    force: bool = False,
) -> str:
    key = (ak, region)
    now = time.time()
    if not force:
        cached = _BAILIAN_TOKEN_CACHE.get(key)
        if cached and cached[0] > now:
            return cached[1]
    token = _bailian_mint_token(ak, sk, region, security_token, timeout)
    _BAILIAN_TOKEN_CACHE[key] = (now + _BAILIAN_TOKEN_TTL_S, token)
    return token


def _bailian_unwrap(payload: Any) -> Any:
    """Unwrap the Console DataV2 envelope, matching bailian-cli's
    unwrapResponse: {data:{DataV2:{data:{data:...}}}} -> innermost data."""
    if not isinstance(payload, dict):
        return payload
    data = payload.get("data")
    if not isinstance(data, dict):
        return payload
    dv2 = data.get("DataV2")
    if isinstance(dv2, dict):
        inner = dv2.get("data")
        if isinstance(inner, dict) and "data" in inner:
            return inner.get("data")
        return inner if inner is not None else dv2
    inner = data.get("data")
    return inner if inner is not None else data


def _bailian_error(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return "unexpected response"
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    code = data.get("errorCode")
    if data.get("success") is False and code:
        text = str(code)
        if "NotLogined" in text:
            return "console session expired; run: bl auth login --console"
        msg = data.get("errorMsg") or data.get("message") or text
        if "NotAuthorised" in text or "NotAuthorized" in text:
            msg = f"{msg}; check the AccessKey's Token Plan read permission"
        return f"{msg} (code={text})"
    return None


def _bailian_addon_summary(
    cfg: dict[str, Any],
    token: str,
    region: str,
    site: str,
    switch_agent: Any,
    timeout: float,
) -> dict[str, Any] | None:
    """Active personal add-on package totals (用量包), or None.

    Same Console gateway and token as the plan usage. Aggregates all active
    packages; the card only needs the remaining/total credits and the
    nearest expiry.
    """
    code = _BAILIAN_ADDON_COMMODITY.get(site) or _BAILIAN_ADDON_COMMODITY["domestic"]
    try:
        payload = _bailian_console_call(
            _BAILIAN_ADDON_API, {"commodityCode": code},
            token, region, site, switch_agent, timeout,
        )
    except Exception as exc:
        log.info("addon summary failed: %s", safe_err(exc))
        return None
    body = _bailian_unwrap(payload)
    if not isinstance(body, dict):
        return None
    count = int(_to_float(body.get("activeCount")) or 0)
    total = _to_float(body.get("totalCredits"))
    remaining = _to_float(body.get("remainingCredits"))
    if count <= 0 or total is None or remaining is None or total <= 0:
        return None
    return {
        "count": count,
        "total": total,
        "remaining": max(0.0, min(total, remaining)),
        "expires_ms": _to_float(body.get("nearestExpireTime")),
    }


def _bailian_window_title(count: int, unit: str) -> str:
    if unit == "Month":
        return "Monthly"
    if unit == "Week":
        return "Weekly"
    if unit == "Hour":
        return "5-hour" if count == 5 else f"{count}-hour"
    if unit == "Day":
        return "Daily" if count == 1 else f"{count}-day"
    return f"{count} {unit.lower()}"


def _bailian_session_values(cfg: dict[str, Any]) -> dict[str, Any]:
    stored = _bailian_stored_config(cfg)
    ak = str(cfg.get("access_key_id") or stored.get("access_key_id") or "")
    sk = str(cfg.get("access_key_secret") or stored.get("access_key_secret") or "")
    if _looks_like_placeholder(ak) or _looks_like_placeholder(sk):
        ak = sk = ""
    token = str(cfg.get("access_token") or stored.get("access_token") or "")
    if _looks_like_placeholder(token):
        token = ""
    return {
        "region": str(cfg.get("console_region") or stored.get("console_region") or "cn-beijing"),
        "site": str(cfg.get("console_site") or stored.get("console_site") or "domestic"),
        "switch_agent": stored.get("console_switch_agent"),
        "ak": ak,
        "sk": sk,
        "security_token": cfg.get("security_token") or stored.get("security_token"),
        "token": token,
    }


def fetch_bailian_token_plan(cfg: dict[str, Any], timeout: float) -> Snapshot:
    """Alibaba Cloud Bailian Token Plan (monthly Credits).

    With an AccessKey this mints a fresh console token through
    GenerateCLIAccessToken and never needs a browser login; otherwise it falls
    back to the Console session written by ``bl auth login --console``, which
    expires. The gateway reports each quota window as per<N><Unit>Percentage
    (0-1 fraction) and ...ResetTime (epoch ms); the monthly window drives the
    tray value and the card, the others are listed underneath.
    """
    if cfg.get("disabled"):
        return _unconfigured_snapshot("disabled")
    values = _bailian_session_values(cfg)
    region = values["region"]
    site = values["site"]
    switch_agent = values["switch_agent"]
    ak, sk = values["ak"], values["sk"]
    security_token = values["security_token"]
    token = values["token"]

    mint_error: str | None = None
    if ak and sk:
        try:
            token = _bailian_minted_token(ak, sk, region, security_token, timeout)
        except Exception as exc:
            mint_error = safe_err(exc)
            if not token:
                return Snapshot(ok=False, error=mint_error)
    if not token:
        return _unconfigured_snapshot("no Bailian console session; run: bl auth login --console")

    try:
        payload = _bailian_console_call(
            _BAILIAN_USAGE_API, {}, token, region, site, switch_agent, timeout,
        )
    except Exception as exc:
        return Snapshot(ok=False, error=safe_err(exc))

    err = _bailian_error(payload)
    if err and "session expired" in err and ak and sk and not mint_error:
        try:
            token = _bailian_minted_token(
                ak, sk, region, security_token, timeout, force=True,
            )
            payload = _bailian_console_call(
                _BAILIAN_USAGE_API, {}, token, region, site, switch_agent, timeout,
            )
            err = _bailian_error(payload)
        except Exception as exc:
            mint_error = safe_err(exc)
    if err:
        if mint_error:
            err = f"{err} (AccessKey refresh: {mint_error})"
        return Snapshot(ok=False, error=err, raw=payload)

    addon = _bailian_addon_summary(cfg, token, region, site, switch_agent, timeout)
    body = _bailian_unwrap(payload)
    windows: dict[tuple[int, str], dict[str, float | None]] = {}
    if isinstance(body, dict):
        for key, value in body.items():
            match = _BAILIAN_WINDOW_RE.match(str(key))
            if not match:
                continue
            count, unit, kind = int(match.group(1)), match.group(2), match.group(3)
            windows.setdefault((count, unit), {})[kind] = _to_float(value)

    parsed: list[dict[str, Any]] = []
    for (count, unit), entry in windows.items():
        pct = entry.get("Percentage")
        reset = entry.get("ResetTime")
        if pct is None and reset is None:
            continue
        pct_used = None if pct is None else max(0.0, min(100.0, pct * 100.0))
        parsed.append({
            "count": count, "unit": unit, "pct": pct_used, "reset": reset,
            "total": entry.get("TotalCredits"), "used": entry.get("UsedCredits"),
        })
    parsed.sort(key=lambda w: w["count"] * _BAILIAN_WINDOW_HOURS[w["unit"]])

    primary_window = next(
        (w for w in parsed if w["unit"] == "Month" and w["pct"] is not None),
        None,
    )
    if primary_window is None:
        primary_window = next(
            (w for w in reversed(parsed) if w["pct"] is not None), None,
        )
    primary = primary_window["pct"] if primary_window else None

    if primary is None:
        detail = "no quota data" if not parsed else "no usage percentage"
        return Snapshot(primary=None, ok=False, error=detail, raw=payload, addon=addon)

    return Snapshot(
        primary=primary,
        ok=True,
        raw=payload,
        addon=addon,
        windows=[
            {
                "label": _bailian_window_title(w["count"], w["unit"]),
                "pct": w["pct"],
                "reset_ms": w.get("reset"),
                "total": w.get("total"),
                "used": w.get("used"),
                "primary": w is primary_window,
            }
            for w in parsed
            if w["pct"] is not None
        ],
    )


def _bailian_daily_once(
    values: dict[str, Any], token: str, timeout: float, days: int,
) -> tuple[dict[str, dict[str, float]] | None, str | None]:
    now = datetime.now().astimezone()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start = midnight - timedelta(days=max(1, days) - 1)
    req = {
        "productMode": _BAILIAN_TP_PRODUCT_MODE,
        "metricFilters": [{"metricName": "model_usage", "aggMethod": "sum"}],
        "startTime": int(start.timestamp() * 1000),
        "endTime": int(now.timestamp() * 1000),
        "step": _BAILIAN_DAILY_STEP_S,
    }
    try:
        payload = _bailian_console_call(
            _BAILIAN_MONITOR_API, {"reqDTO": req}, token,
            values["region"], values["site"], values["switch_agent"], timeout,
        )
    except Exception as exc:
        return None, safe_err(exc)
    err = _bailian_error(payload)
    if err:
        return None, err
    body = _bailian_unwrap(payload)
    series = body.get("originData") if isinstance(body, dict) else None

    step_ms = _BAILIAN_DAILY_STEP_S * 1000
    days_map: dict[str, dict[str, float]] = {}
    for item in series if isinstance(series, list) else []:
        if not isinstance(item, dict) or item.get("metricName") != "model_usage":
            continue
        usage_type = (item.get("labels") or {}).get("usage_type")
        key = _BAILIAN_USAGE_FIELDS.get(str(usage_type))
        if key is None:
            continue
        for point in item.get("points") or []:
            ts = _to_float(point.get("timestamp"))
            value = _to_float(point.get("value"))
            if ts is None or value is None:
                continue
            # A point's timestamp marks the end of its step bucket, so the
            # day it reports is the local date the bucket starts on.
            day = datetime.fromtimestamp((ts - step_ms) / 1000.0).strftime("%Y-%m-%d")
            days_map.setdefault(day, {})[key] = max(0.0, value)
    return days_map, None


def fetch_bailian_daily_usage(
    cfg: dict[str, Any], timeout: float = 10.0, days: int = _BAILIAN_DAILY_DAYS,
) -> DailyUsage:
    """Daily Token Plan token totals from the Console telemetry gateway.

    Same endpoint and auth as the quota fetch, scoped with
    ``productMode=TokenPlanPersonal`` (what the console Token Plan usage-detail
    page uses). It only contains Token Plan subscription traffic; pay-as-you-go
    API-key traffic is excluded. Cached input tokens are part of ``input`` (and
    ``total``) alongside the separate ``cached`` series; ``output`` is separate.
    """
    if cfg.get("disabled"):
        return DailyUsage(error="disabled")
    values = _bailian_session_values(cfg)
    token = values["token"]
    mint_error: str | None = None
    if values["ak"] and values["sk"]:
        try:
            token = _bailian_minted_token(
                values["ak"], values["sk"], values["region"],
                values["security_token"], timeout,
            )
        except Exception as exc:
            mint_error = safe_err(exc)
            if not token:
                return DailyUsage(error=mint_error)
    if not token:
        return DailyUsage(
            error=mint_error or "no Bailian console session; run: bl auth login --console",
        )

    try:
        days_map, err = _bailian_daily_once(values, token, timeout, days)
    except Exception as exc:
        return DailyUsage(error=safe_err(exc))
    if err and "session expired" in err and values["ak"] and values["sk"] and not mint_error:
        try:
            token = _bailian_minted_token(
                values["ak"], values["sk"], values["region"],
                values["security_token"], timeout, force=True,
            )
            days_map, err = _bailian_daily_once(values, token, timeout, days)
        except Exception as exc:
            mint_error = safe_err(exc)
    if err:
        if mint_error:
            err = f"{err} (AccessKey refresh: {mint_error})"
        return DailyUsage(error=err)
    return DailyUsage(ok=True, days=days_map or {})


def fetch(cfg: dict[str, Any], timeout: float = 10.0) -> Snapshot:
    kind = str(cfg.get("type") or "").lower()
    if kind in BAILIAN_TYPES:
        return fetch_bailian_token_plan(cfg, timeout)
    return Snapshot(ok=False, error=f"unsupported provider type: {kind or '(missing)'}")
