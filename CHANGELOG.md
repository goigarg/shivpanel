# Changelog

All notable changes to ShivPanel are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.2.4] - 2026-12-28

### Changed
- **Modular panel structure**: split monolithic `panel/app.py` (~3,700 lines) and `panel/index.html` (~2,150 lines) into focused modules under `panel/core/`, `panel/routes/`, `panel/views/`, and `panel/static/` (separate files for config, system, mail, webmail, websites, file manager, databases, and cron). Vendored **Alpine.js 3.14.9** locally (`panel/static/vendor/alpine.min.js`, ~15 KB gzipped, zero npm/build step/CDN) and migrated all 8 tabs from `innerHTML` string templates to declarative Alpine.js views. Updated `Dockerfile`, `install.sh`, `.github/workflows/deploy.yml`, `.github/workflows/ci.yml`, and `docs/architecture.md`.

### Added
- **Streaming File Manager uploads & one-step Upload & Unzip**: `POST /api/sites/{domain}/upload` now accepts raw binary streams (`application/octet-stream`, 64 KB chunks to temp file) up to **50 MB** with a live progress bar (keeping backward-compatible JSON base64 uploads), plus a dedicated **Upload & Unzip** toolbar button and **Unzip** modal supporting destination folder selection (`Current folder` or new subfolder) and optional `.zip` deletion after extraction. Raised `safe_unzip()` safety limit to **150 MB** uncompressed and added `BadZipFile`/null-byte checks.
- **Security hardening & audit logs**: added `core/security.py`, `routes/logs.py`, and the **Logs** tab (`views/logs.html`, `static/logs.js`) backed by SQLite (keeps latest 1,000 events, echoes to `stderr`). Switched login throttling to persistent SQLite-backed per-IP (**5 fails / 15 min lockout** with `Retry-After` and exponential backoff) plus global brute-force cap; fixed `X-Forwarded-For` spoofing (only trusted from loopback peers, rightmost non-loopback IP); added `Content-Security-Policy`, `Referrer-Policy`, `Permissions-Policy`, `COOP`, and `CORP` headers; added `Origin` / `Sec-Fetch-Site` checks on cookie writes; sanitized `Content-Disposition` headers; restricted unauthenticated `/api/config` to `panel_name` + `version`; raised panel password change minimum to 10 characters; masked raw 500 exception messages; hid Python version in `Server:` header; and wrapped cookie parsing against malformed headers.

### Fixed
- **Webmail hang / stuck `imapserve` processes**: replaced `imaplib.IMAP4_stream` + `mox admin imapserve` with a direct Unix-socket `_MoxCtlIMAP4` client talking to `/home/mox/data/ctl`. Reads `ok\n` one byte at a time so coalesced `* PREAUTH ...` greetings are never discarded (eliminating the ~20-30% hang rate and per-request subprocess overhead). Adds a 30s socket timeout and an `AF_UNIX` regression test reproducing the coalesced packet.
- **Stop saving rejected spam copies**: `install.sh` and `docker/entrypoint.sh` now strip `RejectsMailbox:` (and set `KeepRejects: false`) in `domains.conf` so Mox drops rejected SMTP/DMARC/SPF attempts without filling small VPS disks.
- **Newest-first webmail sorting**: `webmail_list_messages()` now filters and sorts IMAP UIDs numerically descending and requests `INTERNALDATE` to order messages by true arrival time (falling back to the `Date` header).

## [1.2.2] - 2026-12-26

### Added
- **Cron Jobs manager** (`panel/app.py`, `panel/index.html`, `docker/entrypoint.sh`): SQLite-backed schedule/command manager synced to root's `crontab` inside a managed `SHIVPANEL_CRON` block, with presets, **Run Now** output modal, edit/toggle/delete, `crond` supervision in Alpine Docker, and `/api/cron` REST endpoints.
- **Let's Encrypt SSL management for websites**: per-website SSL status pill + modal showing certificate issuer, SANs, expiry/days left, DNS readiness check (`A`/`AAAA` vs server IP), Mox ACME config, and on-demand **Check / Issue Certificate** (`GET /api/sites/{domain}/ssl`, `POST /api/sites/{domain}/ssl/check`).
- **Full-page File Manager** inside **Websites**: breadcrumbs, drag-and-drop multi-file upload, search/filter, bulk select (zip/delete), rename, copy, download, inline image preview, Zip-Slip/bomb-guarded extract, octal `chmod`, and improved code editor (Tab indent, Ctrl/Cmd+S, line/byte counter).
- **Lightweight SQLite Editor** (phpMyAdmin-style) inside **SQLite DBs**: tables sidebar with visual `+ Table` builder, Browse (search, sort, paginate, insert/edit/delete rows by `rowid`, `NULL` & `BLOB` handling), Structure (columns, indexes, Add Column, Drop Table), SQL runner (`Ctrl/Cmd+Enter`), Export `.sql`, and Import `.sql`.
- **Native Webmail tab** powered by Mox `admin imapserve` (`imaplib.IMAP4_stream` PREAUTH, zero passwords on disk) + SMTPS/WebAPI sending: mailbox switcher, folders with unread counts, search, pagination, sandboxed HTML/text reader, attachments download, star/unread/archive/junk/trash, drafts, reply/forward, and compose.
- Bottom-right version badge (`v1.2.2`) exposed via `/api/config` and the HTTP `Server` header.

