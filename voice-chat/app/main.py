"""HTTP service for LingoCoach. Port comes from the process, default 8066.

TOTP: set LINGOCOACH_TOTP_SECRET or TOTP_SECRET (base32), or run
`python -m app.totp_setup` to write voice-chat/.totp_secret, then open
Authenticator and enter the code at /login. Unset secret = gate off (dev).
A public host must set LINGOCOACH_TOTP_SECRET; local 127.0.0.1 still boots
without one. Login guesses are capped per IP and process-wide (see
app.limits). Turn and review spend ignores X-Client-Id: session id when
the gate is on, plus an IP ceiling and a process-wide ceiling.
One-time enroll page: `python -m app.totp_qr` → GET /setup/qr?token=…
(open on Mac Chrome; in Google Authenticator tap + → Enter a setup key.
Do not scan with iPhone Camera — it opens Apple Passwords, not GA).
"""

from __future__ import annotations

import logging
import os
import sys
import time
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware

from app.coach import ServiceError, handle_turn, validate_request
from app.keyfile import current_openrouter_key, ensure_openrouter_key, missing_key_reason
from app.ielts_prompts import DIAGNOSTIC, gloss_for, public_bank
from app.ielts_review import handle_review, validate_review_request
from app.ielts_writing import PROMPTS as WRITING_PROMPTS
from app.ielts_writing import check_script
from app import limits as spend_limits
from app.partners import all_partners, public_partner
from app.scenarios import enabled_scenarios, public_scenario
from app import totp_gate
from app import totp_qr

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger("lingocoach")

STATIC = Path(__file__).resolve().parent / "static"

app = FastAPI(title="LingoCoach", docs_url=None, redoc_url=None)


def request_is_https(request: Request) -> bool:
    """True when the client connection is HTTPS (direct or via reverse proxy).

    Behind Caddy/nginx, uvicorn sees http://127.0.0.1; trust X-Forwarded-Proto
    only when LINGOCOACH_HTTPS is set (deploy-vps.sh --https sets this). In that
    mode, prefer Secure session cookies so lc_session is not sent on plain HTTP.
    """
    if request.url.scheme == "https":
        return True
    flag = os.environ.get("LINGOCOACH_HTTPS", "").strip().lower()
    if flag not in {"1", "true", "yes", "on"}:
        return False
    forwarded = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if forwarded == "https":
        return True
    # HTTPS proxy mode: public access is https:// only; set Secure even if the
    # header is missing (e.g. health check or misconfigured proxy).
    return True


_PROXY_FLAGS = {"1", "true", "yes", "on"}


def _proxy_mode() -> bool:
    """True when Caddy is the trusted proxy (deploy-vps.sh --https)."""
    return os.environ.get("LINGOCOACH_HTTPS", "").strip().lower() in _PROXY_FLAGS


def source_ip(request: Request) -> str:
    """Address for rate limits. The client cannot rename this.

    X-Forwarded-For is used only in proxy mode. Caddy appends the connecting
    client, so the last hop is the one we saw. Otherwise the header is
    ignored and the socket peer is used (HTTP mode binds the public port
    directly). Direct hits on loopback uvicorn can still set the header;
    that port is not published when --https is on.
    """
    peer = request.client.host if request.client and request.client.host else "unknown"
    if not _proxy_mode():
        return peer
    forwarded = request.headers.get("x-forwarded-for") or ""
    hops = [part.strip() for part in forwarded.split(",") if part.strip()]
    return hops[-1] if hops else peer


