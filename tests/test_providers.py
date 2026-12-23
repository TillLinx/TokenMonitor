import time
from datetime import date, datetime, timedelta

import providers
from providers import Snapshot, fetch, safe_err

RESET_MS = int((time.time() + 12 * 86400 + 3600) * 1000)


def _cfg(tmp_path, **extra):
    cfg = {
        "type": "bailian_token_plan",
        "access_token": "test-bailian-1234567890",
        "bailian_config": str(tmp_path / "missing.json"),
    }
    cfg.update(extra)
    return cfg


def _envelope(**windows):
    return {"data": {"success": True, "DataV2": {"data": {"data": windows}}}}


def _bucket_end_ms(day):
    """Timestamp of the next local midnight: points mark bucket ends."""
    return int(datetime.combine(day + timedelta(days=1), datetime.min.time()).timestamp() * 1000)


def _daily_envelope(series_days):
    series = []
    for usage_type in ("total_tokens", "input_tokens", "output_tokens", "cached_tokens"):
        points = [
            {"timestamp": _bucket_end_ms(day), "value": entry.get(usage_type, 0.0)}
            for day, entry in sorted(series_days.items())
        ]
        series.append({
            "metricName": "model_usage",
            "labels": {"unit": "tokens", "usage_type": usage_type},
            "points": points,
        })
    return {"data": {"success": True, "DataV2": {"data": {"data": {"originData": series}}}}}


def test_parses_monthly_window(monkeypatch, tmp_path):
    monkeypatch.setattr(providers, "_bailian_console_call", lambda *a, **k: _envelope(
        hasQuotaData=True,
        per1MonthPercentage=0.2345,
        per1MonthResetTime=RESET_MS,
    ))
    snap = fetch(_cfg(tmp_path), timeout=5)
    assert snap.ok, snap.error
    assert abs(snap.primary - 23.45) < 1e-6
    assert len(snap.windows) == 1
    window = snap.windows[0]
    assert window["label"] == "Monthly"
    assert window["primary"] is True
    assert abs(window["pct"] - 23.45) < 1e-6
    assert window["reset_ms"] == RESET_MS


def test_windows_are_sorted_and_monthly_is_primary(monkeypatch, tmp_path):
    monkeypatch.setattr(providers, "_bailian_console_call", lambda *a, **k: _envelope(
        per1MonthPercentage=0.5,
        per5HourPercentage=0.9,
        per1WeekPercentage=0.1,
    ))
    snap = fetch(_cfg(tmp_path), timeout=5)
    assert snap.ok, snap.error
    assert [w["label"] for w in snap.windows] == ["5-hour", "Weekly", "Monthly"]
    assert snap.primary == 50.0
    assert [w["primary"] for w in snap.windows] == [False, False, True]


def test_expired_session_hints_relogin(monkeypatch, tmp_path):
    monkeypatch.setattr(providers, "_bailian_console_call", lambda *a, **k: {
        "data": {"success": False, "errorCode": "NotLogined", "errorMsg": "not logged in"},
    })
    snap = fetch(_cfg(tmp_path), timeout=5)
    assert not snap.ok
    assert not snap.hidden
    assert "bl auth login --console" in (snap.error or "")


def test_access_key_mints_then_retries_once(monkeypatch, tmp_path):
    forces = []
    seen = []

    def fake_mint(ak, sk, region, security_token, timeout, force=False):
        forces.append(force)
        return "minted-token"

    def fake_gateway(api, data, token, region, site, switch_agent, timeout):
        if api.endswith("/addon/summary"):
            return _envelope()
        seen.append(token)
        if len(seen) == 1:
            return {"data": {"success": False, "errorCode": "NotLogined"}}
        return _envelope(per1MonthPercentage=0.23)

    monkeypatch.setattr(providers, "_bailian_minted_token", fake_mint)
    monkeypatch.setattr(providers, "_bailian_console_call", fake_gateway)
    snap = fetch(_cfg(
        tmp_path,
        access_token="",
        access_key_id="test-ak-1234567890",
        access_key_secret="test-sk-1234567890",
    ), timeout=5)
    assert snap.ok, snap.error
    assert seen == ["minted-token", "minted-token"]
    assert forces == [False, True]


