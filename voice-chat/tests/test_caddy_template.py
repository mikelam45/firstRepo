"""Rendered Caddyfile must not produce Chrome's TLS internal_error alert."""

import os
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOMAIN = "103-195-5-86.as-cloud-xip.com"
EXTRA = "service.novabeasthk.com"

# One-line file so deploy-vps.sh treats it as the env file and does not read
# ~/lingocoach.env (which could override LINGOCOACH_EXTRA_DOMAINS).
_HERMETIC_ENV = tempfile.NamedTemporaryFile(
    "w", delete=False, prefix="lc-caddy-env-", suffix=".env"
)
_HERMETIC_ENV.write("# hermetic\n")
_HERMETIC_ENV.close()


def render(email="", extra=None):
    env = os.environ.copy()
    env["LINGOCOACH_PRINT_CADDYFILE"] = "1"
    env["LINGOCOACH_DOMAIN"] = DOMAIN
    env["LINGOCOACH_ENV_FILE"] = _HERMETIC_ENV.name
    env.pop("DOMAIN", None)
    env.pop("VPS_HOST", None)
    env.pop("ACME_EMAIL", None)
    env.pop("LINGOCOACH_ACME_EMAIL", None)
    # None → script default (service.novabeasthk.com). Any string, including
    # empty, is an explicit LINGOCOACH_EXTRA_DOMAINS value.
    if extra is None:
        env.pop("LINGOCOACH_EXTRA_DOMAINS", None)
    else:
        env["LINGOCOACH_EXTRA_DOMAINS"] = extra
    if email:
        env["LINGOCOACH_ACME_EMAIL"] = email
    proc = subprocess.run(
        ["./deploy-vps.sh"],
        cwd=ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout


def test_template_has_no_secrets_or_internal_ca():
    text = (ROOT / "Caddyfile.template").read_text()
    assert "tls internal" not in text
    assert "Strict-Transport-Security \"" not in text
    assert "__LINGOCOACH_DOMAIN__" in text
    assert "__LINGOCOACH_HTTP_EXTRA__" in text
    assert "__LINGOCOACH_HTTPS_EXTRA__" in text
    assert "103-195-5-86" not in text.split("example host")[0]


def test_rendered_listener_is_chrome_safe():
    text = render(email="ops@example.com")
    assert f"https://{DOMAIN}:8066, https://{EXTRA}:8066 {{" in text
    assert f"http://{DOMAIN}, http://{EXTRA} {{" in text
    assert "reverse_proxy 127.0.0.1:18066" in text
    assert "auto_https disable_redirects" in text
    assert f"default_sni {DOMAIN}" in text
    assert f"fallback_sni {DOMAIN}" in text
    assert f"default_sni {EXTRA}" not in text
    assert f"fallback_sni {EXTRA}" not in text
    assert "redir @not_acme https://{http.request.host}:8066{uri} permanent" in text
    assert "protocols h1 h2" in text
    assert "protocols h1 h2 h3" not in text
    assert "protocols tls1.2 tls1.3" in text
    assert 'Alt-Svc "clear"' in text
    assert "-Strict-Transport-Security" in text
    assert "tls internal" not in text
    assert "\temail ops@example.com\n" in text
    # One global options block, and the email directive sits inside it.
    assert text.count("\n{") == 1
    global_block = text.split(f"http://{DOMAIN}", 1)[0]
    assert "\temail ops@example.com" in global_block
    assert "h3=" not in text
    assert "__LINGOCOACH_HTTP_EXTRA__" not in text
    assert "__LINGOCOACH_HTTPS_EXTRA__" not in text


def test_rendered_caddyfile_omits_email_when_unset():
    text = render()
    assert not any(line.strip().startswith("email ") for line in text.splitlines())
    assert "__ACME_EMAIL_LINE__" not in text
    assert "__LINGOCOACH_DOMAIN__" not in text
    assert f"https://{EXTRA}:8066" in text


def test_explicit_extra_domain_matches_the_default():
    text = render(extra=EXTRA)
    assert f"https://{DOMAIN}:8066, https://{EXTRA}:8066 {{" in text
    assert f"fallback_sni {DOMAIN}" in text


def _config(text):
    """Drop comments so example hostnames in the template header do not count."""
    return "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))


def test_extra_domains_none_keeps_primary_only():
    for extra in ("", "none", "NONE", "-"):
        text = _config(render(extra=extra))
        assert f"https://{DOMAIN}:8066 {{" in text
        assert f"http://{DOMAIN} {{" in text
        assert EXTRA not in text
        assert f"default_sni {DOMAIN}" in text
        assert f"fallback_sni {DOMAIN}" in text


def test_extra_equal_to_primary_is_not_duplicated():
    text = _config(render(extra=DOMAIN))
    assert text.count(f"https://{DOMAIN}:8066") == 1
    assert EXTRA not in text


def test_primary_domain_still_works_with_default_extra():
    text = render()
    assert f"https://{DOMAIN}:8066" in text
    assert f"fallback_sni {DOMAIN}" in text
    assert EXTRA in text


def _run_print(extra=None, email=None):
    env = os.environ.copy()
    env["LINGOCOACH_PRINT_CADDYFILE"] = "1"
    env["LINGOCOACH_DOMAIN"] = DOMAIN
    env["LINGOCOACH_ENV_FILE"] = _HERMETIC_ENV.name
    env.pop("LINGOCOACH_EXTRA_DOMAINS", None)
    if extra is not None:
        env["LINGOCOACH_EXTRA_DOMAINS"] = extra
    if email is not None:
        env["LINGOCOACH_ACME_EMAIL"] = email
    return subprocess.run(
        ["./deploy-vps.sh"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )


def test_bad_acme_email_is_rejected():
    proc = _run_print(email="not an email")
    assert proc.returncode != 0
    assert "Invalid ACME email" in proc.stderr


def test_bad_extra_domain_is_rejected():
    proc = _run_print(extra="not a domain")
    assert proc.returncode != 0
    assert "Invalid domain" in proc.stderr
    proc = _run_print(extra="bad{host}")
    assert proc.returncode != 0
    assert "Invalid domain" in proc.stderr
