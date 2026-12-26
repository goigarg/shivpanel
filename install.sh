#!/usr/bin/env bash
# ShivPanel All-in-One Reusable Installer
# Stack: Mox Mail (SMTP/IMAP/ACME TLS) + Nginx (internal) + PHP-FPM (ondemand) + SQLite + ShivPanel
# Supports Debian/Ubuntu, RHEL/Fedora/Rocky/Alma/CentOS/Amazon Linux, Arch/Manjaro,
# openSUSE, and Alpine Linux (amd64 / arm64, systemd or OpenRC). Zero Apache.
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
USE_DOCKER=0

usage() {
  cat <<EOF
Usage: sudo bash install.sh [options]

Options:
  --docker                 Install the lite Alpine Linux Docker build (Docker Compose)
  --mail-domain DOMAIN     Primary mail domain (e.g. example.com)
  --mail-host HOST         Mail server hostname (e.g. mail.example.com)
  --panel-domain HOST      Panel hostname (e.g. example.com or srv1.example.com)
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
    --docker) USE_DOCKER=1; shift ;;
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

if [[ "${USE_DOCKER}" -eq 0 ]]; then
  [[ "${EUID}" -eq 0 ]] || die "Run as root: sudo bash install.sh (or use --docker)"
fi

# ---------- Detect OS, package manager, init system, architecture ----------
OS_ID="unknown"
OS_PRETTY="Linux"
if [[ -f /etc/os-release ]]; then
  # shellcheck disable=SC1091
  source /etc/os-release
  OS_ID="${ID:-unknown}"
  OS_PRETTY="${PRETTY_NAME:-$OS_ID}"
fi

if [[ "${USE_DOCKER}" -eq 0 ]]; then
  if command -v apt-get >/dev/null 2>&1; then
    PKG_MGR="apt-get"
    DISTRO_FAMILY="debian"
  elif command -v dnf >/dev/null 2>&1; then
    PKG_MGR="dnf"
    DISTRO_FAMILY="rhel"
  elif command -v yum >/dev/null 2>&1; then
    PKG_MGR="yum"
    DISTRO_FAMILY="rhel"
  elif command -v pacman >/dev/null 2>&1; then
    PKG_MGR="pacman"
    DISTRO_FAMILY="arch"
  elif command -v zypper >/dev/null 2>&1; then
    PKG_MGR="zypper"
    DISTRO_FAMILY="suse"
  elif command -v apk >/dev/null 2>&1; then
    PKG_MGR="apk"
    DISTRO_FAMILY="alpine"
  else
    die "Unsupported distribution (${OS_PRETTY}). No supported package manager found (apt-get, dnf, yum, pacman, zypper, apk)."
  fi

  if [[ -d /run/systemd/system ]] && command -v systemctl >/dev/null 2>&1; then
    INIT_SYSTEM="systemd"
  elif command -v rc-service >/dev/null 2>&1 && command -v rc-update >/dev/null 2>&1; then
    INIT_SYSTEM="openrc"
  else
    die "Unsupported init system on ${OS_PRETTY}. Expected systemd or OpenRC."
  fi
fi

ARCH="$(uname -m)"
case "${ARCH}" in
  x86_64|amd64) MOX_ARCH="linux-amd64" ;;
  aarch64|arm64) MOX_ARCH="linux-arm64" ;;
  *) die "Unsupported architecture: ${ARCH}" ;;
esac

if [[ "${USE_DOCKER}" -eq 1 ]]; then
  log "Mode: Alpine Linux Docker lite build (arch: ${ARCH})"
else
  log "Detected ${OS_PRETTY} (family: ${DISTRO_FAMILY}, pkg: ${PKG_MGR}, init: ${INIT_SYSTEM}, arch: ${ARCH})"
fi

svc_enable() {
  local svc="$1"
  if [[ "${INIT_SYSTEM}" == "systemd" ]]; then
    systemctl enable "${svc}"
  else
    rc-update add "${svc}" default >/dev/null 2>&1 || true
  fi
}

svc_restart() {
  local svc="$1"
  if [[ "${INIT_SYSTEM}" == "systemd" ]]; then
    systemctl restart "${svc}"
  else
    rc-service "${svc}" restart || rc-service "${svc}" start
  fi
}

svc_enable_now() {
  local svc="$1"
  svc_enable "${svc}"
  svc_restart "${svc}"
}

