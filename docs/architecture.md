# Architecture

ShivPanel is designed to stay small and predictable on low-RAM VPS servers by avoiding Apache, external database servers, and heavy web stacks.

## Request & Mail Flow

```mermaid
flowchart LR
    Client["Browser / Mail Client"] -->|"25, 465, 993 (SMTP/IMAPS)"| Mox["Mox Mail Server"]
    Client -->|"80, 443 (HTTP/HTTPS + ACME)"| Mox

    Mox -->|"panel_domain /panel/*"| Panel["ShivPanel (127.0.0.1:8090)"]
    Mox -->|"website domains/*"| Nginx["nginx-light (127.0.0.1:8088)"]

    Panel -->|"CLI (shell=False)"| Mox
    Panel -->|"writes vhost + reload"| Nginx
    Panel -->|"read/write"| PanelDB[("panel.db (SQLite)")]
    Panel -->|"manage"| SiteDBs[("/srv/databases/*.db")]

    Nginx -->|"static files"| WebRoot[("/var/www/<domain>/public")]
    Nginx -->|"*.php (FastCGI socket)"| PHP["PHP-FPM (pm = ondemand)"]
    Nginx -->|"proxy_pass"| Upstream["Local App / Container"]
    PHP -->|"WAL mode"| SiteDBs
```

## Port Map

| Port | Bind | Service | Purpose |
| --- | --- | --- | --- |
| `25` | public | Mox | Inbound/outbound SMTP |
| `80` | public | Mox | HTTP redirects & Let's Encrypt ACME HTTP-01 |
| `443` | public | Mox | HTTPS termination & ACME TLS-ALPN-01 |
| `465` | public | Mox | Authenticated SMTPS submission |
| `993` | public | Mox | IMAPS mail access |
| `8088` | `127.0.0.1` | Nginx | Internal static/PHP/reverse-proxy listener |
| `8090` | `127.0.0.1` | ShivPanel | Internal panel web UI & REST API |
| `53` | `127.0.0.1` | Unbound *(optional)* | Local DNSSEC-verifying resolver |

Both internal ports are configurable via `NGINX_PORT` and `PANEL_PORT` in `config.env`.

## Distro Compatibility Matrix

`install.sh` detects the package manager, init system (`systemd` / `OpenRC`), web user, Nginx layout, and PHP-FPM paths automatically, then writes them into `/opt/shivpanel/config.json` so `panel/app.py` stays completely distro-agnostic.

| Family | Package Manager | Init System | Default Web User | Nginx Vhost Dir | PHP-FPM Pool / Socket |
| --- | --- | --- | --- | --- | --- |
| Debian / Ubuntu | `apt-get` | `systemd` | `www-data:www-data` | `sites-available` + `sites-enabled` | `/etc/php/<ver>/fpm/pool.d/www.conf` · `/run/php/php<ver>-fpm.sock` |
| RHEL / Fedora / Rocky / Alma / Amazon | `dnf` / `yum` | `systemd` | `nginx:nginx` | `/etc/nginx/conf.d` | `/etc/php-fpm.d/www.conf` · `/run/php-fpm/www.sock` |
| Arch / Manjaro / EndeavourOS | `pacman` | `systemd` | `http:http` | `/etc/nginx/conf.d` | `/etc/php/php-fpm.d/www.conf` · `/run/php-fpm/php-fpm.sock` |
| openSUSE | `zypper` | `systemd` | `nginx` (fallback `wwwrun`) | `/etc/nginx/conf.d` | `/etc/php8/fpm/php-fpm.d/www.conf` · `/run/php-fpm/www.sock` |
| Alpine Linux | `apk` | `OpenRC` | `nginx:nginx` | `/etc/nginx/conf.d` | `/etc/php8x/php-fpm.d/www.conf` · `/run/php-fpm/php8x-fpm.sock` |
| Alpine Linux (Docker Lite) | `apk` (build time) | `docker` (supervisor) | `nginx:nginx` | `/etc/nginx/conf.d` | `/etc/php83/php-fpm.d/www.conf` · `/run/php-fpm/php83-fpm.sock` |

Nginx PHP vhosts use portable inline FastCGI directives (`fastcgi_split_path_info`, `fastcgi_params`, `SCRIPT_FILENAME`) rather than Debian's `snippets/fastcgi-php.conf`.

