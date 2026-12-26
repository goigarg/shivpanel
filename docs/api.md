# REST API Reference

When running behind Mox, the base URL is:

```text
https://<panel_domain>/panel/api
```

Locally on the server (loopback only), `/panel` is optional:

```text
http://127.0.0.1:8090/api
```

## Authentication

Two authentication modes are supported:

1. **Bearer API key** (recommended for scripts/automation):
   ```text
   Authorization: Bearer sp_<your_key>
   ```
   Retrieve the current key prefix or rotate it in the **API & Settings** tab or via `/api/settings/api-key/rotate`.
2. **Session cookie** (used by the web UI):
   - Obtained via `POST /api/login`.
   - Cookie name: `shivpanel_sess` (`HttpOnly; Secure; SameSite=Strict; Path=/panel`, 7-day TTL).
   - **CSRF protection**: All cookie-authenticated write requests (`POST`, `PUT`, `DELETE`) must include:
     ```text
     X-Panel-CSRF: 1
     ```

Errors return JSON `{ "error": "..." }` with standard HTTP status codes (`400`, `401`, `403`, `404`, `429`, `500`).

---

## Public & Session Endpoints

| Method | Path | Auth | Description |
| --- | --- | --- | --- |
| `GET` | `/api/config` | None | Public display config (`panel_name`, `panel_domain`, `mail_host`, `server_ip`, `php_version`, `db_dir`, `nginx_port`, `web_user`, `version`) |
| `POST` | `/api/login` | None | Authenticate with `{"password": "..."}`. Rate-limited to 10 failures / 5 min per IP |
| `POST` | `/api/logout` | None | Clear the session cookie |
| `GET` | `/api/me` | None | Returns `{"authenticated": bool, "mode": "api"\|"cookie"\|""}` |
| `GET` | `/api/status` | Required | System memory, swap, disk, load averages, uptime, systemd services, and resource counts |

---

## Mail (Mox)

| Method | Path | Body / Query | Description |
| --- | --- | --- | --- |
| `GET` | `/api/mail` | — | List mail domains, accounts, addresses/catch-alls, and primary domain |
| `POST` | `/api/mail/domains` | `{"domain": "example.com", "account": "admin"}` | Add a mail domain and return generated DNS records |
| `POST` | `/api/mail/domains/{domain}/toggle` | `{"enabled": true}` | Enable or disable a mail domain |
| `GET` | `/api/mail/domains/{domain}/dns` | — | Return required DNS records and live `mox config dnscheck` output |
| `DELETE` | `/api/mail/domains/{domain}` | — | Remove a non-primary mail domain |
| `POST` | `/api/mail/accounts` | `{"account": "info", "email": "info@example.com", "password": "..."}` | Create account (min 8-char password) |
| `POST` | `/api/mail/accounts/{account}/password` | `{"password": "..."}` | Update account password (min 8 chars) |
| `DELETE` | `/api/mail/accounts/{account}` | — | Delete account (`admin` is protected) |
| `POST` | `/api/mail/addresses` | `{"address": "alias@example.com"\|"@example.com", "account": "info"}` | Add an address alias or domain catch-all |
| `DELETE` | `/api/mail/addresses` | `{"address": "alias@example.com"}` | Remove an address alias or catch-all |
| `POST` | `/api/mail/accounts/{account}/toggle` | `{"enabled": bool, "reason": "..."}` | Enable or disable a mail account |
| `GET` | `/api/mail/aliases` | — | List aliases / mailing lists and members |
| `POST` | `/api/mail/aliases` | `{"alias": "team@example.com", "addresses": [...]}` | Create an alias / mailing list |
| `DELETE` | `/api/mail/aliases` | `{"alias": "team@example.com"}` | Delete an alias / mailing list |
| `POST`/`DELETE` | `/api/mail/aliases/members` | `{"alias": "...", "address": "..."}` | Add or remove an alias member |
| `GET` | `/api/mail/queue` | — | List outbound mail queue |
| `POST` | `/api/mail/queue/action` | `{"action": "retry"\|"hold"\|"unhold"\|"drop"\|"fail", "id": ""}` | Manage queued messages |
| `GET` | `/api/mail/queue/{id}/dump` | — | Dump raw queued message metadata/content |
| `GET`/`POST`/`DELETE` | `/api/mail/suppressions` | `{"account", "address", "reason"}` | List, add, or remove suppression entries |
| `GET` | `/api/mail/server` | — | Get Mox version and config test status |
| `POST` | `/api/mail/server/action` | `{"action": "configtest"\|"retrain"\|"checkupdate"}` | Run Mox maintenance actions |

---

## Native Webmail (Mox IMAP PREAUTH)

