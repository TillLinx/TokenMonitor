import time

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