def _budget_checks(request: Request, kind: str) -> list[tuple[str, int, float]]:
    """Session (gate on) + IP + process. Never the X-Client-Id header."""
    if kind == "turn":
        session_limit = spend_limits.TURN_SESSION_LIMIT
        ip_limit = spend_limits.TURN_IP_LIMIT
        global_limit = spend_limits.TURN_GLOBAL_LIMIT
        window = spend_limits.TURN_WINDOW_S
    else:
        session_limit = spend_limits.REVIEW_SESSION_LIMIT
        ip_limit = spend_limits.REVIEW_IP_LIMIT
        global_limit = spend_limits.REVIEW_GLOBAL_LIMIT
        window = spend_limits.REVIEW_WINDOW_S
    checks: list[tuple[str, int, float]] = []
    if totp_gate.is_enabled():
        budget_id = totp_gate.session_budget_id(request.cookies.get(totp_gate.COOKIE_NAME))
        if budget_id:
            checks.append((f"{kind}:session:{budget_id}", session_limit, window))
    checks.append((f"{kind}:ip:{source_ip(request)}", ip_limit, window))
    checks.append((f"{kind}:global", global_limit, window))
    return checks


def _session_cookie_flags(request: Request) -> dict:
    return {
        "httponly": True,
        "samesite": "lax",
        "secure": request_is_https(request),
        "path": "/",
    }


def attach_session_cookie(response, request: Request, token: str) -> None:
    """Set lc_session with the sliding idle Max-Age. Never logs the token."""
    response.set_cookie(
        key=totp_gate.COOKIE_NAME,
        value=token,
        max_age=totp_gate.SESSION_MAX_AGE_S,
        **_session_cookie_flags(request),
    )


def clear_session_cookie(response, request: Request) -> None:
    """Expire lc_session with the same path/secure/samesite as attach."""
    response.delete_cookie(key=totp_gate.COOKIE_NAME, **_session_cookie_flags(request))


if "pytest" not in sys.modules:
    if ensure_openrouter_key():
        logger.info(
            "OpenRouter key is available (%s characters).",
            len(current_openrouter_key()),
        )
    else:
        logger.info("No OpenRouter key. Replies use offline examples.")
    totp_gate.ensure_configured()


class TotpMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if not totp_gate.is_enabled():
            return await call_next(request)
        path = request.url.path
        if totp_gate.is_public_path(path):
            return await call_next(request)
        token = request.cookies.get(totp_gate.COOKIE_NAME)
        if totp_gate.session_valid(token):
            response = await call_next(request)
            fresh = totp_gate.mint_session_token(token)
            if fresh:
                attach_session_cookie(response, request, fresh)
            return response
        wants_html = "text/html" in (request.headers.get("accept") or "")
        error = totp_gate.session_error(token)
        if path.startswith("/api/") or not wants_html:
            return JSONResponse({"error": error}, status_code=401)
        return RedirectResponse(url="/login", status_code=303)


app.add_middleware(TotpMiddleware)


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.get("/login")
def login_page() -> FileResponse:
    return FileResponse(STATIC / "login.html")


@app.get("/setup/qr")
def setup_qr_page(request: Request):
    """One-time Authenticator enroll page. Token required; consumed on first success.

    Behavior: valid token + configured secret → 200 HTML with a huge
    grouped setup key (primary: Google Authenticator Enter a setup key),
    a secondary otpauth:// SVG-module QR (GA in-app scanner / Android),
    and an otpauth deep link if opened on the phone, then the token
    file is deleted.
    Missing / wrong / expired / already-used token → 404. Never logs the
    secret or otpauth URI.
    """
    if not totp_gate.is_enabled():
        return HTMLResponse("Not found", status_code=404)
    token = request.query_params.get("token")
    if not totp_qr.consume_enroll_token(token):
        return HTMLResponse("Not found", status_code=404)
    secret = totp_gate.current_secret()
    otpauth = totp_qr.otpauth_uri()
    if not secret or not otpauth:
        return HTMLResponse("Not found", status_code=404)
    template = (STATIC / "setup_qr.html").read_text(encoding="utf-8")
    html = totp_qr.render_setup_page(template, secret, otpauth)
    return HTMLResponse(
        html,
        status_code=200,
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, private",
            "Pragma": "no-cache",
        },
    )


def _totp_limited(retry: int) -> JSONResponse:
    """429 that does not say whether the submitted code was correct."""
    logger.info("totp_verify result=limited")
    return JSONResponse(
        {"error": "too_many_attempts"},
        status_code=429,
        headers={"Retry-After": str(retry)},
    )


