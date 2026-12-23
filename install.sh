#!/usr/bin/env bash
# ShivPanel All-in-One Reusable Installer
# Stack: Mox Mail (SMTP/IMAP/ACME TLS) + Nginx (internal) + PHP-FPM (ondemand) + SQLite + ShivPanel
# Supports Ubuntu 22.04/24.04+ and Debian 12+ (amd64 / arm64). Zero Apache.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Optional env config file
if [[ -f "${SCRIPT_DIR}/config.env" ]]; then
  # shellcheck disable=SC1091
  source "${SCRIPT_DIR}/config.env"
fi

PANEL_NAME="${PANEL_NAME:-ShivPanel}"
MAIL_DOMAIN="${MAIL_DOMAIN:-}"
MAIL_HOST="${MAIL_HOST:-}"
PANEL_DOMAIN="${PANEL_DOMAIN:-}"
ADMIN_EMAIL="${ADMIN_EMAIL:-}"
PANEL_PASSWORD="${PANEL_PASSWORD:-}"
SERVER_IP="${SERVER_IP:-}"
INSTALL_UNBOUND="${INSTALL_UNBOUND:-yes}"
SKIP_MOX_DIAL="${SKIP_MOX_DIAL:-no}"
NGINX_PORT="${NGINX_PORT:-8088}"
PANEL_PORT="${PANEL_PORT:-8090}"
MOX_DIR="${MOX_DIR:-/home/mox}"
DB_DIR="${DB_DIR:-/srv/databases}"
WEB_ROOT="${WEB_ROOT:-/var/www}"
PANEL_DIR="${PANEL_DIR:-/opt/shivpanel}"
NON_INTERACTIVE=0

usage() {
  cat <<EOF
Usage: sudo bash install.sh [options]

Options:
  --mail-domain DOMAIN     Primary mail domain (e.g. example.com)
  --mail-host HOST         Mail server hostname (e.g. mail.example.com)
  --panel-domain HOST      Panel hostname (e.g. srv1.example.com)
  --admin-email EMAIL      Initial Mox email account (e.g. admin@example.com)
  --panel-password PASS    Panel admin password (auto-generated if empty)
  --server-ip IP           Public IPv4 address (auto-detected if empty)
  --no-unbound             Skip installing unbound DNSSEC resolver
  --skip-dial              Pass -skipdial to mox quickstart
  --non-interactive        Fail instead of prompting if required values are missing
  -h, --help               Show this help

You can also copy config.example.env to config.env and run: sudo bash install.sh
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mail-domain) MAIL_DOMAIN="$2"; shift 2 ;;
    --mail-host) MAIL_HOST="$2"; shift 2 ;;
    --panel-domain) PANEL_DOMAIN="$2"; shift 2 ;;
    --admin-email) ADMIN_EMAIL="$2"; shift 2 ;;
    --panel-password) PANEL_PASSWORD="$2"; shift 2 ;;
    --server-ip) SERVER_IP="$2"; shift 2 ;;
    --no-unbound) INSTALL_UNBOUND="no"; shift ;;
    --skip-dial) SKIP_MOX_DIAL="yes"; shift ;;
    --non-interactive) NON_INTERACTIVE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1"; usage; exit 1 ;;
  esac
done

log()  { printf '\n\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[WARN]\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31m[ERROR]\033[0m %s\n' "$*" >&2; exit 1; }

[[ "${EUID}" -eq 0 ]] || die "Run as root: sudo bash install.sh"
command -v apt-get >/dev/null 2>&1 || die "Only Ubuntu/Debian (apt-get) is supported."

ARCH="$(uname -m)"
case "${ARCH}" in
  x86_64) MOX_ARCH="linux-amd64" ;;
  aarch64|arm64) MOX_ARCH="linux-arm64" ;;
  *) die "Unsupported architecture: ${ARCH}" ;;
esac

