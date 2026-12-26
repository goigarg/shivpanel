# ShivPanel Lite — Alpine Linux Container
# Stack: Mox Mail + Nginx + PHP-FPM (ondemand) + SQLite + ShivPanel (Python 3 stdlib)
FROM alpine:3.21

ARG TARGETARCH
ARG ALPINE_PHP=php83
ARG INSTALL_UNBOUND=no

ENV PANEL_NAME=ShivPanel \
    NGINX_PORT=8088 \
    PANEL_PORT=8090 \
    MOX_DIR=/home/mox \
    DB_DIR=/srv/databases \
    WEB_ROOT=/var/www \
    PANEL_DIR=/opt/shivpanel \
    INSTALL_UNBOUND=${INSTALL_UNBOUND} \
    SKIP_MOX_DIAL=no \
    PYTHONUNBUFFERED=1

RUN set -eux; \
    apk add --no-cache \
      nginx \
      "${ALPINE_PHP}" "${ALPINE_PHP}-fpm" "${ALPINE_PHP}-sqlite3" "${ALPINE_PHP}-pdo_sqlite" \
      "${ALPINE_PHP}-curl" "${ALPINE_PHP}-mbstring" "${ALPINE_PHP}-xml" "${ALPINE_PHP}-dom" \
      "${ALPINE_PHP}-zip" "${ALPINE_PHP}-gd" "${ALPINE_PHP}-intl" "${ALPINE_PHP}-session" "${ALPINE_PHP}-ctype" \
      sqlite python3 curl openssl bind-tools ca-certificates gcompat shadow bash; \
    if [ "${INSTALL_UNBOUND}" = "yes" ]; then \
      apk add --no-cache unbound; \
    fi; \
    # Symlink unversioned php / php-fpm convenience binaries if absent
    if [ ! -e /usr/bin/php ]; then ln -s "/usr/bin/${ALPINE_PHP}" /usr/bin/php; fi; \
    PHP_SHORT="${ALPINE_PHP#php}"; \
    PHP_BIN="$(command -v "php-fpm${PHP_SHORT}")"; \
    ln -sf "${PHP_BIN}" /usr/local/bin/php-fpm-shivpanel; \
    # Determine architecture for Mox binary download
    ARCH="${TARGETARCH:-}"; \
    if [ -z "${ARCH}" ]; then \
      case "$(uname -m)" in \
        x86_64|amd64) ARCH="amd64" ;; \
        aarch64|arm64) ARCH="arm64" ;; \
        *) echo "Unsupported architecture: $(uname -m)" >&2; exit 1 ;; \
      esac; \
    fi; \
    adduser -D -h /home/mox mox; \
    mkdir -p /home/mox/config /home/mox/data /opt/shivpanel/data /opt/shivpanel/themes /srv/databases /var/www /etc/nginx/conf.d /run/php-fpm /var/log/nginx; \
    curl -fSL "https://beta.gobuilds.org/github.com/mjl-/mox@latest/linux-${ARCH}-latest/dl" -o /home/mox/mox; \
    chmod 755 /home/mox/mox; \
    chown mox:mox /home/mox/mox; \
    # Verify Mox executes on Alpine (with gcompat)
    /home/mox/mox version; \
    # Ensure SQLite & web directories are owned by nginx
    chown -R nginx:nginx /srv/databases /var/www; \
    chmod 2775 /srv/databases; \
    # Tune PHP-FPM to pm = ondemand for low idle RAM
    POOL="/etc/${ALPINE_PHP}/php-fpm.d/www.conf"; \
    sed -i 's/^[[:space:]]*pm[[:space:]]*=.*/pm = ondemand/' "${POOL}"; \
    sed -i 's/^[[:space:]]*pm\.max_children[[:space:]]*=.*/pm.max_children = 10/' "${POOL}"; \
    sed -i 's/^[[:space:]]*;*[[:space:]]*pm\.process_idle_timeout[[:space:]]*=.*/pm.process_idle_timeout = 10s/' "${POOL}"; \
    sed -i 's/^[[:space:]]*user[[:space:]]*=.*/user = nginx/' "${POOL}"; \
    sed -i 's/^[[:space:]]*group[[:space:]]*=.*/group = nginx/' "${POOL}"; \
    sed -i "s|^[[:space:]]*listen[[:space:]]*=.*|listen = /run/php-fpm/php${PHP_SHORT}-fpm.sock|" "${POOL}"; \
    sed -i 's/^[[:space:]]*;*[[:space:]]*listen\.owner[[:space:]]*=.*/listen.owner = nginx/' "${POOL}"; \
    sed -i 's/^[[:space:]]*;*[[:space:]]*listen\.group[[:space:]]*=.*/listen.group = nginx/' "${POOL}"; \
    sed -i 's/^[[:space:]]*;*[[:space:]]*listen\.mode[[:space:]]*=.*/listen.mode = 0660/' "${POOL}"; \
    echo "${PHP_SHORT}" > /opt/shivpanel/.php_short

COPY panel/app.py /opt/shivpanel/app.py
COPY panel/index.html /opt/shivpanel/index.html
COPY themes/webadmin.css /opt/shivpanel/themes/webadmin.css
COPY themes/webmail.css /opt/shivpanel/themes/webmail.css
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh

RUN chmod 755 /opt/shivpanel/app.py /usr/local/bin/entrypoint.sh && \
    chmod 644 /opt/shivpanel/index.html /opt/shivpanel/themes/*.css

EXPOSE 25 80 443 465 993

VOLUME ["/home/mox/config", "/home/mox/data", "/opt/shivpanel/data", "/srv/databases", "/var/www"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD curl -fsS "http://127.0.0.1:${PANEL_PORT}/api/config" >/dev/null || exit 1

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