@app.post("/api/totp/verify")
async def totp_verify(request: Request):
    """Check a login code. Never logs the code or the TOTP secret.

    The body is read first. Lockout is then decided and the failure is
    recorded with no further await, so parallel requests cannot all pass
    the counter. A correct code is not checked while locked (still 429).
    """
    if not totp_gate.is_enabled():
        return JSONResponse({"error": "totp_disabled"}, status_code=404)
    ip = source_ip(request)
    try:
        body = await request.json()
    except Exception:
        body = None
        parse_ok = False
    else:
        parse_ok = isinstance(body, dict)

    locked, retry = spend_limits.totp_locked(ip)
    if locked:
        return _totp_limited(retry)

    if not parse_ok:
        spend_limits.note_totp_failure(ip)
        logger.info("totp_verify result=invalid_request")
        return JSONResponse({"error": "invalid_request"}, status_code=400)

    # Local name only. Do not log it, and do not put it on the response.
    submitted = str(body.get("code") or "") if isinstance(body, dict) else ""
    if not totp_gate.verify_code(submitted):
        spend_limits.note_totp_failure(ip)
        logger.info("totp_verify result=invalid_code")
        return JSONResponse({"error": "invalid_code"}, status_code=401)
    if totp_gate.accepted_code_replayed(submitted):
        # Same status as a wrong code so this response does not confirm a hit.
        logger.info("totp_verify result=invalid_code")
        return JSONResponse({"error": "invalid_code"}, status_code=401)
    token = totp_gate.mint_session_token()
    if not token:
        return JSONResponse({"error": "totp_disabled"}, status_code=404)
    totp_gate.remember_accepted_code(submitted)
    spend_limits.clear_totp_ip(ip)
    logger.info("totp_verify result=ok")
    response = JSONResponse({"ok": True})
    attach_session_cookie(response, request, token)
    return response


@app.post("/logout")
def logout(request: Request):
    """Clear lc_session and send the browser back to /login."""
    response = RedirectResponse(url="/login", status_code=303)
    clear_session_cookie(response, request)
    return response


@app.post("/api/totp/logout")
def totp_logout(request: Request):
    response = JSONResponse({"ok": True})
    clear_session_cookie(response, request)
    return response


@app.get("/api/totp/setup")
def totp_setup():
    """One-shot otpauth URI after a secret was just created this process. Never logs the URI."""
    uri = totp_gate.consume_setup_uri()
    if not uri:
        return JSONResponse({"error": "setup_unavailable"}, status_code=404)
    return {"otpauth_uri": uri, "secret_length": len(totp_gate.current_secret() or "")}


@app.get("/api/openrouter/status")
def openrouter_status() -> dict:
    """Say whether OpenRouter accepts the configured key.

    The body is only booleans and a short reason (no_key / path / auth /
    payment / unreachable). The key, account payload, and response body
    never leave this function.
    """
    if not ensure_openrouter_key():
        reason = missing_key_reason()
        logger.info("openrouter_status status=- reason=%s", reason)
        return {"connected": False, "reason": reason}
    key = current_openrouter_key()
    if not key:
        reason = missing_key_reason()
        logger.info("openrouter_status status=- reason=%s", reason)
        return {"connected": False, "reason": reason}
    return _probe_openrouter(key)


def _probe_openrouter(key: str) -> dict:
    status_code = None
    try:
        with httpx.Client(timeout=4.0) as client:
            response = client.get(
                "https://openrouter.ai/api/v1/key",
                headers={
                    "Authorization": f"Bearer {key}",
                    "X-Title": "LingoCoach",
                },
            )
            status_code = response.status_code
    except (httpx.TimeoutException, httpx.HTTPError, OSError):
        logger.info("openrouter_status status=- reason=unreachable")
        return {"connected": False, "reason": "unreachable"}
    if status_code == 200:
        logger.info("openrouter_status status=200 reason=ok")
        return {"connected": True}
    if status_code in (401, 403):
        logger.info("openrouter_status status=%s reason=auth", status_code)
        return {"connected": False, "reason": "auth"}
    if status_code == 402:
        logger.info("openrouter_status status=402 reason=payment")
        return {"connected": False, "reason": "payment"}
    logger.info("openrouter_status status=%s reason=unreachable", status_code)
    return {"connected": False, "reason": "unreachable"}