if [[ -z "${SERVER_IP}" ]]; then
  SERVER_IP="$(curl -4 -fsS --max-time 5 https://api.ipify.org 2>/dev/null || hostname -I | awk '{print $1}')"
fi

prompt_if_empty() {
  local var_name="$1" label="$2" default_val="${3:-}"
  local cur="${!var_name}"
  if [[ -n "${cur}" ]]; then return; fi
  if [[ "${NON_INTERACTIVE}" -eq 1 ]]; then
    if [[ -n "${default_val}" ]]; then
      printf -v "${var_name}" '%s' "${default_val}"
      return
    fi
    die "Missing required setting: ${var_name}"
  fi
  local input=""
  if [[ -n "${default_val}" ]]; then
    read -r -p "${label} [${default_val}]: " input
    input="${input:-$default_val}"
  else
    read -r -p "${label}: " input
  fi
  [[ -n "${input}" ]] || die "${label} cannot be empty."
  printf -v "${var_name}" '%s' "${input}"
}

prompt_if_empty MAIL_DOMAIN "Primary mail domain (e.g. example.com)"
prompt_if_empty MAIL_HOST "Mail server hostname" "mail.${MAIL_DOMAIN}"
prompt_if_empty PANEL_DOMAIN "Panel hostname" "srv1.${MAIL_DOMAIN}"
prompt_if_empty ADMIN_EMAIL "Initial Mox email account" "admin@${MAIL_DOMAIN}"
prompt_if_empty SERVER_IP "Server public IPv4"

# Sanity check Apache / conflicting services
if systemctl is-active --quiet apache2 2>/dev/null; then
  warn "apache2 is currently active and may conflict with Mox on ports 80/443."
fi

log "Installing packages (nginx-light, php-fpm, sqlite3, python3, curl, openssl, dnsutils)..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
PKGS=(
  nginx-light
  php-fpm php-sqlite3 php-curl php-mbstring php-xml php-zip php-gd php-intl php-cli
  sqlite3 python3 curl openssl dnsutils ca-certificates
)
if [[ "${INSTALL_UNBOUND}" == "yes" ]]; then
  PKGS+=(unbound)
fi
apt-get install -y --no-install-recommends "${PKGS[@]}"

# Detect installed PHP version dynamically
PHP_VER="$(php -r 'echo PHP_MAJOR_VERSION.".".PHP_MINOR_VERSION;')"
PHP_SERVICE="php${PHP_VER}-fpm"
PHP_SOCK="/run/php/php${PHP_VER}-fpm.sock"
PHP_POOL="/etc/php/${PHP_VER}/fpm/pool.d/www.conf"
log "Detected PHP ${PHP_VER} (${PHP_SERVICE})"

# Configure unbound DNSSEC resolver if requested and port 53 is free / already unbound
if [[ "${INSTALL_UNBOUND}" == "yes" ]]; then
  log "Configuring unbound DNSSEC resolver..."
  systemctl enable --now unbound
  if dig @127.0.0.1 +dnssec cloudflare.com A 2>/dev/null | grep -q 'flags:.* ad'; then
    if [[ ! -f /etc/resolv.conf.pre-shivpanel ]]; then
      cp /etc/resolv.conf /etc/resolv.conf.pre-shivpanel || true
    fi
    printf 'nameserver 127.0.0.1\noptions edns0 trust-ad\n' > /etc/resolv.conf
  else
    warn "unbound did not return DNSSEC AD flag yet; leaving /etc/resolv.conf unchanged."
  fi
fi

# Configure Nginx strictly on localhost (no conflict with Mox on 80/443)
log "Configuring internal Nginx on 127.0.0.1:${NGINX_PORT}..."
rm -f /etc/nginx/sites-enabled/default
cat > /etc/nginx/sites-available/00-default.conf <<EOF
server {
    listen 127.0.0.1:${NGINX_PORT} default_server;
    server_name _;
    return 404 "Site not configured in ${PANEL_NAME}\n";
}
EOF
ln -sf /etc/nginx/sites-available/00-default.conf /etc/nginx/sites-enabled/00-default.conf
nginx -t
systemctl enable nginx
systemctl restart nginx

