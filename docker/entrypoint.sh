#!/usr/bin/env bash
# ShivPanel Lite (Alpine Docker) entrypoint & lightweight process supervisor
set -euo pipefail

PANEL_NAME="${PANEL_NAME:-ShivPanel}"
MAIL_DOMAIN="${MAIL_DOMAIN:-}"
MAIL_HOST="${MAIL_HOST:-}"
PANEL_DOMAIN="${PANEL_DOMAIN:-}"
ADMIN_EMAIL="${ADMIN_EMAIL:-}"
PANEL_PASSWORD="${PANEL_PASSWORD:-}"
SERVER_IP="${SERVER_IP:-}"
SKIP_MOX_DIAL="${SKIP_MOX_DIAL:-no}"
INSTALL_UNBOUND="${INSTALL_UNBOUND:-no}"
NGINX_PORT="${NGINX_PORT:-8088}"
PANEL_PORT="${PANEL_PORT:-8090}"
MOX_DIR="${MOX_DIR:-/home/mox}"
DB_DIR="${DB_DIR:-/srv/databases}"
WEB_ROOT="${WEB_ROOT:-/var/www}"
PANEL_DIR="${PANEL_DIR:-/opt/shivpanel}"

die() { printf '[ERROR] %s\n' "$*" >&2; exit 1; }
log() { printf '[shivpanel-docker] %s\n' "$*"; }

[[ -n "${MAIL_DOMAIN}" ]] || die "MAIL_DOMAIN is required (set it in config.env or docker environment)."
MAIL_HOST="${MAIL_HOST:-mail.${MAIL_DOMAIN}}"
PANEL_DOMAIN="${PANEL_DOMAIN:-${MAIL_DOMAIN}}"
ADMIN_EMAIL="${ADMIN_EMAIL:-admin@${MAIL_DOMAIN}}"

if [[ -z "${SERVER_IP}" ]]; then
  SERVER_IP="$(curl -4 -fsS --max-time 5 https://api.ipify.org 2>/dev/null || ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src") {print $(i+1); exit}}' || echo '127.0.0.1')"
fi

PHP_SHORT="$(cat "${PANEL_DIR}/.php_short" 2>/dev/null || echo 83)"
PHP_VER="$(php -r 'echo PHP_MAJOR_VERSION.".".PHP_MINOR_VERSION;')"
PHP_SOCK="/run/php-fpm/php${PHP_SHORT}-fpm.sock"
PHP_SERVICE="php-fpm${PHP_SHORT}"
PYTHON_BIN="$(command -v python3)"
NGINX_CONF_DIR="/etc/nginx/conf.d"

mkdir -p "${MOX_DIR}/config" "${MOX_DIR}/data" "${PANEL_DIR}/data" "${DB_DIR}" "${WEB_ROOT}" "${NGINX_CONF_DIR}" /run/php-fpm /var/log/nginx
chown nginx:nginx "${DB_DIR}" "${WEB_ROOT}"
chmod 2775 "${DB_DIR}"

# ---------- Internal localhost-only Nginx ----------
cat > /etc/nginx/nginx.conf <<EOF
user nginx;
worker_processes 1;
error_log /var/log/nginx/error.log warn;
pid /run/nginx.pid;
daemon off;

events {
    worker_connections 256;
}