def test_reads_active_addon_summary(monkeypatch, tmp_path):
    calls = []

    def fake_gateway(api, data, token, region, site, switch_agent, timeout):
        calls.append((api, data))
        if api.endswith("/usage"):
            return _envelope(per1MonthPercentage=1.0, per1MonthResetTime=RESET_MS)
        if api.endswith("/addon/summary"):
            return {"data": {"success": True, "DataV2": {"data": {"data": {
                "remainingCredits": 14743.84,
                "activeCount": 1,
                "totalCredits": 20000.0,
                "nearestExpireTime": 1799942400000,
            }}}}}
        raise AssertionError(api)

    monkeypatch.setattr(providers, "_bailian_console_call", fake_gateway)
    snap = fetch(_cfg(tmp_path), timeout=5)
    assert snap.ok, snap.error
    assert snap.addon is not None
    assert snap.addon["count"] == 1
    assert abs(snap.addon["total"] - 20000.0) < 1e-6
    assert abs(snap.addon["remaining"] - 14743.84) < 1e-6
    addon_data = next(data for api, data in calls if api.endswith("/addon/summary"))
    assert addon_data["commodityCode"] == "sfm_tokenplansoloaddon_public_cn"


def test_addon_summary_absent_without_active_packages(monkeypatch, tmp_path):
    def fake_gateway(api, data, token, region, site, switch_agent, timeout):
        if api.endswith("/usage"):
            return _envelope(per1MonthPercentage=0.5)
        return {"data": {"success": True, "DataV2": {"data": {"data": {
            "remainingCredits": 0,
            "activeCount": 0,
            "totalCredits": 0,
            "nearestExpireTime": 0,
        }}}}}

    monkeypatch.setattr(providers, "_bailian_console_call", fake_gateway)
    snap = fetch(_cfg(tmp_path), timeout=5)
    assert snap.ok, snap.error
    assert snap.addon is None


def test_mint_failure_surfaces(monkeypatch, tmp_path):
    def fake_mint(*args, **kwargs):
        raise RuntimeError(
            "Alibaba Cloud GenerateCLIAccessToken failed: InvalidAccessKeyId.NotFound",
        )

    monkeypatch.setattr(providers, "_bailian_minted_token", fake_mint)
    snap = fetch(_cfg(
        tmp_path,
        access_token="",
        access_key_id="test-ak-1234567890",
        access_key_secret="test-sk-1234567890",
    ), timeout=5)
    assert not snap.ok
    assert not snap.hidden
    assert "InvalidAccessKeyId" in (snap.error or "")


def test_missing_session_is_hidden_but_explains_itself(tmp_path):
    snap = fetch(_cfg(tmp_path, access_token=""), timeout=5)
    assert snap.hidden
    assert "bl auth login --console" in (snap.error or "")


def test_disabled_provider_is_hidden(tmp_path):
    snap = fetch(_cfg(tmp_path, disabled=True), timeout=5)
    assert snap.hidden


def test_unsupported_type_is_reported(tmp_path):
    snap = fetch({"type": "openrouter", "name": "old"}, timeout=5)
    assert not snap.ok
    assert "unsupported provider type: openrouter" in (snap.error or "")


def test_safe_err_redacts_and_stays_on_one_line():
    class Boom(Exception):
        def __str__(self):
            return (
                "HTTPSConnectionPool(host='api.example.com', port=443): "
                "Max retries exceeded with url: /v1/usage?api_key=sk-secret\n"
                "Caused by SSLError: certificate verify failed"
            )

    msg = safe_err(Boom())
    assert "\n" not in msg
    assert "sk-secret" not in msg
    assert "url: (redacted)" in msg
    assert "api.example.com" in msg
    assert len(msg) <= 160


def test_placeholder_keys_are_ignored():
    assert providers._looks_like_placeholder("REPLACE_ME")
    assert providers._looks_like_placeholder("sk-cp-REPLACE_ME")
    assert providers._looks_like_placeholder("Bearer YOUR_TOKEN")
    assert providers._looks_like_placeholder("")
    assert not providers._looks_like_placeholder("sk-abcYOUR_TOKENdef")
    assert not providers._looks_like_placeholder("LTAI5tRealKey")


def test_snapshot_defaults():
    snap = Snapshot()
    assert snap.primary is None
    assert snap.ok is False
    assert snap.stale is False
    assert snap.windows == []
    assert snap.addon is None


# ---------- daily usage ----------