# Tune PHP-FPM to ondemand for low RAM VPS
log "Tuning ${PHP_SERVICE} (pm = ondemand)..."
if [[ -f "${PHP_POOL}" ]]; then
  sed -i 's/^pm = .*/pm = ondemand/' "${PHP_POOL}"
  sed -i 's/^pm.max_children = .*/pm.max_children = 10/' "${PHP_POOL}"
  sed -i 's/^;*pm.process_idle_timeout = .*/pm.process_idle_timeout = 10s/' "${PHP_POOL}"
fi
"php-fpm${PHP_VER}" -t
systemctl enable "${PHP_SERVICE}"
systemctl restart "${PHP_SERVICE}"

# Prepare web root & SQLite database directories
mkdir -p "${DB_DIR}" "${WEB_ROOT}"
chown www-data:www-data "${DB_DIR}"
chmod 2775 "${DB_DIR}"

# Install Mox mail server
log "Setting up Mox mail server in ${MOX_DIR}..."
id mox >/dev/null 2>&1 || useradd -m -d "${MOX_DIR}" mox
mkdir -p "${MOX_DIR}"

if [[ ! -x "${MOX_DIR}/mox" ]]; then
  log "Downloading latest Mox binary (${MOX_ARCH})..."
  curl -fSL "https://beta.gobuilds.org/github.com/mjl-/mox@latest/${MOX_ARCH}-latest/dl" -o "${MOX_DIR}/mox"
  chmod +x "${MOX_DIR}/mox"
  chown mox:mox "${MOX_DIR}/mox"
else
  log "Mox binary already present at ${MOX_DIR}/mox — keeping it."
fi

MOX_NEW_INSTALL=0
if [[ ! -f "${MOX_DIR}/config/mox.conf" ]]; then
  MOX_NEW_INSTALL=1
  QS_ARGS=(-hostname "${MAIL_HOST}")
  if [[ "${SKIP_MOX_DIAL}" == "yes" ]]; then
    QS_ARGS=(-skipdial "${QS_ARGS[@]}")
  fi
  log "Running mox quickstart ${QS_ARGS[*]} ${ADMIN_EMAIL}..."
  (cd "${MOX_DIR}" && ./mox quickstart "${QS_ARGS[@]}" "${ADMIN_EMAIL}")
else
  log "Existing Mox config found at ${MOX_DIR}/config/mox.conf — preserving it."
fi

# Install custom Mox admin & webmail CSS themes
log "Installing custom webadmin.css and webmail.css themes..."
if [[ -f "${SCRIPT_DIR}/themes/webadmin.css" && ! -f "${MOX_DIR}/config/webadmin.css" ]]; then
  cp "${SCRIPT_DIR}/themes/webadmin.css" "${MOX_DIR}/config/webadmin.css"
  chown mox:root "${MOX_DIR}/config/webadmin.css"
  chmod 640 "${MOX_DIR}/config/webadmin.css"
fi
if [[ -f "${SCRIPT_DIR}/themes/webmail.css" && ! -f "${MOX_DIR}/config/webmail.css" ]]; then
  cp "${SCRIPT_DIR}/themes/webmail.css" "${MOX_DIR}/config/webmail.css"
  chown mox:root "${MOX_DIR}/config/webmail.css"
  chmod 640 "${MOX_DIR}/config/webmail.css"
fi

# Ensure Mox WebHandlers route admin/webmail to MAIL_HOST and panel to PANEL_DOMAIN
log "Wiring Mox WebHandlers for ${MAIL_HOST} and ${PANEL_DOMAIN}..."
python3 - "${MOX_DIR}/config/domains.conf" "${MAIL_HOST}" "${PANEL_DOMAIN}" "${PANEL_PORT}" <<'PY'
import pathlib, re, sys