svc_is_active() {
  local svc="$1"
  if [[ "${INIT_SYSTEM}" == "systemd" ]]; then
    systemctl is-active --quiet "${svc}" 2>/dev/null
  else
    rc-service "${svc}" status >/dev/null 2>&1
  fi
}

svc_status_text() {
  local svc="$1"
  if svc_is_active "${svc}"; then
    printf '%s: active\n' "${svc}"
  else
    printf '%s: inactive\n' "${svc}"
  fi
}

detect_server_ip() {
  local ip=""
  if command -v curl >/dev/null 2>&1; then
    ip="$(curl -4 -fsS --max-time 5 https://api.ipify.org 2>/dev/null || true)"
  fi
  if [[ -z "${ip}" ]] && command -v ip >/dev/null 2>&1; then
    ip="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src") {print $(i+1); exit}}' || true)"
  fi
  if [[ -z "${ip}" ]] && command -v hostname >/dev/null 2>&1; then
    ip="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
  fi
  printf '%s' "${ip}"
}

if [[ -z "${SERVER_IP}" ]]; then
  SERVER_IP="$(detect_server_ip)"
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

# ---------- Optional Alpine Linux Docker lite install ----------
if [[ "${USE_DOCKER}" -eq 1 ]]; then
  command -v docker >/dev/null 2>&1 || die "Docker is not installed. Install Docker first or run without --docker."
  if docker compose version >/dev/null 2>&1; then
    COMPOSE_CMD=(docker compose)
  elif command -v docker-compose >/dev/null 2>&1; then
    COMPOSE_CMD=(docker-compose)
  else
    die "Docker Compose is not available (install docker-compose-plugin or docker-compose)."
  fi
  # Lite Docker build skips Unbound by default to save RAM (override with INSTALL_UNBOUND=yes docker compose up --build)
  log "Building and starting Alpine Linux lite container via ${COMPOSE_CMD[*]}..."
  PANEL_NAME="${PANEL_NAME}" \
  MAIL_DOMAIN="${MAIL_DOMAIN}" \
  MAIL_HOST="${MAIL_HOST}" \
  PANEL_DOMAIN="${PANEL_DOMAIN}" \
  ADMIN_EMAIL="${ADMIN_EMAIL}" \
  PANEL_PASSWORD="${PANEL_PASSWORD}" \
  SERVER_IP="${SERVER_IP}" \
  SKIP_MOX_DIAL="${SKIP_MOX_DIAL}" \
  INSTALL_UNBOUND="no" \
  NGINX_PORT="${NGINX_PORT}" \
  PANEL_PORT="${PANEL_PORT}" \
  "${COMPOSE_CMD[@]}" -f "${SCRIPT_DIR}/docker-compose.yml" up -d --build
  log "Container started! View credentials & summary with:"
  echo "  docker exec shivpanel cat /opt/shivpanel/install-summary.txt"
  echo "  docker logs -f shivpanel"
  exit 0
fi

# Sanity check conflicting web servers
for web_svc in apache2 httpd; do
  if svc_is_active "${web_svc}"; then
    warn "${web_svc} is currently active and may conflict with Mox on ports 80/443."
  fi
done

