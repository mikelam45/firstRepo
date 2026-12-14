#!/usr/bin/env bash
# Deploy / restart LingoCoach on an Ubuntu VPS on port 8066.
#
# Prefer Podman (PRD §21.5). If Podman is missing, fall back to ./restart.sh
# (same venv + uvicorn path as the Mac).
#
# Never prints the OpenRouter key. Never copies secrets into the image or git.
# Never invents a public hostname — HTTPS needs LINGOCOACH_DOMAIN (or DOMAIN /
# VPS_HOST) that you supply. Extra names default to service.novabeasthk.com
# (LINGOCOACH_EXTRA_DOMAINS; "none" or empty serves only the primary name).
#
# Usage (from voice-chat/ on the VPS):
#   ./deploy-vps.sh              # build + run (podman) or restart.sh
#   ./deploy-vps.sh --systemd    # durable venv unit (or Podman quadlet with --podman)
#   ./deploy-vps.sh --install-service  # alias for --systemd (venv unit)
#   ./deploy-vps.sh --local      # force restart.sh path (no container)
#   ./deploy-vps.sh --https      # Caddy TLS on :8066 → 127.0.0.1:18066
#                                # (Caddy >= 2.10, HTTP/1.1+HTTP/2, no HTTP/3, no HSTS)
#   ./deploy-vps.sh --https --systemd   # recommended: unit + Caddy (survives reboot)
#   LINGOCOACH_DOMAIN=103-195-5-86.as-cloud-xip.com ./deploy-vps.sh --https
#   PORT=8066 ./deploy-vps.sh
#
# HTTPS public URL form: https://DOMAIN:HTTPS_PORT/  (default HTTPS_PORT=8066)
# Also https://service.novabeasthk.com:8066/ unless LINGOCOACH_EXTRA_DOMAINS=none.
# ACME HTTP-01 still needs port 80 open. App binds loopback INTERNAL_PORT (18066).
# Day-2 ops: ./lingocoachctl.sh start|stop|restart|status|stop-all|qr
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

# HTTP-only: public app port. HTTPS: public TLS port defaults to the same 8066
# (Caddy), while the app moves to INTERNAL_PORT on loopback.
PORT="${PORT:-8066}"
HTTPS_PORT="${LINGOCOACH_HTTPS_PORT:-${HTTPS_PORT:-8066}}"
INTERNAL_PORT="${LINGOCOACH_INTERNAL_PORT:-${INTERNAL_PORT:-18066}}"
# Same :8066 listener as LINGOCOACH_DOMAIN. Caddy obtains a separate Let's Encrypt
# certificate per name (it does not bundle them into one SAN cert). Unset uses
# this default so the VPS deploy includes it without an extra flag. Set
# LINGOCOACH_EXTRA_DOMAINS=none (or empty) to serve only the primary name.
DEFAULT_EXTRA_DOMAINS="service.novabeasthk.com"
IMAGE="${LINGOCOACH_IMAGE:-lingocoach:revOct23}"
CONTAINER_NAME="${LINGOCOACH_CONTAINER:-lingocoach}"
MODE="auto" # auto | podman | local
INSTALL_SERVICE=0
HTTPS=0

for arg in "$@"; do
  case "$arg" in
    --systemd|--install-service) INSTALL_SERVICE=1 ;;
    --local) MODE="local" ;;
    --podman) MODE="podman" ;;
    --https) HTTPS=1 ;;
    -h|--help)
      sed -n '2,26p' "${SCRIPT_DIR}/deploy-vps.sh"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 2
      ;;
  esac
done

# Resolve env file. Prefer PRD path ~/lingocoach.env, then voice-chat/.env.
# Do not create the file; the operator must place secrets (mode 600).
# Accepts OpenRouter and/or TOTP assignments (values never printed).
resolve_env_file() {
  local candidates=(
    "${LINGOCOACH_ENV_FILE:-}"
    "${HOME}/lingocoach.env"
    "$(pwd)/.env"
  )
  local f
  for f in "${candidates[@]}"; do
    [[ -n "$f" && -f "$f" ]] || continue
    if grep -qE '^[[:space:]]*(export[[:space:]]+)?(OPENROUTER_API_KEY|LINGOCOACH_TOTP_SECRET|TOTP_SECRET)=' "$f" \
      || [[ "$(grep -cve '^[[:space:]]*$' "$f" || true)" == "1" ]]; then
      printf '%s' "$f"
      return 0
    fi
  done
  return 1
}