conf_path = pathlib.Path(sys.argv[1])
mail_host, panel_domain, panel_port = sys.argv[2], sys.argv[3], sys.argv[4]
start, end = "# >>> SHIVPANEL_CORE_START", "# <<< SHIVPANEL_CORE_END"

text = conf_path.read_text()
text = re.sub(rf"\n?{re.escape(start)}.*?{re.escape(end)}\n?", "\n", text, flags=re.DOTALL).rstrip("\n")

block = f"""{start}
\t-
\t\tLogName: sp-core-admin-redir
\t\tDomain: {mail_host}
\t\tPathRegexp: ^/admin$
\t\tWebRedirect:
\t\t\tOrigPathRegexp: ^/admin$
\t\t\tReplacePath: /admin/
\t\t\tStatusCode: 302
\t-
\t\tLogName: sp-core-webmail-redir
\t\tDomain: {mail_host}
\t\tPathRegexp: ^/webmail$
\t\tWebRedirect:
\t\t\tOrigPathRegexp: ^/webmail$
\t\t\tReplacePath: /webmail/
\t\t\tStatusCode: 302
\t-
\t\tLogName: sp-core-admin
\t\tDomain: {mail_host}
\t\tPathRegexp: ^/admin/
\t\tCompress: true
\t\tWebInternal:
\t\t\tBasePath: /admin/
\t\t\tService: admin
\t-
\t\tLogName: sp-core-webmail
\t\tDomain: {mail_host}
\t\tPathRegexp: ^/webmail/
\t\tCompress: true
\t\tWebInternal:
\t\t\tBasePath: /webmail/
\t\t\tService: webmail
\t-
\t\tLogName: sp-core-panel-root
\t\tDomain: {panel_domain}
\t\tPathRegexp: ^/$
\t\tWebRedirect:
\t\t\tOrigPathRegexp: ^/$
\t\t\tReplacePath: /panel/
\t\t\tStatusCode: 302
\t-
\t\tLogName: sp-core-panel-redir
\t\tDomain: {panel_domain}
\t\tPathRegexp: ^/panel$
\t\tWebRedirect:
\t\t\tOrigPathRegexp: ^/panel$
\t\t\tReplacePath: /panel/
\t\t\tStatusCode: 302
\t-
\t\tLogName: sp-core-panel
\t\tDomain: {panel_domain}
\t\tPathRegexp: ^/panel/
\t\tCompress: true
\t\tWebForward:
\t\t\tURL: http://127.0.0.1:{panel_port}
{end}"""

if "WebHandlers:" in text:
    idx = text.index("WebHandlers:") + len("WebHandlers:")
    nl = text.find("\n", idx)
    if nl == -1:
        new_text = text + "\n" + block + "\n"
    else:
        rest = text[nl + 1:]
        new_text = text[:nl] + "\n" + block + ("\n" + rest if rest else "") + "\n"
else:
    new_text = text + "\nWebHandlers:\n" + block + "\n"

conf_path.write_text(new_text)
PY
chown mox:root "${MOX_DIR}/config/domains.conf"
chmod 640 "${MOX_DIR}/config/domains.conf"

# Validate & enable/start Mox service
(cd "${MOX_DIR}" && ./mox config test)
if [[ -f "${MOX_DIR}/mox.service" && ! -f /etc/systemd/system/mox.service ]]; then
  chmod 644 "${MOX_DIR}/mox.service"
  systemctl enable "${MOX_DIR}/mox.service"
fi
systemctl restart mox.service

# Install ShivPanel
log "Installing ${PANEL_NAME} to ${PANEL_DIR}..."
mkdir -p "${PANEL_DIR}/data"
cp "${SCRIPT_DIR}/panel/app.py" "${PANEL_DIR}/app.py"
cp "${SCRIPT_DIR}/panel/index.html" "${PANEL_DIR}/index.html"
chmod 755 "${PANEL_DIR}/app.py"
chmod 644 "${PANEL_DIR}/index.html"