http {
    include /etc/nginx/mime.types;
    default_type application/octet-stream;

    sendfile on;
    tcp_nopush on;
    keepalive_timeout 30;
    server_tokens off;

    access_log /var/log/nginx/access.log;

    include ${NGINX_CONF_DIR}/*.conf;
}
EOF

cat > "${NGINX_CONF_DIR}/00-default.conf" <<EOF
server {
    listen 127.0.0.1:${NGINX_PORT} default_server;
    server_name _;
    return 404 "Site not configured in ${PANEL_NAME}\n";
}
EOF

nginx -t

# ---------- Mox initialization (first run only) ----------
MOX_NEW_INSTALL=0
if [[ ! -f "${MOX_DIR}/config/mox.conf" ]]; then
  MOX_NEW_INSTALL=1
  QS_ARGS=(-hostname "${MAIL_HOST}")
  if [[ "${SKIP_MOX_DIAL}" == "yes" ]]; then
    QS_ARGS=(-skipdial "${QS_ARGS[@]}")
  fi
  log "Initializing Mox (${QS_ARGS[*]} ${ADMIN_EMAIL})..."
  (cd "${MOX_DIR}" && ./mox quickstart "${QS_ARGS[@]}" "${ADMIN_EMAIL}")
else
  log "Existing Mox config found — preserving it."
fi

# Install custom Mox themes on first run
for theme in webadmin.css webmail.css; do
  if [[ -f "${PANEL_DIR}/themes/${theme}" && ! -f "${MOX_DIR}/config/${theme}" ]]; then
    cp "${PANEL_DIR}/themes/${theme}" "${MOX_DIR}/config/${theme}"
    chown mox:root "${MOX_DIR}/config/${theme}"
    chmod 640 "${MOX_DIR}/config/${theme}"
  fi
done

# Wire core WebHandlers at TOP of WebHandlers: (NO ^/$ redirect — single-domain safe!)
"${PYTHON_BIN}" - "${MOX_DIR}/config/domains.conf" "${MAIL_HOST}" "${PANEL_DOMAIN}" "${PANEL_PORT}" <<'PY'
import pathlib, re, sys

conf_path = pathlib.Path(sys.argv[1])
mail_host, panel_domain, panel_port = sys.argv[2], sys.argv[3], sys.argv[4]
start, end = "# >>> SHIVPANEL_CORE_START", "# <<< SHIVPANEL_CORE_END"

text = conf_path.read_text()
text = re.sub(rf"\n?{re.escape(start)}.*?{re.escape(end)}\n?", "\n", text, flags=re.DOTALL).rstrip("\n")

hosts = [mail_host]
if panel_domain and panel_domain != mail_host:
    hosts.append(panel_domain)

entries = []
for idx, h in enumerate(hosts):
    suffix = "" if idx == 0 else "-panel"
    entries.append(f"""\t-
\t\tLogName: sp-core-admin-redir{suffix}
\t\tDomain: {h}
\t\tPathRegexp: ^/admin$
\t\tWebRedirect:
\t\t\tOrigPathRegexp: ^/admin$
\t\t\tReplacePath: /admin/
\t\t\tStatusCode: 302
\t-
\t\tLogName: sp-core-webmail-redir{suffix}
\t\tDomain: {h}
\t\tPathRegexp: ^/webmail$
\t\tWebRedirect:
\t\t\tOrigPathRegexp: ^/webmail$
\t\t\tReplacePath: /webmail/
\t\t\tStatusCode: 302
\t-
\t\tLogName: sp-core-admin{suffix}
\t\tDomain: {h}
\t\tPathRegexp: ^/admin/
\t\tCompress: true
\t\tWebInternal:
\t\t\tBasePath: /admin/
\t\t\tService: admin
\t-
\t\tLogName: sp-core-webmail{suffix}
\t\tDomain: {h}
\t\tPathRegexp: ^/webmail/
\t\tCompress: true
\t\tWebInternal:
\t\t\tBasePath: /webmail/
\t\t\tService: webmail""")

entries.append(f"""\t-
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
\t\t\tURL: http://127.0.0.1:{panel_port}""")

block = f"{start}\n" + "\n".join(entries) + f"\n{end}"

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
(cd "${MOX_DIR}" && ./mox config test)

# ---------- Write ShivPanel runtime config.json ----------
"${PYTHON_BIN}" - "${PANEL_DIR}/config.json" \
  "${PANEL_NAME}" "${PANEL_DOMAIN}" "${MAIL_HOST}" "${MAIL_DOMAIN}" "${SERVER_IP}" \
  "${MOX_DIR}" "${DB_DIR}" "${WEB_ROOT}" "${NGINX_PORT}" "${NGINX_CONF_DIR}" "${PANEL_PORT}" \
  "${PHP_VER}" "${PHP_SERVICE}" "${PHP_SOCK}" <<'PY'
import json, os, pathlib, sys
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
    "web_user": "nginx",
    "web_group": "nginx",
    "nginx_port": int(sys.argv[10]),
    "nginx_avail_dir": sys.argv[11],
    "nginx_enabled_dir": "",
    "panel_host": "127.0.0.1",
    "panel_port": int(sys.argv[12]),
    "init_system": "docker",
    "mox_service": "mox",
    "nginx_service": "nginx",
    "unbound_service": "unbound",
    "php_version": sys.argv[13],
    "php_fpm_service": sys.argv[14],
    "php_fpm_sock": sys.argv[15],
    "disk_limit_mb": int(os.environ.get("DISK_LIMIT_MB") or 0),
    "reserved_domains": ["localhost"],
}
out.write_text(json.dumps(cfg, indent=2) + "\n")
PY
chmod 640 "${PANEL_DIR}/config.json"

INIT_OUT="$(SHIVPANEL_INIT_PASSWORD="${PANEL_PASSWORD}" "${PYTHON_BIN}" "${PANEL_DIR}/app.py" init)"

SUMMARY="${PANEL_DIR}/install-summary.txt"
{
  echo "=========================================="
  echo " ${PANEL_NAME} (Alpine Docker Lite) Summary"
  echo "=========================================="
  echo "Panel URL:       https://${PANEL_DOMAIN}/panel/"
  echo "Mox Admin URL:   https://${MAIL_HOST}/admin/"
  echo "Webmail URL:     https://${MAIL_HOST}/webmail/"
  echo "Server IP:       ${SERVER_IP}"
  echo "PHP Version:     ${PHP_VER} (${PHP_SERVICE}, ondemand)"
  echo "Nginx internal:  127.0.0.1:${NGINX_PORT} (${NGINX_CONF_DIR})"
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
} > "${SUMMARY}"
chmod 600 "${SUMMARY}"
cat "${SUMMARY}"

# ---------- Minimal process supervisor ----------
STOP=0
UNBOUND_PID=""
PHP_PID=""
NGINX_PID=""
MOX_PID=""
PANEL_PID=""
CROND_PID=""

shutdown() {
  STOP=1
  log "Shutting down services..."
  for pid in "${PANEL_PID}" "${CROND_PID}" "${MOX_PID}" "${NGINX_PID}" "${PHP_PID}" "${UNBOUND_PID}"; do
    if [[ -n "${pid}" ]] && kill -0 "${pid}" 2>/dev/null; then
      kill -TERM "${pid}" 2>/dev/null || true
    fi
  done
  wait 2>/dev/null || true
  exit 0
}
trap shutdown TERM INT

start_unbound() {
  if [[ "${INSTALL_UNBOUND}" == "yes" ]] && command -v unbound >/dev/null 2>&1; then
    unbound -d &
    UNBOUND_PID=$!
  fi
}
start_php() {
  /usr/local/bin/php-fpm-shivpanel -F -R &
  PHP_PID=$!
}
start_nginx() {
  nginx &
  NGINX_PID=$!
}
start_mox() {
  (cd "${MOX_DIR}" && exec ./mox serve) &
  MOX_PID=$!
}
start_panel() {
  (cd "${PANEL_DIR}" && exec "${PYTHON_BIN}" "${PANEL_DIR}/app.py") &
  PANEL_PID=$!
}
start_crond() {
  if command -v crond >/dev/null 2>&1; then
    crond -f -l 8 &
    CROND_PID=$!
  fi
}

start_unbound
start_php
start_nginx
start_mox
start_crond
start_panel

log "All services started (single-domain safe: panel at /panel/)."

# Restart any exited service (e.g. Mox after website sync signals SIGTERM)
while [[ "${STOP}" -eq 0 ]]; do
  if [[ "${INSTALL_UNBOUND}" == "yes" && -n "${UNBOUND_PID}" ]] && ! kill -0 "${UNBOUND_PID}" 2>/dev/null; then
    log "Restarting unbound..."
    start_unbound
  fi
  if ! kill -0 "${PHP_PID}" 2>/dev/null; then
    log "Restarting php-fpm..."
    start_php
  fi
  if ! kill -0 "${NGINX_PID}" 2>/dev/null; then
    log "Restarting nginx..."
    start_nginx
  fi
  if ! kill -0 "${MOX_PID}" 2>/dev/null; then
    log "Restarting mox..."
    start_mox
  fi
  if [[ -n "${CROND_PID}" ]] && ! kill -0 "${CROND_PID}" 2>/dev/null; then
    log "Restarting crond..."
    start_crond
  fi
  if ! kill -0 "${PANEL_PID}" 2>/dev/null; then
    log "Restarting shivpanel..."
    start_panel
  fi
  sleep 1
done