# ---------- Install packages per distro family ----------
install_packages() {
  local -a pkgs=()
  case "${DISTRO_FAMILY}" in
    debian)
      log "Installing packages via apt-get (nginx-light, php-fpm, sqlite3, python3, curl, openssl, dnsutils)..."
      export DEBIAN_FRONTEND=noninteractive
      apt-get update -qq
      pkgs=(
        nginx-light
        php-fpm php-sqlite3 php-curl php-mbstring php-xml php-zip php-gd php-intl php-cli
        sqlite3 python3 curl openssl dnsutils ca-certificates
      )
      [[ "${INSTALL_UNBOUND}" == "yes" ]] && pkgs+=(unbound)
      apt-get install -y --no-install-recommends "${pkgs[@]}"
      ;;
    rhel)
      log "Installing packages via ${PKG_MGR} (nginx, php-fpm, sqlite, python3, curl, openssl, bind-utils)..."
      pkgs=(
        nginx
        php-fpm php-pdo php-mbstring php-xml php-zip php-gd php-intl php-cli
        sqlite python3 curl openssl bind-utils ca-certificates
      )
      [[ "${INSTALL_UNBOUND}" == "yes" ]] && pkgs+=(unbound)
      "${PKG_MGR}" install -y "${pkgs[@]}"
      ;;
    arch)
      log "Installing packages via pacman (nginx, php-fpm, php-sqlite, sqlite, python, curl, openssl, bind)..."
      pkgs=(
        nginx
        php-fpm php-sqlite php-gd php-intl
        sqlite python curl openssl bind ca-certificates
      )
      [[ "${INSTALL_UNBOUND}" == "yes" ]] && pkgs+=(unbound)
      pacman -Sy --noconfirm --needed "${pkgs[@]}"
      ;;
    suse)
      log "Installing packages via zypper (nginx, php-fpm, sqlite3, python3, curl, openssl, bind-utils)..."
      local php_pkg="php8"
      if ! zypper --non-interactive info php8-fpm >/dev/null 2>&1; then
        php_pkg="php"
      fi
      pkgs=(
        nginx
        "${php_pkg}-fpm" "${php_pkg}-sqlite" "${php_pkg}-curl" "${php_pkg}-mbstring"
        "${php_pkg}-xml" "${php_pkg}-zip" "${php_pkg}-gd" "${php_pkg}-intl"
        sqlite3 python3 curl openssl bind-utils ca-certificates
      )
      [[ "${INSTALL_UNBOUND}" == "yes" ]] && pkgs+=(unbound)
      zypper --non-interactive install -y "${pkgs[@]}"
      ;;
    alpine)
      log "Installing packages via apk (nginx, php-fpm, sqlite, python3, curl, openssl, bind-tools)..."
      apk update
      local alp_php=""
      for cand in php84 php83 php82; do
        if apk search -x "${cand}-fpm" 2>/dev/null | grep -q "^${cand}-fpm"; then
          alp_php="${cand}"
          break
        fi
      done
      [[ -n "${alp_php}" ]] || die "Could not find a supported php8x-fpm package in Alpine repositories."
      pkgs=(
        nginx
        "${alp_php}" "${alp_php}-fpm" "${alp_php}-sqlite3" "${alp_php}-pdo_sqlite"
        "${alp_php}-curl" "${alp_php}-mbstring" "${alp_php}-xml" "${alp_php}-dom"
        "${alp_php}-zip" "${alp_php}-gd" "${alp_php}-intl" "${alp_php}-session" "${alp_php}-ctype"
        sqlite python3 curl openssl bind-tools ca-certificates shadow
      )
      [[ "${INSTALL_UNBOUND}" == "yes" ]] && pkgs+=(unbound)
      apk add --no-cache "${pkgs[@]}"
      ;;
  esac
}

install_packages

# ---------- Detect PHP, web user, nginx layout, python3 ----------
PYTHON_BIN="$(command -v python3 || command -v python || true)"
[[ -n "${PYTHON_BIN}" ]] || die "python3 not found after package installation."

PHP_VER="$(php -r 'echo PHP_MAJOR_VERSION.".".PHP_MINOR_VERSION;')"
PHP_SHORT="${PHP_VER//./}"
PHP_BIN="$(command -v "php-fpm${PHP_VER}" 2>/dev/null || command -v "php-fpm${PHP_SHORT}" 2>/dev/null || command -v php-fpm 2>/dev/null || true)"
[[ -n "${PHP_BIN}" ]] || die "php-fpm binary not found for PHP ${PHP_VER}."

detect_web_user() {
  local -a candidates=()
  case "${DISTRO_FAMILY}" in
    debian) candidates=(www-data nginx http) ;;
    arch)   candidates=(http nginx www-data) ;;
    suse)   candidates=(nginx wwwrun www-data http) ;;
    *)      candidates=(nginx www-data http apache) ;;
  esac
  local u
  for u in "${candidates[@]}"; do
    if id "${u}" >/dev/null 2>&1; then
      printf '%s' "${u}"
      return
    fi
  done
  die "Could not determine web server user (tried: ${candidates[*]})."
}

WEB_USER="$(detect_web_user)"
WEB_GROUP="$(id -gn "${WEB_USER}")"

