"""TOTP unlock gate: invalid codes, session cookie, protected routes, public health."""

from __future__ import annotations

import hashlib
import hmac
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pyotp
import pytest
from fastapi.testclient import TestClient

from app import totp_gate
from app.limits import TOTP_IP_WINDOW_S
from app.totp_setup import main as totp_setup_main
from app.main import app

# Fixed test-only base32 secret (not a production value).
TEST_SECRET = "JBSWY3DPEHPK3PXP"


def _enable(monkeypatch):
    totp_gate.reset_for_tests()
    monkeypatch.setenv("LINGOCOACH_TOTP_SECRET", TEST_SECRET)
    totp_gate.ensure_configured()
    assert totp_gate.is_enabled()


def _disable(monkeypatch):
    totp_gate.reset_for_tests()
    monkeypatch.delenv("LINGOCOACH_TOTP_SECRET", raising=False)
    monkeypatch.delenv("TOTP_SECRET", raising=False)
    # Avoid picking up a developer .totp_secret during tests.
    monkeypatch.setattr(totp_gate, "_SECRET_FILE", totp_gate._SECRET_FILE.with_name(".totp_secret_test_missing"))
    totp_gate.ensure_configured()
    assert not totp_gate.is_enabled()


def test_health_public_without_cookie(monkeypatch):
    _enable(monkeypatch)
    client = TestClient(app)
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_turn_without_cookie_is_401(monkeypatch):
    _enable(monkeypatch)
    client = TestClient(app)
    response = client.post(
        "/api/turn",
        json={
            "session_id": "s",
            "scenario_id": "hk-cha-chaan-teng",
            "settings": {
                "target": "yue",
                "support": "en",
                "level": "beginner",
                "script": "Hant",
                "accent": "en-GB",
                "pinyin_tone": "mark",
            },
            "history": [],
        },
    )
    assert response.status_code == 401
    assert response.json()["error"] == "auth_required"


def test_index_redirects_to_login(monkeypatch):
    _enable(monkeypatch)
    client = TestClient(app, follow_redirects=False)
    response = client.get("/", headers={"Accept": "text/html"})
    assert response.status_code == 303
    assert response.headers.get("location") == "/login"


def test_invalid_code_is_401(monkeypatch):
    _enable(monkeypatch)
    client = TestClient(app)
    response = client.post("/api/totp/verify", json={"code": "000000"})
    assert response.status_code == 401
    assert response.json()["error"] == "invalid_code"
    assert totp_gate.COOKIE_NAME not in response.cookies


def test_valid_code_sets_session_and_unlocks(monkeypatch):
    _enable(monkeypatch)
    client = TestClient(app)
    code = pyotp.TOTP(TEST_SECRET).now()
    response = client.post("/api/totp/verify", json={"code": code})
    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert totp_gate.COOKIE_NAME in response.cookies
    # Local HTTP: Secure must stay off so the browser stores lc_session.
    set_cookie = response.headers.get("set-cookie") or ""
    assert "Secure" not in set_cookie
    assert totp_gate.SESSION_MAX_AGE_S == 40 * 60
    assert "Max-Age=2400" in set_cookie or "max-age=2400" in set_cookie.lower()

    catalogue = client.get("/api/catalogue")
    assert catalogue.status_code == 200
    assert "partners" in catalogue.json()

    turn = client.post(
        "/api/turn",
        json={
            "session_id": "s",
            "scenario_id": "hk-cha-chaan-teng",
            "settings": {
                "target": "yue",
                "support": "en",
                "level": "beginner",
                "script": "Hant",
                "accent": "en-GB",
                "pinyin_tone": "mark",
            },
            "history": [],
        },
    )
    assert turn.status_code == 200