### Fixed
- Removed public `/admin/` and `/webmail/` Mox `WebHandlers` routes from `install.sh` and `docker/entrypoint.sh` (Mail Admin and Webmail are now built into ShivPanel at `/panel/`; Mox's loopback-only `internal:` listener remains enabled for `WebAPIHTTP` sending fallback).
- Docker container memory reporting now reads cgroup v2/v1 instead of the host VM's `/proc/meminfo` (accurate ~55 MiB idle RAM inside containers).
- Auto-detect `mail_host` from Mox's `domains.conf`/`mox.conf` when `config.json` omits it or says `localhost`, and use `moxUrl()` so **Mox Admin** and **Webmail** links never fall back to broken `https://localhost/...`.
- Auto-detect public `server_ip` from Mox's `WebserverHTTPS` listener or cached `https://api.ipify.org` lookup instead of `127.0.0.1` for DNS checks and the Websites tab hint.
- Fixed Alpine `nginx` `/proc` status detection (`nginx: master process nginx`) and switched `Dockerfile` to copy static `/bin/mox` from `r.xmox.nl/mox:latest` (replacing hanging `beta.gobuilds.org`).

## [Unreleased]

### Added
- Multi-distro Linux support in `install.sh` for Debian/Ubuntu (`apt-get`), RHEL/Fedora/Rocky/Alma/CentOS/Amazon Linux (`dnf`/`yum`), Arch/Manjaro (`pacman`), openSUSE (`zypper`), and Alpine Linux (`apk`).
- `OpenRC` init system support alongside `systemd` in both `install.sh` and `panel/app.py`.
- Distro-agnostic runtime settings in `config.json` (`web_user`, `web_group`, `nginx_avail_dir`, `nginx_enabled_dir`, `init_system`, `mox_service`, `nginx_service`, `unbound_service`) with backward-compatible Debian/Ubuntu defaults.
- Portable inline Nginx FastCGI directives (replaces Debian-only `snippets/fastcgi-php.conf`) and automatic `conf.d` vhost handling.
- SELinux configuration (`httpd_can_network_connect` and file context labeling when `semanage` is available) for enforcing RHEL/Fedora systems.
- Unit tests for `sites-available`/`sites-enabled` vs `conf.d` vhost syncing, portable FastCGI rendering, and `systemd`/`OpenRC` service helpers.
- Alpine Linux Docker lite build (`Dockerfile`, `docker-compose.yml`, `.dockerignore`, `docker/entrypoint.sh`, and `install.sh --docker`) with `init_system: "docker"` process monitoring/reloading in `panel/app.py`.
- GitHub UI screenshots under `docs/screenshots/` (`overview.png`, `mail.png`, `websites.png`, `sqlite.png`) embedded in `README.md`.
- CI validation for `docker/entrypoint.sh`, `docker-compose.yml`, and Alpine Docker image builds.

### Changed
- **Single-domain support**: removed the `^/$` → `/panel/` redirect from `install.sh`, stopped auto-reserving `panel_domain` and `mail_host` in `panel/app.py` and `config.json` (only `localhost` is reserved by default), updated `Panel URL` summary to `https://<panel_domain>/panel/`, and updated `sync_nginx_and_mox()` to insert `SHIVPANEL_SITES_START`…`SHIVPANEL_SITES_END` at the end of `WebHandlers:` so core `/panel/`, `/admin/`, and `/webmail/` handlers always match first.

## [1.1.0] - 2026-12-23

### Added
- Idempotent all-in-one Ubuntu/Debian installer (`install.sh`) for Mox, `nginx-light`, on-demand PHP-FPM, SQLite 3, optional Unbound DNSSEC resolver, and ShivPanel.
- Unattended installation support via CLI flags and `config.env` (`config.example.env`).
- Portable zero-dependency Python 3 stdlib backend and REST API (`panel/app.py`) configured via `/opt/shivpanel/config.json`.
- Single-file responsive web UI (`panel/index.html`) covering system overview, Mox mail management, websites + file editor/uploads, SQLite query/backup tools, and API/password settings.
- Custom light/dark Mox themes (`themes/webadmin.css`, `themes/webmail.css`).
- Repository documentation (`docs/architecture.md`, `docs/api.md`, `docs/dns-setup.md`), contributing/security guides, GNU GPLv3 license, GitHub Actions CI, issue/PR templates, and `unittest` suite (`tests/test_panel.py`).
