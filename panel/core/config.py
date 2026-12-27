"""Configuration, SQLite panel database, password hashing, and session signing."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import sqlite3
import time
from pathlib import Path

APP_VERSION = "1.2.4"
BASE_DIR = Path(os.environ.get("SHIVPANEL_BASE_DIR", "/opt/shivpanel"))
CONFIG_FILE = BASE_DIR / "config.json"
DATA_DIR = BASE_DIR / "data"
PANEL_DB = DATA_DIR / "panel.db"
STATIC_INDEX = BASE_DIR / "index.html"
STATIC_DIR = BASE_DIR / "static"

DEFAULT_CONFIG = {
    "panel_name": "ShivPanel",
    "panel_domain": "localhost",
    "mail_host": "localhost",
    "mail_domain": "",
    "server_ip": "127.0.0.1",
    "mox_dir": "/home/mox",
    "db_dir": "/srv/databases",
    "web_root": "/var/www",
    "web_user": "www-data",
    "web_group": "www-data",
    "nginx_port": 8088,
    "nginx_avail_dir": "/etc/nginx/sites-available",
    "nginx_enabled_dir": "/etc/nginx/sites-enabled",
    "panel_host": "127.0.0.1",
    "panel_port": 8090,
    "init_system": "systemd",
    "mox_service": "mox",
    "nginx_service": "nginx",
    "unbound_service": "unbound",
    "php_version": "8.3",
    "php_fpm_service": "php8.3-fpm",
    "php_fpm_sock": "/run/php/php8.3-fpm.sock",
    "reserved_domains": ["localhost"],
}


def _detect_mox_mail_host(mox_dir: Path) -> str:
    """Auto-detect mail hostname from Mox configs if config.json omitted it or left 'localhost'."""
    domains_conf = mox_dir / "config" / "domains.conf"
    if domains_conf.exists():
        text = domains_conf.read_text(encoding="utf-8", errors="ignore")
        m = re.search(r"LogName:\s*sp-core-(?:admin|webmail)\s*\n\s*Domain:\s*([^\s#]+)", text)
        if m:
            return m.group(1).strip().lower()
        m = re.search(r"ClientSettingsDomain:\s*([^\s#]+)", text)
        if m:
            return m.group(1).strip().lower()
    mox_conf = mox_dir / "config" / "mox.conf"
    if mox_conf.exists():
        text = mox_conf.read_text(encoding="utf-8", errors="ignore")
        m = re.search(r"^Hostname:\s*([^\s#]+)", text, flags=re.MULTILINE)
        if m:
            return m.group(1).strip().lower()
    return ""


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_FILE.exists():
        loaded = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        cfg.update(loaded)
    mox_dir = Path(str(cfg.get("mox_dir") or "/home/mox"))
    mail_host = str(cfg.get("mail_host", "")).strip().lower()
    if not mail_host or mail_host in ("localhost", "127.0.0.1"):
        detected = _detect_mox_mail_host(mox_dir)
        if detected:
            cfg["mail_host"] = detected
    reserved = {d.strip().lower() for d in cfg.get("reserved_domains", []) if d}
    reserved.add("localhost")
    cfg["reserved_domains"] = sorted(reserved)
    return cfg



def _apply_config() -> None:
    global BASE_DIR, CONFIG_FILE, DATA_DIR, PANEL_DB, STATIC_INDEX, STATIC_DIR
    global CFG, DB_DIR, WEB_ROOT_BASE, WEB_USER, WEB_GROUP, NGINX_AVAIL, NGINX_ENABLED
    global NGINX_INTERNAL_PORT, INIT_SYSTEM, MOX_SERVICE, NGINX_SERVICE, UNBOUND_SERVICE
    global MOX_DIR, MOX_BIN, DOMAINS_CONF, PHP_VER, PHP_SERVICE, PHP_SOCK
    global RESERVED_DOMAINS, PRIMARY_MAIL_DOMAIN

    BASE_DIR = Path(os.environ.get("SHIVPANEL_BASE_DIR", "/opt/shivpanel"))
    CONFIG_FILE = BASE_DIR / "config.json"
    DATA_DIR = BASE_DIR / "data"
    PANEL_DB = DATA_DIR / "panel.db"
    STATIC_INDEX = BASE_DIR / "index.html"
    STATIC_DIR = BASE_DIR / "static"

    CFG = load_config()
    DB_DIR = Path(CFG["db_dir"])
    WEB_ROOT_BASE = Path(CFG["web_root"])
    WEB_USER = str(CFG.get("web_user") or "www-data")
    WEB_GROUP = str(CFG.get("web_group") or WEB_USER)
    NGINX_AVAIL = Path(CFG.get("nginx_avail_dir") or "/etc/nginx/sites-available")
    enabled_raw = str(CFG.get("nginx_enabled_dir") if CFG.get("nginx_enabled_dir") is not None else "/etc/nginx/sites-enabled").strip()
    NGINX_ENABLED = Path(enabled_raw) if enabled_raw else None
    NGINX_INTERNAL_PORT = int(CFG["nginx_port"])
    INIT_SYSTEM = str(CFG.get("init_system") or "systemd").strip().lower()
    MOX_SERVICE = str(CFG.get("mox_service") or "mox")
    NGINX_SERVICE = str(CFG.get("nginx_service") or "nginx")
    UNBOUND_SERVICE = str(CFG.get("unbound_service") or "unbound")
    MOX_DIR = Path(CFG["mox_dir"])
    MOX_BIN = MOX_DIR / "mox"
    DOMAINS_CONF = MOX_DIR / "config" / "domains.conf"
    PHP_VER = str(CFG["php_version"])
    PHP_SERVICE = str(CFG["php_fpm_service"])
    PHP_SOCK = str(CFG["php_fpm_sock"])
    RESERVED_DOMAINS = set(CFG["reserved_domains"])
    PRIMARY_MAIL_DOMAIN = str(CFG.get("mail_domain", "")).strip().lower()


reload_config = _apply_config
_apply_config()

START_MARKER = "# >>> SHIVPANEL_SITES_START"
END_MARKER = "# <<< SHIVPANEL_SITES_END"
CRON_START_MARKER = "# >>> SHIVPANEL_CRON_START"
CRON_END_MARKER = "# <<< SHIVPANEL_CRON_END"
CRON_SPECIALS = {"@reboot", "@hourly", "@daily", "@midnight", "@weekly", "@monthly", "@yearly", "@annually"}
CRON_FIELD_RE = re.compile(r"^[0-9*/,\-]+$")

DOMAIN_RE = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
ACCOUNT_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")
LOCALPART_RE = re.compile(r"^[a-z0-9][a-z0-9._+-]{0,63}$")
DBNAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,48}$")
PROXY_RE = re.compile(r"^https?://[a-zA-Z0-9._:\[\]-]+(?:/[^\s'\";]*)?$")

LOGIN_ATTEMPTS: dict[str, list[float]] = {}
SESSION_COOKIE = "shivpanel_sess"
SESSION_TTL = 86400 * 7
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_JSON_BYTES = 15 * 1024 * 1024
MAX_UNZIP_BYTES = 150 * 1024 * 1024
MAX_LOG_ROWS = 1000
LOGIN_WINDOW_SEC = 900
LOGIN_MAX_FAILS = 5
LOGIN_GLOBAL_WINDOW_SEC = 300
LOGIN_GLOBAL_MAX_FAILS = 40
LOGIN_GLOBAL_COOLDOWN_SEC = 60



def db_connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(PANEL_DB, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def hash_password(password: str, salt: bytes | None = None) -> str:
    if salt is None:
        salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000)
    return base64.b64encode(salt).decode() + "$" + base64.b64encode(dk).decode()


def verify_password(password: str, stored: str) -> bool:
    try:
        salt_b64, dk_b64 = stored.split("$", 1)
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(dk_b64)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000)
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def chown_web(path: Path) -> None:
    try:
        shutil.chown(path, user=WEB_USER, group=WEB_GROUP)
    except Exception:
        pass


def init_db() -> tuple[str | None, str | None]:
    DB_DIR.mkdir(parents=True, exist_ok=True)
    WEB_ROOT_BASE.mkdir(parents=True, exist_ok=True)
    chown_web(DB_DIR)
    try:
        os.chmod(DB_DIR, 0o2775)
    except Exception:
        pass

    gen_pw = None
    gen_key = None
    with db_connect() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS sites (
                domain TEXT PRIMARY KEY,
                type TEXT NOT NULL,
                root TEXT NOT NULL,
                proxy_url TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at INTEGER NOT NULL
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS cron_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                schedule TEXT NOT NULL,
                command TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at INTEGER NOT NULL,
                last_run INTEGER NOT NULL DEFAULT 0,
                last_status TEXT NOT NULL DEFAULT ''
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts INTEGER NOT NULL,
                level TEXT NOT NULL,
                event TEXT NOT NULL,
                ip TEXT NOT NULL DEFAULT '',
                actor TEXT NOT NULL DEFAULT '',
                detail TEXT NOT NULL DEFAULT ''
            )"""
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_logs_ts ON logs(ts)")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS login_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ip TEXT NOT NULL,
                ts INTEGER NOT NULL
            )"""
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_login_attempts_ip_ts ON login_attempts(ip, ts)")

        def get_m(k: str) -> str | None:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (k,)).fetchone()
            return row["value"] if row else None

        def set_m(k: str, v: str) -> None:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (k, v),
            )

        if not get_m("session_secret"):
            set_m("session_secret", secrets.token_hex(32))
        if not get_m("password_hash"):
            gen_pw = os.environ.get("SHIVPANEL_INIT_PASSWORD") or secrets.token_urlsafe(12)
            set_m("password_hash", hash_password(gen_pw))
        if not get_m("api_key_hash"):
            gen_key = os.environ.get("SHIVPANEL_INIT_API_KEY") or ("sp_" + secrets.token_urlsafe(28))
            set_m("api_key_hash", hashlib.sha256(gen_key.encode()).hexdigest())
            set_m("api_key_prefix", gen_key[:10])
        conn.commit()
    try:
        os.chmod(PANEL_DB, 0o600)
    except Exception:
        pass
    return gen_pw, gen_key


def get_meta(key: str) -> str:
    with db_connect() as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else ""


def set_meta(key: str, value: str) -> None:
    with db_connect() as conn:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        conn.commit()


def sign_session(username: str = "admin") -> str:
    exp = int(time.time()) + SESSION_TTL
    payload = f"{username}:{exp}"
    secret = get_meta("session_secret").encode()
    sig = hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}:{sig}"


def verify_session(token: str) -> bool:
    try:
        parts = token.split(":")
        if len(parts) != 3:
            return False
        user, exp_s, sig = parts
        if int(exp_s) < int(time.time()):
            return False
        payload = f"{user}:{exp_s}"
        secret = get_meta("session_secret").encode()
        expected = hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected)
    except Exception:
        return False