Reads, searches, drafts, flags, moves, deletes, and attachment downloads run through `mox admin imapserve <address>` via Python stdlib `imaplib.IMAP4_stream` (no passwords stored on disk). Sending uses SMTPS (`465`) with fallback to Mox `WebAPIHTTP` using the mailbox password supplied per session (never stored).

| Method | Path | Body / Query | Description |
| --- | --- | --- | --- |
| `GET` | `/api/webmail/accounts` | — | List Mox mailbox addresses available in Webmail |
| `GET` | `/api/webmail/folders` | `?address=...` | List mailboxes with total & unread counts |
| `GET` | `/api/webmail/messages` | `?address=&folder=Inbox&limit=30&offset=0&search=` | List paginated headers (newest first) |
| `GET` | `/api/webmail/message` | `?address=&folder=&uid=` | Fetch parsed message (`text_body`, `html_body`, `attachments`) & mark `\Seen` |
| `GET` | `/api/webmail/attachment` | `?address=&folder=&uid=&idx=0` | Download an attachment |
| `POST` | `/api/webmail/flags` | `{"address", "folder", "uid", "flag", "value"}` | Toggle `\Seen`, `\Flagged`, or `\Answered` |
| `POST` | `/api/webmail/move` | `{"address", "folder", "uid", "dest"}` | Move message to another mailbox |
| `POST` | `/api/webmail/delete` | `{"address", "folder", "uid"}` | Move to Trash (or permanently delete if already in Trash) |
| `POST` | `/api/webmail/draft` | `{"address", "to", "cc", "subject", "body"}` | Append a draft to `Drafts` |
| `POST` | `/api/webmail/send` | `{"address", "password", "to", "cc", "subject", "body", ...}` | Send email and append copy to `Sent` |

---

## Websites & File Manager

Only `localhost` is reserved by default (so single-domain setups can host a website at `/` on the same domain used for `/panel/`, `/admin/`, and `/webmail/`). Any additional domains listed in `config.json`'s `reserved_domains` are also blocked.

| Method | Path | Body / Query | Description |
| --- | --- | --- | --- |
| `GET` | `/api/sites` | — | List configured websites |
| `POST` | `/api/sites` | `{"domain": "app.example.com", "type": "php"\|"static"\|"proxy", "proxy_url": "..."}` | Create or update a website and sync Nginx + Mox |
| `POST` | `/api/sites/{domain}/toggle` | `{"enabled": false}` | Enable or disable a website |
| `GET` | `/api/sites/{domain}/ssl` | — | Live Let's Encrypt certificate status, DNS readiness, and Mox ACME config |
| `POST` | `/api/sites/{domain}/ssl/check` | — | Trigger Mox on-demand ACME issuance/renewal via SNI handshake and return updated status |
| `DELETE` | `/api/sites/{domain}` | `?delete_files=0\|1` | Remove website (optionally deleting `/var/www/<domain>`) |
| `GET` | `/api/sites/{domain}/files` | `?path=public` | List directory entries inside `/var/www/<domain>` |
| `GET` | `/api/sites/{domain}/file` | `?path=public/index.php` | Read a text file (max 2 MB) |
| `PUT` | `/api/sites/{domain}/file` | `{"path": "public/index.php", "content": "..."}` | Write or overwrite a text file |
| `DELETE` | `/api/sites/{domain}/file` | `?path=public/old.php` | Delete a file or subdirectory (root and `public/` protected) |
| `POST` | `/api/sites/{domain}/mkdir` | `{"path": "public/assets"}` | Create a directory |
| `POST` | `/api/sites/{domain}/upload` | `{"path": "public/logo.png", "data_b64": "..."}` | Upload a base64-encoded file (max 10 MB) |
| `GET` | `/api/sites/{domain}/download` | `?path=public/logo.png&inline=0\|1` | Download a file (or preview inline, max 50 MB) |
| `POST` | `/api/sites/{domain}/rename` | `{"from": "public/a.php", "to": "public/b.php"}` | Rename or move a file or folder |
| `POST` | `/api/sites/{domain}/copy` | `{"from": "public/a.php", "to": "public/a-copy.php"}` | Copy a file or folder |
| `POST` | `/api/sites/{domain}/chmod` | `{"path": "public/script.sh", "mode": "755"}` | Set octal file/folder permissions |
| `POST` | `/api/sites/{domain}/unzip` | `{"path": "public/site.zip"}` | Safely extract a `.zip` archive (Zip-Slip & 50 MB guarded) |
| `POST` | `/api/sites/{domain}/zip` | `{"dir": "public", "name": "backup.zip", "paths": [...]}` | Create a `.zip` archive from selected items |
| `POST` | `/api/sites/{domain}/delete-batch` | `{"paths": [...]}` | Delete multiple selected files/folders |