python3 - "${PANEL_DIR}/config.json" \
  "${PANEL_NAME}" "${PANEL_DOMAIN}" "${MAIL_HOST}" "${MAIL_DOMAIN}" "${SERVER_IP}" \
  "${MOX_DIR}" "${DB_DIR}" "${WEB_ROOT}" "${NGINX_PORT}" "${PANEL_PORT}" \
  "${PHP_VER}" "${PHP_SERVICE}" "${PHP_SOCK}" <<'PY'
import json, pathlib, sys
out = pathlib.Path(sys.argv[1])
cfg = {
    "panel_name": sys.argv[2],
    "panel_domain": sys.argv[3],
    "mail_host": sys.argv[4],
    "mail_domain": sys.argv[5],
    "server_ip": sys.argv[6],
    "mox_dir": sys.argv[7],
    "db_dir": sys.argv[8],
    "web_root": sys.argv[9],
    "nginx_port": int(sys.argv[10]),
    "panel_host": "127.0.0.1",
    "panel_port": int(sys.argv[11]),
    "php_version": sys.argv[12],
    "php_fpm_service": sys.argv[13],
    "php_fpm_sock": sys.argv[14],
    "reserved_domains": [sys.argv[3], sys.argv[4], "localhost"],
}
out.write_text(json.dumps(cfg, indent=2) + "\n")
PY
chmod 640 "${PANEL_DIR}/config.json"

INIT_OUT="$(SHIVPANEL_INIT_PASSWORD="${PANEL_PASSWORD}" python3 "${PANEL_DIR}/app.py" init)"

cat > /etc/systemd/system/shivpanel.service <<EOF
[Unit]
Description=${PANEL_NAME} lightweight hosting, mail & SQLite panel
After=network-online.target mox.service nginx.service ${PHP_SERVICE}.service

[Service]
Type=simple
WorkingDirectory=${PANEL_DIR}
ExecStart=/usr/bin/python3 ${PANEL_DIR}/app.py
Restart=always
RestartSec=3s
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable shivpanel.service
systemctl restart shivpanel.service

# Save summary
SUMMARY="${PANEL_DIR}/install-summary.txt"
{
  echo "=========================================="
  echo " ${PANEL_NAME} Installation Summary"
  echo "=========================================="
  echo "Panel URL:       https://${PANEL_DOMAIN}/"
  echo "Mox Admin URL:   https://${MAIL_HOST}/admin/"
  echo "Webmail URL:     https://${MAIL_HOST}/webmail/"
  echo "Server IP:       ${SERVER_IP}"
  echo "PHP Version:     ${PHP_VER} (${PHP_SERVICE}, ondemand)"
  echo "Nginx internal:  127.0.0.1:${NGINX_PORT}"
  echo "SQLite dir:      ${DB_DIR}"
  echo "Web root:        ${WEB_ROOT}"
  echo ""
  echo "ShivPanel Init Credentials (only shown on first install):"
  echo "${INIT_OUT:-"(already initialized — existing password & API key kept)"}"
  if [[ "${MOX_NEW_INSTALL}" -eq 1 && -f "${MOX_DIR}/quickstart.log" ]]; then
    echo ""
    echo "Mox Quickstart Log: ${MOX_DIR}/quickstart.log"
    grep -E 'Admin password:|IMAP, SMTP submission' "${MOX_DIR}/quickstart.log" || true
  fi
  echo ""
  echo "DNS A Records Needed (point to ${SERVER_IP}, DNS-only for mail):"
  echo "  ${MAIL_HOST}    -> ${SERVER_IP}"
  echo "  ${PANEL_DOMAIN} -> ${SERVER_IP}"
  echo "And add the DKIM/SPF/DMARC/MX records from: ${MOX_DIR}/mox config dnsrecords ${MAIL_DOMAIN}"
} > "${SUMMARY}"
chmod 600 "${SUMMARY}"

log "Done! Active services:"
systemctl is-active mox nginx "${PHP_SERVICE}" shivpanel || true
echo ""
cat "${SUMMARY}"