def test_secure_cookie_when_https_proxy_mode(monkeypatch):
    """Behind Caddy, deploy sets LINGOCOACH_HTTPS=1; cookie must be Secure."""
    _enable(monkeypatch)
    monkeypatch.setenv("LINGOCOACH_HTTPS", "1")
    client = TestClient(app)
    code = pyotp.TOTP(TEST_SECRET).now()
    response = client.post(
        "/api/totp/verify",
        json={"code": code},
        headers={"X-Forwarded-Proto": "https"},
    )
    assert response.status_code == 200
    set_cookie = response.headers.get("set-cookie") or ""
    assert "Secure" in set_cookie
    assert "HttpOnly" in set_cookie


def test_secure_cookie_with_https_flag_without_forwarded_header(monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setenv("LINGOCOACH_HTTPS", "1")
    client = TestClient(app)
    code = pyotp.TOTP(TEST_SECRET).now()
    response = client.post("/api/totp/verify", json={"code": code})
    assert response.status_code == 200
    assert "Secure" in (response.headers.get("set-cookie") or "")


def test_no_secure_cookie_when_forwarded_proto_spoofed_without_flag(monkeypatch):
    """Ignore X-Forwarded-Proto unless LINGOCOACH_HTTPS is opted in."""
    _enable(monkeypatch)
    monkeypatch.delenv("LINGOCOACH_HTTPS", raising=False)
    client = TestClient(app)
    code = pyotp.TOTP(TEST_SECRET).now()
    response = client.post(
        "/api/totp/verify",
        json={"code": code},
        headers={"X-Forwarded-Proto": "https"},
    )
    assert response.status_code == 200
    assert "Secure" not in (response.headers.get("set-cookie") or "")


def test_login_page_is_public(monkeypatch):
    _enable(monkeypatch)
    client = TestClient(app)
    response = client.get("/login")
    assert response.status_code == 200
    assert "LingoCoach" in response.text
    assert "one-time" in response.text.lower() or "Unlock" in response.text


def test_setup_unavailable_without_just_created(monkeypatch):
    _enable(monkeypatch)
    client = TestClient(app)
    response = client.get("/api/totp/setup")
    assert response.status_code == 404


def test_setup_once_after_mark(monkeypatch):
    _enable(monkeypatch)
    totp_gate.mark_just_created()
    client = TestClient(app)
    first = client.get("/api/totp/setup")
    assert first.status_code == 200
    body = first.json()
    assert body["otpauth_uri"].startswith("otpauth://totp/")
    assert body["secret_length"] == len(TEST_SECRET)
    second = client.get("/api/totp/setup")
    assert second.status_code == 404


def test_gate_skipped_when_unset(monkeypatch):
    _disable(monkeypatch)
    client = TestClient(app)
    response = client.get("/api/catalogue")
    assert response.status_code == 200


def test_totp_secret_alias_enables_gate(monkeypatch):
    totp_gate.reset_for_tests()
    monkeypatch.delenv("LINGOCOACH_TOTP_SECRET", raising=False)
    monkeypatch.setenv("TOTP_SECRET", TEST_SECRET)
    monkeypatch.setattr(totp_gate, "_SECRET_FILE", totp_gate._SECRET_FILE.with_name(".totp_secret_test_missing"))
    totp_gate.ensure_configured()
    assert totp_gate.is_enabled()
    client = TestClient(app)
    assert client.get("/api/catalogue").status_code == 401
    code = pyotp.TOTP(TEST_SECRET).now()
    assert client.post("/api/totp/verify", json={"code": code}).status_code == 200
    assert client.get("/api/catalogue").status_code == 200


def test_static_assets_gated_when_enabled(monkeypatch):
    _enable(monkeypatch)
    client = TestClient(app)
    response = client.get("/static/styles.css")
    assert response.status_code == 401


@pytest.mark.parametrize(
    "raw",
    [
        '"JBSWY3DPEHPK3PXP"',
        "'JBSWY3DPEHPK3PXP'",
        "JBSW Y3DP EHPK 3PXP",
        "jbswy3dpehpk3pxp",
        "JBSWY3DPEHPK3PXP====",
        "  JBSWY3DPEHPK3PXP \n",
    ],
)
def test_normalize_secret_strips_quotes_spaces_padding(raw):
    assert totp_gate.normalize_secret(raw) == TEST_SECRET


def test_messy_env_secret_verifies_like_clean_secret(monkeypatch):
    """Quoted/spaced env values must verify the same codes GA would mint."""
    totp_gate.reset_for_tests()
    monkeypatch.setenv("LINGOCOACH_TOTP_SECRET", f'"{TEST_SECRET}"')
    monkeypatch.setattr(
        totp_gate, "_SECRET_FILE", totp_gate._SECRET_FILE.with_name(".totp_secret_test_missing")
    )
    totp_gate.ensure_configured()
    assert totp_gate.current_secret() == TEST_SECRET
    code = pyotp.TOTP(TEST_SECRET).now()
    assert totp_gate.verify_code(code)
    client = TestClient(app)
    response = client.post("/api/totp/verify", json={"code": code})
    assert response.status_code == 200


def test_env_secret_wins_over_file(monkeypatch, tmp_path):
    totp_gate.reset_for_tests()
    other = pyotp.random_base32()
    secret_file = tmp_path / ".totp_secret"
    secret_file.write_text(other + "\n", encoding="utf-8")
    monkeypatch.setattr(totp_gate, "_SECRET_FILE", secret_file)
    monkeypatch.setenv("LINGOCOACH_TOTP_SECRET", TEST_SECRET)
    totp_gate.ensure_configured()
    assert totp_gate.current_secret() == TEST_SECRET
    env_code = pyotp.TOTP(TEST_SECRET).now()
    file_code = pyotp.TOTP(other).now()
    assert totp_gate.verify_code(env_code)
    if file_code != env_code:
        assert not totp_gate.verify_code(file_code)


def test_verify_accepts_plus_minus_two_windows(monkeypatch):
    _enable(monkeypatch)
    totp = totp_gate._totp(TEST_SECRET)
    now = totp_gate._now_utc()
    for offset in (-2, -1, 0, 1, 2):
        assert totp_gate.verify_code(totp.at(now, offset))
    assert not totp_gate.verify_code(totp.at(now, -3))
    assert not totp_gate.verify_code(totp.at(now, 3))


def test_verify_strips_spaces_in_submitted_code(monkeypatch):
    _enable(monkeypatch)
    code = pyotp.TOTP(TEST_SECRET).now()
    spaced = f" {code[:3]} {code[3:]} "
    client = TestClient(app)
    response = client.post("/api/totp/verify", json={"code": spaced})
    assert response.status_code == 200
    assert totp_gate.COOKIE_NAME in response.cookies


def test_totp_setup_uses_env_not_divergent_file(monkeypatch, tmp_path, capsys):
    """CLI enroll helper must print the same secret the running gate verifies."""
    totp_gate.reset_for_tests()
    other = pyotp.random_base32()
    secret_file = tmp_path / ".totp_secret"
    secret_file.write_text(other + "\n", encoding="utf-8")
    monkeypatch.setattr(totp_gate, "_SECRET_FILE", secret_file)
    monkeypatch.setenv("LINGOCOACH_TOTP_SECRET", TEST_SECRET)
    assert totp_setup_main([]) == 0
    out = capsys.readouterr().out
    assert totp_gate.provisioning_uri(TEST_SECRET) in out
    assert totp_gate.provisioning_uri(other) not in out
    assert "does not rotate this secret" in out.lower()


def test_login_page_invalid_copy_mentions_time_and_allows_spaces(monkeypatch):
    _enable(monkeypatch)
    html = TestClient(app).get("/login").text
    assert 'maxlength="6"' not in html
    assert "30-second" in html
    assert "agree on the time" in html


def test_session_cookie_max_age_is_forty_minutes(monkeypatch):
    _enable(monkeypatch)
    client = TestClient(app)
    code = pyotp.TOTP(TEST_SECRET).now()
    response = client.post("/api/totp/verify", json={"code": code})
    assert response.status_code == 200
    set_cookie = response.headers.get("set-cookie") or ""
    assert totp_gate.COOKIE_NAME in set_cookie
    assert "Max-Age=2400" in set_cookie or "max-age=2400" in set_cookie.lower()
    assert totp_gate.SESSION_MAX_AGE_S == 40 * 60


def test_session_invalid_after_idle_timeout(monkeypatch):
    """Signed cookie expires after 40 minutes of idle time (no remint)."""
    _enable(monkeypatch)
    client = TestClient(app, follow_redirects=False)
    t0 = 1_700_000_000
    monkeypatch.setattr(totp_gate, "_now_ts", lambda: t0)
    code = pyotp.TOTP(TEST_SECRET).now()
    login = client.post("/api/totp/verify", json={"code": code})
    assert login.status_code == 200
    token = login.cookies.get(totp_gate.COOKIE_NAME)
    assert token
    assert totp_gate.session_valid(token)

    monkeypatch.setattr(totp_gate, "_now_ts", lambda: t0 + totp_gate.SESSION_MAX_AGE_S + 1)
    assert not totp_gate.session_valid(token)
    html = client.get("/", headers={"Accept": "text/html"})
    assert html.status_code == 303
    assert html.headers.get("location") == "/login"
    api = client.get("/api/catalogue")
    assert api.status_code == 401
    assert api.json()["error"] == "session_expired"


def test_idle_timeout_slides_on_authenticated_request(monkeypatch):
    """Active use remints lc_session so 40 minutes is idle, not wall-clock from login."""
    _enable(monkeypatch)
    client = TestClient(app)
    t0 = 1_700_000_000
    monkeypatch.setattr(totp_gate, "_now_ts", lambda: t0)
    code = pyotp.TOTP(TEST_SECRET).now()
    assert client.post("/api/totp/verify", json={"code": code}).status_code == 200

    monkeypatch.setattr(totp_gate, "_now_ts", lambda: t0 + 30 * 60)
    mid = client.get("/api/catalogue")
    assert mid.status_code == 200
    set_cookie = mid.headers.get("set-cookie") or ""
    assert "Max-Age=2400" in set_cookie or "max-age=2400" in set_cookie.lower()

    monkeypatch.setattr(totp_gate, "_now_ts", lambda: t0 + 55 * 60)
    assert client.get("/api/catalogue").status_code == 200

    monkeypatch.setattr(totp_gate, "_now_ts", lambda: t0 + 55 * 60 + totp_gate.SESSION_MAX_AGE_S + 1)
    late = client.get("/api/catalogue")
    assert late.status_code == 401
    assert late.json()["error"] == "session_expired"


def test_logout_clears_cookie_and_gates_again(monkeypatch):
    _enable(monkeypatch)
    client = TestClient(app, follow_redirects=False)
    code = pyotp.TOTP(TEST_SECRET).now()
    login = client.post("/api/totp/verify", json={"code": code})
    assert login.status_code == 200
    assert client.get("/api/catalogue").status_code == 200

    out = client.post("/logout")
    assert out.status_code == 303
    assert out.headers.get("location") == "/login"
    set_cookie = out.headers.get("set-cookie") or ""
    assert totp_gate.COOKIE_NAME in set_cookie
    assert "Max-Age=0" in set_cookie or "max-age=0" in set_cookie.lower()

    assert client.get("/api/catalogue").status_code == 401
    home = client.get("/", headers={"Accept": "text/html"})
    assert home.status_code == 303
    assert home.headers.get("location") == "/login"


def test_api_logout_clears_cookie(monkeypatch):
    _enable(monkeypatch)
    client = TestClient(app)
    code = pyotp.TOTP(TEST_SECRET).now()
    assert client.post("/api/totp/verify", json={"code": code}).status_code == 200
    response = client.post("/api/totp/logout")
    assert response.status_code == 200
    assert response.json() == {"ok": True}
    set_cookie = response.headers.get("set-cookie") or ""
    assert totp_gate.COOKIE_NAME in set_cookie
    assert "Max-Age=0" in set_cookie or "max-age=0" in set_cookie.lower()
    assert client.get("/api/catalogue").status_code == 401


def test_logout_without_cookie_still_redirects(monkeypatch):
    _enable(monkeypatch)
    client = TestClient(app, follow_redirects=False)
    response = client.post("/logout")
    assert response.status_code == 303
    assert response.headers.get("location") == "/login"


def _client_at(ip: str) -> TestClient:
    """ASGI peer address. Starlette's TestClient always uses host ``testclient``."""

    async def application(scope, receive, send):
        if scope["type"] in {"http", "websocket"}:
            scope = dict(scope)
            scope["client"] = (ip, 50000)
        await app(scope, receive, send)

    return TestClient(application)


def _assert_secret_and_code_absent(blob: str, *needles: str) -> None:
    for needle in needles:
        assert needle not in blob


def test_totp_five_failures_then_429_and_correct_code_stays_hidden(monkeypatch):
    """Five bad guesses lock the IP. A correct code during lockout is still 429."""
    _enable(monkeypatch)
    client = _client_at("203.0.113.10")
    code = pyotp.TOTP(TEST_SECRET).now()
    for _ in range(5):
        bad = client.post("/api/totp/verify", json={"code": "135790"})
        assert bad.status_code == 401
        assert bad.json()["error"] == "invalid_code"
        _assert_secret_and_code_absent(bad.text, TEST_SECRET, "135790", code)
    locked = client.post("/api/totp/verify", json={"code": code})
    assert locked.status_code == 429
    assert locked.json() == {"error": "too_many_attempts"}
    retry = int(locked.headers["retry-after"])
    assert 1 <= retry <= TOTP_IP_WINDOW_S + 1
    _assert_secret_and_code_absent(locked.text, TEST_SECRET, code, "135790")
    # Still locked: the correct code did not clear the counter or open a session.
    again = client.post("/api/totp/verify", json={"code": code})
    assert again.status_code == 429
    assert totp_gate.COOKIE_NAME not in (again.headers.get("set-cookie") or "")

    other = _client_at("203.0.113.11")
    other_bad = other.post("/api/totp/verify", json={"code": "246801"})
    assert other_bad.status_code == 401
    opened = other.post("/api/totp/verify", json={"code": code})
    assert opened.status_code == 200
    assert opened.json() == {"ok": True}


def test_totp_global_failure_ceiling_blocks_a_fresh_ip(monkeypatch):
    """Rotating source addresses still hits the process-wide guess cap."""
    _enable(monkeypatch)
    monkeypatch.setattr("app.limits.TOTP_GLOBAL_FAILURES", 3)
    code = pyotp.TOTP(TEST_SECRET).now()
    for index in range(3):
        client = _client_at(f"203.0.113.{index + 1}")
        response = client.post("/api/totp/verify", json={"code": "135790"})
        assert response.status_code == 401
        _assert_secret_and_code_absent(response.text, TEST_SECRET, code, "135790")
    fresh = _client_at("203.0.113.50")
    blocked = fresh.post("/api/totp/verify", json={"code": code})
    assert blocked.status_code == 429
    assert blocked.json() == {"error": "too_many_attempts"}
    _assert_secret_and_code_absent(blocked.text, TEST_SECRET, code)


def test_totp_lockout_expires_with_the_window(monkeypatch):
    _enable(monkeypatch)
    clock = {"now": 1_000_000.0}
    monkeypatch.setattr("app.limits.time.monotonic", lambda: clock["now"])
    client = TestClient(app)
    for _ in range(5):
        assert client.post("/api/totp/verify", json={"code": "135790"}).status_code == 401
    assert client.post("/api/totp/verify", json={"code": "135790"}).status_code == 429
    clock["now"] += TOTP_IP_WINDOW_S + 1
    assert client.post("/api/totp/verify", json={"code": "135790"}).status_code == 401


def test_accepted_code_cannot_be_reused_later_window_can(monkeypatch):
    _enable(monkeypatch)
    fixed = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(totp_gate, "_now_utc", lambda: fixed)
    totp = pyotp.TOTP(TEST_SECRET)
    code = totp.at(fixed)
    client = TestClient(app)
    first = client.post("/api/totp/verify", json={"code": code})
    assert first.status_code == 200
    set_cookie = first.headers.get("set-cookie") or ""
    assert "HttpOnly" in set_cookie
    assert "samesite=lax" in set_cookie.lower()
    assert "max-age=2400" in set_cookie.lower()
    assert totp_gate._accepted
    for stored in totp_gate._accepted:
        assert stored != code
        assert len(stored) == 64
    replay = client.post("/api/totp/verify", json={"code": f"{code[:3]} {code[3:]}"})
    assert replay.status_code == 401
    assert replay.json()["error"] == "invalid_code"
    assert "set-cookie" not in {name.lower() for name in replay.headers}
    _assert_secret_and_code_absent(replay.text, TEST_SECRET, code)

    later = fixed + timedelta(seconds=totp_gate.PERIOD_SECONDS)
    monkeypatch.setattr(totp_gate, "_now_utc", lambda: later)
    later_code = totp.at(later)
    assert later_code != code
    # The first code is still inside valid_window, but it was already accepted.
    assert client.post("/api/totp/verify", json={"code": code}).status_code == 401
    opened = client.post("/api/totp/verify", json={"code": later_code})
    assert opened.status_code == 200
    assert opened.json() == {"ok": True}


def test_totp_secret_and_code_never_logged(monkeypatch, caplog):
    _enable(monkeypatch)
    caplog.set_level(logging.DEBUG)
    code = pyotp.TOTP(TEST_SECRET).now()
    client = TestClient(app)
    bad = client.post("/api/totp/verify", json={"code": "135790"})
    ok = client.post("/api/totp/verify", json={"code": code})
    assert bad.status_code == 401
    assert ok.status_code == 200
    blob = "\n".join(
        [caplog.text, bad.text, ok.text]
        + [record.getMessage() for record in caplog.records]
        + [str(record.args) for record in caplog.records]
    )
    _assert_secret_and_code_absent(blob, TEST_SECRET, code, "135790")
    assert "result=invalid_code" in caplog.text
    assert "result=ok" in caplog.text


def test_login_page_says_too_many_tries(monkeypatch):
    _enable(monkeypatch)
    html = TestClient(app).get("/login").text
    assert "Too many tries. Wait a moment and try again." in html
    assert "尝试次数过多。请稍等后再试。" in html
    assert "試得太多。等一陣再試。" in html
    assert "response.status === 429" in html
    assert "valid_window" not in html
    assert "TOTP_IP" not in html


def test_budget_id_stable_across_sliding_remint_and_legacy_cookie(monkeypatch):
    _enable(monkeypatch)
    t0 = 1_700_000_000
    monkeypatch.setattr(totp_gate, "_now_ts", lambda: t0)
    first = totp_gate.mint_session_token()
    assert first is not None and first.count(".") == 2
    budget_id = totp_gate.session_budget_id(first)
    assert budget_id
    monkeypatch.setattr(totp_gate, "_now_ts", lambda: t0 + 60)
    second = totp_gate.mint_session_token(first)
    assert totp_gate.session_budget_id(second) == budget_id
    assert TEST_SECRET not in first
    assert TEST_SECRET not in budget_id

    secret = totp_gate.current_secret()
    assert secret
    exp = t0 + 60 + totp_gate.SESSION_MAX_AGE_S
    payload = str(exp)
    sig = hmac.new(totp_gate._signing_key(secret), payload.encode(), hashlib.sha256).hexdigest()
    legacy = f"{payload}.{sig}"
    assert totp_gate.session_valid(legacy)
    legacy_id = totp_gate.session_budget_id(legacy)
    carried = totp_gate.mint_session_token(legacy)
    assert carried is not None and carried.count(".") == 2
    assert totp_gate.session_budget_id(carried) == legacy_id
    assert TEST_SECRET not in legacy


def test_portal_js_has_visible_logout_control():
    js = (Path(__file__).resolve().parents[1] / "app" / "static" / "app.js").read_text(encoding="utf-8")
    assert 'action="/logout"' in js
    assert "登出" in js
    assert 'logout: "Logout"' in js
    assert "logoutControl()" in js
    assert "function logoutControl" in js
