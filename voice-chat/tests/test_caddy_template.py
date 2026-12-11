"""Rendered Caddyfile must not produce Chrome's TLS internal_error alert."""

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOMAIN = "103-195-5-86.as-cloud-xip.com"


def render(email=""):
    env = os.environ.copy()
    env["LINGOCOACH_PRINT_CADDYFILE"] = "1"
    env["LINGOCOACH_DOMAIN"] = DOMAIN
    env.pop("DOMAIN", None)
    env.pop("VPS_HOST", None)
    env.pop("ACME_EMAIL", None)
    env.pop("LINGOCOACH_ACME_EMAIL", None)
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
    assert "103-195-5-86" not in text.split("example host")[0]


def test_rendered_listener_is_chrome_safe():
    text = render(email="ops@example.com")
    assert f"https://{DOMAIN}:8066" in text
    assert "reverse_proxy 127.0.0.1:18066" in text
    assert "auto_https disable_redirects" in text
    assert f"default_sni {DOMAIN}" in text
    assert f"fallback_sni {DOMAIN}" in text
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


def test_rendered_caddyfile_omits_email_when_unset():
    text = render()
    assert not any(line.strip().startswith("email ") for line in text.splitlines())
    assert "__ACME_EMAIL_LINE__" not in text
    assert "__LINGOCOACH_DOMAIN__" not in text


def test_bad_acme_email_is_rejected():
    env = os.environ.copy()
    env["LINGOCOACH_PRINT_CADDYFILE"] = "1"
    env["LINGOCOACH_DOMAIN"] = DOMAIN
    env["LINGOCOACH_ACME_EMAIL"] = "not an email"
    proc = subprocess.run(
        ["./deploy-vps.sh"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
    assert "Invalid ACME email" in proc.stderr
