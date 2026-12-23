# Security Policy

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities.

Instead, report vulnerabilities privately using **GitHub Security Advisories** (the repository's **Security → Report a vulnerability** button) or contact the repository maintainer directly. Please include:

- A description of the issue and its potential impact.
- Steps to reproduce or a minimal proof of concept.
- Affected OS / ShivPanel version.

## Built-in Security Controls

- **Localhost binding**: Both Nginx (`127.0.0.1:8088`) and ShivPanel (`127.0.0.1:8090`) listen only on loopback; Mox terminates public TLS on `443`.
- **Password hashing**: Admin panel passwords use PBKDF2-HMAC-SHA256 (200,000 iterations) with a random 16-byte salt.
- **Sessions & CSRF**: Browser sessions use HMAC-SHA256-signed cookies (`HttpOnly; Secure; SameSite=Strict; Path=/panel`) with a 7-day TTL. Cookie-authenticated write requests require `X-Panel-CSRF: 1`.
- **Rate limiting**: `/api/login` limits failed attempts to 10 per 5 minutes per IP with a short delay.
- **API keys**: Bearer tokens (`sp_...`) are stored as SHA-256 hashes with only a short prefix saved for display.
- **Subprocess safety**: External commands (`mox`, `nginx`, `systemctl`) are invoked with argument lists and `shell=False`.
- **File permissions**: `/opt/shivpanel/data/panel.db` and `/opt/shivpanel/install-summary.txt` are created with mode `0600`; `/opt/shivpanel/config.json` and `/home/mox/config/domains.conf` use `0640`.
- **Path traversal guards**: Website file operations resolve and enforce paths inside `/var/www/<domain>`. SQLite database names are strictly validated before constructing paths under `/srv/databases`.

## Operational Notes & Hardening Tips

- **Delete or move `/opt/shivpanel/install-summary.txt`** after saving your initial passwords and API key elsewhere.
- **Rotate credentials** if you ever expose the summary file or share logs.
- **Firewall**: Allow inbound TCP `22` (SSH), `25` (SMTP), `80` (HTTP/ACME), `443` (HTTPS/ACME), `465` (SMTPS), and `993` (IMAPS). Keep `8088` and `8090` closed (they already bind to `127.0.0.1`).
- **Mox binary download**: `install.sh` fetches the prebuilt Mox binary from `https://beta.gobuilds.org/github.com/mjl-/mox@latest/<arch>-latest/dl` when `/home/mox/mox` does not already exist. Security-sensitive deployments can pre-place a self-built or checksum-verified Mox binary at `/home/mox/mox` before running `install.sh`—the installer will preserve it.
- **SQL query endpoint**: Authenticated admins can run arbitrary SQLite queries via `/api/dbs/<name>/query`. Protect your panel password and API keys accordingly.
- **Trusted `X-Forwarded-For`**: Rate limiting reads the first IP in `X-Forwarded-For` because ShivPanel sits behind Mox on `127.0.0.1`. Do not expose port `8090` directly to untrusted networks.