When running in Docker (`init_system: "docker"`), `docker/entrypoint.sh` acts as a minimal POSIX/Bash supervisor managing `php-fpm`, `nginx`, `mox serve`, and `panel/app.py` (plus optional `unbound`). `panel/app.py` inspects `/proc` for service health, calls `nginx -s reload` for vhost changes, and signals `SIGTERM` to `mox` so the supervisor restarts it cleanly.

## Filesystem Layout

| Path | Permissions | Description |
| --- | --- | --- |
| `/opt/shivpanel/app.py` | `0755` | Entrypoint server, static asset handler, and route dispatcher |
| `/opt/shivpanel/core/` | `0644` | Backend modules (`config`, `system`, `mail`, `webmail`, `websites`, `file_manager`, `databases`, `cron`) |
| `/opt/shivpanel/routes/` | `0644` | REST API route handlers (`auth`, `mail`, `webmail`, `websites`, `file_manager`, `databases`, `cron`) |
| `/opt/shivpanel/index.html` | `0644` | Web UI shell (includes `views/*.html` server-side) |
| `/opt/shivpanel/views/` | `0644` | Declarative Alpine.js HTML templates per tab |
| `/opt/shivpanel/static/` | `0644` | CSS, Alpine.js view components, and vendored `vendor/alpine.min.js` |
| `/opt/shivpanel/config.json` | `0640` | Generated runtime config |
| `/opt/shivpanel/data/panel.db` | `0600` | Auth hashes, session secret, API key hash, sites table |
| `/opt/shivpanel/install-summary.txt` | `0600` | Initial credentials & DNS checklist |
| `/home/mox/mox` | `0755` (`mox:mox`) | Mox binary |
| `/home/mox/config/domains.conf` | `0640` (`mox:root`) | Mail domains & managed `WebHandlers` blocks |
| `/home/mox/config/webadmin.css` | `0640` (`mox:root`) | Custom Mox admin theme |
| `/home/mox/config/webmail.css` | `0640` (`mox:root`) | Custom Mox webmail theme |
| `/etc/nginx/sites-available/sp-*.conf` *(Debian/Ubuntu)* or `/etc/nginx/conf.d/sp-*.conf` | — | Managed per-site Nginx vhosts |
| `/var/www/<domain>/public/` | `<web_user>:<web_group>` | Static / PHP document root |
| `/srv/databases/<name>.db` | `0664` (`<web_user>:<web_group>`, dir `2775`) | SQLite 3 databases (WAL mode) |

## How Config Syncing Works

### Mox `WebHandlers`
`install.sh` manages a marked block inside `/home/mox/config/domains.conf`:

- `# >>> SHIVPANEL_CORE_START` … `# <<< SHIVPANEL_CORE_END` — routes only `/panel` → `302 /panel/` and `/panel/` → ShivPanel (`127.0.0.1:<panel_port>`) on `panel_domain`. Public `/admin/` and `/webmail/` routes are not exposed since Mail Admin and Webmail are built into ShivPanel.

When you add, toggle, or remove a website in ShivPanel, `panel/app.py` manages a second marked block:

- `# >>> SHIVPANEL_SITES_START` … `# <<< SHIVPANEL_SITES_END` — inserted at the **end** of `WebHandlers:` (before the next top-level key or EOF), forwarding each active website domain to `http://127.0.0.1:<nginx_port>`. Because Mox matches `WebHandlers` top-to-bottom, the core `/panel/` route always matches before any website's `^/` rule, enabling single-domain setups.

Before applying changes, ShivPanel backs up `domains.conf`, runs `nginx -t` and `mox config test`, rolls back if validation fails, and triggers a delayed `systemctl restart mox.service` so the current HTTP response completes cleanly.

## Low-RAM Tuning Choices

- **Nginx**: `nginx-light` package (minimal compiled modules), no public TLS duplication.
- **PHP-FPM**: `pm = ondemand`, `pm.max_children = 10`, `pm.process_idle_timeout = 10s` (tuned by `install.sh`).
- **SQLite 3**: WAL journal mode for concurrent reads/writes without a resident DB daemon.
- **ShivPanel**: Python 3 stdlib only (`ThreadingHTTPServer`), no Gunicorn/uWSGI/Node/Redis/Celery.