@app.get("/api/catalogue")
def catalogue() -> dict:
    return {
        "partners": [public_partner(partner) for partner in all_partners()],
        "scenarios": [public_scenario(scenario) for scenario in enabled_scenarios()],
        "ielts": public_bank("drill"),
        "diagnostic": DIAGNOSTIC,
        "writing": {
            key: {"task": value["task"], "module": value["module"], "prompt": value["prompt"]}
            for key, value in WRITING_PROMPTS.items()
        },
        "key_loaded": ensure_openrouter_key(),
    }


@app.get("/api/ielts/gloss")
def ielts_gloss(prompt_id: str, support: str = "en", kind: str = "drill") -> dict:
    try:
        text = gloss_for(prompt_id, support, kind)
    except KeyError:
        return JSONResponse({"error": "invalid_request", "message": "Unknown prompt."}, status_code=400)
    return {"gloss": text}


@app.post("/api/turn")
async def turn(request: Request):
    started = time.perf_counter()
    try:
        body = await request.json()
    except Exception:
        return _error(ServiceError(400, "invalid_request", "Body must be JSON."))
    try:
        payload = validate_request(body)
        allowed, retry = spend_limits.LIMITER.allow_all(_budget_checks(request, "turn"))
        if not allowed:
            raise ServiceError(429, "slow_down", "Too many turns. Wait a moment.", retry)
        result = handle_turn(payload)
    except ServiceError as exc:
        logger.info(
            "turn session_id=%s ms=%d result=%s",
            body.get("session_id") if isinstance(body, dict) else "-",
            int((time.perf_counter() - started) * 1000),
            exc.error,
        )
        return _error(exc)
    logger.info(
        "turn session_id=%s ms=%d result=ok",
        payload["session_id"],
        int((time.perf_counter() - started) * 1000),
    )
    return result


@app.post("/api/ielts/review")
async def ielts_review(request: Request):
    started = time.perf_counter()
    try:
        body = await request.json()
    except Exception:
        return _error(ServiceError(400, "invalid_request", "Body must be JSON."))
    try:
        payload = validate_review_request(body)
        allowed, retry = spend_limits.LIMITER.allow_all(_budget_checks(request, "review"))
        if not allowed:
            raise ServiceError(429, "slow_down", "Too many turns. Wait a moment.", retry)
        result = handle_review(payload, _provider())
    except ServiceError as exc:
        logger.info(
            "review session_id=%s ms=%d result=%s",
            body.get("session_id") if isinstance(body, dict) else "-",
            int((time.perf_counter() - started) * 1000),
            exc.error,
        )
        return _error(exc)
    logger.info(
        "review session_id=%s ms=%d result=ok",
        payload["session_id"],
        int((time.perf_counter() - started) * 1000),
    )
    return result


@app.post("/api/ielts/writing-check")
async def writing_check(request: Request):
    try:
        body = await request.json()
    except Exception:
        return _error(ServiceError(400, "invalid_request", "Body must be JSON."))
    task = body.get("task")
    module = body.get("module")
    text = body.get("text")
    if task not in {"task1", "task2"} or module not in {"academic", "general", "both"}:
        return _error(ServiceError(400, "invalid_request", "task or module is invalid."))
    if not isinstance(text, str):
        return _error(ServiceError(400, "invalid_request", "text is required."))
    return check_script(task, module, text)


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC / "index.html")


def _provider():
    from app.coach import resolve_provider

    return resolve_provider()


def _error(exc: ServiceError) -> JSONResponse:
    body = {"error": exc.error}
    if exc.message and exc.status == 400:
        body["message"] = exc.message
    headers = {}
    if exc.retry_after:
        headers["Retry-After"] = str(exc.retry_after)
    return JSONResponse(body, status_code=exc.status, headers=headers)


app.mount("/static", StaticFiles(directory=STATIC), name="static")
