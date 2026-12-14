"""Spend caps ignore X-Client-Id. Session when the gate is on; IP and process always."""

from __future__ import annotations

import pyotp
from fastapi.testclient import TestClient
from starlette.requests import Request

from app import totp_gate
from app.main import app, source_ip

TEST_SECRET = "JBSWY3DPEHPK3PXP"

TURN = {
    "session_id": "11111111-1111-1111-1111-111111111111",
    "scenario_id": "hk-cha-chaan-teng",
    "partner_id": "amelia",
    "settings": {
        "target": "yue",
        "support": "en",
        "level": "beginner",
        "script": "Hant",
        "accent": "en-GB",
        "pinyin_tone": "mark",
        "partner": "amelia",
    },
    "history": [],
    "fired_signals": [],
}

REVIEW = {
    "session_id": "22222222-2222-2222-2222-222222222222",
    "kind": "drill",
    "part": 1,
    "prompt_id": "food-at-home",
    "target_band": 6.5,
    "support": "en",
    "learner_text": "I usually cook at home and yesterday I ate noodles with my sister there.",
    "speech_ms": 45000,
}


def _enable(monkeypatch):
    totp_gate.reset_for_tests()
    monkeypatch.setenv("LINGOCOACH_TOTP_SECRET", TEST_SECRET)
    totp_gate.ensure_configured()


def _disable(monkeypatch):
    totp_gate.reset_for_tests()
    monkeypatch.delenv("LINGOCOACH_TOTP_SECRET", raising=False)
    monkeypatch.delenv("TOTP_SECRET", raising=False)
    monkeypatch.delenv("LINGOCOACH_HTTPS", raising=False)
    monkeypatch.setattr(totp_gate, "_SECRET_FILE", totp_gate._SECRET_FILE.with_name(".totp_secret_test_missing"))
    totp_gate.ensure_configured()
    assert not totp_gate.is_enabled()


def _client_at(ip: str) -> TestClient:
    async def application(scope, receive, send):
        if scope["type"] in {"http", "websocket"}:
            scope = dict(scope)
            scope["client"] = (ip, 50000)
        await app(scope, receive, send)

    return TestClient(application)


def _turn(client: TestClient, client_id: str | None, extra: dict | None = None):
    headers = {}
    if client_id is not None:
        headers["X-Client-Id"] = client_id
    if extra:
        headers.update(extra)
    return client.post("/api/turn", headers=headers, json=TURN)


def _review(client: TestClient, client_id: str | None):
    headers = {}
    if client_id is not None:
        headers["X-Client-Id"] = client_id
    return client.post("/api/ielts/review", headers=headers, json=REVIEW)


def _request(ip: str, headers: dict | None = None) -> Request:
    raw = []
    for key, value in (headers or {}).items():
        raw.append((key.lower().encode(), value.encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/turn",
        "raw_path": b"/api/turn",
        "query_string": b"",
        "headers": raw,
        "client": (ip, 1234),
        "server": ("test", 80),
    }
    return Request(scope)


def test_client_id_does_not_reset_session_budget(monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setattr("app.limits.TURN_SESSION_LIMIT", 2)
    monkeypatch.setattr("app.limits.TURN_IP_LIMIT", 50)
    monkeypatch.setattr("app.limits.TURN_GLOBAL_LIMIT", 50)
    monkeypatch.setattr("app.limits.REVIEW_SESSION_LIMIT", 1)
    monkeypatch.setattr("app.limits.REVIEW_IP_LIMIT", 50)
    monkeypatch.setattr("app.limits.REVIEW_GLOBAL_LIMIT", 50)
    client = TestClient(app)
    code = pyotp.TOTP(TEST_SECRET).now()
    assert client.post("/api/totp/verify", json={"code": code}).status_code == 200
    assert _turn(client, "alpha").status_code == 200
    assert _turn(client, "beta").status_code == 200
    blocked = _turn(client, "gamma")
    assert blocked.status_code == 429
    assert blocked.json()["error"] == "slow_down"
    assert blocked.headers.get("retry-after")
    # Missing header is the same session, still over the cap.
    assert _turn(client, None).status_code == 429

    assert _review(client, "review-a").status_code == 200
    review_blocked = _review(client, "review-b")
    assert review_blocked.status_code == 429
    assert review_blocked.json()["error"] == "slow_down"


def test_public_requests_share_ip_and_global_cap(monkeypatch):
    _disable(monkeypatch)
    monkeypatch.setattr("app.limits.TURN_IP_LIMIT", 2)
    monkeypatch.setattr("app.limits.TURN_GLOBAL_LIMIT", 3)
    same_a = _client_at("203.0.113.10")
    same_b = _client_at("203.0.113.10")
    other = _client_at("203.0.113.11")
    third = _client_at("203.0.113.12")
    assert _turn(same_a, "alpha").status_code == 200
    assert _turn(same_a, "beta").status_code == 200
    renamed = _turn(same_b, "gamma")
    assert renamed.status_code == 429
    assert renamed.json()["error"] == "slow_down"
    assert _turn(same_b, None).status_code == 429
    # A second address still has room under the process cap.
    assert _turn(other, "delta").status_code == 200
    # Process cap is full. A new address and a new client id do not reset it.
    blocked = _turn(third, "epsilon")
    assert blocked.status_code == 429
    assert blocked.json()["error"] == "slow_down"


def test_public_reviews_share_ip_cap(monkeypatch):
    _disable(monkeypatch)
    monkeypatch.setattr("app.limits.REVIEW_IP_LIMIT", 1)
    monkeypatch.setattr("app.limits.REVIEW_GLOBAL_LIMIT", 10)
    client = TestClient(app)
    assert _review(client, "one").status_code == 200
    blocked = _review(client, "two")
    assert blocked.status_code == 429
    assert blocked.json()["error"] == "slow_down"


def test_forwarded_for_cannot_rename_ip_unless_proxy_mode(monkeypatch):
    _disable(monkeypatch)
    monkeypatch.setattr("app.limits.TURN_IP_LIMIT", 1)
    monkeypatch.setattr("app.limits.TURN_GLOBAL_LIMIT", 20)
    client = TestClient(app)
    assert _turn(client, "alpha").status_code == 200
    spoofed = _turn(client, "beta", {"X-Forwarded-For": "198.51.100.20"})
    assert spoofed.status_code == 429

    direct = source_ip(_request("203.0.113.8", {"X-Forwarded-For": "198.51.100.20"}))
    assert direct == "203.0.113.8"


def test_https_proxy_uses_forwarded_for_last_hop(monkeypatch):
    _disable(monkeypatch)
    monkeypatch.setenv("LINGOCOACH_HTTPS", "1")
    monkeypatch.setattr("app.limits.TURN_IP_LIMIT", 1)
    monkeypatch.setattr("app.limits.TURN_GLOBAL_LIMIT", 20)
    client = TestClient(app)
    assert _turn(client, "alpha", {"X-Forwarded-For": "198.51.100.8"}).status_code == 200
    # A client-supplied prefix does not replace the hop the proxy appended.
    prefixed = _turn(client, "beta", {"X-Forwarded-For": "203.0.113.5, 198.51.100.8"})
    assert prefixed.status_code == 429
    assert _turn(client, "gamma", {"X-Forwarded-For": "198.51.100.9"}).status_code == 200

    assert source_ip(_request("127.0.0.1", {"X-Forwarded-For": "203.0.113.5, 198.51.100.8"})) == "198.51.100.8"
    assert source_ip(_request("127.0.0.1")) == "127.0.0.1"
