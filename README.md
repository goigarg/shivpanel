# ShivPanel — Lightweight Low-RAM Linux VPS & Mox Mail Control Panel

[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](LICENSE)
[![OS](https://img.shields.io/badge/OS-Linux%20(Debian%20%7C%20RHEL%20%7C%20Arch%20%7C%20SUSE%20%7C%20Alpine)-informational.svg)](#requirements)
[![Python](https://img.shields.io/badge/Python-3%20stdlib%20only-3776AB.svg)](#what-it-installs)
[![Web%20Server](https://img.shields.io/badge/Apache-none%20%2F%20Nginx%20light-22c55e.svg)](#why-low-ram)
[![Docs](https://img.shields.io/badge/Docs-GitHub%20Pages-6366f1.svg)](https://goigarg.github.io/shivpanel/)

A **lightweight cPanel alternative** and **self-hosted Mox mail panel** built specifically for **very small, low-RAM VPS servers** (256 MB–1 GB instances).

ShivPanel pairs a **zero-Apache**, Python 3 stdlib backend/UI (`~13–25 MB RAM` on a VPS; `~55–72 MiB` total in Alpine Docker including Mox + Nginx + PHP-FPM + `crond`) with **Mox** (all-in-one mail + automatic Let's Encrypt HTTPS), **Nginx (`nginx-light`)**, **PHP-FPM (`ondemand`)**, and **SQLite 3** (`~0 MB idle RAM`).

> **Documentation site:** [goigarg.github.io/shivpanel](https://goigarg.github.io/shivpanel/) · **Features:** Built-in Mail Admin, Native Webmail, Websites + DNS/SSL, File Manager, SQLite Editor, Cron Jobs, and REST API.

---

## Screenshots

| Overview | Mail Admin |
| --- | --- |
| ![ShivPanel Overview](docs/screenshots/overview.png) | ![ShivPanel Mail Admin](docs/screenshots/mail.png) |
| **Native Webmail** | **Websites (DNS & Let's Encrypt SSL)** |
| ![ShivPanel Webmail](docs/screenshots/webmail.png) | ![ShivPanel Websites](docs/screenshots/websites.png) |
| **File Manager** | **SQLite Editor** |
| ![ShivPanel File Manager](docs/screenshots/file-manager.png) | ![ShivPanel SQLite Editor](docs/screenshots/sqlite.png) |
| **Cron Jobs** | |
| ![ShivPanel Cron Jobs](docs/screenshots/cron.png) | |

*Rendered from the actual `panel/index.html` UI (`v1.2.2`) with sample data.*

---

## Why a Low-RAM VPS Control Panel?

Traditional hosting panels (cPanel, CyberPanel, HestiaCP, CloudPanel) bundle Apache, MariaDB/MySQL, Postfix, Dovecot, SpamAssassin, ClamAV, and heavy web runtimes that sit at 1–2 GB+ idle RAM. ShivPanel keeps the footprint tiny:

- **Zero external Python dependencies** — runs directly on `/usr/bin/python3` stdlib (`ThreadingHTTPServer` + `sqlite3`).
- **Single-process mail + TLS termination** — Mox handles SMTP, IMAP, submission, webmail, admin UI, and automatic ACME/Let's Encrypt certificates on public ports `25/80/443/465/993`.
- **Internal `nginx-light`** — listens only on `127.0.0.1:8088` behind Mox, with zero port conflicts.
- **PHP-FPM `pm = ondemand`** — workers spawn only when hit and exit after `10s` idle (`pm.max_children = 10`).
- **SQLite 3 in WAL mode** — no database daemon running at idle.

## What It Installs

| Component | Role | Default Binding / Location |
| --- | --- | --- |
| **Mox Mail Server** | SMTP (`25`), SMTPS (`465`), IMAPS (`993`), HTTP/HTTPS (`80`/`443`), auto Let's Encrypt, DKIM/DMARC/MTA-STS/TLSRPT | `/home/mox` |
| **Custom Mox Themes** | Light/dark `webadmin.css` and modern Gmail/Proton-inspired `webmail.css` | `/home/mox/config/` |
| **Nginx (`nginx-light`)** | Internal static, PHP, and reverse-proxy web server | `127.0.0.1:8088` |
| **PHP-FPM** | Auto-detected OS PHP version, `pm = ondemand`, with `sqlite3`, `curl`, `mbstring`, `xml`, `zip`, `gd`, `intl` | `/run/php/php<ver>-fpm.sock` |
| **SQLite 3** | WAL-mode databases (`www-data` writable) | `/srv/databases/` |
| **ShivPanel** | Web UI + REST API for mail, websites, file editor/uploads, and SQLite | `127.0.0.1:8090` (only at `https://<panel_domain>/panel/`) |
| **Unbound** *(optional, on by default)* | Local DNSSEC-verifying resolver recommended by Mox | `127.0.0.1:53` |

## Requirements

- Fresh Linux VPS (`amd64` / `arm64`) with **systemd** or **OpenRC**:
  - **Debian / Ubuntu** family (`apt-get`): Ubuntu 22.04/24.04+, Debian 12+, etc.
  - **RHEL / Fedora** family (`dnf` / `yum`): Fedora, Rocky Linux, AlmaLinux, RHEL, CentOS Stream, Amazon Linux
  - **Arch** family (`pacman`): Arch Linux, Manjaro, EndeavourOS
  - **openSUSE** family (`zypper`): Leap, Tumbleweed
  - **Alpine Linux** (`apk`, OpenRC)
- Root access (`sudo`)
- A domain you control for mail and panel DNS records
- No conflicting service (such as `apache2` or `httpd`) bound to ports `80`/`443`

> **Note:** On non-Debian distros, `install.sh` backs up `/etc/nginx/nginx.conf` to `/etc/nginx/nginx.conf.pre-shivpanel` and writes a minimal localhost-only config so stock `listen 80;` blocks don't conflict with Mox. On SELinux-enforcing RHEL/Fedora systems, it enables `httpd_can_network_connect` and labels web/DB directories when `semanage` is installed. On Alpine, it installs `gcompat` automatically if needed by the Mox binary.

## Quick Start

### 1. Clone on your server

```bash
git clone https://github.com/goigarg/shivpanel.git
cd shivpanel
```

### 2. Run the installer

**Interactive:**

```bash
sudo bash install.sh
```

**Unattended with flags:**

```bash
sudo bash install.sh \
  --mail-domain example.com \
  --mail-host mail.example.com \
  --panel-domain srv1.example.com \
  --admin-email admin@example.com \
  --non-interactive
```

**Or via config file:**

```bash
cp config.example.env config.env
# Edit config.env with your domains and options
sudo bash install.sh
```

### Option B — Alpine Linux Docker (Lite Build)

Prefer containers? Run the entire stack in a lightweight **Alpine 3.21** image (`amd64` / `arm64`) with Unbound disabled by default to keep memory usage even lower:

```bash
git clone https://github.com/goigarg/shivpanel.git
cd shivpanel

# Interactive wrapper (prompts for domains, then builds & starts the container)
bash install.sh --docker
```

Or pull the prebuilt multi-arch image from GitHub Container Registry (`amd64` / `arm64`):

```bash
docker pull ghcr.io/goigarg/shivpanel:latest
docker compose --env-file config.env up -d
```

Or build & run Docker Compose locally:

```bash
cp config.example.env config.env
# Edit config.env with MAIL_DOMAIN, etc.
docker compose --env-file config.env up -d --build
```

- **Multi-arch official Mox binary:** copies `/bin/mox` directly from `r.xmox.nl/mox:latest` (no `gcompat` needed; measured ~55 MiB idle RAM for the full stack in Alpine Docker).
- **Credentials & summary:** `docker exec shivpanel cat /opt/shivpanel/install-summary.txt`
- **Logs:** `docker logs -f shivpanel`
- **Optional Unbound inside Docker:** `INSTALL_UNBOUND=yes docker compose --env-file config.env up -d --build`
- **Persistent volumes:** `mox_config`, `mox_data`, `panel_data`, `sqlite_dbs`, and `web_root` (upgrading the image preserves all mail, sites, credentials, and databases).
- **Single-domain safe:** Defaults `PANEL_DOMAIN` to `MAIL_DOMAIN` if unset and only mounts the panel at `/panel/` (never hijacks `/`).
- **Port 25 blocked during setup?** Set `SKIP_MOX_DIAL="yes"` in `config.env`.

---

### 3. Configure DNS

Point your DNS records to the server IP and verify them using the guide in [docs/dns-setup.md](docs/dns-setup.md):

- `A mail.example.com` → server IP (**DNS-only**, not proxied in Cloudflare)
- `A srv1.example.com` → server IP
- Reverse DNS (PTR) in your VPS provider panel → `mail.example.com`
- `MX`, `SPF`, `DKIM`, `DMARC`, `MTA-STS`, `TLSRPT` from:

```bash
/home/mox/mox config dnsrecords example.com
```

### 4. Save your credentials

First-run credentials (panel password, API key, and Mox quickstart log path) are written with `chmod 600` to:

```text
/opt/shivpanel/install-summary.txt
```

## Installer Options

All flags can also be set via `config.env` (see [config.example.env](config.example.env)):

| Flag | `config.env` Variable | Default | Description |
| --- | --- | --- | --- |
| `--docker` | — | off | Build and start the lite Alpine Linux Docker container via Docker Compose |
| `--mail-domain DOMAIN` | `MAIL_DOMAIN` | *(prompt)* | Primary mail domain (e.g. `example.com`) |
| `--mail-host HOST` | `MAIL_HOST` | `mail.<domain>` | Mail server hostname |
| `--panel-domain HOST` | `PANEL_DOMAIN` | `srv1.<domain>` | Hostname serving ShivPanel |
| `--admin-email EMAIL` | `ADMIN_EMAIL` | `admin@<domain>` | Initial Mox email account |
| `--panel-password PASS` | `PANEL_PASSWORD` | *(generated)* | Initial panel admin password |
| `--server-ip IP` | `SERVER_IP` | *(auto-detect)* | Public IPv4 address |
| `--no-unbound` | `INSTALL_UNBOUND` | `yes` | Skip installing Unbound DNSSEC resolver |
| `--skip-dial` | `SKIP_MOX_DIAL` | `no` | Pass `-skipdial` to `mox quickstart` (if outbound port 25 is blocked during setup) |
| `--non-interactive` | — | off | Fail instead of prompting if required values are missing |
| `-h`, `--help` | — | — | Show CLI help |

Additional path and port overrides in `config.env`: `PANEL_NAME`, `NGINX_PORT` (`8088`), `PANEL_PORT` (`8090`), `MOX_DIR` (`/home/mox`), `DB_DIR` (`/srv/databases`), `WEB_ROOT` (`/var/www`), and `PANEL_DIR` (`/opt/shivpanel`).

> Re-running `install.sh` is idempotent: it preserves existing Mox configs, custom themes, panel password/API key, websites, and SQLite databases.
>
> **Single-domain friendly:** ShivPanel is only mounted at `/panel/` and never hijacks or redirects `/`. If you only have one domain, you can host your normal website at `https://yourdomain.com/` alongside `https://yourdomain.com/panel/`, `https://yourdomain.com/admin/`, and `https://yourdomain.com/webmail/`.

## Repository Structure

```text
ShivPanel/
├── install.sh                 # Main idempotent multi-distro Linux installer (incl. --docker)
├── config.example.env         # Template for unattended installs (copy to config.env)
├── Dockerfile                 # Lite Alpine Linux 3.21 container image
├── docker-compose.yml         # Ready-to-run Compose stack with persistent volumes
├── .dockerignore
├── docker/
│   └── entrypoint.sh          # Container init + lightweight process supervisor
├── panel/
│   ├── app.py                 # Zero-dependency Python 3 backend + REST API
│   └── index.html             # Single-file responsive web UI (dark/light mode)
├── themes/
│   ├── webadmin.css           # Custom Mox Admin stylesheet
│   └── webmail.css            # Custom Mox Webmail stylesheet
├── docs/
│   ├── architecture.md        # Request flow, port map, and low-RAM layout
│   ├── api.md                 # Complete REST API reference
│   ├── dns-setup.md           # DNS, Cloudflare, PTR, and verification guide
│   └── screenshots/           # UI screenshots (Overview, Mail, Websites, SQLite)
├── tests/
│   └── test_panel.py          # Zero-dependency unittest suite
├── .github/
│   ├── workflows/ci.yml       # ShellCheck, Compose check, Docker build, py_compile, tests
│   ├── workflows/deploy.yml   # Optional SSH auto-deploy to native VPS install via Secrets
│   ├── workflows/docker-publish.yml # Multi-arch GHCR image publish (latest & tags)
│   ├── ISSUE_TEMPLATE/        # Bug report & feature request forms
│   └── PULL_REQUEST_TEMPLATE.md
├── CHANGELOG.md
├── CONTRIBUTING.md
├── SECURITY.md
└── LICENSE                    # GNU GPLv3
```

## Features

- **Overview** — live RAM (cgroup-aware in Docker), disk (container-dir aware in Docker), load average, uptime, and systemd/OpenRC/Docker service health.
- **Built-in Mail Admin** *(no separate Mox admin redirect)* — 5 sub-tabs covering **Domains & Accounts** (with registrar-ready DNS setup guide + merged DKIM copy buttons), **Aliases / Lists**, outbound **Queue** (retry/hold/unhold/dump/drop), **Suppressions**, and **Server** (version, config test, Bayes spam retrain, update check).
- **Native Webmail** — per-account 3-pane Webmail UI powered by Mox `admin imapserve` (PREAUTH, zero passwords stored on disk) + SMTPS/WebAPI sending: folders with unread counts, search, pagination, sandboxed HTML/text reader, attachments, star/unread/archive/junk/trash, drafts, reply, forward, and compose.
- **Websites + DNS & Let's Encrypt SSL** — create **PHP**, **static HTML**, or **reverse-proxy** sites with automatic Mox TLS + Nginx vhost syncing, per-site **DNS** modal, and **SSL** modal (live certificate details, DNS readiness check, Mox ACME info, on-demand **Check / Issue Certificate**).
- **Full-page File Manager** — breadcrumbs, drag-and-drop multi-file upload, search/filter, bulk select (zip/delete), rename/move, copy, download, inline image preview, Zip-Slip/bomb-guarded extract, octal `chmod`, and improved code editor (`Tab` indent, `Ctrl/Cmd+S`).
- **Lightweight SQLite Editor** *(phpMyAdmin-style)* — tables sidebar with visual **`+ Table`** builder, **Browse** (search, sort, paginate, insert/edit/delete rows by `rowid`, `NULL` & `BLOB` handling), **Structure** (columns, indexes, Add Column, Drop Table), **SQL** runner (`Ctrl/Cmd+Enter`), **Export `.sql`**, and **Import `.sql`**.
- **Cron Jobs** — SQLite-backed schedule/command manager synced to root's `crontab` inside a managed `SHIVPANEL_CRON` block (preserves your own entries), with presets, **Run Now** output modal, edit/toggle/delete, and `crond` supervision in Alpine Docker.
- **API & Settings** — bearer-token REST API (`sp_...` key rotation) and panel password management, plus a bottom-right version badge (`v1.2.2`).

See [docs/api.md](docs/api.md) for endpoint details and `curl` examples, and [docs/architecture.md](docs/architecture.md) for how requests flow through Mox, Nginx, and ShivPanel.

## Quick Verification & Troubleshooting

```bash
# Service status (systemd)
systemctl status mox nginx shivpanel php*-fpm
# Or on OpenRC (Alpine)
rc-status

# Logs
journalctl -u shivpanel -n 50 --no-pager
journalctl -u mox -n 50 --no-pager

# Validate configs
sudo nginx -t
cd /home/mox && ./mox config test
```

## Auto-Deploy with GitHub Actions

[`.github/workflows/deploy.yml`](.github/workflows/deploy.yml) deploys `panel/app.py` and `panel/index.html` to an existing native install (`/opt/shivpanel`) over SSH using a dedicated deploy key—preserving `config.json`, `panel.db`, Mox configs, websites, and SQLite databases. It never stores your server IP or keys in the repo.

Add these secrets under **Settings → Secrets and variables → Actions**:

| Secret | Required | Description |
| --- | --- | --- |
| `VPS_HOST` | Yes | Server IP or hostname |
| `VPS_USER` | Yes | SSH user (e.g. `root` or deploy user) |
| `VPS_SSH_KEY` | One of key/pass | Private Ed25519 key dedicated to GitHub Actions *(recommended)* |
| `VPS_PASSWORD` | One of key/pass | SSH password (used via `sshpass -e` if `VPS_SSH_KEY` is unset) |
| `VPS_PORT` | No | SSH port (default `22`) |
| `VPS_KNOWN_HOSTS` | No | Output of `ssh-keyscan -H <host>` for strict host-key verification |
| `PANEL_DIR` | No | Install directory (default `/opt/shivpanel`) |
| `PANEL_PORT` | No | Internal panel port for health check (default `8090`) |

If the required secrets are not set, pushes skip deployment cleanly. You can also trigger a deploy manually from the **Actions → Deploy → Run workflow** button.

## Local Checks (Development)

```bash
bash -n install.sh
python3 -m py_compile panel/app.py tests/test_panel.py
python3 -m unittest discover -s tests -v
```

See [CONTRIBUTING.md](CONTRIBUTING.md) before opening a pull request.

## Security

Please review [SECURITY.md](SECURITY.md) for hardening notes, how to report vulnerabilities privately, and a note about the Mox binary download source.

## License

Released under the [GNU General Public License v3.0](LICENSE) (`GPL-3.0-or-later`).
