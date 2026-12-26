# ShivPanel

A small hosting and mail panel for cheap, low-RAM Linux VPS boxes (256 MB to 1 GB).

It skips Apache and MariaDB completely. Mail and TLS run on [Mox](https://www.xmox.nl/), sites go through an internal `nginx-light` listener with `php-fpm` on demand, databases are SQLite in WAL mode, and the panel itself is one Python 3 stdlib script plus a single `index.html`.

On my VPS the panel sits around 13-14 MB of RAM. Running the whole stack inside Alpine Docker (Mox, Nginx, PHP 8.3 FPM, `crond`, and the panel) comes out to roughly 55-72 MB of RAM and ~40 MB on disk before you add your own sites or mail.

Docs: https://goigarg.github.io/shivpanel/
License: [GPLv3](LICENSE)

## Screenshots

| Overview | Mail |
| --- | --- |
| ![Overview](docs/screenshots/overview.png) | ![Mail](docs/screenshots/mail.png) |
| Webmail | Websites |
| ![Webmail](docs/screenshots/webmail.png) | ![Websites](docs/screenshots/websites.png) |
| File Manager | SQLite |
| ![File Manager](docs/screenshots/file-manager.png) | ![SQLite](docs/screenshots/sqlite.png) |
| Cron | |
| ![Cron](docs/screenshots/cron.png) | |

*(Captured from `panel/index.html` with dummy `example.com` data.)*

## What it sets up

- **Mox** on public ports `25`, `80`, `443`, `465`, `993` for SMTP/IMAP, DKIM/DMARC/MTA-STS/TLSRPT, and Let's Encrypt certs.
- **Nginx (`nginx-light`)** on `127.0.0.1:8088` so it doesn't fight Mox for ports 80/443.
- **PHP-FPM** (whatever version your distro ships), set to `pm = ondemand` with a 10s idle timeout. Extensions: `sqlite3`, `curl`, `mbstring`, `xml`, `zip`, `gd`, `intl`.
- **SQLite 3** databases stored under `/srv/databases/` in WAL mode.
- **ShivPanel** on `127.0.0.1:8090`, exposed only at `/panel/` through Mox.
- **Unbound** (optional, on by default on bare installs, off by default in Docker) for DNSSEC lookups.

The panel covers:
- System stats (RAM, disk, load, uptime, service status). In Docker it reads cgroup memory and walks the data dirs so it doesn't show the host VM numbers.
- Mail admin inside the panel (domains, accounts, catch-alls, aliases/lists, outbound queue, suppressions, spam retrain, DNS check and zone parser that merges split DKIM lines). Public `/admin/` and `/webmail/` routes aren't exposed.
- Built-in webmail using `mox admin imapserve` over stdin/stdout (no mailbox passwords stored on disk). Sending uses SMTPS or Mox's local WebAPI with the password kept in the browser tab memory only. HTML mail opens in a sandboxed iframe.
- Websites (PHP, static HTML, reverse proxy), with a per-site DNS check and Let's Encrypt cert status modal.
- File manager (breadcrumbs, drag-and-drop uploads up to 10 MB, rename/copy/chmod, image preview, zip/unzip with path traversal checks, code editor with Tab and Ctrl/Cmd+S).
- SQLite editor (table builder, browse/search/sort, row edit/delete via `rowid`, structure view, SQL box, `.sql` import/export).
- Cron jobs synced to root's crontab inside a marker block, plus a Run Now button.
- REST API using bearer tokens (`sp_...`).

Single-domain setups work fine: `/panel/` never redirects `/`, so you can host a normal site at `https://yourdomain.com/` and still open `https://yourdomain.com/panel/`.

## Supported OS

Works on `amd64` and `arm64`, with `systemd` or `OpenRC`:
- Debian / Ubuntu (`apt-get`)
- RHEL / Rocky / Alma / Fedora / CentOS Stream / Amazon Linux (`dnf` / `yum`)
- Arch / Manjaro / EndeavourOS (`pacman`)
- openSUSE (`zypper`)
- Alpine Linux (`apk`, OpenRC)
- Alpine Docker (multi-arch image on GHCR)

On non-Debian distros `install.sh` backs up `/etc/nginx/nginx.conf` to `nginx.conf.pre-shivpanel` and swaps in a localhost-only config so default `listen 80` blocks don't clash with Mox. If SELinux is enforcing, it enables `httpd_can_network_connect` and labels web/DB dirs when `semanage` is available.

## Install

### VPS install

```bash
git clone https://github.com/goigarg/shivpanel.git
cd shivpanel
sudo bash install.sh
```

Unattended with flags:

```bash
sudo bash install.sh \
  --mail-domain example.com \
  --mail-host mail.example.com \
  --panel-domain srv1.example.com \
  --admin-email admin@example.com \
  --non-interactive
```

Or copy `config.example.env` to `config.env`, fill it in, and run `sudo bash install.sh`. Re-running `install.sh` keeps existing Mox configs, sites, databases, and passwords.

### Alpine Docker

```bash
git clone https://github.com/goigarg/shivpanel.git
cd shivpanel
bash install.sh --docker
```

Or pull the image directly:

```bash
docker pull ghcr.io/goigarg/shivpanel:latest
docker compose --env-file config.env up -d
```

First-run credentials and summary end up at `/opt/shivpanel/install-summary.txt` (`chmod 600`). In Docker, grab it with:

```bash
docker exec shivpanel cat /opt/shivpanel/install-summary.txt
```

If you want Unbound inside the container too, build with `INSTALL_UNBOUND=yes`.

### Flags and `config.env`

| Flag | `config.env` | Default | Notes |
| --- | --- | --- | --- |
| `--docker` | - | off | Build and run via Docker Compose |
| `--mail-domain` | `MAIL_DOMAIN` | prompt | Primary mail domain |
| `--mail-host` | `MAIL_HOST` | `mail.<domain>` | Mail server hostname |
| `--panel-domain` | `PANEL_DOMAIN` | `srv1.<domain>` | Hostname for `/panel/` |
| `--admin-email` | `ADMIN_EMAIL` | `admin@<domain>` | Initial Mox mailbox |
| `--panel-password` | `PANEL_PASSWORD` | random | Admin login password |
| `--server-ip` | `SERVER_IP` | auto | Public IPv4 |
| `--no-unbound` | `INSTALL_UNBOUND` | `yes` | Skip Unbound on bare installs |
| `--skip-dial` | `SKIP_MOX_DIAL` | `no` | Pass `-skipdial` to `mox quickstart` if port 25 is blocked |
| `--non-interactive` | - | off | Exit instead of prompting |

You can also override `PANEL_NAME`, `NGINX_PORT` (`8088`), `PANEL_PORT` (`8090`), `MOX_DIR` (`/home/mox`), `DB_DIR` (`/srv/databases`), `WEB_ROOT` (`/var/www`), `PANEL_DIR` (`/opt/shivpanel`), and `DISK_LIMIT_MB` (Docker only).

## DNS

Point these A records to your server IP (in Cloudflare, leave `mail` as DNS-only, not proxied):
- `mail.example.com` -> server IP
- `srv1.example.com` -> server IP
- Reverse DNS (PTR) in your VPS panel -> `mail.example.com`

MX, SPF, DKIM, DMARC, MTA-STS, and TLSRPT records show up under **Mail -> DNS** inside the panel, or via `/home/mox/mox config dnsrecords example.com`. More detail in [docs/dns-setup.md](docs/dns-setup.md).

## Repo layout

```text
install.sh              # multi-distro installer (also --docker)
config.example.env      # sample env config
Dockerfile              # Alpine 3.21 + r.xmox.nl/mox:latest
docker-compose.yml      # persistent volumes + ports
docker/entrypoint.sh    # container setup + simple process loop
panel/app.py            # backend + REST API (stdlib only)
panel/index.html        # single-file UI
themes/                 # optional Mox CSS themes
docs/                   # architecture, API, DNS guide, GitHub Pages site, screenshots
tests/test_panel.py     # unittest suite
```

## Notes / tradeoffs

- SQLite is great for small PHP sites and side projects. It's not meant for heavy concurrent writes.
- `install.sh` grabs the Mox binary from `beta.gobuilds.org` unless `/home/mox/mox` is already there (you can drop in your own build first). The Docker image copies `/bin/mox` from `r.xmox.nl/mox:latest`.
- Checks:

```bash
bash -n install.sh docker/entrypoint.sh
python3 -m py_compile panel/app.py tests/test_panel.py
python3 -m unittest discover -s tests -v
```

More docs:
- [Architecture & port map](docs/architecture.md)
- [REST API](docs/api.md)
- [DNS setup](docs/dns-setup.md)
- [Security notes](SECURITY.md)
- [Contributing](CONTRIBUTING.md)
- [Changelog](CHANGELOG.md)

## Auto-deploy (optional)

`.github/workflows/deploy.yml` pushes `panel/app.py` and `panel/index.html` to an existing native install over SSH on commits to `panel/**`. Nothing is hardcoded in the repo. Add these under GitHub Actions secrets:

- `VPS_HOST`, `VPS_USER`
- `VPS_SSH_KEY` (recommended) or `VPS_PASSWORD` (uses `sshpass -e`)
- Optional: `VPS_PORT` (`22`), `VPS_KNOWN_HOSTS`, `PANEL_DIR` (`/opt/shivpanel`), `PANEL_PORT` (`8090`)

If the secrets aren't set, the job just skips.

## License

GPLv3. See [LICENSE](LICENSE).
