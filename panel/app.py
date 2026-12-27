#!/usr/bin/env python3
"""ShivPanel — Lightweight Hosting, Mail (Mox), Website (Nginx+PHP-FPM) & SQLite Panel.
Zero external dependencies (Python 3 stdlib only). Configured via /opt/shivpanel/config.json.

Module layout:
    core/     — config, system, mail, webmail, websites, file_manager, databases, cron
    routes/   — REST API handlers grouped by feature
    static/   — modular frontend CSS & JS (no build step)
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import sqlite3
import sys
import time
import urllib.parse
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PANEL_ROOT = Path(__file__).resolve().parent
if str(PANEL_ROOT) not in sys.path:
    sys.path.insert(0, str(PANEL_ROOT))

from core import config
config.reload_config()

# Re-export core symbols so `import app; app.<helper>` remains backward compatible.
from core.config import (  # noqa: E402,F401
    APP_VERSION,
    BASE_DIR,
    CFG,
    CONFIG_FILE,
    CRON_END_MARKER,
    CRON_START_MARKER,
    DATA_DIR,
    DB_DIR,
    DEFAULT_CONFIG,
    DOMAINS_CONF,
    END_MARKER,
    INIT_SYSTEM,
    LOGIN_ATTEMPTS,
    MAX_JSON_BYTES,
    MAX_UNZIP_BYTES,
    MAX_UPLOAD_BYTES,
    MOX_BIN,
    MOX_DIR,
    MOX_SERVICE,
    NGINX_AVAIL,
    NGINX_ENABLED,
    NGINX_INTERNAL_PORT,
    NGINX_SERVICE,
    PANEL_DB,
    PHP_SERVICE,
    PHP_SOCK,
    PHP_VER,
    PRIMARY_MAIL_DOMAIN,
    RESERVED_DOMAINS,
    SESSION_COOKIE,
    SESSION_TTL,
    START_MARKER,
    STATIC_DIR,
    STATIC_INDEX,
    UNBOUND_SERVICE,
    WEB_GROUP,
    WEB_ROOT_BASE,
    WEB_USER,
    _detect_mox_mail_host,
    chown_web,
    db_connect,
    get_meta,
    hash_password,
    init_db,
    load_config,
    reload_config,
    set_meta,
    sign_session,
    verify_password,
    verify_session,
)
from core.cron import (  # noqa: E402,F401
    cron_service_state,
    list_cron_jobs,
    render_managed_crontab,
    sync_crontab,
    validate_cron_command,
    validate_cron_schedule,
)
from core.databases import (  # noqa: E402,F401
    SQL_TYPES,
    list_sqlite_dbs,
    quote_ident,
    safe_db_path,
    sqlite_create_table_sql,
    sqlite_table_columns,
    sqlite_table_exists,
    validate_sql_ident,
)
from core.file_manager import (  # noqa: E402,F401
    IMAGE_EXTS,
    TEXT_EXTS,
    safe_site_path,
    safe_unzip,
    validate_chmod_mode,
)
from core.mail import (  # noqa: E402,F401
    inspect_site_ssl,
    list_mox_aliases,
    list_mox_mail,
    parse_mox_acme,
    parse_mox_dns_records,
    parse_mox_dnscheck_summary,
    parse_mox_domains,
    parse_mox_queue,
    parse_mox_suppressions,
    parse_x509_info,
)
from core.security import (  # noqa: E402,F401
    check_login_allowed,
    check_same_origin,
    clear_login_failures,
    clear_logs,
    list_logs,
    log_event,
    record_login_failure,
    resolve_client_ip,
    safe_content_disposition,
)
from core.system import (  # noqa: E402,F401
    _find_service_pids,
    check_domain_dns,
    get_container_disk_used,
    get_container_memory,
    get_system_stats,
    mox_cmd,
    resolve_server_ip,
    run_cmd,
    service_action,
    service_state,
)
from core.webmail import (  # noqa: E402,F401
    _MoxCtlIMAP4,
    _message_sort_ts,
    _parse_imap_list_line,
    extract_email_attachment,
    find_mox_ctl_socket,
    open_mox_imap,
    parse_email_message,
    webmail_list_folders,
    webmail_list_messages,
    webmail_send_message,
)
from core.websites import (  # noqa: E402,F401
    render_nginx_vhost,
    starter_html,
    starter_php,
    sync_nginx_and_mox,
    update_mox_webhandlers,
    validate_domain,
    write_nginx_vhosts,
)
from routes import (  # noqa: E402
    auth as auth_routes,
    cron as cron_routes,
    databases as databases_routes,
    file_manager as file_manager_routes,
    logs as logs_routes,
    mail as mail_routes,
    webmail as webmail_routes,
    websites as websites_routes,
)

STATIC_MIME = {
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
}

ROUTE_HANDLERS = (
    auth_routes.handle,
    mail_routes.handle,
    webmail_routes.handle,
    file_manager_routes.handle,
    websites_routes.handle,
    databases_routes.handle,
    cron_routes.handle,
    logs_routes.handle,
)

CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-eval'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "frame-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)


class PanelHandler(BaseHTTPRequestHandler):
    server_version = f"ShivPanel/{config.APP_VERSION}"
    sys_version = ""

    def log_message(self, format: str, *args) -> None:
        sys.stderr.write(f"[{self.log_date_time_string()}] {self.client_ip()} {format % args}\n")

    def client_ip(self) -> str:
        peer = self.client_address[0] if self.client_address else ""
        return resolve_client_ip(self.headers, peer)

    def send_security_headers(self, include_csp: bool = False) -> None:
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=(), usb=()")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        if include_csp:
            self.send_header("Content-Security-Policy", CSP_HEADER)

    def normalized_path(self) -> tuple[str, dict[str, list[str]]]:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path == "/panel":
            path = "/"
        elif path.startswith("/panel/"):
            path = path[len("/panel"):]
        return path, urllib.parse.parse_qs(parsed.query)

    def read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > config.MAX_JSON_BYTES:
            raise ValueError("Request body too large.")
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def send_json(self, data: dict | list, status: int = 200, extra_headers: dict[str, str] | None = None) -> None:
        payload = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_security_headers()
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(payload)

    def is_authenticated(self) -> tuple[bool, str]:
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            token = auth[7:].strip()
            digest = hashlib.sha256(token.encode()).hexdigest()
            stored = config.get_meta("api_key_hash")
            if stored and hmac.compare_digest(digest, stored):
                return True, "api"
            log_event("warn", "auth_fail", "Invalid bearer token", ip=self.client_ip(), actor="api")
            return False, ""
        cookie_hdr = self.headers.get("Cookie", "")
        if cookie_hdr:
            try:
                c = SimpleCookie()
                c.load(cookie_hdr)
                if config.SESSION_COOKIE in c and config.verify_session(c[config.SESSION_COOKIE].value):
                    return True, "cookie"
            except Exception:
                return False, ""
        return False, ""

    def require_auth(self, write: bool = False) -> bool:
        ok, mode = self.is_authenticated()
        if not ok:
            self.send_json({"error": "Unauthorized"}, 401)
            return False
        if write and mode == "cookie":
            if self.headers.get("X-Panel-CSRF") != "1":
                log_event("warn", "csrf_blocked", "Missing X-Panel-CSRF header", ip=self.client_ip(), actor="admin")
                self.send_json({"error": "Missing CSRF header"}, 403)
                return False
            if not check_same_origin(self.headers):
                log_event("warn", "origin_blocked", f"Origin mismatch: {self.headers.get('Origin', '')}", ip=self.client_ip(), actor="admin")
                self.send_json({"error": "Cross-origin request denied"}, 403)
                return False
        self._auth_mode = mode
        return True

    def check_rate_limit(self, ip: str) -> tuple[bool, int, str]:
        return check_login_allowed(ip)

    def record_login_failure(self, ip: str) -> tuple[int, float]:
        return record_login_failure(ip)

    def _serve_static(self, rel_name: str) -> bool:
        if "\\" in rel_name or ".." in rel_name or rel_name.startswith("/"):
            return False
        static_root = config.STATIC_DIR.resolve()
        target = (static_root / rel_name).resolve()
        if not target.is_relative_to(static_root) or not target.is_file():
            return False
        ctype = STATIC_MIME.get(target.suffix.lower())
        if not ctype:
            return False
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_security_headers()
        self.send_header("Cache-Control", "public, max-age=300")
        self.end_headers()
        self.wfile.write(data)
        return True

    def _render_index(self) -> bytes:
        html = config.STATIC_INDEX.read_text(encoding="utf-8")
        views_dir = (config.BASE_DIR / "views").resolve()

        def _include(m: re.Match) -> str:
            target = (views_dir / m.group(1)).resolve()
            if not target.is_relative_to(views_dir) or not target.is_file():
                return ""
            return target.read_text(encoding="utf-8")

        html = re.sub(r"<!--\s*@include\s+([a-z0-9_-]+\.html)\s*-->", _include, html)
        return html.replace("__APP_VERSION__", config.APP_VERSION).encode("utf-8")

    def handle_dispatch(self, method: str) -> None:
        path, qs = self.normalized_path()
        try:
            if method == "GET" and path in ("/", "/index.html"):
                html = self._render_index()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.send_security_headers(include_csp=True)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(html)
                return

            if method == "GET" and path.startswith("/static/"):
                if self._serve_static(path[len("/static/"):]):
                    return
                self.send_json({"error": "Not found"}, 404)
                return

            for handler_fn in ROUTE_HANDLERS:
                if handler_fn(self, method, path, qs):
                    return

            self.send_json({"error": "Not found"}, 404)
        except ValueError as e:
            self.send_json({"error": str(e)}, 400)
        except sqlite3.Error as e:
            self.send_json({"error": f"SQLite error: {e}"}, 400)
        except RuntimeError as e:
            log_event("error", "runtime_error", f"{method} {path}: {e}", ip=self.client_ip())
            self.send_json({"error": str(e)}, 500)
        except Exception as e:
            log_event("error", "server_error", f"{method} {path}: {type(e).__name__}: {e}", ip=self.client_ip())
            self.send_json({"error": "Internal server error"}, 500)

    def do_GET(self) -> None:
        self.handle_dispatch("GET")

    def do_POST(self) -> None:
        self.handle_dispatch("POST")

    def do_PUT(self) -> None:
        self.handle_dispatch("PUT")

    def do_DELETE(self) -> None:
        self.handle_dispatch("DELETE")


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "init":
        pw, key = init_db()
        if pw:
            print(f"PANEL_PASSWORD={pw}")
        if key:
            print(f"API_KEY={key}")
        return

    init_db()
    host = str(config.CFG.get("panel_host", "127.0.0.1"))
    port = int(config.CFG.get("panel_port", 8090))
    server = ThreadingHTTPServer((host, port), PanelHandler)
    print(f"{config.CFG['panel_name']} listening on http://{host}:{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