---

## SQLite Databases

Database names must match `^[a-z0-9][a-z0-9_-]{0,48}$` and are stored at `<db_dir>/<name>.db` in WAL mode.

| Method | Path | Body / Query | Description |
| --- | --- | --- | --- |
| `GET` | `/api/dbs` | — | List databases with table count, size, and modified time |
| `POST` | `/api/dbs` | `{"name": "myapp"}` | Create a new WAL-mode SQLite database |
| `GET` | `/api/dbs/{name}/tables` | — | List tables, `CREATE TABLE` SQL, and row counts |
| `POST` | `/api/dbs/{name}/tables` | `{"name", "columns": [...]}` | Create a table visually |
| `GET` | `/api/dbs/{name}/table/{table}/schema` | — | Inspect columns, indexes, row count, and DDL |
| `GET` | `/api/dbs/{name}/table/{table}/rows` | `?limit=&offset=&search=&sort=&dir=` | Browse paginated, searchable, sortable rows (with `rowid`) |
| `POST` | `/api/dbs/{name}/table/{table}/rows` | `{"values": {...}}` | Insert a row (parameterized) |
| `PUT` | `/api/dbs/{name}/table/{table}/rows` | `{"rowid": 1, "values": {...}}` | Update a row by `rowid` |
| `DELETE` | `/api/dbs/{name}/table/{table}/rows` | `{"rowid": 1}` | Delete a row by `rowid` |
| `POST` | `/api/dbs/{name}/table/{table}/column` | `{"name", "type", "default", "notnull"}` | Add a column via `ALTER TABLE` |
| `DELETE` | `/api/dbs/{name}/table/{table}` | — | Drop a table |
| `POST` | `/api/dbs/{name}/query` | `{"sql": "SELECT ..."}` | Execute SQL (returns up to 500 rows; BLOBs shown as `<BLOB NB>`) |
| `GET` | `/api/dbs/{name}/export` | — | Export full SQL dump (`.sql` via `iterdump()`) |
| `POST` | `/api/dbs/{name}/import` | `{"sql": "..."}` | Run an uploaded `.sql` script (max 5 MB) |
| `GET` | `/api/dbs/{name}/download` | — | Download the `.db` file as an attachment |
| `DELETE` | `/api/dbs/{name}` | — | Delete `.db`, `-wal`, and `-shm` files |

---

## Cron Jobs

Cron jobs are stored in `panel.db` and synced to root's `crontab` inside a managed `# >>> SHIVPANEL_CRON_START` … `# <<< SHIVPANEL_CRON_END` block (preserving existing user entries).

| Method | Path | Body | Description |
| --- | --- | --- | --- |
| `GET` | `/api/cron` | — | List cron jobs, `crontab_available`, and `cron_service` status |
| `POST` | `/api/cron` | `{"name", "schedule", "command", "enabled"}` | Create a cron job and sync crontab |
| `PUT` | `/api/cron/{id}` | `{"name", "schedule", "command", "enabled"}` | Update a cron job and sync crontab |
| `POST` | `/api/cron/{id}/toggle` | `{"enabled": bool}` | Enable or pause a cron job |
| `POST` | `/api/cron/{id}/run` | — | Execute immediately (60s timeout) and return exit code, duration, and output |
| `DELETE` | `/api/cron/{id}` | — | Delete a cron job and sync crontab |

---

## Settings

| Method | Path | Body | Description |
| --- | --- | --- | --- |
| `GET` | `/api/settings/api-key` | — | Get current API key prefix |
| `POST` | `/api/settings/api-key/rotate` | — | Generate and reveal a new `sp_...` API key (invalidates the old key immediately) |
| `POST` | `/api/settings/password` | `{"current": "...", "new_password": "..."}` | Change panel password (min 8 chars) and rotate session secret |

---

## Example `curl` Calls

```bash
export PANEL_URL="https://srv1.example.com/panel/api"
export API_KEY="sp_your_api_key_here"

# Check status
curl -H "Authorization: Bearer $API_KEY" "$PANEL_URL/status"

# Create a PHP website
curl -X POST \
  -H "Authorization: Bearer $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"domain":"site.example.com","type":"php"}' \
  "$PANEL_URL/sites"

# Add a catch-all email address
curl -X POST \
  -H "Authorization: Bearer $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"address":"@example.com","account":"admin"}' \
  "$PANEL_URL/mail/addresses"

# Create a SQLite database
curl -X POST \
  -H "Authorization: Bearer $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"name":"myapp"}' \
  "$PANEL_URL/dbs"
```
