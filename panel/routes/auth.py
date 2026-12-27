"""Authentication, session, system overview, and API/password settings routes."""

from __future__ import annotations

import hashlib
import secrets
import time

from core import config
from core.cron import list_cron_jobs
from core.databases import list_sqlite_dbs
from core.mail import list_mox_mail
from core.security import clear_login_failures, log_event
from core.system import get_system_stats, resolve_server_ip


def handle(h, method: str, path: str, qs: dict[str, list[str]]) -> bool:
    if method == "GET" and path == "/api/config":
        ok, _ = h.is_authenticated()
        if not ok:
            h.send_json({
                "panel_name": config.CFG["panel_name"],
                "version": config.APP_VERSION,
            })
            return True
        h.send_json({
            "panel_name": config.CFG["panel_name"],
            "panel_domain": config.CFG["panel_domain"],
            "mail_host": config.CFG["mail_host"],
            "server_ip": resolve_server_ip(),
            "php_version": config.PHP_VER,
            "db_dir": str(config.DB_DIR),
            "nginx_port": config.NGINX_INTERNAL_PORT,
            "web_user": config.WEB_USER,
            "version": config.APP_VERSION,
        })
        return True

    if method == "POST" and path == "/api/login":
        ip = h.client_ip()
        allowed, retry_after, reason = h.check_rate_limit(ip)
        if not allowed:
            log_event("warn", "login_blocked", f"Throttled ({reason}), retry in {retry_after}s", ip=ip)
            msg = f"Too many login attempts. Try again in {max(1, (retry_after + 59) // 60)} minute(s)."
            h.send_json({"error": msg, "retry_after": retry_after}, 429, {"Retry-After": str(retry_after)})
            return True
        body = h.read_json()
        pw = str(body.get("password", ""))
        if config.verify_password(pw, config.get_meta("password_hash")):
            clear_login_failures(ip)
            token = config.sign_session("admin")
            cookie = f"{config.SESSION_COOKIE}={token}; Path=/panel; HttpOnly; Secure; SameSite=Strict; Max-Age={config.SESSION_TTL}"
            log_event("info", "login_ok", "Admin signed in", ip=ip, actor="admin")
            h.send_json({"ok": True}, 200, {"Set-Cookie": cookie})
        else:
            count, delay = h.record_login_failure(ip)
            remaining = max(0, config.LOGIN_MAX_FAILS - count)
            log_event("warn", "login_fail", f"Invalid password ({count}/{config.LOGIN_MAX_FAILS})", ip=ip)
            time.sleep(delay)
            detail = "Invalid password." if remaining > 0 else "Too many failed attempts. Account locked for 15 minutes."
            h.send_json({"error": detail, "attempts_left": remaining}, 401 if remaining > 0 else 429)
        return True

    if method == "POST" and path == "/api/logout":
        log_event("info", "logout", "Admin signed out", ip=h.client_ip(), actor="admin")
        cookie = f"{config.SESSION_COOKIE}=; Path=/panel; HttpOnly; Secure; SameSite=Strict; Max-Age=0"
        h.send_json({"ok": True}, 200, {"Set-Cookie": cookie})
        return True

    if method == "GET" and path == "/api/me":
        ok, mode = h.is_authenticated()
        h.send_json({"authenticated": ok, "mode": mode})
        return True

    if method == "GET" and path == "/api/status":
        if not h.require_auth():
            return True
        stats = get_system_stats()
        mail = list_mox_mail()
        with config.db_connect() as conn:
            site_count = conn.execute("SELECT COUNT(*) FROM sites").fetchone()[0]
        stats["counts"] = {
            "mail_domains": len(mail["domains"]),
            "mail_accounts": len(mail["accounts"]),
            "sites": site_count,
            "databases": len(list_sqlite_dbs()),
            "cron_jobs": len(list_cron_jobs()),
        }
        h.send_json(stats)
        return True

    # ---------- MAIL (MOX) ----------

    if method == "GET" and path == "/api/settings/api-key":
        if not h.require_auth():
            return True
        h.send_json({"prefix": config.get_meta("api_key_prefix")})
        return True

    if method == "POST" and path == "/api/settings/api-key/rotate":
        if not h.require_auth(write=True):
            return True
        new_key = "sp_" + secrets.token_urlsafe(28)
        config.set_meta("api_key_hash", hashlib.sha256(new_key.encode()).hexdigest())
        config.set_meta("api_key_prefix", new_key[:10])
        log_event("warn", "api_key_rotated", f"New prefix {new_key[:10]}", ip=h.client_ip(), actor=getattr(h, "_auth_mode", "admin"))
        h.send_json({"ok": True, "api_key": new_key, "prefix": new_key[:10]})
        return True

    if method == "POST" and path == "/api/settings/password":
        if not h.require_auth(write=True):
            return True
        body = h.read_json()
        cur = str(body.get("current", ""))
        new_pw = str(body.get("new_password", ""))
        if not config.verify_password(cur, config.get_meta("password_hash")):
            log_event("warn", "password_change_fail", "Incorrect current password", ip=h.client_ip(), actor="admin")
            raise ValueError("Current password is incorrect.")
        if len(new_pw) < 10:
            raise ValueError("New password must be at least 10 characters.")
        config.set_meta("password_hash", config.hash_password(new_pw))
        config.set_meta("session_secret", secrets.token_hex(32))
        token = config.sign_session("admin")
        cookie = f"{config.SESSION_COOKIE}={token}; Path=/panel; HttpOnly; Secure; SameSite=Strict; Max-Age={config.SESSION_TTL}"
        log_event("warn", "password_changed", "Panel password updated; prior sessions invalidated", ip=h.client_ip(), actor="admin")
        h.send_json({"ok": True}, 200, {"Set-Cookie": cookie})
        return True


    return False