detect_php_service() {
  local -a candidates=()
  case "${DISTRO_FAMILY}" in
    debian) candidates=("php${PHP_VER}-fpm" "php-fpm") ;;
    alpine) candidates=("php-fpm${PHP_SHORT}" "php-fpm") ;;
    suse)   candidates=("php-fpm" "php8-fpm" "php${PHP_VER}-fpm") ;;
    *)      candidates=("php-fpm" "php${PHP_VER}-fpm") ;;
  esac
  local s
  for s in "${candidates[@]}"; do
    if [[ "${INIT_SYSTEM}" == "systemd" ]]; then
      if systemctl list-unit-files "${s}.service" >/dev/null 2>&1 && systemctl list-unit-files "${s}.service" 2>/dev/null | grep -q "${s}.service"; then
        printf '%s' "${s}"
        return
      fi
    else
      if [[ -x "/etc/init.d/${s}" ]]; then
        printf '%s' "${s}"
        return
      fi
    fi
  done
  printf '%s' "${candidates[0]}"
}

PHP_SERVICE="$(detect_php_service)"

find_php_pool() {
  local -a candidates=(
    "/etc/php/${PHP_VER}/fpm/pool.d/www.conf"
    "/etc/php-fpm.d/www.conf"
    "/etc/php/php-fpm.d/www.conf"
    "/etc/php8/fpm/php-fpm.d/www.conf"
    "/etc/php${PHP_SHORT}/php-fpm.d/www.conf"
  )
  local p
  for p in "${candidates[@]}"; do
    if [[ -f "${p}" ]]; then
      printf '%s' "${p}"
      return
    fi
    if [[ -f "${p}.default" ]]; then
      cp "${p}.default" "${p}"
      printf '%s' "${p}"
      return
    fi
  done
  # Fallback glob
  local found
  found="$(find /etc -maxdepth 4 -path '*fpm*pool.d/www.conf' 2>/dev/null | head -n 1 || true)"
  if [[ -n "${found}" ]]; then
    printf '%s' "${found}"
    return
  fi
  die "Could not locate PHP-FPM www.conf pool configuration."
}

PHP_POOL="$(find_php_pool)"

if [[ "${DISTRO_FAMILY}" == "debian" ]]; then
  NGINX_AVAIL_DIR="/etc/nginx/sites-available"
  NGINX_ENABLED_DIR="/etc/nginx/sites-enabled"
  PHP_SOCK="/run/php/php${PHP_VER}-fpm.sock"
else
  NGINX_AVAIL_DIR="/etc/nginx/conf.d"
  NGINX_ENABLED_DIR=""
  case "${DISTRO_FAMILY}" in
    alpine) PHP_SOCK="/run/php-fpm/php${PHP_SHORT}-fpm.sock" ;;
    suse)   PHP_SOCK="/run/php-fpm/www.sock" ;;
    *)      PHP_SOCK="/run/php-fpm/www.sock" ;;
  esac
fi