# Strip scheme, path, port, and surrounding quotes/whitespace. Prints the host.
normalize_domain() {
  local d="$1"
  d="${d#"${d%%[![:space:]]*}"}"
  d="${d%"${d##*[![:space:]]}"}"
  d="${d#\"}"
  d="${d%\"}"
  d="${d#\'}"
  d="${d%\'}"
  d="${d#"${d%%[![:space:]]*}"}"
  d="${d%"${d##*[![:space:]]}"}"
  d="${d#http://}"
  d="${d#https://}"
  d="${d%%/*}"
  d="${d%%:*}"
  printf '%s' "$d"
}

# Public DNS name for Let's Encrypt. Never invent one.
# Prefers the shell env; if unset, reads LINGOCOACH_DOMAIN / DOMAIN / VPS_HOST
# from ~/lingocoach.env (or voice-chat/.env) so a single secrets file is enough.
resolve_domain() {
  local d="${LINGOCOACH_DOMAIN:-${DOMAIN:-${VPS_HOST:-}}}"
  if [[ -z "$d" ]]; then
    local f line
    if f="$(resolve_env_file)"; then
      line="$(grep -E '^[[:space:]]*(export[[:space:]]+)?(LINGOCOACH_DOMAIN|DOMAIN|VPS_HOST)=' "$f" | head -n1 || true)"
      if [[ -n "$line" ]]; then
        d="${line#*=}"
      fi
    fi
  fi
  normalize_domain "$d"
}

# Host port the app (uvicorn/Podman publish) listens on.
app_host_port() {
  if [[ "$HTTPS" -eq 1 ]]; then
    printf '%s' "$INTERNAL_PORT"
  else
    printf '%s' "$PORT"
  fi
}

bind_host() {
  if [[ "$HTTPS" -eq 1 ]]; then
    printf '127.0.0.1'
  else
    printf '0.0.0.0'
  fi
}

health_check() {
  local app_port
  app_port="$(app_host_port)"
  local url="http://127.0.0.1:${app_port}/health"
  local log="${HOME}/lingocoach-uvicorn.log"
  local _try _max=60
  echo "LingoCoach: waiting for ${url} (up to ${_max}s)…"
  for ((_try = 1; _try <= _max; _try++)); do
    if curl -fsS "$url" >/dev/null 2>&1; then
      echo "LingoCoach: health ok at ${url}"
      return 0
    fi
    sleep 1
  done
  echo "LingoCoach: health check failed for ${url}" >&2
  if [[ -f "$log" ]]; then
    echo "LingoCoach: last lines of ${log}:" >&2
    tail -n 40 "$log" >&2 || true
  else
    echo "LingoCoach: no log at ${log} yet (uvicorn may not have started)." >&2
  fi
  echo "LingoCoach: debug: ss -lntp | grep ${app_port} ; curl -v ${url}" >&2
  return 1
}

free_port_host() {
  # Best-effort: stop our container or uvicorn holding the app host port
  # (and HTTPS public port when switching from prior HTTP-on-8066).
  if command -v podman >/dev/null 2>&1; then
    podman stop "$CONTAINER_NAME" >/dev/null 2>&1 || true
    podman rm "$CONTAINER_NAME" >/dev/null 2>&1 || true
  fi
  if [[ -x ./restart.sh ]]; then
    # shellcheck source=local-common.sh
    . ./local-common.sh
    # force_stop_port uses PORT from the environment.
    local _saved_port="${PORT}"
    PORT="$(app_host_port)" force_stop_port || true
    if [[ "$HTTPS" -eq 1 && "$HTTPS_PORT" != "$(app_host_port)" ]]; then
      PORT="$HTTPS_PORT" force_stop_port || true
    fi
    PORT="$_saved_port"
  fi
}

refuse_placeholder_domain() {
  local domain="$1"
  case "$domain" in
    YOUR_DOMAIN_HERE|your.domain.example|example.com|coach.example.com|*.invalid|*placeholder*)
      echo "Refusing placeholder domain '${domain}'. Use your real DNS name." >&2
      echo "  Example (operator host): LINGOCOACH_DOMAIN=103-195-5-86.as-cloud-xip.com ./deploy-vps.sh --https" >&2
      exit 1
      ;;
  esac
}

# Letters, digits, dots, hyphens only — blocks Caddyfile injection.
validate_domain_syntax() {
  local domain="$1"
  if [[ "$domain" == *" "* || "$domain" == *$'\n'* || "$domain" == *$'\t'* || "$domain" == *"{"* || "$domain" == *"}"* ]]; then
    echo "Invalid domain (whitespace or braces)." >&2
    exit 1
  fi
  if [[ ! "$domain" =~ ^[A-Za-z0-9.-]+$ ]]; then
    echo "Invalid domain (use letters, digits, dots, and hyphens only)." >&2
    exit 1
  fi
  # A public ACME name needs at least one dot. Single labels ("not", "a")
  # must not be accepted just because they contain no spaces.
  if [[ "$domain" != *.* || "$domain" == .* || "$domain" == *. || "$domain" == *..* ]]; then
    echo "Invalid domain (need a DNS name with a dot)." >&2
    exit 1
  fi
}

# Raw extra-domain string. Shell wins, then ~/lingocoach.env, then the default.
# "none" or "-" clears the list. An empty shell value also clears it.
# Comma- or whitespace-separated. Do not run the whole string through
# normalize_domain — that would strip the port off only the last name.
resolve_extra_domains_raw() {
  local raw="" line f
  if [[ -v LINGOCOACH_EXTRA_DOMAINS ]]; then
    raw="$LINGOCOACH_EXTRA_DOMAINS"
  elif f="$(resolve_env_file)"; then
    line="$(grep -E '^[[:space:]]*(export[[:space:]]+)?LINGOCOACH_EXTRA_DOMAINS=' "$f" | head -n1 || true)"
    if [[ -n "$line" ]]; then
      raw="${line#*=}"
    else
      raw="$DEFAULT_EXTRA_DOMAINS"
    fi
  else
    raw="$DEFAULT_EXTRA_DOMAINS"
  fi
  raw="${raw#"${raw%%[![:space:]]*}"}"
  raw="${raw%"${raw##*[![:space:]]}"}"
  if [[ ${#raw} -ge 2 && "${raw:0:1}" == '"' && "${raw: -1}" == '"' ]]; then
    raw="${raw:1:${#raw}-2}"
  elif [[ ${#raw} -ge 2 && "${raw:0:1}" == "'" && "${raw: -1}" == "'" ]]; then
    raw="${raw:1:${#raw}-2}"
  fi
  raw="${raw#"${raw%%[![:space:]]*}"}"
  raw="${raw%"${raw##*[![:space:]]}"}"
  case "$raw" in
    none|NONE|-) raw="" ;;
  esac
  printf '%s' "$raw"
}

# Literal placeholder replace. ${var//pat/repl} treats "/" in the replacement
# as the end of the replacement, so site addresses (https://…) cannot use it.
replace_placeholder() {
  local text="$1" key="$2" val="$3" out=""
  while [[ "$text" == *"$key"* ]]; do
    out+="${text%%"$key"*}${val}"
    text="${text#*"$key"}"
  done
  printf '%s' "${out}${text}"
}

# One extra hostname per line, excluding the primary. Validates each name.
extra_domain_lines() {
  local primary="$1"
  local raw token d seen=" ${primary} "
  raw="$(resolve_extra_domains_raw)"
  [[ -n "$raw" ]] || return 0
  raw="${raw//,/$'\n'}"
  raw="${raw//[[:space:]]/$'\n'}"
  while IFS= read -r token || [[ -n "$token" ]]; do
    d="$(normalize_domain "$token")"
    [[ -n "$d" ]] || continue
    if [[ "$seen" == *" ${d} "* ]]; then
      continue
    fi
    refuse_placeholder_domain "$d"
    validate_domain_syntax "$d"
    seen+="${d} "
    printf '%s\n' "$d"
  done <<< "$raw"
}

render_caddyfile() {
  local domain="$1"
  local template="${SCRIPT_DIR}/Caddyfile.template"
  local out="$2"
  local email_line=""
  local email="${LINGOCOACH_ACME_EMAIL:-${ACME_EMAIL:-}}"

  [[ -f "$template" ]] || {
    echo "Missing ${template}" >&2
    exit 1
  }

  # One global options block only. The email line is inserted inside it.
  if [[ -n "$email" ]]; then
    if [[ "$email" == *$'\n'* || "$email" == *" "* || "$email" == *"{"* || "$email" == *"}"* ]]; then
      echo "Invalid ACME email (whitespace or braces)." >&2
      exit 1
    fi
    if [[ ! "$email" =~ ^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$ ]]; then
      echo "Invalid ACME email." >&2
      exit 1
    fi
    # Leading newline so an empty value does not leave a blank line in the global block.
    email_line="$(printf '\n\temail %s' "$email")"
  fi

  # Substitute placeholders. Domain must not contain spaces or newlines.
  validate_domain_syntax "$domain"
  if [[ ! "$HTTPS_PORT" =~ ^[0-9]+$ || ! "$INTERNAL_PORT" =~ ^[0-9]+$ ]]; then
    echo "HTTPS_PORT and INTERNAL_PORT must be numeric." >&2
    exit 1
  fi
  if [[ "$HTTPS_PORT" == "$INTERNAL_PORT" ]]; then
    echo "HTTPS_PORT (${HTTPS_PORT}) and INTERNAL_PORT (${INTERNAL_PORT}) must differ." >&2
    echo "  Caddy binds the public TLS port; the app binds loopback INTERNAL_PORT." >&2
    exit 1
  fi
  local http_extra="" https_extra="" extra extra_list
  extra_list="$(extra_domain_lines "$domain")"
  if [[ -n "$extra_list" ]]; then
    while IFS= read -r extra; do
      [[ -n "$extra" ]] || continue
      http_extra+=", http://${extra}"
      https_extra+=", https://${extra}:${HTTPS_PORT}"
    done <<< "$extra_list"
  fi

  local content
  content="$(cat "$template")"
  # Extra placeholders first so a hostname cannot eat them.
  content="$(replace_placeholder "$content" "__LINGOCOACH_HTTP_EXTRA__" "$http_extra")"
  content="$(replace_placeholder "$content" "__LINGOCOACH_HTTPS_EXTRA__" "$https_extra")"
  content="$(replace_placeholder "$content" "__LINGOCOACH_DOMAIN__" "$domain")"
  content="$(replace_placeholder "$content" "__HTTPS_PORT__" "$HTTPS_PORT")"
  content="$(replace_placeholder "$content" "__INTERNAL_PORT__" "$INTERNAL_PORT")"
  content="$(replace_placeholder "$content" "__ACME_EMAIL_LINE__" "$email_line")"
  # Opening /dev/stdout for redirect fails with ENXIO when stdout is a pipe.
  if [[ "$out" == "/dev/stdout" ]]; then
    printf '%s\n' "$content"
  else
    printf '%s\n' "$content" >"$out"
  fi
}

# Installed Caddy version (empty if caddy is missing). "v2.6.2 h1:…" → 2.6.2.
caddy_version_string() {
  command -v caddy >/dev/null 2>&1 || return 1
  caddy version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -n1
}

# True when $1 >= $2 (both dotted versions). Empty $1 is not new enough.
caddy_version_at_least() {
  local have="$1" want="$2"
  [[ -n "$have" ]] || return 1
  printf '%s\n%s\n' "$want" "$have" | sort -C -V
}

# Ubuntu's caddy package is 2.6.x: it advertises HTTP/3 and answers an unmatched
# SNI with TLS alert 80 (Chrome: SSL_ERROR_INTERNAL_ERROR_ALERT). Official
# stable (>= 2.10) accepts this Caddyfile (fallback_sni, protocols h1 h2).
install_official_caddy() {
  local keyring="/usr/share/keyrings/caddy-stable-archive-keyring.gpg"
  local list="/etc/apt/sources.list.d/caddy-stable.list"
  local tmp
  if ! command -v sudo >/dev/null 2>&1; then
    echo "sudo + apt required to install Caddy >= 2.10, or install it yourself and re-run." >&2
    exit 1
  fi
  echo "LingoCoach: installing official Caddy stable (need >= 2.10 for a Chrome-safe :${HTTPS_PORT} listener)…"
  sudo apt-get update
  sudo apt-get install -y debian-keyring debian-archive-keyring apt-transport-https curl gnupg
  tmp="$(mktemp)"
  curl -fsSL 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' -o "$tmp"
  sudo rm -f "$keyring"
  sudo gpg --batch --yes --dearmor -o "$keyring" "$tmp"
  rm -f "$tmp"
  curl -fsSL 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | sudo tee "$list" >/dev/null
  sudo chmod o+r "$keyring" "$list"
  # Keep apt from later replacing this with Ubuntu's older caddy.
  sudo tee /etc/apt/preferences.d/caddy-official >/dev/null <<'EOF'
Package: caddy
Pin: origin dl.cloudsmith.io
Pin-Priority: 990
EOF
  sudo apt-get update
  if ! sudo apt-get install -y caddy; then
    echo "LingoCoach: apt install caddy returned an error (the unit may have failed to start)." >&2
    echo "  Continuing if the caddy binary itself is present." >&2
    command -v caddy >/dev/null 2>&1 || exit 1
  fi
}

ensure_caddy() {
  local ver
  ver="$(caddy_version_string || true)"
  if caddy_version_at_least "$ver" "2.10.0"; then
    echo "LingoCoach: Caddy ${ver} (>= 2.10)."
    return 0
  fi
  if [[ -n "$ver" ]]; then
    echo "LingoCoach: Caddy ${ver} is older than 2.10.0."
    echo "  That build sends TLS alert internal_error when SNI does not match a certificate,"
    echo "  and it advertises HTTP/3 (alt-svc h3) on :${HTTPS_PORT}. Chrome reports"
    echo "  SSL_ERROR_INTERNAL_ERROR_ALERT and stops loading the site."
  else
    echo "LingoCoach: Caddy is not installed."
  fi
  install_official_caddy
  ver="$(caddy_version_string || true)"
  if ! caddy_version_at_least "$ver" "2.10.0"; then
    echo "Caddy ${ver:-missing} is still older than 2.10.0. The Chrome-safe Caddyfile was not installed." >&2
    exit 1
  fi
  echo "LingoCoach: Caddy ${ver} is installed."
}

# Run a command with sudo when /etc/caddy is not writable as this user.
caddy_root() {
  if [[ -w /etc/caddy/Caddyfile ]] || [[ -w /etc/caddy ]]; then
    "$@"
  else
    sudo "$@"
  fi
}

# Show listeners on ACME (:80) and public TLS (HTTPS_PORT) for diagnostics.
show_http_listeners() {
  echo "LingoCoach: listeners on :80 and :${HTTPS_PORT}:" >&2
  if command -v ss >/dev/null 2>&1; then
    ss -lntp 2>/dev/null | grep -E ":(80|${HTTPS_PORT})\\b" >&2 || echo "  (none via ss)" >&2
  elif command -v lsof >/dev/null 2>&1; then
    lsof -nP -iTCP:80,${HTTPS_PORT} -sTCP:LISTEN 2>/dev/null >&2 || echo "  (none via lsof)" >&2
  fi
}

install_caddy_https() {
  local domain tmp_cfg
  domain="$(resolve_domain)"
  if [[ -z "$domain" ]]; then
    echo "HTTPS requires a real DNS name." >&2
    echo "  Set LINGOCOACH_DOMAIN (preferred), or DOMAIN / VPS_HOST, then re-run with --https." >&2
    echo "  Example: LINGOCOACH_DOMAIN=103-195-5-86.as-cloud-xip.com ./deploy-vps.sh --https" >&2
    exit 1
  fi
  refuse_placeholder_domain "$domain"

  echo "LingoCoach: HTTPS https://${domain}:${HTTPS_PORT}/ (Caddy → 127.0.0.1:${INTERNAL_PORT})"
  echo "LingoCoach: default_sni and fallback_sni are ${domain} (no SNI / raw IP use this certificate)."
  local extra_list extra
  extra_list="$(extra_domain_lines "$domain")"
  if [[ -n "$extra_list" ]]; then
    echo "LingoCoach: same :${HTTPS_PORT} listener, separate Let's Encrypt certificate per name:"
    while IFS= read -r extra; do
      [[ -n "$extra" ]] || continue
      echo "  https://${extra}:${HTTPS_PORT}/"
    done <<< "$extra_list"
    echo "  DNS: each extra name must A-record to this VPS. Inbound TCP 80 and ${HTTPS_PORT} must be open or ACME fails."
  fi
  if [[ -n "${LINGOCOACH_ACME_EMAIL:-${ACME_EMAIL:-}}" ]]; then
    echo "LingoCoach: ACME account email is set (value not printed)."
  else
    echo "LingoCoach: no ACME email (optional: LINGOCOACH_ACME_EMAIL=you@example.com)."
  fi

  ensure_caddy

  # Caddy must own public HTTPS_PORT (8066). A leftover uvicorn/HTTP deploy on
  # 0.0.0.0:8066 makes systemctl start fail with "address already in use".
  # Do NOT free INTERNAL_PORT here — the app is already healthy on 18066.
  echo "LingoCoach: freeing public :${HTTPS_PORT} for Caddy (app stays on :${INTERNAL_PORT})…"
  if command -v podman >/dev/null 2>&1; then
    # Old HTTP publish of the container on 8066 (ignore if absent).
    podman stop "$CONTAINER_NAME" >/dev/null 2>&1 || true
    podman rm "$CONTAINER_NAME" >/dev/null 2>&1 || true
  fi
  # shellcheck source=local-common.sh
  . ./local-common.sh
  PORT="$HTTPS_PORT" force_stop_port || true

  tmp_cfg="$(mktemp)"
  # shellcheck disable=SC2064
  trap "rm -f '$tmp_cfg'" RETURN
  render_caddyfile "$domain" "$tmp_cfg"

  echo "LingoCoach: validating Caddyfile…"
  if ! caddy validate --config "$tmp_cfg" --adapter caddyfile; then
    echo "Caddyfile validation failed. Config not installed." >&2
    exit 1
  fi

  caddy_root mkdir -p /etc/caddy
  caddy_root cp "$tmp_cfg" /etc/caddy/Caddyfile
  # Prefer restart over enable --now + reload: reload fails when the unit never started.
  caddy_root systemctl enable caddy >/dev/null 2>&1 || true
  if ! caddy_root systemctl restart caddy; then
    echo "LingoCoach: caddy.service failed to start." >&2
    show_http_listeners
    echo "--- systemctl status caddy ---" >&2
    caddy_root systemctl status caddy --no-pager -l 2>&1 | tail -n 40 >&2 || true
    echo "--- journalctl -u caddy (recent) ---" >&2
    caddy_root journalctl -u caddy -n 40 --no-pager 2>&1 | tail -n 40 >&2 || true
    echo "Common fix: something else is bound to :80 or :${HTTPS_PORT}." >&2
    echo "  sudo ss -lntp | grep -E ':80|:${HTTPS_PORT}'" >&2
    echo "  # stop leftover app on 8066, then: cd ~/lingocoach/voice-chat && ./deploy-vps.sh --https" >&2
    exit 1
  fi

  if ! caddy_root systemctl is-active --quiet caddy; then
    echo "LingoCoach: caddy.service is not active after restart." >&2
    show_http_listeners
    caddy_root journalctl -u caddy -n 40 --no-pager 2>&1 | tail -n 40 >&2 || true
    exit 1
  fi

  echo "LingoCoach: Caddy is active. Visit https://${domain}:${HTTPS_PORT}/"
  if [[ -n "$extra_list" ]]; then
    while IFS= read -r extra; do
      [[ -n "$extra" ]] || continue
      echo "LingoCoach: also https://${extra}:${HTTPS_PORT}/"
    done <<< "$extra_list"
  fi
  echo "  ACME HTTP-01 uses :80 (keep 80/tcp open). Public TLS is :${HTTPS_PORT} (HTTP/1.1 + HTTP/2, no HTTP/3, no HSTS)."
  echo "  ufw: allow 80/tcp + ${HTTPS_PORT}/tcp. UDP ${HTTPS_PORT} is not required."
  echo "  App stays on 127.0.0.1:${INTERNAL_PORT}; that port stays closed to the internet."
  echo "  If external curl hangs on :${HTTPS_PORT} (TCP connect timeout) while :80 redirects: open TCP ${HTTPS_PORT} in the cloud provider panel (ufw alone is not enough). See DEPLOY-VPS.md."
  confirm_public_tls "$domain"
}

# After reload, the public name must complete a handshake (not TLS alert 80),
# the certificate must be for that name (not Caddy's internal CA), and the
# response must not advertise HSTS or HTTP/3.
confirm_public_tls() {
  local domain="$1"
  local attempt max=30 extra_list
  extra_list="$(extra_domain_lines "$domain")"
  if [[ -n "$extra_list" ]]; then
    # A second HTTP-01 issuance often finishes after the primary certificate.
    max=90
  fi
  if ! command -v openssl >/dev/null 2>&1; then
    echo "LingoCoach: openssl is required to confirm the TLS listener." >&2
    echo "  sudo apt-get install -y openssl" >&2
    exit 1
  fi
  echo "LingoCoach: confirming TLS on 127.0.0.1:${HTTPS_PORT} (up to ${max}s)…"
  for ((attempt = 1; attempt <= max; attempt++)); do
    if public_tls_ready "$domain" 2>/dev/null; then
      echo "LingoCoach: TLS ok for ${domain}:${HTTPS_PORT} (no internal_error alert, no HSTS, no HTTP/3)."
      if [[ -n "$extra_list" ]]; then
        echo "LingoCoach: TLS ok for extra name(s) on :${HTTPS_PORT} (each SNI presents its own certificate)."
      fi
      return 0
    fi
    sleep 1
  done
  public_tls_ready "$domain" || true
  echo "LingoCoach: TLS check failed for https://${domain}:${HTTPS_PORT}/" >&2
  if [[ -n "$extra_list" ]]; then
    echo "  Extra names on the same listener also need a publicly trusted certificate:" >&2
    local extra
    while IFS= read -r extra; do
      [[ -n "$extra" ]] || continue
      echo "    https://${extra}:${HTTPS_PORT}/" >&2
    done <<< "$extra_list"
    echo "  DNS: each extra name must A-record to this VPS. Inbound TCP 80 and ${HTTPS_PORT} must be open or ACME fails." >&2
  fi
  echo "  Chrome SSL_ERROR_INTERNAL_ERROR_ALERT is TLS alert 80 from Caddy." >&2
  echo "  See DEPLOY-VPS.md → Chrome SSL_ERROR_INTERNAL_ERROR_ALERT." >&2
  echo "  sudo journalctl -u caddy -n 80 --no-pager" >&2
  exit 1
}

# Named SNI, empty SNI, and (when DNS resolves) the raw IP must all present
# the primary hostname certificate. An unmatched name used to be alert 80.
# Each extra name must present its own certificate when that SNI is sent.
# fallback_sni stays the primary, so a missing extra cert must not count as
# success just because the xip certificate was substituted.
public_tls_ready() {
  local domain="$1" ip extra extra_list
  tls_probe_ok "$domain" "$domain" "SNI ${domain}" || return 1
  tls_probe_ok "$domain" "" "no SNI" || return 1
  tls_headers_ok "$domain" || return 1
  ip="$(getent ahostsv4 "$domain" 2>/dev/null | awk '{print $1; exit}' || true)"
  if [[ -n "$ip" && "$ip" != "$domain" ]]; then
    tls_probe_ok "$domain" "$ip" "SNI ${ip}" || return 1
  fi
  extra_list="$(extra_domain_lines "$domain")"
  if [[ -n "$extra_list" ]]; then
    while IFS= read -r extra; do
      [[ -n "$extra" ]] || continue
      tls_probe_ok "$extra" "$extra" "SNI ${extra}" || return 1
      tls_headers_ok "$extra" || return 1
    done <<< "$extra_list"
  fi
  return 0
}

# $1 domain that must appear in the certificate subject
# $2 SNI (empty = omit -servername)
# $3 label for errors
tls_probe_ok() {
  local domain="$1" sni="$2" label="$3" out subj iss
  if [[ -n "$sni" ]]; then
    out="$(timeout 8 openssl s_client -connect "127.0.0.1:${HTTPS_PORT}" -servername "$sni" </dev/null 2>&1 || true)"
  else
    out="$(timeout 8 openssl s_client -connect "127.0.0.1:${HTTPS_PORT}" </dev/null 2>&1 || true)"
  fi
  if printf '%s\n' "$out" | grep -E -q 'alert internal error|alert number 80'; then
    echo "LingoCoach: TLS alert internal_error (${label})." >&2
    return 1
  fi
  subj="$(printf '%s\n' "$out" | grep -F 'subject=' | head -n1 || true)"
  iss="$(printf '%s\n' "$out" | grep -F 'issuer=' | head -n1 || true)"
  if [[ "$subj" != *"$domain"* ]]; then
    echo "LingoCoach: TLS ${label} did not present a certificate for ${domain} (subject: ${subj:-none})." >&2
    return 1
  fi
  if [[ "$iss" == *"Caddy Local"* || "$iss" == *"caddy.local"* ]]; then
    echo "LingoCoach: TLS ${label} is using Caddy's internal CA, not a public certificate." >&2
    return 1
  fi
  if ! printf '%s\n' "$out" | grep -E -q 'Protocol +: TLSv1\.[23]|New, TLSv1\.[23]'; then
    echo "LingoCoach: TLS ${label} is not TLS 1.2 or 1.3." >&2
    return 1
  fi
  return 0
}

tls_headers_ok() {
  local domain="$1" hdrs
  if ! command -v curl >/dev/null 2>&1; then
    echo "LingoCoach: curl is required to confirm response headers." >&2
    return 1
  fi
  hdrs="$(timeout 10 curl -skI --connect-timeout 5 --max-time 8 \
    "https://127.0.0.1:${HTTPS_PORT}/health" -H "Host: ${domain}" || true)"
  if [[ -z "$hdrs" ]]; then
    echo "LingoCoach: no HTTPS response headers from 127.0.0.1:${HTTPS_PORT}." >&2
    return 1
  fi
  if printf '%s\n' "$hdrs" | grep -qi '^strict-transport-security:'; then
    echo "LingoCoach: response still sends Strict-Transport-Security (would pin browsers to :443)." >&2
    return 1
  fi
  if printf '%s\n' "$hdrs" | grep -Eqi '^alt-svc:.*h3'; then
    echo "LingoCoach: response still advertises HTTP/3 (alt-svc h3). Chrome can then fail the handshake." >&2
    return 1
  fi
  return 0
}

run_local() {
  local host app_port log
  host="$(bind_host)"
  app_port="$(app_host_port)"
  log="${HOME}/lingocoach-uvicorn.log"
  echo "LingoCoach: using ./restart.sh (venv + uvicorn on ${host}:${app_port})"
  export PORT="$app_port"
  if [[ "$HTTPS" -eq 1 ]]; then
    export LINGOCOACH_HTTPS=1
    # run-local.sh binds 0.0.0.0 by default; force loopback for HTTPS proxy mode.
    export HOST="${host}"
  fi
  # restart.sh execs run-local.sh in the foreground. For --https we must return
  # so install_caddy_https can run; always background in that mode.
  if [[ "$HTTPS" -eq 0 && -t 1 ]]; then
    # Interactive HTTP-only: leave in foreground so logs stream (same as Mac).
    exec ./restart.sh
  fi

  # Install deps in the foreground first (cold pip often exceeds a short health wait).
  echo "LingoCoach: preparing venv/deps in foreground…"
  if ! LINGOCOACH_PREPARE_ONLY=1 ./run-local.sh; then
    echo "LingoCoach: prepare failed. Fix venv/pip, then retry." >&2
    return 1
  fi

  : >"$log"
  nohup ./restart.sh >>"$log" 2>&1 &
  echo "LingoCoach: started in background pid $! (log: ${log})"
  health_check
}

run_podman() {
  local env_file="" host app_port
  host="$(bind_host)"
  app_port="$(app_host_port)"
  if env_file="$(resolve_env_file)"; then
    echo "LingoCoach: using env file ${env_file} (contents not printed)."
    chmod 600 "$env_file" 2>/dev/null || true
    if grep -qE '^[[:space:]]*(export[[:space:]]+)?(LINGOCOACH_TOTP_SECRET|TOTP_SECRET)=' "$env_file"; then
      echo "LingoCoach: TOTP gate will be enabled (secret from env file)."
    else
      echo "LingoCoach: TOTP not in env file. A public host must set LINGOCOACH_TOTP_SECRET. The process still starts; local 127.0.0.1 without a secret stays open."
    fi
  else
    echo "LingoCoach: no env file found."
    echo "  Create ${HOME}/lingocoach.env (mode 600) with:"
    echo "    OPENROUTER_API_KEY=..."
    echo "    LINGOCOACH_TOTP_SECRET=...   # required on a public host; unset stays open for local dev"
    echo "  Or voice-chat/.env. App still starts; live turns need the key."
  fi

  echo "LingoCoach: building image ${IMAGE}…"
  # Prefer host network for RUN (apt/pip DNS). Slirp DNS often cannot resolve
  # pypi.org / deb.debian.org on locked-down VPS images.
  # Fallback: venv path (same as --local) so --https can still finish.
  if ! podman build \
    --network=host \
    --dns "${LINGOCOACH_BUILD_DNS1:-8.8.8.8}" \
    --dns "${LINGOCOACH_BUILD_DNS2:-1.1.1.1}" \
    -t "$IMAGE" .; then
    echo "LingoCoach: Podman build failed (often DNS inside the build netns)." >&2
    echo "  Falling back to ./restart.sh (venv). Or re-run: ./deploy-vps.sh --https --local" >&2
    run_local
    return 0
  fi

  free_port_host

  local run_args=(
    --replace
    --name "$CONTAINER_NAME"
    --read-only
    --tmpfs /tmp
    --cap-drop=ALL
    --security-opt=no-new-privileges
    -p "${host}:${app_port}:8066"
  )
  if [[ "$HTTPS" -eq 1 ]]; then
    run_args+=(-e LINGOCOACH_HTTPS=1)
  fi
  if [[ -n "${env_file}" ]]; then
    run_args+=(--env-file "$env_file")
  else
    [[ -n "${OPENROUTER_API_KEY:-}" ]] && run_args+=(-e OPENROUTER_API_KEY)
    [[ -n "${LINGOCOACH_TOTP_SECRET:-}" ]] && run_args+=(-e LINGOCOACH_TOTP_SECRET)
    [[ -n "${TOTP_SECRET:-}" ]] && run_args+=(-e TOTP_SECRET)
  fi

  echo "LingoCoach: starting container on ${host}:${app_port}…"
  podman run -d "${run_args[@]}" "$IMAGE"
  health_check
}

# Install Podman quadlet user unit (rootless). Prefer install_venv_systemd for
# the venv HTTPS path the operator actually runs.
install_systemd_quadlet() {
  local unit_src unit_dir unit_dst env_file="" host publish app_port
  unit_src="$(pwd)/lingocoach.container"
  unit_dir="${HOME}/.config/containers/systemd"
  unit_dst="${unit_dir}/lingocoach.container"
  host="$(bind_host)"
  app_port="$(app_host_port)"
  publish="${host}:${app_port}:8066"

  [[ -f "$unit_src" ]] || {
    echo "Missing ${unit_src}" >&2
    exit 1
  }

  mkdir -p "$unit_dir"
  # Rewrite PublishPort for this host bind; keep other lines from the repo unit.
  awk -v pub="$publish" -v https="$HTTPS" '
    BEGIN { https_set = 0 }
    /^PublishPort=/ { print "PublishPort=" pub; next }
    /^Environment=LINGOCOACH_HTTPS=/ { next }
    /^EnvironmentFile=/ {
      print
      if (https == 1 && https_set == 0) {
        print "Environment=LINGOCOACH_HTTPS=1"
        https_set = 1
      }
      next
    }
    { print }
    END {
      if (https == 1 && https_set == 0) {
        print "Environment=LINGOCOACH_HTTPS=1"
      }
    }
  ' "$unit_src" >"$unit_dst"

  if env_file="$(resolve_env_file)"; then
    if [[ "$env_file" != "${HOME}/lingocoach.env" ]]; then
      # Quadlet defaults to %h/lingocoach.env; symlink if we found another file.
      ln -sfn "$env_file" "${HOME}/lingocoach.env"
      echo "LingoCoach: linked ${HOME}/lingocoach.env -> ${env_file}"
    fi
    chmod 600 "$env_file" 2>/dev/null || true
  else
    echo "LingoCoach: create ${HOME}/lingocoach.env (mode 600) before enable."
  fi

  echo "LingoCoach: building image for systemd quadlet…"
  if ! podman build \
    --network=host \
    --dns "${LINGOCOACH_BUILD_DNS1:-8.8.8.8}" \
    --dns "${LINGOCOACH_BUILD_DNS2:-1.1.1.1}" \
    -t "$IMAGE" .; then
    echo "LingoCoach: Podman build failed; cannot install quadlet without an image." >&2
    echo "  Use venv unit instead: ./deploy-vps.sh --https --systemd" >&2
    exit 1
  fi

  systemctl --user daemon-reload
  systemctl --user enable --now lingocoach.service
  # Restart so a previous public bind is replaced with the new PublishPort.
  systemctl --user restart lingocoach.service
  health_check
  echo "LingoCoach: systemd user quadlet lingocoach.service is active (PublishPort=${publish})."
  echo "  Logs: journalctl --user -u lingocoach.service -f"
}

# Install native systemd unit for venv + uvicorn (survives reboot; no Podman).
# Root → /etc/systemd/system; otherwise user unit under ~/.config/systemd/user.
install_venv_systemd() {
  local host app_port
  host="$(bind_host)"
  app_port="$(app_host_port)"
  echo "LingoCoach: installing venv systemd unit (uvicorn on ${host}:${app_port})…"
  [[ -x ./lingocoachctl.sh ]] || chmod +x ./lingocoachctl.sh
  if [[ "$HTTPS" -eq 1 ]]; then
    LINGOCOACH_HTTPS=1 HOST="$host" PORT="$app_port" ./lingocoachctl.sh install
  else
    LINGOCOACH_HTTPS=0 HOST="$host" PORT="$app_port" ./lingocoachctl.sh install
  fi
  health_check
  echo "LingoCoach: day-2 ops → ./lingocoachctl.sh status|restart|stop|stop-all|qr"
}

# Render the Caddyfile and exit. Used by tests; not a deploy.
if [[ "${LINGOCOACH_PRINT_CADDYFILE:-}" == "1" && "$HTTPS" -eq 0 && "$INSTALL_SERVICE" -eq 0 ]]; then
  _print_domain="$(resolve_domain)"
  if [[ -z "$_print_domain" ]]; then
    echo "LINGOCOACH_PRINT_CADDYFILE requires LINGOCOACH_DOMAIN." >&2
    exit 1
  fi
  refuse_placeholder_domain "$_print_domain"
  render_caddyfile "$_print_domain" /dev/stdout
  exit 0
fi

# --- entry ---
# Fail fast on --https before binding the app to loopback / rewriting units.
if [[ "$HTTPS" -eq 1 ]]; then
  _early_domain="$(resolve_domain)"
  if [[ -z "$_early_domain" ]]; then
    echo "HTTPS requires a real DNS name." >&2
    echo "  Set LINGOCOACH_DOMAIN (preferred), or DOMAIN / VPS_HOST, then re-run with --https." >&2
    echo "  Example: LINGOCOACH_DOMAIN=103-195-5-86.as-cloud-xip.com ./deploy-vps.sh --https" >&2
    exit 1
  fi
  refuse_placeholder_domain "$_early_domain"
  validate_domain_syntax "$_early_domain"
  extra_domain_lines "$_early_domain" >/dev/null
  if [[ "$HTTPS_PORT" == "$INTERNAL_PORT" ]]; then
    echo "HTTPS_PORT (${HTTPS_PORT}) and INTERNAL_PORT (${INTERNAL_PORT}) must differ." >&2
    exit 1
  fi
  unset _early_domain
fi

# --systemd / --install-service: durable unit instead of nohup.
# Default = venv unit (matches ./deploy-vps.sh --https). Quadlet only with --podman.
if [[ "$INSTALL_SERVICE" -eq 1 ]]; then
  if [[ "$MODE" == "podman" || ( "$MODE" == "auto" && "${LINGOCOACH_USE_PODMAN:-0}" == "1" ) ]]; then
    if ! command -v podman >/dev/null 2>&1; then
      echo "Podman required for --systemd --podman. Or omit --podman for the venv unit." >&2
      exit 1
    fi
    install_systemd_quadlet
  else
    # Force local/venv path when installing the native unit.
    MODE="local"
    install_venv_systemd
  fi
else
  case "$MODE" in
    local)
      run_local
      ;;
    podman)
      if ! command -v podman >/dev/null 2>&1; then
        echo "Podman not found." >&2
        exit 1
      fi
      run_podman
      ;;
    auto)
      # Prefer venv on VPS HTTPS deploys: Podman build DNS is often broken
      # (pypi.org / deb.debian.org). Force containers with --podman.
      if [[ "$HTTPS" -eq 1 && "${LINGOCOACH_USE_PODMAN:-0}" != "1" ]]; then
        echo "LingoCoach: HTTPS auto path uses venv (skip Podman). Force image: --podman"
        echo "LingoCoach: tip — make it durable: ./deploy-vps.sh --https --systemd"
        run_local
      elif command -v podman >/dev/null 2>&1; then
        run_podman
      else
        echo "LingoCoach: Podman not installed; falling back to ./restart.sh"
        run_local
      fi
      ;;
  esac
fi

if [[ "$HTTPS" -eq 1 ]]; then
  install_caddy_https
fi