def test_daily_usage_parses_buckets_and_maps_end_timestamps(monkeypatch, tmp_path):
    calls = []
    day1 = date(2026, 12, 20)
    day2 = date(2026, 12, 21)

    def fake_gateway(api, data, token, region, site, switch_agent, timeout):
        calls.append((api, data, switch_agent))
        return _daily_envelope({
            day1: {"total_tokens": 1000, "input_tokens": 400,
                   "output_tokens": 600, "cached_tokens": 100},
            day2: {"total_tokens": 2000, "input_tokens": 800,
                   "output_tokens": 1200, "cached_tokens": 0},
        })

    monkeypatch.setattr(providers, "_bailian_console_call", fake_gateway)
    usage = providers.fetch_bailian_daily_usage(_cfg(tmp_path), timeout=5)
    assert usage.ok, usage.error
    assert usage.days[day1.isoformat()] == {
        "total": 1000.0, "input": 400.0, "output": 600.0, "cached": 100.0,
    }
    assert usage.days[day2.isoformat()]["cached"] == 0.0
    assert len(calls) == 1
    api, data, _switch = calls[0]
    assert api == providers._BAILIAN_MONITOR_API
    req = data["reqDTO"]
    assert req["productMode"] == "TokenPlanPersonal"
    assert "workspaceId" not in req
    assert req["step"] == 86400
    assert req["metricFilters"] == [{"metricName": "model_usage", "aggMethod": "sum"}]
    start_local = datetime.fromtimestamp(req["startTime"] / 1000)
    assert (start_local.hour, start_local.minute, start_local.second) == (0, 0, 0)
    assert start_local.date() == date.today() - timedelta(days=29)


def test_daily_usage_ignores_image_tokens_series(monkeypatch, tmp_path):
    day = date(2026, 12, 23)
    envelope = _daily_envelope({
        day: {"total_tokens": 500, "input_tokens": 300,
              "output_tokens": 200, "cached_tokens": 100},
    })
    origin = envelope["data"]["DataV2"]["data"]["data"]["originData"]
    origin.append({
        "metricName": "model_usage",
        "labels": {"unit": "tokens", "usage_type": "image_tokens"},
        "points": [{"timestamp": _bucket_end_ms(day), "value": 12345.0}],
    })
    monkeypatch.setattr(providers, "_bailian_console_call", lambda *a, **k: envelope)
    usage = providers.fetch_bailian_daily_usage(_cfg(tmp_path), timeout=5)
    assert usage.ok, usage.error
    assert usage.days[day.isoformat()] == {
        "total": 500.0, "input": 300.0, "output": 200.0, "cached": 100.0,
    }


def test_daily_usage_reports_gateway_errors(monkeypatch, tmp_path):
    monkeypatch.setattr(providers, "_bailian_console_call", lambda *a, **k: {
        "data": {"success": False, "errorCode": "NotAuthorised",
                 "errorMsg": "no permission"},
    })
    usage = providers.fetch_bailian_daily_usage(_cfg(tmp_path), timeout=5)
    assert not usage.ok
    assert "permission" in (usage.error or "")


def test_daily_usage_access_key_refreshes_expired_session(monkeypatch, tmp_path):
    forces = []
    tokens_seen = []

    def fake_mint(ak, sk, region, security_token, timeout, force=False):
        forces.append(force)
        return "minted-token"

    def fake_gateway(api, data, token, region, site, switch_agent, timeout):
        tokens_seen.append(token)
        if len(tokens_seen) == 1:
            return {"data": {"success": False, "errorCode": "NotLogined",
                             "errorMsg": "not logged in"}}
        return _daily_envelope({date.today(): {"total_tokens": 5}})

    monkeypatch.setattr(providers, "_bailian_minted_token", fake_mint)
    monkeypatch.setattr(providers, "_bailian_console_call", fake_gateway)
    usage = providers.fetch_bailian_daily_usage(_cfg(
        tmp_path,
        access_token="",
        access_key_id="test-ak-1234567890",
        access_key_secret="test-sk-1234567890",
    ), timeout=5)
    assert usage.ok, usage.error
    assert forces == [False, True]
    assert tokens_seen == ["minted-token", "minted-token"]
    assert usage.days[date.today().isoformat()]["total"] == 5.0


def test_daily_usage_without_session_reports_login_hint(tmp_path):
    usage = providers.fetch_bailian_daily_usage(_cfg(tmp_path, access_token=""), timeout=5)
    assert not usage.ok
    assert "bl auth login --console" in (usage.error or "")