# Preserve existing unix socket path from pool config if present
if [[ -f "${PHP_POOL}" ]]; then
  existing_listen="$(grep -E '^[[:space:]]*listen[[:space:]]*=' "${PHP_POOL}" | tail -n 1 | cut -d= -f2- | xargs || true)"
  if [[ "${existing_listen}" == /* ]]; then
    PHP_SOCK="${existing_listen}"
  fi
fi

log "Detected PHP ${PHP_VER} (${PHP_SERVICE}, pool: ${PHP_POOL}, sock: ${PHP_SOCK}, web user: ${WEB_USER}:${WEB_GROUP})"

# On Arch Linux, enable common PHP extensions in php.ini (commented out by default)
if [[ "${DISTRO_FAMILY}" == "arch" && -f /etc/php/php.ini ]]; then
  log "Enabling PHP extensions in /etc/php/php.ini..."
  for ext in sqlite3 pdo_sqlite curl gd intl zip iconv; do
    sed -i "s/^;extension=${ext}\$/extension=${ext}/" /etc/php/php.ini
  done
fi

# ---------- Configure Unbound DNSSEC resolver ----------
UNBOUND_SERVICE="unbound"
if [[ "${INSTALL_UNBOUND}" == "yes" ]]; then
  log "Configuring unbound DNSSEC resolver..."
  svc_enable_now "${UNBOUND_SERVICE}" || warn "Could not start unbound; continuing."
  if command -v dig >/dev/null 2>&1 && dig @127.0.0.1 +dnssec cloudflare.com A 2>/dev/null | grep -q 'flags:.* ad'; then
    if [[ ! -f /etc/resolv.conf.pre-shivpanel ]]; then
      cp /etc/resolv.conf /etc/resolv.conf.pre-shivpanel || true
    fi
    printf 'nameserver 127.0.0.1\noptions edns0 trust-ad\n' > /etc/resolv.conf
  else
    warn "unbound did not return DNSSEC AD flag yet; leaving /etc/resolv.conf unchanged."
  fi
fi

# ---------- Configure Nginx strictly on localhost (no conflict with Mox on 80/443) ----------
NGINX_SERVICE="nginx"
log "Configuring internal Nginx on 127.0.0.1:${NGINX_PORT}..."
mkdir -p "${NGINX_AVAIL_DIR}" /var/log/nginx

if [[ "${DISTRO_FAMILY}" == "debian" ]]; then
  mkdir -p "${NGINX_ENABLED_DIR}"
  rm -f "${NGINX_ENABLED_DIR}/default"
  cat > "${NGINX_AVAIL_DIR}/00-default.conf" <<EOF
server {
    listen 127.0.0.1:${NGINX_PORT} default_server;
    server_name _;
    return 404 "Site not configured in ${PANEL_NAME}\n";
}
EOF
  ln -sf "${NGINX_AVAIL_DIR}/00-default.conf" "${NGINX_ENABLED_DIR}/00-default.conf"
else
  # Non-Debian stock nginx.conf typically defines a public "listen 80;" server block
  # that conflicts with Mox. Back it up once and write a minimal localhost-only config.
  if [[ -f /etc/nginx/nginx.conf && ! -f /etc/nginx/nginx.conf.pre-shivpanel ]]; then
    cp /etc/nginx/nginx.conf /etc/nginx/nginx.conf.pre-shivpanel
  fi
  cat > /etc/nginx/nginx.conf <<EOF
user ${WEB_USER};
worker_processes auto;
error_log /var/log/nginx/error.log warn;
pid /run/nginx.pid;

events {
    worker_connections 512;
}

http {
    include /etc/nginx/mime.types;
    default_type application/octet-stream;

    sendfile on;
    tcp_nopush on;
    keepalive_timeout 30;
    server_tokens off;

    access_log /var/log/nginx/access.log;

    include ${NGINX_AVAIL_DIR}/*.conf;
}
EOF
  cat > "${NGINX_AVAIL_DIR}/00-default.conf" <<EOF
server {
    listen 127.0.0.1:${NGINX_PORT} default_server;
    server_name _;
    return 404 "Site not configured in ${PANEL_NAME}\n";
}
EOF
fi

nginx -t
svc_enable_now "${NGINX_SERVICE}"

# ---------- Tune PHP-FPM to ondemand for low RAM VPS ----------
log "Tuning ${PHP_SERVICE} (pm = ondemand, user = ${WEB_USER})..."
mkdir -p "$(dirname "${PHP_SOCK}")"
if [[ -f "${PHP_POOL}" ]]; then
  sed -i 's/^[[:space:]]*pm[[:space:]]*=.*/pm = ondemand/' "${PHP_POOL}"
  sed -i 's/^[[:space:]]*pm\.max_children[[:space:]]*=.*/pm.max_children = 10/' "${PHP_POOL}"
  sed -i 's/^[[:space:]]*;*[[:space:]]*pm\.process_idle_timeout[[:space:]]*=.*/pm.process_idle_timeout = 10s/' "${PHP_POOL}"
  sed -i "s/^[[:space:]]*user[[:space:]]*=.*/user = ${WEB_USER}/" "${PHP_POOL}"
  sed -i "s/^[[:space:]]*group[[:space:]]*=.*/group = ${WEB_GROUP}/" "${PHP_POOL}"
  sed -i "s|^[[:space:]]*listen[[:space:]]*=.*|listen = ${PHP_SOCK}|" "${PHP_POOL}"
  sed -i "s|^[[:space:]]*;*[[:space:]]*listen\.owner[[:space:]]*=.*|listen.owner = ${WEB_USER}|" "${PHP_POOL}"
  sed -i "s|^[[:space:]]*;*[[:space:]]*listen\.group[[:space:]]*=.*|listen.group = ${WEB_GROUP}|" "${PHP_POOL}"
  sed -i "s|^[[:space:]]*;*[[:space:]]*listen\.mode[[:space:]]*=.*|listen.mode = 0660|" "${PHP_POOL}"
  # Disable ACL override if it restricts socket ownership on RHEL/Fedora
  sed -i 's/^[[:space:]]*listen\.acl_users[[:space:]]*=.*/;&/' "${PHP_POOL}"
fi
"${PHP_BIN}" -t
svc_enable_now "${PHP_SERVICE}"

# ---------- Prepare web root & SQLite database directories ----------
mkdir -p "${DB_DIR}" "${WEB_ROOT}"
chown "${WEB_USER}:${WEB_GROUP}" "${DB_DIR}"
chmod 2775 "${DB_DIR}"

# SELinux adjustments on RHEL/Fedora/Rocky/Alma when enforcing
if command -v getenforce >/dev/null 2>&1 && [[ "$(getenforce 2>/dev/null || true)" == "Enforcing" ]]; then
  log "Configuring SELinux booleans/contexts for Nginx & SQLite..."
  if command -v setsebool >/dev/null 2>&1; then
    setsebool -P httpd_can_network_connect 1 || true
  fi
  if command -v semanage >/dev/null 2>&1 && command -v restorecon >/dev/null 2>&1; then
    semanage fcontext -a -t httpd_sys_content_t "${WEB_ROOT}(/.*)?" >/dev/null 2>&1 || true
    semanage fcontext -a -t httpd_sys_rw_content_t "${DB_DIR}(/.*)?" >/dev/null 2>&1 || true
    restorecon -R "${WEB_ROOT}" "${DB_DIR}" >/dev/null 2>&1 || true
  else
    warn "SELinux is Enforcing and semanage is not installed; install policycoreutils-python-utils if PHP/Nginx cannot access ${WEB_ROOT} or ${DB_DIR}."
  fi
fi

# ---------- Install Mox mail server ----------
log "Setting up Mox mail server in ${MOX_DIR}..."
if ! id mox >/dev/null 2>&1; then
  if command -v useradd >/dev/null 2>&1; then
    useradd -m -d "${MOX_DIR}" mox
  else
    adduser -D -h "${MOX_DIR}" mox
  fi
fi
mkdir -p "${MOX_DIR}"

if [[ ! -x "${MOX_DIR}/mox" ]]; then
  log "Downloading latest Mox binary (${MOX_ARCH})..."
  curl -fSL "https://beta.gobuilds.org/github.com/mjl-/mox@latest/${MOX_ARCH}-latest/dl" -o "${MOX_DIR}/mox"
  chmod +x "${MOX_DIR}/mox"
  chown mox:mox "${MOX_DIR}/mox"
else
  log "Mox binary already present at ${MOX_DIR}/mox — keeping it."
fi

# Alpine uses musl; install gcompat if the downloaded Mox binary cannot execute directly
if [[ "${DISTRO_FAMILY}" == "alpine" ]] && ! "${MOX_DIR}/mox" version >/dev/null 2>&1; then
  log "Installing gcompat on Alpine for Mox binary compatibility..."
  apk add --no-cache gcompat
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

# Validate & enable/start Mox service
MOX_SERVICE="mox"
(cd "${MOX_DIR}" && ./mox config test)
if [[ "${INIT_SYSTEM}" == "systemd" ]]; then
  if [[ -f "${MOX_DIR}/mox.service" && ! -f /etc/systemd/system/mox.service ]]; then
    cp "${MOX_DIR}/mox.service" /etc/systemd/system/mox.service
    chmod 644 /etc/systemd/system/mox.service
    systemctl daemon-reload
    systemctl enable mox.service
  fi
else
  cat > /etc/init.d/mox <<EOF
#!/sbin/openrc-run
name="mox"
description="Mox mail server"
directory="${MOX_DIR}"
command="${MOX_DIR}/mox"
command_args="serve"
command_background=true
pidfile="/run/mox.pid"
output_log="/var/log/mox.log"
error_log="/var/log/mox.log"

depend() {
    need net
    after firewall unbound
}
EOF
  chmod 755 /etc/init.d/mox
  svc_enable "${MOX_SERVICE}"
fi
svc_restart "${MOX_SERVICE}"

# ---------- Install ShivPanel ----------
log "Installing ${PANEL_NAME} to ${PANEL_DIR}..."
mkdir -p "${PANEL_DIR}/data"
cp "${SCRIPT_DIR}/panel/app.py" "${PANEL_DIR}/app.py"
cp "${SCRIPT_DIR}/panel/index.html" "${PANEL_DIR}/index.html"
chmod 755 "${PANEL_DIR}/app.py"
chmod 644 "${PANEL_DIR}/index.html"

"${PYTHON_BIN}" - "${PANEL_DIR}/config.json" \
  "${PANEL_NAME}" "${PANEL_DOMAIN}" "${MAIL_HOST}" "${MAIL_DOMAIN}" "${SERVER_IP}" \
  "${MOX_DIR}" "${DB_DIR}" "${WEB_ROOT}" "${WEB_USER}" "${WEB_GROUP}" \
  "${NGINX_PORT}" "${NGINX_AVAIL_DIR}" "${NGINX_ENABLED_DIR}" "${PANEL_PORT}" \
  "${INIT_SYSTEM}" "${MOX_SERVICE}" "${NGINX_SERVICE}" "${UNBOUND_SERVICE}" \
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
    "web_user": sys.argv[10],
    "web_group": sys.argv[11],
    "nginx_port": int(sys.argv[12]),
    "nginx_avail_dir": sys.argv[13],
    "nginx_enabled_dir": sys.argv[14],
    "panel_host": "127.0.0.1",
    "panel_port": int(sys.argv[15]),
    "init_system": sys.argv[16],
    "mox_service": sys.argv[17],
    "nginx_service": sys.argv[18],
    "unbound_service": sys.argv[19],
    "php_version": sys.argv[20],
    "php_fpm_service": sys.argv[21],
    "php_fpm_sock": sys.argv[22],
    "reserved_domains": ["localhost"],
}
out.write_text(json.dumps(cfg, indent=2) + "\n")
PY
chmod 640 "${PANEL_DIR}/config.json"

INIT_OUT="$(SHIVPANEL_INIT_PASSWORD="${PANEL_PASSWORD}" "${PYTHON_BIN}" "${PANEL_DIR}/app.py" init)"

if [[ "${INIT_SYSTEM}" == "systemd" ]]; then
  cat > /etc/systemd/system/shivpanel.service <<EOF
[Unit]
Description=${PANEL_NAME} lightweight hosting, mail & SQLite panel
After=network-online.target ${MOX_SERVICE}.service ${NGINX_SERVICE}.service ${PHP_SERVICE}.service

[Service]
Type=simple
WorkingDirectory=${PANEL_DIR}
ExecStart=${PYTHON_BIN} ${PANEL_DIR}/app.py
Restart=always
RestartSec=3s
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable shivpanel.service
  systemctl restart shivpanel.service
else
  cat > /etc/init.d/shivpanel <<EOF
#!/sbin/openrc-run
name="shivpanel"
description="${PANEL_NAME} lightweight hosting, mail & SQLite panel"
directory="${PANEL_DIR}"
command="${PYTHON_BIN}"
command_args="${PANEL_DIR}/app.py"
command_background=true
pidfile="/run/shivpanel.pid"
output_log="/var/log/shivpanel.log"
error_log="/var/log/shivpanel.log"
export PYTHONUNBUFFERED=1

depend() {
    need net
    after ${MOX_SERVICE} ${NGINX_SERVICE} ${PHP_SERVICE}
}
EOF
  chmod 755 /etc/init.d/shivpanel
  svc_enable_now shivpanel
fi

# ---------- Save summary ----------
SUMMARY="${PANEL_DIR}/install-summary.txt"
{
  echo "=========================================="
  echo " ${PANEL_NAME} Installation Summary"
  echo "=========================================="
  echo "OS:              ${OS_PRETTY} (${DISTRO_FAMILY}, ${INIT_SYSTEM})"
  echo "Panel URL:       https://${PANEL_DOMAIN}/panel/"
  echo "Mox Admin URL:   https://${MAIL_HOST}/admin/"
  echo "Webmail URL:     https://${MAIL_HOST}/webmail/"
  echo "Server IP:       ${SERVER_IP}"
  echo "Web user:        ${WEB_USER}:${WEB_GROUP}"
  echo "PHP Version:     ${PHP_VER} (${PHP_SERVICE}, ondemand)"
  echo "Nginx internal:  127.0.0.1:${NGINX_PORT} (${NGINX_AVAIL_DIR})"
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
svc_status_text "${MOX_SERVICE}"
svc_status_text "${NGINX_SERVICE}"
svc_status_text "${PHP_SERVICE}"
svc_status_text shivpanel
echo ""
cat "${SUMMARY}"
