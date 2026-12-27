#!/usr/bin/env python3
"""ShivPanel — Portable Lightweight Hosting, Mail (Mox), Website (Nginx+PHP-FPM) & SQLite Panel.
Zero external dependencies (Python 3 stdlib only). Configured via /opt/shivpanel/config.json.
"""

from __future__ import annotations

import base64
import email
import email.header
import email.message
import email.policy
import email.utils
import hashlib
import hmac
import imaplib
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import shlex
import shutil
import signal
import smtplib
import socket
import sqlite3
import ssl
import stat
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import zipfile
from contextlib import contextmanager
from datetime import datetime, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP_VERSION = "1.2.3"
BASE_DIR = Path(os.environ.get("SHIVPANEL_BASE_DIR", "/opt/shivpanel"))
CONFIG_FILE = BASE_DIR / "config.json"
DATA_DIR = BASE_DIR / "data"
PANEL_DB = DATA_DIR / "panel.db"
STATIC_INDEX = BASE_DIR / "index.html"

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


CFG = load_config()
DB_DIR = Path(CFG["db_dir"])
WEB_ROOT_BASE = Path(CFG["web_root"])
WEB_USER = str(CFG.get("web_user") or "www-data")
WEB_GROUP = str(CFG.get("web_group") or WEB_USER)
NGINX_AVAIL = Path(CFG.get("nginx_avail_dir") or "/etc/nginx/sites-available")
_enabled_raw = str(CFG.get("nginx_enabled_dir") if CFG.get("nginx_enabled_dir") is not None else "/etc/nginx/sites-enabled").strip()
NGINX_ENABLED: Path | None = Path(_enabled_raw) if _enabled_raw else None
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
MAX_UPLOAD_BYTES = 10 * 1024 * 1024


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


def run_cmd(args: list[str], cwd: Path | None = None, stdin_text: str | None = None, timeout: int = 30) -> tuple[int, str, str]:
    proc = subprocess.run(
        args,
        cwd=str(cwd) if cwd else None,
        input=stdin_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        shell=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def mox_cmd(subargs: list[str], stdin_text: str | None = None, timeout: int = 30) -> tuple[int, str, str]:
    if not MOX_BIN.exists():
        return 1, "", f"Mox binary not found at {MOX_BIN}"
    return run_cmd([str(MOX_BIN), *subargs], cwd=MOX_DIR, stdin_text=stdin_text, timeout=timeout)


def validate_cron_schedule(schedule: str) -> str:
    s = " ".join(schedule.strip().split())
    if not s:
        raise ValueError("Cron schedule cannot be empty.")
    if s.startswith("@"):
        low = s.lower()
        if low not in CRON_SPECIALS:
            raise ValueError(f"Unsupported cron special schedule '{s}'.")
        return low
    parts = s.split(" ")
    if len(parts) != 5 or not all(CRON_FIELD_RE.match(p) for p in parts):
        raise ValueError("Use a 5-field cron expression (e.g. '0 3 * * *') or @hourly/@daily/@weekly/@monthly/@reboot.")
    return " ".join(parts)


def validate_cron_command(command: str) -> str:
    cmd = command.strip()
    if not cmd:
        raise ValueError("Command cannot be empty.")
    if any(ch in cmd for ch in ("\n", "\r", "\x00")):
        raise ValueError("Command must be a single line.")
    if len(cmd) > 1000:
        raise ValueError("Command exceeds 1000 character limit.")
    return cmd


def render_managed_crontab(existing_text: str, jobs: list[dict]) -> str:
    pattern = re.compile(
        rf"\n?{re.escape(CRON_START_MARKER)}.*?{re.escape(CRON_END_MARKER)}\n?", re.DOTALL
    )
    cleaned = re.sub(pattern, "\n", existing_text).strip("\n")
    active = [j for j in jobs if j["enabled"]]
    if not active:
        return (cleaned + "\n") if cleaned else ""
    block = [CRON_START_MARKER]
    for j in active:
        safe_name = " ".join(str(j["name"]).splitlines()).strip()[:80]
        block.append(f"# shivpanel-job:{j['id']} {safe_name}")
        block.append(f"{j['schedule']} {j['command']}")
    block.append(CRON_END_MARKER)
    return ((cleaned + "\n\n") if cleaned else "") + "\n".join(block) + "\n"


def list_cron_jobs() -> list[dict]:
    with db_connect() as conn:
        rows = conn.execute(
            "SELECT id, name, schedule, command, enabled, created_at, last_run, last_status FROM cron_jobs ORDER BY id"
        ).fetchall()
    return [dict(r) for r in rows]


def cron_service_state() -> str:
    if INIT_SYSTEM == "docker":
        return "active" if _find_service_pids("crond") else "inactive"
    for svc in ("cron", "crond", "cronie"):
        if service_state(svc) == "active":
            return "active"
    return "inactive"


def sync_crontab() -> tuple[bool, str]:
    if not shutil.which("crontab"):
        return False, "crontab binary not found on this host."
    code, out, err = run_cmd(["crontab", "-l"], timeout=10)
    if code != 0:
        low = (err or out).lower()
        if "no crontab" in low or "can't open" in low:
            existing = ""
        else:
            return False, (err or out).strip() or "Failed to read crontab."
    else:
        existing = out
    updated = render_managed_crontab(existing, list_cron_jobs())
    if not updated:
        # Remove empty crontab cleanly if user has no entries left
        run_cmd(["crontab", "-r"], timeout=10)
        return True, ""
    wcode, wout, werr = run_cmd(["crontab", "-"], stdin_text=updated, timeout=10)
    if wcode != 0:
        return False, (werr or wout).strip() or "Failed to install crontab."
    return True, ""


def _find_service_pids(name: str) -> list[int]:
    """Find PIDs for a managed service via /proc (used when init_system == 'docker')."""
    if name == "nginx":
        needle = "nginx"
    elif name == "mox":
        needle = "mox"
    elif name == "unbound":
        needle = "unbound"
    elif "php" in name and "fpm" in name:
        needle = "php-fpm"
    else:
        needle = name

    pids: list[int] = []
    proc_root = Path("/proc")
    if not proc_root.exists():
        return pids
    my_pid = os.getpid()
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == my_pid:
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes().decode("utf-8", errors="ignore")
            parts = [p for p in cmdline.split("\x00") if p]
            if not parts:
                continue
            exe = os.path.basename(parts[0])
            if needle == "mox" and exe == "mox" and ("serve" in parts[1:]):
                pids.append(pid)
            elif needle == "nginx" and (exe == "nginx" or exe.startswith("nginx:")):
                # Prefer master process for signaling; match rewritten cmdline like "nginx: master process nginx"
                if "master" in cmdline:
                    pids.insert(0, pid)
                else:
                    pids.append(pid)
            elif needle == "php-fpm" and exe.startswith("php-fpm"):
                pids.append(pid)
            elif needle == "unbound" and exe == "unbound":
                pids.append(pid)
            elif needle == name and exe == name:
                pids.append(pid)
        except Exception:
            continue
    return pids


def service_action(name: str, action: str, timeout: int = 20) -> tuple[int, str, str]:
    if INIT_SYSTEM == "docker":
        if name == "nginx" and action == "reload":
            return run_cmd(["nginx", "-s", "reload"], timeout=timeout)
        if name == "mox" and action == "restart":
            # Signal Mox to exit; docker/entrypoint.sh supervisor restarts it immediately.
            pids = _find_service_pids("mox")
            for pid in pids:
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            return 0, f"signaled {len(pids)} mox process(es)", ""
        if "php" in name and "fpm" in name and action in ("reload", "restart"):
            sig = signal.SIGUSR2 if action == "reload" else signal.SIGTERM
            pids = _find_service_pids(name)
            for pid in pids:
                try:
                    os.kill(pid, sig)
                except ProcessLookupError:
                    pass
            return 0, f"signaled {len(pids)} {name} process(es)", ""
        return 0, "", ""
    if INIT_SYSTEM == "openrc":
        return run_cmd(["rc-service", name, action], timeout=timeout)
    return run_cmd(["systemctl", action, name], timeout=timeout)


def service_state(name: str) -> str:
    if INIT_SYSTEM == "docker":
        return "active" if _find_service_pids(name) else "inactive"
    if INIT_SYSTEM == "openrc":
        code, out, _ = run_cmd(["rc-service", name, "status"], timeout=5)
        if code == 0:
            return "active"
        return "inactive" if not out.strip() else "inactive"
    code, out, _ = run_cmd(["systemctl", "is-active", name], timeout=5)
    return out.strip() if code == 0 else (out.strip() or "inactive")


_DISK_CACHE: tuple[float, int] = (0.0, 0)


def get_container_disk_used(dirs: list[Path] | None = None) -> int:
    """Sum actual bytes used by ShivPanel data directories (cached 30s; used in Docker)."""
    global _DISK_CACHE
    use_cache = dirs is None
    now = time.time()
    if use_cache and _DISK_CACHE[1] > 0 and (now - _DISK_CACHE[0]) < 30:
        return _DISK_CACHE[1]
    targets = dirs if dirs is not None else [MOX_DIR, BASE_DIR, DB_DIR, WEB_ROOT_BASE]
    seen_inodes: set[tuple[int, int]] = set()
    total = 0
    for root in targets:
        if not root.exists():
            continue
        for dirpath, _, filenames in os.walk(root):
            for fn in filenames:
                fp = os.path.join(dirpath, fn)
                try:
                    st = os.lstat(fp)
                    key = (st.st_dev, st.st_ino)
                    if key in seen_inodes:
                        continue
                    seen_inodes.add(key)
                    if stat.S_ISREG(st.st_mode):
                        total += st.st_size
                except Exception:
                    continue
    if use_cache:
        _DISK_CACHE = (now, total)
    return total


def get_container_memory(host_total: int, cgroup_root: Path = Path("/sys/fs/cgroup")) -> tuple[int, int] | None:
    """Return (used_bytes, total_bytes) from cgroup v2 or v1 to match `docker stats`."""
    # cgroup v2
    cur_v2 = cgroup_root / "memory.current"
    if cur_v2.exists():
        try:
            used = int(cur_v2.read_text().strip())
            stat_v2 = cgroup_root / "memory.stat"
            if stat_v2.exists():
                for line in stat_v2.read_text().splitlines():
                    parts = line.split()
                    if len(parts) == 2 and parts[0] == "inactive_file":
                        used = max(0, used - int(parts[1]))
                        break
            max_v2 = cgroup_root / "memory.max"
            total = host_total
            if max_v2.exists():
                raw_max = max_v2.read_text().strip()
                if raw_max.isdigit():
                    lim = int(raw_max)
                    if 0 < lim < (host_total or lim + 1):
                        total = lim
            return used, total
        except Exception:
            pass
    # cgroup v1
    cur_v1 = cgroup_root / "memory" / "memory.usage_in_bytes"
    if cur_v1.exists():
        try:
            used = int(cur_v1.read_text().strip())
            stat_v1 = cgroup_root / "memory" / "memory.stat"
            if stat_v1.exists():
                for line in stat_v1.read_text().splitlines():
                    parts = line.split()
                    if len(parts) == 2 and parts[0] == "total_inactive_file":
                        used = max(0, used - int(parts[1]))
                        break
            max_v1 = cgroup_root / "memory" / "memory.limit_in_bytes"
            total = host_total
            if max_v1.exists():
                lim = int(max_v1.read_text().strip())
                if 0 < lim < (host_total or lim + 1):
                    total = lim
            return used, total
        except Exception:
            pass
    return None


def get_system_stats() -> dict:
    mem_total = mem_avail = swap_total = swap_free = 0
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            parts = line.split()
            if len(parts) >= 2:
                val = int(parts[1]) * 1024
                if parts[0] == "MemTotal:":
                    mem_total = val
                elif parts[0] == "MemAvailable:":
                    mem_avail = val
                elif parts[0] == "SwapTotal:":
                    swap_total = val
                elif parts[0] == "SwapFree:":
                    swap_free = val
    except Exception:
        pass
    mem_used = max(0, mem_total - mem_avail)
    if INIT_SYSTEM == "docker":
        cg_mem = get_container_memory(mem_total)
        if cg_mem is not None:
            mem_used, mem_total = cg_mem
    disk = shutil.disk_usage("/")
    disk_total = disk.total
    disk_used = disk.used
    if INIT_SYSTEM == "docker":
        disk_used = get_container_disk_used()
        raw_lim = os.environ.get("DISK_LIMIT_MB") or CFG.get("disk_limit_mb")
        try:
            lim_mb = int(raw_lim) if raw_lim not in (None, "", 0, "0") else 0
        except Exception:
            lim_mb = 0
        if lim_mb > 0:
            disk_total = lim_mb * 1024 * 1024
    load1, load5, load15 = os.getloadavg()
    uptime_s = 0.0
    try:
        uptime_s = float(Path("/proc/uptime").read_text().split()[0])
    except Exception:
        pass

    services = {
        "mox": service_state(MOX_SERVICE),
        "nginx": service_state(NGINX_SERVICE),
        PHP_SERVICE: service_state(PHP_SERVICE),
        "unbound": service_state(UNBOUND_SERVICE),
    }
    return {
        "mem_total": mem_total,
        "mem_used": mem_used,
        "swap_total": swap_total,
        "swap_used": max(0, swap_total - swap_free),
        "disk_total": disk_total,
        "disk_used": disk_used,
        "load": [round(load1, 2), round(load5, 2), round(load15, 2)],
        "uptime": int(uptime_s),
        "services": services,
    }


def parse_mox_acme() -> dict:
    """Parse ACME provider summary from Mox's mox.conf."""
    info = {
        "enabled": False,
        "provider": "",
        "directory_url": "",
        "contact_email": "",
        "issuer_domain": "",
        "webserver_https": False,
    }
    mox_conf = MOX_DIR / "config" / "mox.conf"
    if not mox_conf.exists():
        return info
    in_acme = False
    in_web_https = False
    for raw in mox_conf.read_text(encoding="utf-8", errors="ignore").splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip("\t"))
        stripped = raw.strip()
        if indent == 0:
            in_acme = stripped == "ACME:"
            in_web_https = False
            continue
        if in_acme:
            if indent == 1 and stripped.endswith(":") and not info["provider"]:
                info["provider"] = stripped[:-1].strip()
                info["enabled"] = True
            elif indent == 2 and info["provider"]:
                if stripped.startswith("DirectoryURL:"):
                    info["directory_url"] = stripped.split(":", 1)[1].strip()
                elif stripped.startswith("ContactEmail:"):
                    info["contact_email"] = stripped.split(":", 1)[1].strip()
                elif stripped.startswith("IssuerDomainName:"):
                    info["issuer_domain"] = stripped.split(":", 1)[1].strip()
        if stripped == "WebserverHTTPS:":
            in_web_https = True
        elif in_web_https and stripped.startswith("Enabled:"):
            info["webserver_https"] = stripped.split(":", 1)[1].strip().lower() == "true"
            in_web_https = False
    return info


def parse_x509_info(cert_bytes: bytes, form: str = "DER") -> dict:
    """Parse X.509 certificate metadata using openssl CLI."""
    # Pass bytes directly via subprocess.run so DER works cleanly without temp files
    try:
        proc = subprocess.run(
            ["openssl", "x509", "-inform", form, "-noout", "-subject", "-issuer", "-dates", "-ext", "subjectAltName"],
            input=cert_bytes,
            capture_output=True,
            timeout=5,
        )
        code = proc.returncode
        out = proc.stdout.decode("utf-8", errors="replace")
        err = proc.stderr.decode("utf-8", errors="replace")
    except Exception as e:
        return {"status": "error", "error": str(e)}
    if code != 0:
        return {"status": "error", "error": err.strip() or "Failed to parse certificate."}

    subject = issuer = not_before_raw = not_after_raw = ""
    sans: list[str] = []
    for line in out.splitlines():
        ls = line.strip()
        if ls.startswith("subject="):
            subject = ls[8:].strip()
        elif ls.startswith("issuer="):
            issuer = ls[7:].strip()
        elif ls.startswith("notBefore="):
            not_before_raw = ls[10:].strip()
        elif ls.startswith("notAfter="):
            not_after_raw = ls[9:].strip()
        elif "DNS:" in ls:
            for item in ls.split(","):
                item = item.strip()
                if item.startswith("DNS:"):
                    sans.append(item[4:])

    not_before = not_after = ""
    days_left: int | None = None
    status = "active"
    now = datetime.now(timezone.utc)
    for raw_val, target in ((not_before_raw, "before"), (not_after_raw, "after")):
        if not raw_val:
            continue
        try:
            dt = datetime.strptime(" ".join(raw_val.split()), "%b %d %H:%M:%S %Y %Z").replace(tzinfo=timezone.utc)
            iso = dt.strftime("%Y-%m-%d %H:%M UTC")
            if target == "before":
                not_before = iso
            else:
                not_after = iso
                days_left = (dt - now).days
        except Exception:
            if target == "before":
                not_before = raw_val
            else:
                not_after = raw_val

    if days_left is not None:
        if days_left < 0:
            status = "expired"
        elif days_left < 15:
            status = "expiring"

    # Extract concise issuer organization or CN for display
    issuer_short = issuer
    m_org = re.search(r"O\s*=\s*([^,/]+)", issuer)
    m_cn = re.search(r"CN\s*=\s*([^,/]+)", issuer)
    if m_org:
        issuer_short = m_org.group(1).strip()
    elif m_cn:
        issuer_short = m_cn.group(1).strip()

    return {
        "status": status,
        "issuer": issuer_short,
        "issuer_full": issuer,
        "subject": subject,
        "not_before": not_before,
        "not_after": not_after,
        "days_left": days_left,
        "sans": sans,
    }


def _find_cached_acme_cert(domain: str) -> bytes | None:
    acme_dir = MOX_DIR / "data" / "acme"
    if not acme_dir.exists():
        return None
    dom = domain.lower()
    candidates = [
        p for p in acme_dir.rglob("*")
        if p.is_file() and (p.name.lower() == dom or p.name.lower().startswith(dom + "+") or p.name.lower() == f"{dom}.pem")
    ]
    for p in candidates:
        try:
            data = p.read_bytes()
            if b"BEGIN CERTIFICATE" in data:
                return data
        except Exception:
            continue
    return None


def _mox_public_https_ips() -> list[str]:
    """Read listener IPs with WebserverHTTPS enabled from mox.conf (Mox binds public IP, not 127.0.0.1)."""
    mox_conf = MOX_DIR / "config" / "mox.conf"
    if not mox_conf.exists():
        return ["127.0.0.1"]
    ips: list[str] = []
    in_listeners = False
    cur_ips: list[str] = []
    in_ips = False
    in_https = False
    cur_https = False

    def flush() -> None:
        nonlocal cur_ips, cur_https
        if cur_https:
            for ip in cur_ips:
                if ip not in ips:
                    ips.append(ip)
        cur_ips = []
        cur_https = False

    for raw in mox_conf.read_text(encoding="utf-8", errors="ignore").splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip("\t"))
        stripped = raw.strip()
        if indent == 0:
            if in_listeners:
                flush()
            in_listeners = stripped == "Listeners:"
            in_ips = in_https = False
            continue
        if not in_listeners:
            continue
        if indent == 1 and stripped.endswith(":"):
            flush()
            in_ips = in_https = False
        elif indent == 2:
            in_ips = stripped == "IPs:"
            in_https = stripped == "WebserverHTTPS:"
        elif indent == 3:
            if in_ips and stripped.startswith("- "):
                ip = stripped[2:].strip()
                if ip == "0.0.0.0":
                    ip = "127.0.0.1"
                elif ip == "::":
                    ip = "::1"
                cur_ips.append(ip)
            elif in_https and stripped.startswith("Enabled:"):
                cur_https = stripped.split(":", 1)[1].strip().lower() == "true"
    if in_listeners:
        flush()
    if "127.0.0.1" not in ips:
        ips.append("127.0.0.1")
    return ips


def inspect_site_ssl(domain: str, live: bool = False, timeout: float = 4.0) -> dict:
    """Inspect a website's TLS certificate from Mox ACME cache or live Mox HTTPS listener."""
    if live:
        last_err = ""
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        for target_ip in _mox_public_https_ips():
            try:
                with socket.create_connection((target_ip, 443), timeout=timeout) as sock:
                    with ctx.wrap_socket(sock, server_hostname=domain) as ssock:
                        der = ssock.getpeercert(binary_form=True)
                        if der:
                            info = parse_x509_info(der, form="DER")
                            info["source"] = "live"
                            return info
            except Exception as e:
                if not last_err or not isinstance(e, ConnectionRefusedError):
                    last_err = str(e)
        cached = _find_cached_acme_cert(domain)
        if cached:
            info = parse_x509_info(cached, form="PEM")
            info["source"] = "cache"
            return info
        return {
            "status": "pending",
            "source": "none",
            "days_left": None,
            "issuer": "",
            "not_after": "",
            "sans": [],
            "error": last_err,
        }

    cached = _find_cached_acme_cert(domain)
    if cached:
        info = parse_x509_info(cached, form="PEM")
        info["source"] = "cache"
        return info
    return {
        "status": "pending",
        "source": "none",
        "days_left": None,
        "issuer": "",
        "not_after": "",
        "sans": [],
    }


_SERVER_IP_CACHE: tuple[float, str] = (0.0, "")


def _is_global_ip(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip).is_global
    except ValueError:
        return False


def resolve_server_ip() -> str:
    """Return configured server_ip, or auto-detect the public IP from Mox or api.ipify.org."""
    global _SERVER_IP_CACHE
    configured = str(CFG.get("server_ip", "")).strip()
    if configured and configured not in ("127.0.0.1", "::1", "0.0.0.0"):
        return configured
    # Prefer a public IP directly from Mox's WebserverHTTPS listener (no external call)
    for ip in _mox_public_https_ips():
        if _is_global_ip(ip):
            return ip
    now = time.time()
    cached_ts, cached_ip = _SERVER_IP_CACHE
    if cached_ip and (now - cached_ts) < 3600:
        return cached_ip
    try:
        with urllib.request.urlopen("https://api.ipify.org", timeout=3) as resp:
            ip = resp.read().decode("utf-8").strip()
            if _is_global_ip(ip):
                _SERVER_IP_CACHE = (now, ip)
                return ip
    except Exception:
        pass
    for ip in _mox_public_https_ips():
        if ip not in ("127.0.0.1", "::1", "0.0.0.0"):
            return ip
    return configured or "127.0.0.1"


def check_domain_dns(domain: str) -> dict:
    server_ip = resolve_server_ip()
    ips: list[str] = []
    error = ""
    try:
        infos = socket.getaddrinfo(domain, 443, type=socket.SOCK_STREAM)
        seen: set[str] = set()
        for info in infos:
            ip = info[4][0]
            if ip not in seen:
                seen.add(ip)
                ips.append(ip)
    except Exception as e:
        error = str(e)
    return {
        "ips": ips,
        "expected_ip": server_ip,
        "points_here": bool(server_ip and server_ip in ips),
        "error": error,
    }


def _short_dns_host(fqdn: str, domain: str) -> str:
    h = fqdn.strip().rstrip(".").lower()
    d = domain.strip().rstrip(".").lower()
    if h == d:
        return "@"
    suffix = "." + d
    if h.endswith(suffix):
        return h[:-len(suffix)]
    return h


def _dns_purpose(rtype: str, host: str, value: str) -> tuple[str, bool]:
    """Return (plain-English description, is_optional)."""
    v = value.lower()
    if rtype == "MX":
        return "Routes incoming mail to your server", False
    if rtype == "TXT":
        if v.startswith("v=spf1"):
            return "Authorizes this server to send mail (SPF)", False
        if v.startswith("v=dkim1"):
            return "Cryptographic mail signing key (DKIM)", False
        if v.startswith("v=dmarc1"):
            return "Policy for failed SPF/DKIM (DMARC)", False
        if v.startswith("v=stsv1"):
            return "Enforces TLS for incoming mail (MTA-STS)", False
        if v.startswith("v=tlsrptv1"):
            return "TLS failure reporting (TLSRPT)", True
    if rtype == "CNAME":
        if host.startswith("mta-sts"):
            return "MTA-STS policy host", False
        if host.startswith("autoconfig"):
            return "Thunderbird auto-setup", True
    if rtype == "SRV":
        if value.startswith("0 0 "):
            return "Explicitly disables insecure/POP3 port", True
        return "Auto-discovery for mail apps", True
    if rtype == "TLSA":
        return "DANE TLS pinning (requires DNSSEC)", True
    if rtype == "CAA":
        return "Restricts TLS issuance to Let's Encrypt", True
    if rtype in ("A", "AAAA"):
        return "Points hostname to server IP", False
    return "", False


def parse_mox_dns_records(raw_text: str, domain: str) -> list[dict]:
    """Parse `mox config dnsrecords` BIND zone output into registrar-ready copy/paste records."""
    records: list[dict] = []
    lines = raw_text.splitlines()
    i = 0
    while i < len(lines):
        raw = lines[i]
        i += 1
        stripped = raw.strip()
        if not stripped or stripped.startswith("$TTL"):
            continue
        commented_optional = False
        if stripped.startswith(";;"):
            # Commented-out optional TLSA records
            stripped = stripped.lstrip(";").strip()
            commented_optional = True
        elif stripped.startswith(";"):
            continue

        # Multi-line TXT ( ... ) block (e.g. DKIM)
        if "(" in stripped and ")" not in stripped:
            buf = [stripped]
            while i < len(lines):
                nxt = lines[i].strip()
                i += 1
                buf.append(nxt)
                if ")" in nxt:
                    break
            joined = " ".join(buf)
            m = re.match(r"^(\S+)\s+(?:IN\s+)?([A-Z]+)\s+\((.*)\)$", joined)
            if not m:
                continue
            fqdn, rtype, body = m.group(1), m.group(2), m.group(3)
            quoted = re.findall(r'"([^"]*)"', body)
            val = "".join(quoted) if quoted else body.strip()
        else:
            m = re.match(r"^(\S+)\s+(?:IN\s+)?([A-Z]+)\s+(.+)$", stripped)
            if not m:
                continue
            fqdn, rtype, body = m.group(1), m.group(2), m.group(3).strip()
            if rtype == "TXT":
                quoted = re.findall(r'"([^"]*)"', body)
                val = "".join(quoted) if quoted else body.strip('"')
            else:
                val = body.rstrip(".") if rtype in ("CNAME", "MX", "SRV") and not body.endswith(" .") else body

        host = _short_dns_host(fqdn, domain)
        purpose, opt = _dns_purpose(rtype, host, val)
        # Handle MX priority cleanly
        priority = ""
        if rtype == "MX":
            pm = re.match(r"^(\d+)\s+(.+)$", val)
            if pm:
                priority = pm.group(1)
                val = pm.group(2).rstrip(".")
        records.append({
            "type": rtype,
            "host": host,
            "fqdn": fqdn.rstrip("."),
            "value": val,
            "priority": priority,
            "purpose": purpose,
            "optional": commented_optional or opt,
        })
    return records


def parse_mox_dnscheck_summary(raw_text: str) -> dict:
    """Summarize `mox config dnscheck` output into easy-to-scan status items."""
    issues: list[str] = []
    warnings: list[str] = []
    for line in raw_text.splitlines():
        s = line.strip()
        if not s:
            continue
        low = s.lower()
        if low.startswith("error") or "mismatch" in low or "does not match" in low or "not found" in low or "missing" in low or "nxdomain" in low or "fail" in low:
            issues.append(s)
        elif low.startswith("warn") or "not dnssec" in low:
            warnings.append(s)
    status = "ok" if not issues and not warnings else ("error" if issues else "warn")
    return {
        "status": status,
        "issues": issues[:12],
        "warnings": warnings[:8],
    }


def parse_mox_domains() -> list[dict]:
    domains: list[dict] = []
    if not DOMAINS_CONF.exists():
        return domains
    in_domains = False
    current: dict | None = None
    for raw in DOMAINS_CONF.read_text().splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip("\t"))
        stripped = raw.strip()
        if indent == 0:
            if stripped == "Domains:":
                in_domains = True
            else:
                in_domains = False
                if current:
                    domains.append(current)
                    current = None
            continue
        if not in_domains:
            continue
        if indent == 1 and stripped.endswith(":"):
            if current:
                domains.append(current)
            name = stripped[:-1].strip()
            current = {"name": name, "disabled": False, "client_settings_domain": ""}
        elif indent == 2 and current:
            if stripped.startswith("Disabled:"):
                current["disabled"] = stripped.split(":", 1)[1].strip().lower() == "true"
            elif stripped.startswith("ClientSettingsDomain:"):
                current["client_settings_domain"] = stripped.split(":", 1)[1].strip()
    if current:
        domains.append(current)
    return domains


def _decode_mime_header(value: str | None) -> str:
    if not value:
        return ""
    try:
        parts = email.header.decode_header(value)
        out = []
        for chunk, enc in parts:
            if isinstance(chunk, bytes):
                out.append(chunk.decode(enc or "utf-8", errors="replace"))
            else:
                out.append(chunk)
        return "".join(out).strip()
    except Exception:
        return str(value).strip()


def parse_email_message(raw_bytes: bytes, uid: str = "", flags: list[str] | None = None) -> dict:
    """Parse raw RFC822 message bytes into clean JSON-safe text/HTML bodies and attachment metadata."""
    msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
    text_parts: list[str] = []
    html_parts: list[str] = []
    attachments: list[dict] = []
    att_idx = 0

    def walk_part(part: email.message.Message) -> None:
        nonlocal att_idx
        if part.is_multipart():
            for sub in part.iter_parts():
                walk_part(sub)
            return
        disp = (part.get_content_disposition() or "").lower()
        filename = part.get_filename()
        ctype = (part.get_content_type() or "application/octet-stream").lower()
        payload = part.get_payload(decode=True) or b""
        if disp == "attachment" or filename:
            attachments.append({
                "index": att_idx,
                "filename": _decode_mime_header(filename) or f"attachment-{att_idx + 1}",
                "content_type": ctype,
                "size": len(payload),
            })
            att_idx += 1
        elif ctype == "text/plain":
            charset = part.get_content_charset() or "utf-8"
            text_parts.append(payload.decode(charset, errors="replace"))
        elif ctype == "text/html":
            charset = part.get_content_charset() or "utf-8"
            html_parts.append(payload.decode(charset, errors="replace"))
        elif disp == "inline" and ctype.startswith("image/"):
            attachments.append({
                "index": att_idx,
                "filename": f"inline-{att_idx + 1}.{ctype.split('/')[-1]}",
                "content_type": ctype,
                "size": len(payload),
            })
            att_idx += 1

    walk_part(msg)
    return {
        "uid": str(uid),
        "flags": list(flags or []),
        "subject": _decode_mime_header(msg.get("Subject")) or "(no subject)",
        "from": _decode_mime_header(msg.get("From")),
        "to": _decode_mime_header(msg.get("To")),
        "cc": _decode_mime_header(msg.get("Cc")),
        "date": str(msg.get("Date") or ""),
        "message_id": str(msg.get("Message-ID") or ""),
        "references": str(msg.get("References") or ""),
        "text_body": "\n".join(text_parts),
        "html_body": "\n".join(html_parts),
        "attachments": attachments,
    }


def extract_email_attachment(raw_bytes: bytes, idx: int) -> tuple[str, str, bytes]:
    msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
    cur = 0

    def walk(part: email.message.Message) -> tuple[str, str, bytes] | None:
        nonlocal cur
        if part.is_multipart():
            for sub in part.iter_parts():
                res = walk(sub)
                if res is not None:
                    return res
            return None
        disp = (part.get_content_disposition() or "").lower()
        filename = part.get_filename()
        ctype = (part.get_content_type() or "application/octet-stream").lower()
        if disp == "attachment" or filename or (disp == "inline" and ctype.startswith("image/")):
            if cur == idx:
                payload = part.get_payload(decode=True) or b""
                safe_name = os.path.basename(_decode_mime_header(filename) or f"attachment-{idx + 1}")
                return safe_name, ctype, payload
            cur += 1
        return None

    found = walk(msg)
    if found is None:
        raise ValueError("Attachment not found.")
    return found


def ensure_mox_ctl_link() -> None:
    """Mox `admin imapserve` expects config/ctl; symlink to ../data/ctl if missing."""
    data_ctl = MOX_DIR / "data" / "ctl"
    cfg_ctl = MOX_DIR / "config" / "ctl"
    if data_ctl.exists() and not cfg_ctl.exists():
        try:
            cfg_ctl.symlink_to("../data/ctl")
        except Exception:
            pass


def _valid_webmail_address(address: str) -> str:
    addr = address.strip().lower()
    if "@" not in addr:
        raise ValueError("Invalid email address.")
    mail = list_mox_mail()
    all_addrs = {a.lower() for acc in mail["accounts"] for a in acc["addresses"] if "@" in a and not a.startswith("@")}
    if addr not in all_addrs:
        raise ValueError(f"Address '{addr}' is not configured in Mox.")
    return addr


def _imap_quote(name: str) -> str:
    if any(ch in name for ch in ("\r", "\n", "\x00")):
        raise ValueError("Invalid mailbox name.")
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _parse_imap_list_line(raw: bytes) -> tuple[list[str], str] | None:
    line = raw.decode("utf-8", errors="replace").strip()
    m = re.match(r'^\(([^)]*)\)\s+(?:"[^"]*"|NIL)\s+(.+)$', line)
    if not m:
        return None
    flags = [f.strip() for f in m.group(1).split() if f.strip()]
    name = m.group(2).strip()
    if name.startswith('"') and name.endswith('"'):
        name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return flags, name


def _parse_imap_flags(meta: bytes) -> list[str]:
    m = re.search(rb"FLAGS\s*\(([^)]*)\)", meta)
    if not m:
        return []
    return [f.decode("utf-8", errors="ignore") for f in m.group(1).split() if f]


def find_mox_ctl_socket() -> Path:
    for candidate in (MOX_DIR / "data" / "ctl", MOX_DIR / "config" / "ctl"):
        if candidate.exists():
            return candidate
    raise RuntimeError(f"Mox control socket not found under {MOX_DIR}/data/ctl")


class _MoxCtlIMAP4(imaplib.IMAP4):
    """Direct Unix-socket IMAP4 client for Mox's data/ctl `imapserve` protocol.

    Avoids `mox admin imapserve`'s 4 KB bufio bug that discards the buffered
    `* PREAUTH ...` greeting when `ok\\n` and the greeting arrive together.
    """

    def __init__(self, ctl_path: Path, address: str, timeout: float = 30.0) -> None:
        self._ctl_path = str(ctl_path)
        self._preauth_address = address
        super().__init__(host="", port=0, timeout=timeout)

    def open(self, host: str = "", port: int = 0, timeout: float | None = None) -> None:
        self.host = self._ctl_path
        self.port = 0
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout if timeout is not None else 30.0)
        try:
            sock.connect(self._ctl_path)
            sock.sendall(f"imapserve\n{self._preauth_address}\n".encode("utf-8"))
            # Read exactly up to the first '\n' one byte at a time so any
            # coalesced `* PREAUTH ...` bytes stay unread in the kernel buffer.
            def _readline_exact() -> str:
                buf = bytearray()
                while True:
                    ch = sock.recv(1)
                    if not ch:
                        raise RuntimeError("Mox control socket closed before replying.")
                    if ch == b"\n":
                        return buf.decode("utf-8", errors="replace").strip()
                    if len(buf) > 4096:
                        raise RuntimeError("Unexpected response from Mox control socket.")
                    buf.extend(ch)

            reply = _readline_exact()
            # Mox v0.0.18+ sends a `ctlv0\n` protocol banner before `ok\n`.
            if reply == "ctlv0":
                reply = _readline_exact()
            if reply != "ok":
                raise RuntimeError(f"Mox imapserve error: {reply or 'empty response'}")
            self.sock = sock
            self.file = sock.makefile("rb")
        except Exception:
            try:
                sock.close()
            except Exception:
                pass
            raise


@contextmanager
def open_mox_imap(address: str, timeout: float = 30.0):
    ctl_path = find_mox_ctl_socket()
    conn = _MoxCtlIMAP4(ctl_path, address, timeout=timeout)
    try:
        yield conn
    finally:
        try:
            conn.logout()
        except Exception:
            try:
                conn.shutdown()
            except Exception:
                pass


def webmail_list_folders(address: str) -> list[dict]:
    order = {"Inbox": 0, "Drafts": 1, "Sent": 2, "Archive": 3, "Junk": 4, "Trash": 5}
    folders: list[dict] = []
    with open_mox_imap(address) as m:
        typ, data = m.list()
        if typ != "OK":
            raise RuntimeError("Failed to list mailboxes.")
        for raw in data or []:
            if not isinstance(raw, bytes):
                continue
            parsed = _parse_imap_list_line(raw)
            if not parsed:
                continue
            flags, name = parsed
            total = unread = 0
            st_typ, st_data = m.status(_imap_quote(name), "(MESSAGES UNSEEN)")
            if st_typ == "OK" and st_data and isinstance(st_data[0], bytes):
                sline = st_data[0].decode("utf-8", errors="ignore")
                mm = re.search(r"MESSAGES\s+(\d+)", sline)
                mu = re.search(r"UNSEEN\s+(\d+)", sline)
                total = int(mm.group(1)) if mm else 0
                unread = int(mu.group(1)) if mu else 0
            folders.append({"name": name, "flags": flags, "total": total, "unread": unread})
    folders.sort(key=lambda f: (order.get(f["name"], 50), f["name"].lower()))
    return folders


def _message_sort_ts(msg_date: str, meta: bytes) -> float:
    """Return Unix timestamp preferring IMAP INTERNALDATE (true arrival time), falling back to Date header."""
    im = re.search(rb'INTERNALDATE\s+"([^"]+)"', meta)
    if im:
        try:
            dt = email.utils.parsedate_to_datetime(im.group(1).decode("ascii", errors="ignore"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except Exception:
            pass
    if msg_date:
        try:
            dt = email.utils.parsedate_to_datetime(msg_date)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except Exception:
            pass
    return 0.0


def webmail_list_messages(address: str, folder: str, limit: int = 30, offset: int = 0, search: str = "") -> dict:
    limit = max(1, min(100, limit))
    offset = max(0, offset)
    with open_mox_imap(address) as m:
        typ, _ = m.select(_imap_quote(folder), readonly=True)
        if typ != "OK":
            raise ValueError(f"Mailbox '{folder}' not found.")
        if search.strip():
            q = _imap_quote(search.strip())
            st, uid_data = m.uid("SEARCH", "TEXT", q)
            if st != "OK":
                st, uid_data = m.uid("SEARCH", "ALL")
        else:
            st, uid_data = m.uid("SEARCH", "ALL")
        all_uids = [
            u for u in (uid_data[0].decode("ascii", errors="ignore").split() if st == "OK" and uid_data and uid_data[0] else [])
            if u.isdigit()
        ]
        # RFC 3501 does not guarantee SEARCH returns UIDs sorted ascending — sort numerically newest first.
        all_uids.sort(key=int, reverse=True)
        total = len(all_uids)
        page_uids = all_uids[offset:offset + limit]
        messages: list[dict] = []
        if page_uids:
            uid_set = ",".join(page_uids)
            ft, fdata = m.uid(
                "FETCH",
                uid_set,
                "(UID FLAGS INTERNALDATE BODY.PEEK[HEADER.FIELDS (SUBJECT FROM TO DATE MESSAGE-ID)] BODYSTRUCTURE)",
            )
            if ft == "OK" and fdata:
                for item in fdata:
                    if not isinstance(item, tuple) or len(item) < 2:
                        continue
                    meta, hdr_bytes = item[0], item[1]
                    um = re.search(rb"UID\s+(\d+)", meta)
                    if not um:
                        continue
                    uid_s = um.group(1).decode("ascii")
                    flags = _parse_imap_flags(meta)
                    hdr = email.message_from_bytes(hdr_bytes, policy=email.policy.default)
                    date_s = str(hdr.get("Date") or "")
                    has_att = b'"attachment"' in meta.lower() or b'"ATTACHMENT"' in meta
                    messages.append({
                        "uid": uid_s,
                        "flags": flags,
                        "seen": "\\Seen" in flags,
                        "flagged": "\\Flagged" in flags,
                        "subject": _decode_mime_header(hdr.get("Subject")) or "(no subject)",
                        "from": _decode_mime_header(hdr.get("From")),
                        "to": _decode_mime_header(hdr.get("To")),
                        "date": date_s,
                        "has_attachment": has_att,
                        "_ts": _message_sort_ts(date_s, meta),
                    })
                messages.sort(key=lambda x: (x["_ts"], int(x["uid"])), reverse=True)
                for msg in messages:
                    msg.pop("_ts", None)
        return {"folder": folder, "messages": messages, "total": total, "limit": limit, "offset": offset}


def _fetch_raw_message(m: imaplib.IMAP4, folder: str, uid: str, mark_seen: bool = False) -> tuple[bytes, list[str]]:
    if not uid.isdigit():
        raise ValueError("Invalid message UID.")
    typ, _ = m.select(_imap_quote(folder), readonly=not mark_seen)
    if typ != "OK":
        raise ValueError(f"Mailbox '{folder}' not found.")
    fetch_cmd = "(FLAGS BODY[])" if mark_seen else "(FLAGS BODY.PEEK[])"
    ft, fdata = m.uid("FETCH", uid, fetch_cmd)
    if ft != "OK" or not fdata:
        raise ValueError("Message not found.")
    for item in fdata:
        if isinstance(item, tuple) and len(item) >= 2:
            return item[1], _parse_imap_flags(item[0])
    raise ValueError("Message not found.")


def _build_outbound_message(from_addr: str, to_addr: str, subject: str, body: str, cc: str = "", in_reply_to: str = "", references: str = "") -> email.message.EmailMessage:
    msg = email.message.EmailMessage()
    msg["From"] = from_addr
    msg["To"] = to_addr
    if cc.strip():
        msg["Cc"] = cc.strip()
    msg["Subject"] = subject.strip() or "(no subject)"
    msg["Date"] = email.utils.formatdate(localtime=True)
    msg["Message-ID"] = email.utils.make_msgid(domain=from_addr.split("@", 1)[1])
    if in_reply_to.strip():
        msg["In-Reply-To"] = in_reply_to.strip()
    if references.strip():
        msg["References"] = references.strip()
    msg.set_content(body)
    return msg


def webmail_send_message(from_addr: str, password: str, to_addr: str, subject: str, body: str, cc: str = "", in_reply_to: str = "", references: str = "") -> dict:
    if not password:
        raise ValueError("Mailbox password is required to send email.")
    if not to_addr.strip():
        raise ValueError("Recipient (To) is required.")
    msg = _build_outbound_message(from_addr, to_addr.strip(), subject, body, cc, in_reply_to, references)
    raw = msg.as_bytes()
    rcpts = [addr for _, addr in email.utils.getaddresses([to_addr, cc]) if addr]
    if not rcpts:
        raise ValueError("No valid recipient email addresses found.")

    sent_via = ""
    last_err = ""
    # 1. Try SMTPS (465) on Mox's listener IP
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    for host_ip in _mox_public_https_ips():
        try:
            with smtplib.SMTP_SSL(host_ip, 465, timeout=15, context=ctx) as smtp:
                smtp.login(from_addr, password)
                smtp.sendmail(from_addr, rcpts, raw)
            sent_via = "smtps"
            break
        except smtplib.SMTPAuthenticationError:
            raise ValueError("Authentication failed — check the mailbox password.")
        except Exception as e:
            last_err = str(e)

    # 2. Fallback: Mox WebAPIHTTP on localhost (works even without public TLS cert)
    if not sent_via:
        try:
            auth_b64 = base64.b64encode(f"{from_addr}:{password}".encode("utf-8")).decode("ascii")
            payload = json.dumps({
                "From": [{"Address": from_addr}],
                "To": [{"Address": r} for r in rcpts],
                "Subject": msg["Subject"],
                "Text": body,
            }).encode("utf-8")
            req = urllib.request.Request(
                "http://127.0.0.1/webapi/v0/Send",
                data=payload,
                headers={"Content-Type": "application/json", "Authorization": f"Basic {auth_b64}"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                resp.read()
            sent_via = "webapi"
        except Exception as e:
            raise RuntimeError(f"Failed to send email ({last_err or e}).")

    # Save a copy to Sent via IMAP PREAUTH
    try:
        with open_mox_imap(from_addr) as m:
            m.append(_imap_quote("Sent"), "(\\Seen)", imaplib.Time2Internaldate(time.time()), raw)
    except Exception:
        pass
    return {"ok": True, "via": sent_via, "message_id": msg["Message-ID"]}


def list_mox_aliases() -> list[dict]:
    domains = parse_mox_domains()
    aliases: list[dict] = []
    for dm in domains:
        dname = dm["name"]
        code, out, _ = mox_cmd(["config", "alias", "list", dname])
        if code != 0 or not out.strip():
            continue
        for line in out.splitlines():
            alias_addr = line.strip().split()[0] if line.strip() else ""
            if not alias_addr or "@" not in alias_addr:
                continue
            pc, pout, _ = mox_cmd(["config", "alias", "print", alias_addr])
            members: list[str] = []
            post_public = False
            if pc == 0:
                in_members = False
                for pl in pout.splitlines():
                    ps = pl.strip()
                    if not ps:
                        continue
                    if ps.startswith("# postpublic "):
                        post_public = ps.split()[-1].lower() == "true"
                    elif ps == "# members:":
                        in_members = True
                    elif ps.startswith("#"):
                        in_members = False
                    elif in_members and "@" in ps:
                        members.append(ps)
            aliases.append({
                "alias": alias_addr,
                "domain": dname,
                "addresses": members,
                "post_public": post_public,
            })
    return aliases


def parse_mox_queue(raw_text: str) -> list[dict]:
    items: list[dict] = []
    cur: dict | None = None
    for raw in raw_text.splitlines():
        s = raw.strip()
        if not s or s.lower() in ("messages:", "(none)"):
            continue
        if s.startswith("- "):
            if cur:
                items.append(cur)
            first = s[2:].strip()
            parts = first.split()
            qid = parts[0].rstrip(":") if parts else ""
            cur = {"id": qid, "summary": first, "details": [], "hold": "hold" in first.lower()}
        elif cur is not None:
            cur["details"].append(s)
            if "hold" in s.lower() and "true" in s.lower():
                cur["hold"] = True
    if cur:
        items.append(cur)
    return items


def parse_mox_suppressions(raw_text: str) -> list[dict]:
    items: list[dict] = []
    for raw in raw_text.splitlines():
        s = raw.strip()
        if not s or s.lower().startswith("suppressions") or s.lower() == "(none)":
            continue
        parts = s.split("\t") if "\t" in s else s.split(None, 5)
        if len(parts) >= 2:
            items.append({
                "account": parts[0].strip(),
                "address": parts[1].strip(),
                "manual": parts[2].strip() if len(parts) > 2 else "",
                "added": parts[3].strip() if len(parts) > 3 else "",
                "base_address": parts[4].strip() if len(parts) > 4 else "",
                "reason": parts[5].strip() if len(parts) > 5 else "",
            })
    return items


def list_mox_mail() -> dict:
    domains = parse_mox_domains()
    code, out, _ = mox_cmd(["config", "account", "list"])
    accounts: list[dict] = []
    if code == 0:
        for acc in [x.strip() for x in out.splitlines() if x.strip()]:
            ac, aout, _ = mox_cmd(["config", "account", "addresses", acc])
            addrs = [x.strip() for x in aout.splitlines() if x.strip()] if ac == 0 else []
            accounts.append({"name": acc, "addresses": addrs})
    return {"domains": domains, "accounts": accounts, "primary_domain": PRIMARY_MAIL_DOMAIN}


def validate_domain(domain: str, allow_reserved: bool = False) -> str:
    d = domain.strip().lower().rstrip(".")
    if not DOMAIN_RE.match(d):
        raise ValueError("Invalid domain name.")
    if not allow_reserved and d in RESERVED_DOMAINS:
        raise ValueError(f"Domain '{d}' is reserved for mail/panel services.")
    return d


def render_nginx_vhost(site: dict) -> str:
    domain = site["domain"]
    stype = site["type"]
    root = site["root"]
    proxy_url = site["proxy_url"]

    header = f"""# Managed by ShivPanel — do not edit manually
server {{
    listen 127.0.0.1:{NGINX_INTERNAL_PORT};
    server_name {domain};

    client_max_body_size 32M;
    add_header X-Frame-Options SAMEORIGIN always;
    add_header X-Content-Type-Options nosniff always;

    access_log /var/log/nginx/{domain}.access.log;
    error_log  /var/log/nginx/{domain}.error.log;
"""
    if stype == "proxy":
        body = f"""
    location / {{
        proxy_pass {proxy_url};
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_read_timeout 120s;
    }}
}}
"""
    elif stype == "php":
        body = f"""
    root {root};
    index index.php index.html index.htm;

    location / {{
        try_files $uri $uri/ /index.php?$query_string;
    }}

    location ~ \\.php$ {{
        try_files $uri =404;
        fastcgi_split_path_info ^(.+?\\.php)(/.*)$;
        fastcgi_pass unix:{PHP_SOCK};
        fastcgi_index index.php;
        include fastcgi_params;
        fastcgi_param SCRIPT_FILENAME $document_root$fastcgi_script_name;
        fastcgi_param PATH_INFO $fastcgi_path_info;
        fastcgi_param HTTPS on;
        fastcgi_param HTTP_X_FORWARDED_PROTO https;
    }}

    location ~ /\\.(?!well-known) {{
        deny all;
    }}
}}
"""
    else:
        body = f"""
    root {root};
    index index.html index.htm;

    location / {{
        try_files $uri $uri/ =404;
    }}

    location ~ /\\.(?!well-known) {{
        deny all;
    }}
}}
"""
    return header + body


def write_nginx_vhosts(sites: list[dict]) -> None:
    NGINX_AVAIL.mkdir(parents=True, exist_ok=True)
    use_symlinks = NGINX_ENABLED is not None and NGINX_ENABLED != NGINX_AVAIL
    if use_symlinks and NGINX_ENABLED is not None:
        NGINX_ENABLED.mkdir(parents=True, exist_ok=True)
        managed_names = {f"sp-{s['domain']}.conf" for s in sites}
        for p in list(NGINX_ENABLED.glob("sp-*.conf")):
            if p.name not in managed_names:
                p.unlink(missing_ok=True)
        for p in list(NGINX_AVAIL.glob("sp-*.conf")):
            if p.name not in managed_names:
                p.unlink(missing_ok=True)
        for s in sites:
            avail = NGINX_AVAIL / f"sp-{s['domain']}.conf"
            enabled = NGINX_ENABLED / f"sp-{s['domain']}.conf"
            avail.write_text(render_nginx_vhost(s))
            if s["enabled"]:
                if not enabled.exists():
                    enabled.symlink_to(avail)
            else:
                enabled.unlink(missing_ok=True)
    else:
        # conf.d / http.d style: write only enabled sites directly to the included dir
        active_names = {f"sp-{s['domain']}.conf" for s in sites if s["enabled"]}
        for p in list(NGINX_AVAIL.glob("sp-*.conf")):
            if p.name not in active_names:
                p.unlink(missing_ok=True)
        for s in sites:
            if s["enabled"]:
                (NGINX_AVAIL / f"sp-{s['domain']}.conf").write_text(render_nginx_vhost(s))


def update_mox_webhandlers(conf_text: str, sites: list[dict], nginx_port: int | None = None) -> str:
    port = NGINX_INTERNAL_PORT if nginx_port is None else nginx_port
    pattern = re.compile(
        rf"\n?{re.escape(START_MARKER)}.*?{re.escape(END_MARKER)}\n?", re.DOTALL
    )
    cleaned = re.sub(pattern, "\n", conf_text).rstrip("\n")

    active_sites = [s for s in sites if s["enabled"]]
    block_lines: list[str] = []
    if active_sites:
        block_lines = [START_MARKER]
        for s in active_sites:
            block_lines.extend([
                "\t-",
                f"\t\tLogName: sp-{s['domain']}",
                f"\t\tDomain: {s['domain']}",
                "\t\tPathRegexp: ^/",
                "\t\tCompress: true",
                "\t\tWebForward:",
                f"\t\t\tURL: http://127.0.0.1:{port}",
            ])
        block_lines.append(END_MARKER)

    lines = cleaned.splitlines()
    wh_idx = next((i for i, ln in enumerate(lines) if ln.rstrip() == "WebHandlers:"), None)
    if wh_idx is not None:
        # Insert at the END of WebHandlers: (before the next top-level key or EOF)
        # so core /panel/, /admin/, and /webmail/ handlers match before any site's ^/ rule.
        insert_at = wh_idx + 1
        for i in range(wh_idx + 1, len(lines)):
            ln = lines[i]
            if not ln.strip():
                continue
            if ln.startswith(("\t", " ")):
                insert_at = i + 1
                continue
            if ln.lstrip().startswith("#"):
                if ln.strip() == "# <<< SHIVPANEL_CORE_END":
                    insert_at = i + 1
                continue
            break
        if active_sites:
            new_lines = lines[:insert_at] + block_lines + lines[insert_at:]
        else:
            new_lines = lines
        return "\n".join(new_lines) + "\n"
    if active_sites:
        return cleaned + "\nWebHandlers:\n" + "\n".join(block_lines) + "\n"
    return cleaned + "\nWebHandlers:\n"


def sync_nginx_and_mox() -> None:
    with db_connect() as conn:
        rows = conn.execute(
            "SELECT domain, type, root, proxy_url, enabled, created_at FROM sites ORDER BY domain"
        ).fetchall()
    sites = [dict(r) for r in rows]

    write_nginx_vhosts(sites)

    code, out, err = run_cmd(["nginx", "-t"])
    if code != 0:
        raise RuntimeError(f"Nginx config test failed: {err or out}")
    service_action(NGINX_SERVICE, "reload")

    if not DOMAINS_CONF.exists():
        return

    new_conf = update_mox_webhandlers(DOMAINS_CONF.read_text(), sites, NGINX_INTERNAL_PORT)

    backup = DOMAINS_CONF.with_suffix(".conf.spbak")
    shutil.copy2(DOMAINS_CONF, backup)
    try:
        DOMAINS_CONF.write_text(new_conf)
        try:
            shutil.chown(DOMAINS_CONF, user="mox", group="root")
            os.chmod(DOMAINS_CONF, 0o640)
        except Exception:
            pass
        code, out, err = mox_cmd(["config", "test"])
        if code != 0:
            raise RuntimeError(f"Mox config test failed: {err or out}")
    except Exception:
        shutil.copy2(backup, DOMAINS_CONF)
        raise
    finally:
        backup.unlink(missing_ok=True)

    def _delayed_mox_restart() -> None:
        time.sleep(0.8)
        service_action(MOX_SERVICE, "restart", timeout=20)

    threading.Thread(target=_delayed_mox_restart, daemon=True).start()


def safe_site_path(domain: str, rel_path: str) -> Path:
    base = (WEB_ROOT_BASE / domain).resolve()
    if not base.exists():
        raise ValueError("Site directory not found.")
    rel = rel_path.lstrip("/")
    target = (base / rel).resolve()
    if target != base and not str(target).startswith(str(base) + os.sep):
        raise ValueError("Invalid path outside site directory.")
    return target


def validate_chmod_mode(raw: str) -> int:
    s = raw.strip()
    if not re.match(r"^0?[0-7]{3}$", s):
        raise ValueError("Mode must be a 3-digit octal value (e.g. 644 or 755).")
    return int(s, 8)


def safe_unzip(zip_path: Path, dest_dir: Path, base_dir: Path, max_bytes: int = 50 * 1024 * 1024) -> int:
    """Safely extract a zip archive preventing Zip-Slip traversal and huge expansions."""
    dest_resolved = dest_dir.resolve()
    base_resolved = base_dir.resolve()
    total_size = 0
    extracted = 0
    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = zf.infolist()
        for info in infos:
            member_name = info.filename
            if member_name.startswith("/") or "\\" in member_name:
                raise ValueError(f"Unsafe zip entry path: {member_name}")
            target = (dest_resolved / member_name).resolve()
            if target != base_resolved and not str(target).startswith(str(base_resolved) + os.sep):
                raise ValueError(f"Zip-Slip path rejected: {member_name}")
            if target != dest_resolved and not str(target).startswith(str(dest_resolved) + os.sep):
                raise ValueError(f"Zip entry escapes destination directory: {member_name}")
            total_size += info.file_size
            if total_size > max_bytes:
                raise ValueError("Archive exceeds 50 MB uncompressed safety limit.")
        for info in infos:
            member_name = info.filename
            if not member_name or member_name == ".":
                continue
            target = (dest_resolved / member_name).resolve()
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                chown_web(target)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                chown_web(target)
                extracted += 1
    return extracted


TEXT_EXTS = {
    ".php", ".html", ".htm", ".css", ".js", ".mjs", ".cjs", ".ts", ".json", ".xml", ".svg",
    ".txt", ".md", ".csv", ".ini", ".conf", ".env", ".yml", ".yaml", ".toml", ".sh", ".py",
    ".sql", ".htaccess", ".log", ".gitignore", ".lock",
}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".avif"}


def safe_db_path(name: str) -> Path:
    clean = name.strip().lower()
    if clean.endswith(".db"):
        clean = clean[:-3]
    if not DBNAME_RE.match(clean):
        raise ValueError("Invalid database name (use a-z, 0-9, -, _).")
    return DB_DIR / f"{clean}.db"


SQL_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
SQL_TYPES = {"INTEGER", "TEXT", "REAL", "BLOB", "NUMERIC"}


def quote_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def validate_sql_ident(name: str, kind: str = "identifier") -> str:
    s = name.strip()
    if not SQL_IDENT_RE.match(s):
        raise ValueError(f"Invalid {kind} name (use A-Z, a-z, 0-9, _; must not start with a digit).")
    return s


def sqlite_table_columns(conn: sqlite3.Connection, table: str) -> list[dict]:
    rows = conn.execute(f"PRAGMA table_info({quote_ident(table)})").fetchall()
    if not rows:
        raise ValueError(f"Table '{table}' not found.")
    return [
        {
            "cid": r[0],
            "name": r[1],
            "type": r[2] or "",
            "notnull": bool(r[3]),
            "default": r[4],
            "pk": int(r[5]),
        }
        for r in rows
    ]


def sqlite_table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? AND name NOT LIKE 'sqlite_%'",
        (table,),
    ).fetchone()
    return row is not None


def _format_cell(val):
    if isinstance(val, (bytes, bytearray)):
        return f"<BLOB {len(val)}B>"
    return val


def sqlite_create_table_sql(table: str, columns: list[dict]) -> str:
    tname = validate_sql_ident(table, "table")
    if not columns or not isinstance(columns, list):
        raise ValueError("At least one column is required.")
    col_defs: list[str] = []
    pk_cols: list[str] = []
    for col in columns:
        cname = validate_sql_ident(str(col.get("name", "")), "column")
        ctype = str(col.get("type", "TEXT")).strip().upper()
        if ctype not in SQL_TYPES:
            raise ValueError(f"Unsupported column type '{ctype}'.")
        is_pk = bool(col.get("pk"))
        is_ai = bool(col.get("autoincrement")) and is_pk and ctype == "INTEGER"
        is_nn = bool(col.get("notnull")) and not is_pk
        default_val = col.get("default")
        parts = [quote_ident(cname), ctype]
        if is_ai:
            parts.append("PRIMARY KEY AUTOINCREMENT")
        elif is_pk:
            pk_cols.append(cname)
        if is_nn:
            parts.append("NOT NULL")
        if default_val is not None and str(default_val).strip() != "":
            d = str(default_val).strip()
            if re.match(r"^-?\d+(?:\.\d+)?$", d) or d.upper() in ("NULL", "CURRENT_TIMESTAMP", "CURRENT_DATE", "CURRENT_TIME"):
                parts.append(f"DEFAULT {d}")
            else:
                parts.append("DEFAULT '" + d.replace("'", "''") + "'")
        col_defs.append(" ".join(parts))
    if len(pk_cols) == 1 and not any("PRIMARY KEY AUTOINCREMENT" in cd for cd in col_defs):
        col_defs = [
            (cd + " PRIMARY KEY" if cd.startswith(quote_ident(pk_cols[0]) + " ") else cd)
            for cd in col_defs
        ]
    elif len(pk_cols) > 1:
        col_defs.append("PRIMARY KEY (" + ", ".join(quote_ident(c) for c in pk_cols) + ")")
    return f"CREATE TABLE {quote_ident(tname)} ({', '.join(col_defs)})"


def list_sqlite_dbs() -> list[dict]:
    DB_DIR.mkdir(parents=True, exist_ok=True)
    result = []
    for p in sorted(DB_DIR.glob("*.db")):
        tables = 0
        try:
            with sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=3) as c:
                row = c.execute(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchone()
                tables = int(row[0]) if row else 0
        except Exception:
            pass
        result.append({
            "name": p.stem,
            "filename": p.name,
            "path": str(p),
            "size": p.stat().st_size,
            "tables": tables,
            "modified": int(p.stat().st_mtime),
        })
    return result


def starter_html(domain: str) -> str:
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{domain}</title>
  <style>
    body {{ font-family: system-ui, sans-serif; display: grid; place-items: center; min-height: 100vh; margin: 0; background: #0f172a; color: #e2e8f0; }}
    .card {{ background: #1e293b; border: 1px solid #334155; padding: 2rem 2.5rem; border-radius: 14px; text-align: center; max-width: 440px; }}
    h1 {{ margin: 0 0 .5rem; font-size: 1.5rem; }}
    p {{ margin: 0; color: #94a3b8; line-height: 1.5; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>{domain}</h1>
    <p>Static site served via Nginx + Mox HTTPS. Edit files from {CFG['panel_name']}.</p>
  </div>
</body>
</html>
"""


def starter_php(domain: str) -> str:
    return f"""<?php
header('Content-Type: text/html; charset=utf-8');
?><!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{domain}</title>
  <style>
    body {{ font-family: system-ui, sans-serif; display: grid; place-items: center; min-height: 100vh; margin: 0; background: #0f172a; color: #e2e8f0; }}
    .card {{ background: #1e293b; border: 1px solid #334155; padding: 2rem 2.5rem; border-radius: 14px; text-align: center; max-width: 460px; }}
    h1 {{ margin: 0 0 .5rem; font-size: 1.5rem; }}
    p {{ margin: .35rem 0; color: #94a3b8; }}
    code {{ color: #818cf8; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>{domain}</h1>
    <p>Powered by Nginx + <code>PHP <?= htmlspecialchars(PHP_VERSION) ?></code> + Mox HTTPS</p>
    <p>SQLite3 available: <code><?= extension_loaded('sqlite3') ? 'yes' : 'no' ?></code></p>
  </div>
</body>
</html>
"""


class PanelHandler(BaseHTTPRequestHandler):
    server_version = f"ShivPanel/{APP_VERSION}"

    def log_message(self, format: str, *args) -> None:
        sys.stderr.write(f"[{self.log_date_time_string()}] {self.client_ip()} {format % args}\n")

    def client_ip(self) -> str:
        xff = self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
        return xff or self.client_address[0]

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
        if length > MAX_UPLOAD_BYTES * 2:
            raise ValueError("Request body too large.")
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def send_json(self, data: dict | list, status: int = 200, extra_headers: dict[str, str] | None = None) -> None:
        payload = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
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
            stored = get_meta("api_key_hash")
            if stored and hmac.compare_digest(digest, stored):
                return True, "api"
            return False, ""
        cookie_hdr = self.headers.get("Cookie", "")
        if cookie_hdr:
            c = SimpleCookie()
            c.load(cookie_hdr)
            if SESSION_COOKIE in c and verify_session(c[SESSION_COOKIE].value):
                return True, "cookie"
        return False, ""

    def require_auth(self, write: bool = False) -> bool:
        ok, mode = self.is_authenticated()
        if not ok:
            self.send_json({"error": "Unauthorized"}, 401)
            return False
        if write and mode == "cookie" and self.headers.get("X-Panel-CSRF") != "1":
            self.send_json({"error": "Missing CSRF header"}, 403)
            return False
        return True

    def check_rate_limit(self, ip: str) -> bool:
        now = time.time()
        window = [t for t in LOGIN_ATTEMPTS.get(ip, []) if now - t < 300]
        LOGIN_ATTEMPTS[ip] = window
        return len(window) < 10

    def record_login_failure(self, ip: str) -> None:
        LOGIN_ATTEMPTS.setdefault(ip, []).append(time.time())

    def handle_dispatch(self, method: str) -> None:
        path, qs = self.normalized_path()
        try:
            if method == "GET" and path in ("/", "/index.html"):
                html = STATIC_INDEX.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(html)
                return

            if method == "GET" and path == "/api/config":
                self.send_json({
                    "panel_name": CFG["panel_name"],
                    "panel_domain": CFG["panel_domain"],
                    "mail_host": CFG["mail_host"],
                    "server_ip": resolve_server_ip(),
                    "php_version": PHP_VER,
                    "db_dir": str(DB_DIR),
                    "nginx_port": NGINX_INTERNAL_PORT,
                    "web_user": WEB_USER,
                    "version": APP_VERSION,
                })
                return

            if method == "POST" and path == "/api/login":
                ip = self.client_ip()
                if not self.check_rate_limit(ip):
                    self.send_json({"error": "Too many attempts. Try again in 5 minutes."}, 429)
                    return
                body = self.read_json()
                pw = str(body.get("password", ""))
                if verify_password(pw, get_meta("password_hash")):
                    token = sign_session("admin")
                    cookie = f"{SESSION_COOKIE}={token}; Path=/panel; HttpOnly; Secure; SameSite=Strict; Max-Age={SESSION_TTL}"
                    self.send_json({"ok": True}, 200, {"Set-Cookie": cookie})
                else:
                    self.record_login_failure(ip)
                    time.sleep(0.3)
                    self.send_json({"error": "Invalid password."}, 401)
                return

            if method == "POST" and path == "/api/logout":
                cookie = f"{SESSION_COOKIE}=; Path=/panel; HttpOnly; Secure; SameSite=Strict; Max-Age=0"
                self.send_json({"ok": True}, 200, {"Set-Cookie": cookie})
                return

            if method == "GET" and path == "/api/me":
                ok, mode = self.is_authenticated()
                self.send_json({"authenticated": ok, "mode": mode})
                return

            if method == "GET" and path == "/api/status":
                if not self.require_auth():
                    return
                stats = get_system_stats()
                mail = list_mox_mail()
                with db_connect() as conn:
                    site_count = conn.execute("SELECT COUNT(*) FROM sites").fetchone()[0]
                stats["counts"] = {
                    "mail_domains": len(mail["domains"]),
                    "mail_accounts": len(mail["accounts"]),
                    "sites": site_count,
                    "databases": len(list_sqlite_dbs()),
                    "cron_jobs": len(list_cron_jobs()),
                }
                self.send_json(stats)
                return

            # ---------- MAIL (MOX) ----------
            if method == "GET" and path == "/api/mail":
                if not self.require_auth():
                    return
                self.send_json(list_mox_mail())
                return

            if method == "POST" and path == "/api/mail/domains":
                if not self.require_auth(write=True):
                    return
                body = self.read_json()
                domain = validate_domain(str(body.get("domain", "")), allow_reserved=True)
                account = str(body.get("account", "admin")).strip().lower()
                if not ACCOUNT_RE.match(account):
                    raise ValueError("Invalid postmaster account name.")
                code, out, err = mox_cmd(["config", "domain", "add", domain, account])
                if code != 0:
                    raise RuntimeError(err.strip() or out.strip() or "Failed to add domain.")
                _, dns_out, _ = mox_cmd(["config", "dnsrecords", domain])
                self.send_json({"ok": True, "domain": domain, "dns_records": dns_out})
                return

            m = re.match(r"^/api/mail/domains/([^/]+)/toggle$", path)
            if method == "POST" and m:
                if not self.require_auth(write=True):
                    return
                domain = validate_domain(urllib.parse.unquote(m.group(1)), allow_reserved=True)
                body = self.read_json()
                action = "enable" if body.get("enabled") else "disable"
                code, out, err = mox_cmd(["config", "domain", action, domain])
                if code != 0:
                    raise RuntimeError(err.strip() or out.strip())
                self.send_json({"ok": True})
                return

            m = re.match(r"^/api/mail/domains/([^/]+)/dns$", path)
            if method == "GET" and m:
                if not self.require_auth():
                    return
                domain = validate_domain(urllib.parse.unquote(m.group(1)), allow_reserved=True)
                _, recs, rec_err = mox_cmd(["config", "dnsrecords", domain])
                _, chk, chk_err = mox_cmd(["config", "dnscheck", domain], timeout=30)
                raw_recs = recs or rec_err
                raw_chk = chk or chk_err
                self.send_json({
                    "domain": domain,
                    "records": raw_recs,
                    "parsed_records": parse_mox_dns_records(raw_recs, domain),
                    "check": raw_chk,
                    "check_summary": parse_mox_dnscheck_summary(raw_chk),
                })
                return

            m = re.match(r"^/api/mail/domains/([^/]+)$", path)
            if method == "DELETE" and m:
                if not self.require_auth(write=True):
                    return
                domain = validate_domain(urllib.parse.unquote(m.group(1)), allow_reserved=True)
                if PRIMARY_MAIL_DOMAIN and domain == PRIMARY_MAIL_DOMAIN:
                    raise ValueError(f"Refusing to delete primary mail hostname domain {PRIMARY_MAIL_DOMAIN}.")
                code, out, err = mox_cmd(["config", "domain", "rm", domain])
                if code != 0:
                    raise RuntimeError(err.strip() or out.strip())
                self.send_json({"ok": True})
                return

            if method == "POST" and path == "/api/mail/accounts":
                if not self.require_auth(write=True):
                    return
                body = self.read_json()
                account = str(body.get("account", "")).strip().lower()
                email = str(body.get("email", "")).strip().lower()
                password = str(body.get("password", "")).strip()
                if not ACCOUNT_RE.match(account):
                    raise ValueError("Invalid account name (a-z, 0-9, ., _, -).")
                if "@" not in email:
                    raise ValueError("Invalid email address.")
                lp, dom = email.split("@", 1)
                if not LOCALPART_RE.match(lp):
                    raise ValueError("Invalid email local part.")
                validate_domain(dom, allow_reserved=True)
                if len(password) < 8:
                    raise ValueError("Password must be at least 8 characters.")
                code, out, err = mox_cmd(["config", "account", "add", account, f"{lp}@{dom}"])
                if code != 0:
                    raise RuntimeError(err.strip() or out.strip())
                pcode, pout, perr = mox_cmd(["setaccountpassword", account], stdin_text=password + "\n")
                if pcode != 0:
                    raise RuntimeError(perr.strip() or pout.strip())
                self.send_json({"ok": True, "account": account, "email": f"{lp}@{dom}"})
                return

            m = re.match(r"^/api/mail/accounts/([^/]+)/password$", path)
            if method == "POST" and m:
                if not self.require_auth(write=True):
                    return
                account = urllib.parse.unquote(m.group(1)).strip().lower()
                if not ACCOUNT_RE.match(account):
                    raise ValueError("Invalid account name.")
                body = self.read_json()
                password = str(body.get("password", "")).strip()
                if len(password) < 8:
                    raise ValueError("Password must be at least 8 characters.")
                code, out, err = mox_cmd(["setaccountpassword", account], stdin_text=password + "\n")
                if code != 0:
                    raise RuntimeError(err.strip() or out.strip())
                self.send_json({"ok": True})
                return

            m = re.match(r"^/api/mail/accounts/([^/]+)$", path)
            if method == "DELETE" and m:
                if not self.require_auth(write=True):
                    return
                account = urllib.parse.unquote(m.group(1)).strip().lower()
                if not ACCOUNT_RE.match(account):
                    raise ValueError("Invalid account name.")
                if account == "admin":
                    raise ValueError("Refusing to delete the postmaster 'admin' account.")
                code, out, err = mox_cmd(["config", "account", "rm", account])
                if code != 0:
                    raise RuntimeError(err.strip() or out.strip())
                self.send_json({"ok": True})
                return

            if method == "POST" and path == "/api/mail/addresses":
                if not self.require_auth(write=True):
                    return
                body = self.read_json()
                address = str(body.get("address", "")).strip().lower()
                account = str(body.get("account", "")).strip().lower()
                if not ACCOUNT_RE.match(account):
                    raise ValueError("Invalid account name.")
                if "@" not in address:
                    raise ValueError("Use user@domain or @domain (for catch-all).")
                lp, dom = address.split("@", 1)
                if lp and not LOCALPART_RE.match(lp):
                    raise ValueError("Invalid email local part.")
                validate_domain(dom, allow_reserved=True)
                code, out, err = mox_cmd(["config", "address", "add", f"{lp}@{dom}", account])
                if code != 0:
                    raise RuntimeError(err.strip() or out.strip())
                self.send_json({"ok": True})
                return

            if method == "DELETE" and path == "/api/mail/addresses":
                if not self.require_auth(write=True):
                    return
                body = self.read_json()
                address = str(body.get("address", "")).strip().lower()
                if "@" not in address:
                    raise ValueError("Invalid address.")
                lp, dom = address.split("@", 1)
                if lp and not LOCALPART_RE.match(lp):
                    raise ValueError("Invalid local part.")
                validate_domain(dom, allow_reserved=True)
                code, out, err = mox_cmd(["config", "address", "rm", f"{lp}@{dom}"])
                if code != 0:
                    raise RuntimeError(err.strip() or out.strip())
                self.send_json({"ok": True})
                return

            m = re.match(r"^/api/mail/accounts/([^/]+)/toggle$", path)
            if method == "POST" and m:
                if not self.require_auth(write=True):
                    return
                account = urllib.parse.unquote(m.group(1)).strip().lower()
                if not ACCOUNT_RE.match(account):
                    raise ValueError("Invalid account name.")
                body = self.read_json()
                if body.get("enabled"):
                    code, out, err = mox_cmd(["config", "account", "enable", account])
                else:
                    if account == "admin":
                        raise ValueError("Refusing to disable the postmaster 'admin' account.")
                    reason = " ".join(str(body.get("reason", "Disabled by administrator")).splitlines()).strip()[:120]
                    code, out, err = mox_cmd(["config", "account", "disable", account, reason])
                if code != 0:
                    raise RuntimeError(err.strip() or out.strip())
                self.send_json({"ok": True})
                return

            # ---------- MAIL ALIASES / LISTS ----------
            if method == "GET" and path == "/api/mail/aliases":
                if not self.require_auth():
                    return
                self.send_json({"aliases": list_mox_aliases()})
                return

            if method == "POST" and path == "/api/mail/aliases":
                if not self.require_auth(write=True):
                    return
                body = self.read_json()
                alias_addr = str(body.get("alias", "")).strip().lower()
                if "@" not in alias_addr:
                    raise ValueError("Alias must be an email address (e.g. team@example.com).")
                lp, dom = alias_addr.split("@", 1)
                if not LOCALPART_RE.match(lp):
                    raise ValueError("Invalid alias local part.")
                validate_domain(dom, allow_reserved=True)
                raw_members = body.get("addresses") or []
                if isinstance(raw_members, str):
                    raw_members = [x.strip() for x in re.split(r"[,\s]+", raw_members) if x.strip()]
                members = []
                for mem in raw_members:
                    ma = str(mem).strip().lower()
                    if "@" not in ma:
                        raise ValueError(f"Invalid member address: {ma}")
                    mlp, mdom = ma.split("@", 1)
                    if not LOCALPART_RE.match(mlp):
                        raise ValueError(f"Invalid member local part: {ma}")
                    validate_domain(mdom, allow_reserved=True)
                    members.append(f"{mlp}@{mdom}")
                if not members:
                    raise ValueError("Provide at least one destination member address.")
                code, out, err = mox_cmd(["config", "alias", "add", f"{lp}@{dom}", *members])
                if code != 0:
                    raise RuntimeError(err.strip() or out.strip())
                self.send_json({"ok": True})
                return

            if method == "DELETE" and path == "/api/mail/aliases":
                if not self.require_auth(write=True):
                    return
                body = self.read_json()
                alias_addr = str(body.get("alias", "")).strip().lower()
                if "@" not in alias_addr:
                    raise ValueError("Invalid alias address.")
                lp, dom = alias_addr.split("@", 1)
                if not LOCALPART_RE.match(lp):
                    raise ValueError("Invalid alias local part.")
                validate_domain(dom, allow_reserved=True)
                code, out, err = mox_cmd(["config", "alias", "rm", f"{lp}@{dom}"])
                if code != 0:
                    raise RuntimeError(err.strip() or out.strip())
                self.send_json({"ok": True})
                return

            if path == "/api/mail/aliases/members" and method in ("POST", "DELETE"):
                if not self.require_auth(write=True):
                    return
                body = self.read_json()
                alias_addr = str(body.get("alias", "")).strip().lower()
                member = str(body.get("address", "")).strip().lower()
                for a in (alias_addr, member):
                    if "@" not in a:
                        raise ValueError(f"Invalid email address: {a}")
                    alp, adom = a.split("@", 1)
                    if not LOCALPART_RE.match(alp):
                        raise ValueError(f"Invalid email local part: {a}")
                    validate_domain(adom, allow_reserved=True)
                sub = "addaddr" if method == "POST" else "rmaddr"
                code, out, err = mox_cmd(["config", "alias", sub, alias_addr, member])
                if code != 0:
                    raise RuntimeError(err.strip() or out.strip())
                self.send_json({"ok": True})
                return

            # ---------- MAIL QUEUE ----------
            if method == "GET" and path == "/api/mail/queue":
                if not self.require_auth():
                    return
                code, out, err = mox_cmd(["queue", "list"])
                raw = out if code == 0 else (err or out)
                self.send_json({"items": parse_mox_queue(raw), "raw": raw, "ok": code == 0})
                return

            if method == "POST" and path == "/api/mail/queue/action":
                if not self.require_auth(write=True):
                    return
                body = self.read_json()
                action = str(body.get("action", "")).strip().lower()
                qid = str(body.get("id", "")).strip()
                if qid and not qid.isdigit():
                    raise ValueError("Invalid queue message ID.")
                if action == "retry":
                    args = ["queue", "schedule", "-now", *(["-ids", qid] if qid else []), "0s"]
                elif action in ("hold", "unhold", "drop", "fail"):
                    args = ["queue", action, *(["-ids", qid] if qid else [])]
                else:
                    raise ValueError("Unsupported queue action.")
                code, out, err = mox_cmd(args)
                if code != 0:
                    raise RuntimeError(err.strip() or out.strip())
                self.send_json({"ok": True, "output": (out or err).strip()})
                return

            m = re.match(r"^/api/mail/queue/(\d+)/dump$", path)
            if method == "GET" and m:
                if not self.require_auth():
                    return
                code, out, err = mox_cmd(["queue", "dump", m.group(1)])
                if code != 0:
                    raise RuntimeError(err.strip() or out.strip())
                self.send_json({"id": m.group(1), "dump": out})
                return

            # ---------- MAIL SUPPRESSIONS ----------
            if method == "GET" and path == "/api/mail/suppressions":
                if not self.require_auth():
                    return
                code, out, err = mox_cmd(["queue", "suppress", "list"])
                raw = out if code == 0 else (err or out)
                self.send_json({"items": parse_mox_suppressions(raw), "raw": raw, "ok": code == 0})
                return

            if method == "POST" and path == "/api/mail/suppressions":
                if not self.require_auth(write=True):
                    return
                body = self.read_json()
                account = str(body.get("account", "")).strip().lower()
                address = str(body.get("address", "")).strip().lower()
                reason = " ".join(str(body.get("reason", "Manually suppressed")).splitlines()).strip()[:120]
                if not ACCOUNT_RE.match(account):
                    raise ValueError("Invalid account name.")
                if "@" not in address:
                    raise ValueError("Invalid email address.")
                alp, adom = address.split("@", 1)
                if not LOCALPART_RE.match(alp):
                    raise ValueError("Invalid email local part.")
                validate_domain(adom, allow_reserved=True)
                code, out, err = mox_cmd(["queue", "suppress", "add", "-reason", reason, account, address])
                if code != 0:
                    raise RuntimeError(err.strip() or out.strip())
                self.send_json({"ok": True})
                return

            if method == "DELETE" and path == "/api/mail/suppressions":
                if not self.require_auth(write=True):
                    return
                body = self.read_json()
                account = str(body.get("account", "")).strip().lower()
                address = str(body.get("address", "")).strip().lower()
                if not ACCOUNT_RE.match(account):
                    raise ValueError("Invalid account name.")
                if "@" not in address:
                    raise ValueError("Invalid email address.")
                code, out, err = mox_cmd(["queue", "suppress", "remove", account, address])
                if code != 0:
                    raise RuntimeError(err.strip() or out.strip())
                self.send_json({"ok": True})
                return

            # ---------- MAIL SERVER ACTIONS ----------
            if method == "GET" and path == "/api/mail/server":
                if not self.require_auth():
                    return
                vc, vout, verr = mox_cmd(["version"])
                tc, tout, terr = mox_cmd(["config", "test"])
                self.send_json({
                    "version": (vout or verr).strip(),
                    "config_ok": tc == 0,
                    "config_output": (tout or terr).strip(),
                })
                return

            if method == "POST" and path == "/api/mail/server/action":
                if not self.require_auth(write=True):
                    return
                body = self.read_json()
                action = str(body.get("action", "")).strip().lower()
                if action == "configtest":
                    code, out, err = mox_cmd(["config", "test"])
                elif action == "retrain":
                    code, out, err = mox_cmd(["retrain"], timeout=60)
                elif action == "checkupdate":
                    code, out, err = mox_cmd(["checkupdate"], timeout=30)
                else:
                    raise ValueError("Unsupported server action.")
                self.send_json({"ok": code == 0, "output": (out + "\n" + err).strip()})
                return

            # ---------- NATIVE WEBMAIL (MOX IMAP PREAUTH) ----------
            if method == "GET" and path == "/api/webmail/accounts":
                if not self.require_auth():
                    return
                mail = list_mox_mail()
                addrs = []
                for acc in mail["accounts"]:
                    for ad in acc["addresses"]:
                        if "@" in ad and not ad.startswith("@"):
                            addrs.append({"account": acc["name"], "address": ad})
                self.send_json({"accounts": addrs})
                return

            if method == "GET" and path == "/api/webmail/folders":
                if not self.require_auth():
                    return
                addr = _valid_webmail_address(qs.get("address", [""])[0])
                self.send_json({"address": addr, "folders": webmail_list_folders(addr)})
                return

            if method == "GET" and path == "/api/webmail/messages":
                if not self.require_auth():
                    return
                addr = _valid_webmail_address(qs.get("address", [""])[0])
                folder = qs.get("folder", ["Inbox"])[0]
                limit = int(qs.get("limit", ["30"])[0] or 30)
                offset = int(qs.get("offset", ["0"])[0] or 0)
                search = qs.get("search", [""])[0]
                self.send_json(webmail_list_messages(addr, folder, limit, offset, search))
                return

            if method == "GET" and path == "/api/webmail/message":
                if not self.require_auth():
                    return
                addr = _valid_webmail_address(qs.get("address", [""])[0])
                folder = qs.get("folder", ["Inbox"])[0]
                uid = qs.get("uid", [""])[0]
                with open_mox_imap(addr) as m:
                    raw, flags = _fetch_raw_message(m, folder, uid, mark_seen=True)
                self.send_json(parse_email_message(raw, uid=uid, flags=flags))
                return

            if method == "GET" and path == "/api/webmail/attachment":
                if not self.require_auth():
                    return
                addr = _valid_webmail_address(qs.get("address", [""])[0])
                folder = qs.get("folder", ["Inbox"])[0]
                uid = qs.get("uid", [""])[0]
                idx = int(qs.get("idx", ["0"])[0])
                with open_mox_imap(addr) as m:
                    raw, _ = _fetch_raw_message(m, folder, uid, mark_seen=False)
                fname, ctype, payload = extract_email_attachment(raw, idx)
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return

            if method == "POST" and path == "/api/webmail/flags":
                if not self.require_auth(write=True):
                    return
                body = self.read_json()
                addr = _valid_webmail_address(str(body.get("address", "")))
                folder = str(body.get("folder", "Inbox"))
                uid = str(body.get("uid", ""))
                flag = str(body.get("flag", ""))
                if flag not in ("\\Seen", "\\Flagged", "\\Answered"):
                    raise ValueError("Unsupported flag.")
                if not uid.isdigit():
                    raise ValueError("Invalid UID.")
                op = "+FLAGS.SILENT" if body.get("value") else "-FLAGS.SILENT"
                with open_mox_imap(addr) as m:
                    m.select(_imap_quote(folder), readonly=False)
                    m.uid("STORE", uid, op, f"({flag})")
                self.send_json({"ok": True})
                return

            if method == "POST" and path == "/api/webmail/move":
                if not self.require_auth(write=True):
                    return
                body = self.read_json()
                addr = _valid_webmail_address(str(body.get("address", "")))
                folder = str(body.get("folder", "Inbox"))
                dest = str(body.get("dest", "Trash"))
                uid = str(body.get("uid", ""))
                if not uid.isdigit():
                    raise ValueError("Invalid UID.")
                with open_mox_imap(addr) as m:
                    m.select(_imap_quote(folder), readonly=False)
                    st, _ = m.uid("MOVE", uid, _imap_quote(dest))
                    if st != "OK":
                        m.uid("COPY", uid, _imap_quote(dest))
                        m.uid("STORE", uid, "+FLAGS.SILENT", "(\\Deleted)")
                        m.expunge()
                self.send_json({"ok": True})
                return

            if method == "POST" and path == "/api/webmail/delete":
                if not self.require_auth(write=True):
                    return
                body = self.read_json()
                addr = _valid_webmail_address(str(body.get("address", "")))
                folder = str(body.get("folder", "Inbox"))
                uid = str(body.get("uid", ""))
                if not uid.isdigit():
                    raise ValueError("Invalid UID.")
                with open_mox_imap(addr) as m:
                    m.select(_imap_quote(folder), readonly=False)
                    if folder.lower() == "trash":
                        m.uid("STORE", uid, "+FLAGS.SILENT", "(\\Deleted)")
                        m.expunge()
                    else:
                        st, _ = m.uid("MOVE", uid, _imap_quote("Trash"))
                        if st != "OK":
                            m.uid("COPY", uid, _imap_quote("Trash"))
                            m.uid("STORE", uid, "+FLAGS.SILENT", "(\\Deleted)")
                            m.expunge()
                self.send_json({"ok": True})
                return

            if method == "POST" and path == "/api/webmail/draft":
                if not self.require_auth(write=True):
                    return
                body = self.read_json()
                addr = _valid_webmail_address(str(body.get("address", "")))
                msg = _build_outbound_message(
                    addr,
                    str(body.get("to", "")),
                    str(body.get("subject", "")),
                    str(body.get("body", "")),
                    str(body.get("cc", "")),
                )
                with open_mox_imap(addr) as m:
                    m.append(_imap_quote("Drafts"), "(\\Draft \\Seen)", imaplib.Time2Internaldate(time.time()), msg.as_bytes())
                self.send_json({"ok": True})
                return

            if method == "POST" and path == "/api/webmail/send":
                if not self.require_auth(write=True):
                    return
                body = self.read_json()
                addr = _valid_webmail_address(str(body.get("address", "")))
                res = webmail_send_message(
                    addr,
                    str(body.get("password", "")),
                    str(body.get("to", "")),
                    str(body.get("subject", "")),
                    str(body.get("body", "")),
                    str(body.get("cc", "")),
                    str(body.get("in_reply_to", "")),
                    str(body.get("references", "")),
                )
                self.send_json(res)
                return

            # ---------- WEBSITES ----------
            if method == "GET" and path == "/api/sites":
                if not self.require_auth():
                    return
                with db_connect() as conn:
                    rows = conn.execute(
                        "SELECT domain, type, root, proxy_url, enabled, created_at FROM sites ORDER BY domain"
                    ).fetchall()
                sites = []
                for r in rows:
                    item = dict(r)
                    cert = inspect_site_ssl(item["domain"], live=False)
                    item["ssl"] = {"status": cert.get("status", "pending"), "days_left": cert.get("days_left")}
                    sites.append(item)
                self.send_json({"sites": sites})
                return

            m = re.match(r"^/api/sites/([^/]+)/ssl$", path)
            if method == "GET" and m:
                if not self.require_auth():
                    return
                domain = validate_domain(urllib.parse.unquote(m.group(1)))
                self.send_json({
                    "domain": domain,
                    "ssl": inspect_site_ssl(domain, live=True, timeout=4.0),
                    "dns": check_domain_dns(domain),
                    "acme": parse_mox_acme(),
                })
                return

            m = re.match(r"^/api/sites/([^/]+)/ssl/check$", path)
            if method == "POST" and m:
                if not self.require_auth(write=True):
                    return
                domain = validate_domain(urllib.parse.unquote(m.group(1)))
                # Connecting with SNI triggers Mox's on-demand ACME issuance/renewal when DNS points here.
                cert = inspect_site_ssl(domain, live=True, timeout=15.0)
                self.send_json({
                    "ok": cert.get("status") in ("active", "expiring"),
                    "domain": domain,
                    "ssl": cert,
                    "dns": check_domain_dns(domain),
                    "acme": parse_mox_acme(),
                })
                return

            if method == "POST" and path == "/api/sites":
                if not self.require_auth(write=True):
                    return
                body = self.read_json()
                domain = validate_domain(str(body.get("domain", "")))
                stype = str(body.get("type", "php")).strip().lower()
                if stype not in ("php", "static", "proxy"):
                    raise ValueError("Type must be php, static, or proxy.")
                proxy_url = ""
                root = str(WEB_ROOT_BASE / domain / "public")
                if stype == "proxy":
                    proxy_url = str(body.get("proxy_url", "")).strip()
                    if not PROXY_RE.match(proxy_url):
                        raise ValueError("Invalid proxy URL (e.g. http://127.0.0.1:3000).")
                    root = ""
                else:
                    pub = Path(root)
                    pub.mkdir(parents=True, exist_ok=True)
                    if stype == "php" and not (pub / "index.php").exists():
                        (pub / "index.php").write_text(starter_php(domain))
                    elif stype == "static" and not (pub / "index.html").exists():
                        (pub / "index.html").write_text(starter_html(domain))
                    for p in [WEB_ROOT_BASE / domain, pub, *pub.iterdir()]:
                        chown_web(p)

                with db_connect() as conn:
                    existing = conn.execute("SELECT domain FROM sites WHERE domain = ?", (domain,)).fetchone()
                    if existing:
                        conn.execute(
                            "UPDATE sites SET type=?, root=?, proxy_url=?, enabled=1 WHERE domain=?",
                            (stype, root, proxy_url, domain),
                        )
                    else:
                        conn.execute(
                            "INSERT INTO sites(domain, type, root, proxy_url, enabled, created_at) VALUES(?,?,?,?,1,?)",
                            (domain, stype, root, proxy_url, int(time.time())),
                        )
                    conn.commit()
                try:
                    sync_nginx_and_mox()
                except Exception:
                    if not existing:
                        with db_connect() as conn:
                            conn.execute("DELETE FROM sites WHERE domain=?", (domain,))
                            conn.commit()
                    raise
                self.send_json({"ok": True, "domain": domain, "type": stype, "root": root, "proxy_url": proxy_url})
                return

            m = re.match(r"^/api/sites/([^/]+)/toggle$", path)
            if method == "POST" and m:
                if not self.require_auth(write=True):
                    return
                domain = validate_domain(urllib.parse.unquote(m.group(1)))
                body = self.read_json()
                enabled = 1 if body.get("enabled") else 0
                with db_connect() as conn:
                    conn.execute("UPDATE sites SET enabled=? WHERE domain=?", (enabled, domain))
                    conn.commit()
                sync_nginx_and_mox()
                self.send_json({"ok": True})
                return

            m = re.match(r"^/api/sites/([^/]+)/files$", path)
            if method == "GET" and m:
                if not self.require_auth():
                    return
                domain = validate_domain(urllib.parse.unquote(m.group(1)))
                rel = qs.get("path", ["public"])[0]
                target = safe_site_path(domain, rel)
                base = (WEB_ROOT_BASE / domain).resolve()
                if not target.is_dir():
                    raise ValueError("Directory not found.")
                entries = []
                for item in sorted(target.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
                    st = item.stat()
                    ext = item.suffix.lower()
                    is_dir = item.is_dir()
                    is_text = (not is_dir) and (ext in TEXT_EXTS or item.name in (".htaccess", ".env", "Dockerfile", "Makefile") or st.st_size == 0)
                    entries.append({
                        "name": item.name,
                        "path": str(item.relative_to(base)),
                        "is_dir": is_dir,
                        "size": st.st_size,
                        "modified": int(st.st_mtime),
                        "mode": format(stat.S_IMODE(st.st_mode), "04o"),
                        "is_zip": (not is_dir) and ext == ".zip",
                        "is_image": (not is_dir) and ext in IMAGE_EXTS,
                        "is_text": is_text,
                    })
                self.send_json({"domain": domain, "path": str(target.relative_to(base)), "entries": entries})
                return

            m = re.match(r"^/api/sites/([^/]+)/file$", path)
            if m:
                domain = validate_domain(urllib.parse.unquote(m.group(1)))
                if method == "GET":
                    if not self.require_auth():
                        return
                    rel = qs.get("path", [""])[0]
                    target = safe_site_path(domain, rel)
                    if not target.is_file():
                        raise ValueError("File not found.")
                    if target.stat().st_size > 2 * 1024 * 1024:
                        raise ValueError("File too large to edit in browser (>2 MB).")
                    self.send_json({"path": rel, "content": target.read_text(encoding="utf-8", errors="replace")})
                    return
                if method == "PUT":
                    if not self.require_auth(write=True):
                        return
                    body = self.read_json()
                    rel = str(body.get("path", "")).strip()
                    content = str(body.get("content", ""))
                    target = safe_site_path(domain, rel)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(content, encoding="utf-8")
                    chown_web(target)
                    self.send_json({"ok": True})
                    return
                if method == "DELETE":
                    if not self.require_auth(write=True):
                        return
                    rel = qs.get("path", [""])[0]
                    target = safe_site_path(domain, rel)
                    base = (WEB_ROOT_BASE / domain).resolve()
                    if target == base or target == base / "public":
                        raise ValueError("Cannot delete site root directory.")
                    if target.is_dir():
                        shutil.rmtree(target)
                    elif target.exists():
                        target.unlink()
                    self.send_json({"ok": True})
                    return

            m = re.match(r"^/api/sites/([^/]+)/mkdir$", path)
            if method == "POST" and m:
                if not self.require_auth(write=True):
                    return
                domain = validate_domain(urllib.parse.unquote(m.group(1)))
                body = self.read_json()
                rel = str(body.get("path", "")).strip()
                target = safe_site_path(domain, rel)
                target.mkdir(parents=True, exist_ok=True)
                chown_web(target)
                self.send_json({"ok": True})
                return

            m = re.match(r"^/api/sites/([^/]+)/upload$", path)
            if method == "POST" and m:
                if not self.require_auth(write=True):
                    return
                domain = validate_domain(urllib.parse.unquote(m.group(1)))
                body = self.read_json()
                rel = str(body.get("path", "")).strip()
                data = base64.b64decode(str(body.get("data_b64", "")))
                if len(data) > MAX_UPLOAD_BYTES:
                    raise ValueError("Upload exceeds 10 MB limit.")
                target = safe_site_path(domain, rel)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                chown_web(target)
                self.send_json({"ok": True, "size": len(data)})
                return

            m = re.match(r"^/api/sites/([^/]+)/download$", path)
            if method == "GET" and m:
                if not self.require_auth():
                    return
                domain = validate_domain(urllib.parse.unquote(m.group(1)))
                rel = qs.get("path", [""])[0]
                inline = qs.get("inline", ["0"])[0] == "1"
                target = safe_site_path(domain, rel)
                if not target.is_file():
                    raise ValueError("File not found.")
                if target.stat().st_size > 50 * 1024 * 1024:
                    raise ValueError("File exceeds 50 MB download limit.")
                ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
                disp = "inline" if inline else "attachment"
                data = target.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Disposition", f'{disp}; filename="{target.name}"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            m = re.match(r"^/api/sites/([^/]+)/rename$", path)
            if method == "POST" and m:
                if not self.require_auth(write=True):
                    return
                domain = validate_domain(urllib.parse.unquote(m.group(1)))
                body = self.read_json()
                src = safe_site_path(domain, str(body.get("from", "")).strip())
                dst = safe_site_path(domain, str(body.get("to", "")).strip())
                base = (WEB_ROOT_BASE / domain).resolve()
                if src == base or src == base / "public":
                    raise ValueError("Cannot rename or move site root directory.")
                if not src.exists():
                    raise ValueError("Source not found.")
                if dst.exists():
                    raise ValueError("Destination already exists.")
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))
                chown_web(dst)
                self.send_json({"ok": True})
                return

            m = re.match(r"^/api/sites/([^/]+)/copy$", path)
            if method == "POST" and m:
                if not self.require_auth(write=True):
                    return
                domain = validate_domain(urllib.parse.unquote(m.group(1)))
                body = self.read_json()
                src = safe_site_path(domain, str(body.get("from", "")).strip())
                dst = safe_site_path(domain, str(body.get("to", "")).strip())
                if not src.exists():
                    raise ValueError("Source not found.")
                if dst.exists():
                    raise ValueError("Destination already exists.")
                dst.parent.mkdir(parents=True, exist_ok=True)
                if src.is_dir():
                    shutil.copytree(src, dst)
                    for p in [dst, *dst.rglob("*")]:
                        chown_web(p)
                else:
                    shutil.copy2(src, dst)
                    chown_web(dst)
                self.send_json({"ok": True})
                return

            m = re.match(r"^/api/sites/([^/]+)/chmod$", path)
            if method == "POST" and m:
                if not self.require_auth(write=True):
                    return
                domain = validate_domain(urllib.parse.unquote(m.group(1)))
                body = self.read_json()
                target = safe_site_path(domain, str(body.get("path", "")).strip())
                if not target.exists():
                    raise ValueError("Target not found.")
                mode = validate_chmod_mode(str(body.get("mode", "")))
                os.chmod(target, mode)
                self.send_json({"ok": True, "mode": format(mode, "04o")})
                return

            m = re.match(r"^/api/sites/([^/]+)/unzip$", path)
            if method == "POST" and m:
                if not self.require_auth(write=True):
                    return
                domain = validate_domain(urllib.parse.unquote(m.group(1)))
                body = self.read_json()
                rel = str(body.get("path", "")).strip()
                zp = safe_site_path(domain, rel)
                if not zp.is_file() or zp.suffix.lower() != ".zip":
                    raise ValueError("Not a .zip file.")
                base = (WEB_ROOT_BASE / domain).resolve()
                count = safe_unzip(zp, zp.parent, base)
                self.send_json({"ok": True, "extracted": count})
                return

            m = re.match(r"^/api/sites/([^/]+)/zip$", path)
            if method == "POST" and m:
                if not self.require_auth(write=True):
                    return
                domain = validate_domain(urllib.parse.unquote(m.group(1)))
                body = self.read_json()
                paths = body.get("paths") or []
                dir_rel = str(body.get("dir", "public")).strip()
                name = os.path.basename(str(body.get("name", "archive.zip")).strip())
                if not name:
                    raise ValueError("Archive name is required.")
                if not name.lower().endswith(".zip"):
                    name += ".zip"
                if not paths:
                    raise ValueError("Select at least one file or folder.")
                dest_dir = safe_site_path(domain, dir_rel)
                zip_target = safe_site_path(domain, f"{dir_rel}/{name}")
                with zipfile.ZipFile(zip_target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    for rel_item in paths:
                        src = safe_site_path(domain, str(rel_item))
                        if not src.exists() or src == zip_target:
                            continue
                        if src.is_dir():
                            for child in src.rglob("*"):
                                if child.is_file() and child != zip_target:
                                    zf.write(child, arcname=str(child.relative_to(dest_dir)))
                        else:
                            zf.write(src, arcname=src.name)
                chown_web(zip_target)
                self.send_json({"ok": True, "name": name, "path": f"{dir_rel}/{name}"})
                return

            m = re.match(r"^/api/sites/([^/]+)/delete-batch$", path)
            if method == "POST" and m:
                if not self.require_auth(write=True):
                    return
                domain = validate_domain(urllib.parse.unquote(m.group(1)))
                body = self.read_json()
                paths = body.get("paths") or []
                base = (WEB_ROOT_BASE / domain).resolve()
                deleted = 0
                for rel_item in paths:
                    target = safe_site_path(domain, str(rel_item))
                    if target == base or target == base / "public":
                        raise ValueError("Cannot delete site root directory.")
                    if target.is_dir():
                        shutil.rmtree(target)
                        deleted += 1
                    elif target.exists():
                        target.unlink()
                        deleted += 1
                self.send_json({"ok": True, "deleted": deleted})
                return

            m = re.match(r"^/api/sites/([^/]+)$", path)
            if method == "DELETE" and m:
                if not self.require_auth(write=True):
                    return
                domain = validate_domain(urllib.parse.unquote(m.group(1)))
                delete_files = qs.get("delete_files", ["0"])[0] == "1"
                with db_connect() as conn:
                    conn.execute("DELETE FROM sites WHERE domain=?", (domain,))
                    conn.commit()
                sync_nginx_and_mox()
                if delete_files:
                    site_dir = WEB_ROOT_BASE / domain
                    if site_dir.exists():
                        shutil.rmtree(site_dir)
                self.send_json({"ok": True})
                return

            # ---------- SQLITE DATABASES ----------
            if method == "GET" and path == "/api/dbs":
                if not self.require_auth():
                    return
                self.send_json({"databases": list_sqlite_dbs(), "dir": str(DB_DIR)})
                return

            if method == "POST" and path == "/api/dbs":
                if not self.require_auth(write=True):
                    return
                body = self.read_json()
                dbp = safe_db_path(str(body.get("name", "")))
                if dbp.exists():
                    raise ValueError("Database already exists.")
                with sqlite3.connect(dbp) as c:
                    c.execute("PRAGMA journal_mode=WAL;")
                    c.commit()
                chown_web(dbp)
                try:
                    os.chmod(dbp, 0o664)
                except Exception:
                    pass
                self.send_json({"ok": True, "name": dbp.stem, "path": str(dbp)})
                return

            m = re.match(r"^/api/dbs/([^/]+)/tables$", path)
            if m:
                dbp = safe_db_path(urllib.parse.unquote(m.group(1)))
                if not dbp.exists():
                    raise ValueError("Database not found.")
                if method == "GET":
                    if not self.require_auth():
                        return
                    tables = []
                    with sqlite3.connect(dbp, timeout=5) as c:
                        rows = c.execute(
                            "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                        ).fetchall()
                        for name, sql in rows:
                            cnt = c.execute(f"SELECT COUNT(*) FROM {quote_ident(name)}").fetchone()[0]
                            tables.append({"name": name, "sql": sql or "", "rows": cnt})
                    self.send_json({"name": dbp.stem, "path": str(dbp), "size": dbp.stat().st_size, "tables": tables})
                    return
                if method == "POST":
                    if not self.require_auth(write=True):
                        return
                    body = self.read_json()
                    ddl = sqlite_create_table_sql(str(body.get("name", "")), body.get("columns") or [])
                    with sqlite3.connect(dbp, timeout=10) as c:
                        c.execute(ddl)
                        c.commit()
                    self.send_json({"ok": True, "sql": ddl})
                    return

            m = re.match(r"^/api/dbs/([^/]+)/table/([^/]+)/schema$", path)
            if method == "GET" and m:
                if not self.require_auth():
                    return
                dbp = safe_db_path(urllib.parse.unquote(m.group(1)))
                table = urllib.parse.unquote(m.group(2))
                if not dbp.exists():
                    raise ValueError("Database not found.")
                with sqlite3.connect(dbp, timeout=5) as c:
                    if not sqlite_table_exists(c, table):
                        raise ValueError(f"Table '{table}' not found.")
                    cols = sqlite_table_columns(c, table)
                    sql_row = c.execute(
                        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
                    ).fetchone()
                    idx_rows = c.execute(f"PRAGMA index_list({quote_ident(table)})").fetchall()
                    indexes = []
                    for ir in idx_rows:
                        icols = [x[2] for x in c.execute(f"PRAGMA index_info({quote_ident(ir[1])})").fetchall()]
                        indexes.append({"name": ir[1], "unique": bool(ir[2]), "columns": icols})
                    row_count = c.execute(f"SELECT COUNT(*) FROM {quote_ident(table)}").fetchone()[0]
                self.send_json({
                    "table": table,
                    "columns": cols,
                    "indexes": indexes,
                    "sql": (sql_row[0] if sql_row else "") or "",
                    "rows": row_count,
                })
                return

            m = re.match(r"^/api/dbs/([^/]+)/table/([^/]+)/rows$", path)
            if m:
                dbp = safe_db_path(urllib.parse.unquote(m.group(1)))
                table = urllib.parse.unquote(m.group(2))
                if not dbp.exists():
                    raise ValueError("Database not found.")
                if method == "GET":
                    if not self.require_auth():
                        return
                    limit = max(1, min(200, int(qs.get("limit", ["50"])[0] or 50)))
                    offset = max(0, int(qs.get("offset", ["0"])[0] or 0))
                    search = qs.get("search", [""])[0].strip()
                    sort_col = qs.get("sort", [""])[0].strip()
                    sort_dir = "DESC" if qs.get("dir", ["asc"])[0].lower() == "desc" else "ASC"
                    with sqlite3.connect(dbp, timeout=5) as c:
                        if not sqlite_table_exists(c, table):
                            raise ValueError(f"Table '{table}' not found.")
                        cols = sqlite_table_columns(c, table)
                        col_names = [col["name"] for col in cols]
                        where_sql = ""
                        params: list = []
                        if search:
                            like = f"%{search}%"
                            where_sql = " WHERE " + " OR ".join(f"CAST({quote_ident(cn)} AS TEXT) LIKE ?" for cn in col_names)
                            params.extend([like] * len(col_names))
                        order_sql = ""
                        if sort_col and sort_col in col_names:
                            order_sql = f" ORDER BY {quote_ident(sort_col)} {sort_dir}"
                        else:
                            order_sql = " ORDER BY rowid ASC"
                        qt = quote_ident(table)
                        total = c.execute(f"SELECT COUNT(*) FROM {qt}{where_sql}", params).fetchone()[0]
                        select_cols = ", ".join(quote_ident(cn) for cn in col_names)
                        raw_rows = c.execute(
                            f"SELECT rowid AS _sp_rowid, {select_cols} FROM {qt}{where_sql}{order_sql} LIMIT ? OFFSET ?",
                            [*params, limit, offset],
                        ).fetchall()
                        rows = [
                            {"rowid": r[0], "values": [_format_cell(v) for v in r[1:]]}
                            for r in raw_rows
                        ]
                    self.send_json({
                        "table": table,
                        "columns": cols,
                        "rows": rows,
                        "total": total,
                        "limit": limit,
                        "offset": offset,
                    })
                    return
                if method == "POST":
                    if not self.require_auth(write=True):
                        return
                    body = self.read_json()
                    values = body.get("values") or {}
                    with sqlite3.connect(dbp, timeout=10) as c:
                        if not sqlite_table_exists(c, table):
                            raise ValueError(f"Table '{table}' not found.")
                        valid_cols = {col["name"] for col in sqlite_table_columns(c, table)}
                        insert_cols = [k for k in values.keys() if k in valid_cols]
                        if not insert_cols:
                            cur = c.execute(f"INSERT INTO {quote_ident(table)} DEFAULT VALUES")
                        else:
                            cols_sql = ", ".join(quote_ident(k) for k in insert_cols)
                            placeholders = ", ".join("?" for _ in insert_cols)
                            cur = c.execute(
                                f"INSERT INTO {quote_ident(table)} ({cols_sql}) VALUES ({placeholders})",
                                [values[k] for k in insert_cols],
                            )
                        c.commit()
                    self.send_json({"ok": True, "rowid": cur.lastrowid})
                    return
                if method == "PUT":
                    if not self.require_auth(write=True):
                        return
                    body = self.read_json()
                    rowid = int(body["rowid"])
                    values = body.get("values") or {}
                    with sqlite3.connect(dbp, timeout=10) as c:
                        if not sqlite_table_exists(c, table):
                            raise ValueError(f"Table '{table}' not found.")
                        valid_cols = {col["name"] for col in sqlite_table_columns(c, table)}
                        upd_cols = [k for k in values.keys() if k in valid_cols]
                        if not upd_cols:
                            raise ValueError("No valid columns to update.")
                        set_sql = ", ".join(f"{quote_ident(k)} = ?" for k in upd_cols)
                        cur = c.execute(
                            f"UPDATE {quote_ident(table)} SET {set_sql} WHERE rowid = ?",
                            [values[k] for k in upd_cols] + [rowid],
                        )
                        c.commit()
                    self.send_json({"ok": True, "changes": cur.rowcount})
                    return
                if method == "DELETE":
                    if not self.require_auth(write=True):
                        return
                    body = self.read_json()
                    rowid = int(body["rowid"])
                    with sqlite3.connect(dbp, timeout=10) as c:
                        if not sqlite_table_exists(c, table):
                            raise ValueError(f"Table '{table}' not found.")
                        cur = c.execute(f"DELETE FROM {quote_ident(table)} WHERE rowid = ?", (rowid,))
                        c.commit()
                    self.send_json({"ok": True, "changes": cur.rowcount})
                    return

            m = re.match(r"^/api/dbs/([^/]+)/table/([^/]+)/column$", path)
            if method == "POST" and m:
                if not self.require_auth(write=True):
                    return
                dbp = safe_db_path(urllib.parse.unquote(m.group(1)))
                table = urllib.parse.unquote(m.group(2))
                if not dbp.exists():
                    raise ValueError("Database not found.")
                body = self.read_json()
                cname = validate_sql_ident(str(body.get("name", "")), "column")
                ctype = str(body.get("type", "TEXT")).strip().upper()
                if ctype not in SQL_TYPES:
                    raise ValueError(f"Unsupported column type '{ctype}'.")
                default_val = body.get("default")
                parts = [quote_ident(cname), ctype]
                if body.get("notnull"):
                    parts.append("NOT NULL")
                if default_val is not None and str(default_val).strip() != "":
                    d = str(default_val).strip()
                    if re.match(r"^-?\d+(?:\.\d+)?$", d) or d.upper() in ("NULL", "CURRENT_TIMESTAMP", "CURRENT_DATE", "CURRENT_TIME"):
                        parts.append(f"DEFAULT {d}")
                    else:
                        parts.append("DEFAULT '" + d.replace("'", "''") + "'")
                with sqlite3.connect(dbp, timeout=10) as c:
                    if not sqlite_table_exists(c, table):
                        raise ValueError(f"Table '{table}' not found.")
                    c.execute(f"ALTER TABLE {quote_ident(table)} ADD COLUMN {' '.join(parts)}")
                    c.commit()
                self.send_json({"ok": True})
                return

            m = re.match(r"^/api/dbs/([^/]+)/table/([^/]+)$", path)
            if method == "DELETE" and m:
                if not self.require_auth(write=True):
                    return
                dbp = safe_db_path(urllib.parse.unquote(m.group(1)))
                table = urllib.parse.unquote(m.group(2))
                if not dbp.exists():
                    raise ValueError("Database not found.")
                with sqlite3.connect(dbp, timeout=10) as c:
                    if not sqlite_table_exists(c, table):
                        raise ValueError(f"Table '{table}' not found.")
                    c.execute(f"DROP TABLE {quote_ident(table)}")
                    c.commit()
                self.send_json({"ok": True})
                return

            m = re.match(r"^/api/dbs/([^/]+)/export$", path)
            if method == "GET" and m:
                if not self.require_auth():
                    return
                dbp = safe_db_path(urllib.parse.unquote(m.group(1)))
                if not dbp.exists():
                    raise ValueError("Database not found.")
                with sqlite3.connect(dbp, timeout=10) as c:
                    dump = "\n".join(c.iterdump()) + "\n"
                data = dump.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/sql; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="{dbp.stem}.sql"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            m = re.match(r"^/api/dbs/([^/]+)/import$", path)
            if method == "POST" and m:
                if not self.require_auth(write=True):
                    return
                dbp = safe_db_path(urllib.parse.unquote(m.group(1)))
                if not dbp.exists():
                    raise ValueError("Database not found.")
                body = self.read_json()
                sql_script = str(body.get("sql", ""))
                if not sql_script.strip():
                    raise ValueError("SQL script is empty.")
                if len(sql_script.encode("utf-8")) > 5 * 1024 * 1024:
                    raise ValueError("SQL import exceeds 5 MB limit.")
                with sqlite3.connect(dbp, timeout=15) as c:
                    c.executescript(sql_script)
                    c.commit()
                self.send_json({"ok": True})
                return

            m = re.match(r"^/api/dbs/([^/]+)/query$", path)
            if method == "POST" and m:
                if not self.require_auth(write=True):
                    return
                dbp = safe_db_path(urllib.parse.unquote(m.group(1)))
                if not dbp.exists():
                    raise ValueError("Database not found.")
                body = self.read_json()
                sql = str(body.get("sql", "")).strip()
                if not sql:
                    raise ValueError("SQL query is empty.")
                with sqlite3.connect(dbp, timeout=10) as c:
                    cur = c.execute(sql)
                    if cur.description:
                        cols = [d[0] for d in cur.description]
                        rows = cur.fetchmany(500)
                        safe_rows = [
                            [(f"<BLOB {len(v)}B>" if isinstance(v, (bytes, bytearray)) else v) for v in r]
                            for r in rows
                        ]
                        self.send_json({"columns": cols, "rows": safe_rows, "truncated": len(rows) == 500})
                    else:
                        c.commit()
                        self.send_json({"columns": [], "rows": [], "changes": cur.rowcount})
                return

            m = re.match(r"^/api/dbs/([^/]+)/download$", path)
            if method == "GET" and m:
                if not self.require_auth():
                    return
                dbp = safe_db_path(urllib.parse.unquote(m.group(1)))
                if not dbp.exists():
                    raise ValueError("Database not found.")
                data = dbp.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", f'attachment; filename="{dbp.name}"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            m = re.match(r"^/api/dbs/([^/]+)$", path)
            if method == "DELETE" and m:
                if not self.require_auth(write=True):
                    return
                dbp = safe_db_path(urllib.parse.unquote(m.group(1)))
                for suffix in ("", "-wal", "-shm"):
                    p = Path(str(dbp) + suffix)
                    if p.exists():
                        p.unlink()
                self.send_json({"ok": True})
                return

            # ---------- CRON JOBS ----------
            if method == "GET" and path == "/api/cron":
                if not self.require_auth():
                    return
                self.send_json({
                    "jobs": list_cron_jobs(),
                    "crontab_available": bool(shutil.which("crontab")),
                    "cron_service": cron_service_state(),
                })
                return

            if method == "POST" and path == "/api/cron":
                if not self.require_auth(write=True):
                    return
                body = self.read_json()
                name = " ".join(str(body.get("name", "")).splitlines()).strip()[:80]
                if not name:
                    raise ValueError("Job name is required.")
                schedule = validate_cron_schedule(str(body.get("schedule", "")))
                command = validate_cron_command(str(body.get("command", "")))
                enabled = 1 if body.get("enabled", True) else 0
                with db_connect() as conn:
                    cur = conn.execute(
                        "INSERT INTO cron_jobs(name, schedule, command, enabled, created_at) VALUES(?,?,?,?,?)",
                        (name, schedule, command, enabled, int(time.time())),
                    )
                    job_id = cur.lastrowid
                    conn.commit()
                    row = conn.execute(
                        "SELECT id, name, schedule, command, enabled, created_at, last_run, last_status FROM cron_jobs WHERE id=?",
                        (job_id,),
                    ).fetchone()
                synced, sync_err = sync_crontab()
                self.send_json({"ok": True, "job": dict(row), "synced": synced, "sync_warning": sync_err})
                return

            m = re.match(r"^/api/cron/(\d+)/toggle$", path)
            if method == "POST" and m:
                if not self.require_auth(write=True):
                    return
                job_id = int(m.group(1))
                body = self.read_json()
                enabled = 1 if body.get("enabled") else 0
                with db_connect() as conn:
                    cur = conn.execute("UPDATE cron_jobs SET enabled=? WHERE id=?", (enabled, job_id))
                    conn.commit()
                    if cur.rowcount == 0:
                        self.send_json({"error": "Cron job not found."}, 404)
                        return
                synced, sync_err = sync_crontab()
                self.send_json({"ok": True, "synced": synced, "sync_warning": sync_err})
                return

            m = re.match(r"^/api/cron/(\d+)/run$", path)
            if method == "POST" and m:
                if not self.require_auth(write=True):
                    return
                job_id = int(m.group(1))
                with db_connect() as conn:
                    row = conn.execute("SELECT id, name, command FROM cron_jobs WHERE id=?", (job_id,)).fetchone()
                if not row:
                    self.send_json({"error": "Cron job not found."}, 404)
                    return
                started = time.time()
                try:
                    proc = subprocess.run(
                        ["/bin/sh", "-c", row["command"]],
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    exit_code = proc.returncode
                    output = ((proc.stdout or "") + (proc.stderr or "")).strip()
                    status = "ok" if exit_code == 0 else f"exit {exit_code}"
                except subprocess.TimeoutExpired:
                    exit_code = -1
                    output = "Command timed out after 60 seconds."
                    status = "timeout"
                duration_ms = int((time.time() - started) * 1000)
                with db_connect() as conn:
                    conn.execute(
                        "UPDATE cron_jobs SET last_run=?, last_status=? WHERE id=?",
                        (int(time.time()), status, job_id),
                    )
                    conn.commit()
                self.send_json({
                    "ok": exit_code == 0,
                    "exit_code": exit_code,
                    "status": status,
                    "output": output[:8000],
                    "duration_ms": duration_ms,
                })
                return

            m = re.match(r"^/api/cron/(\d+)$", path)
            if m:
                job_id = int(m.group(1))
                if method == "PUT":
                    if not self.require_auth(write=True):
                        return
                    body = self.read_json()
                    name = " ".join(str(body.get("name", "")).splitlines()).strip()[:80]
                    if not name:
                        raise ValueError("Job name is required.")
                    schedule = validate_cron_schedule(str(body.get("schedule", "")))
                    command = validate_cron_command(str(body.get("command", "")))
                    enabled = 1 if body.get("enabled", True) else 0
                    with db_connect() as conn:
                        cur = conn.execute(
                            "UPDATE cron_jobs SET name=?, schedule=?, command=?, enabled=? WHERE id=?",
                            (name, schedule, command, enabled, job_id),
                        )
                        conn.commit()
                        if cur.rowcount == 0:
                            self.send_json({"error": "Cron job not found."}, 404)
                            return
                    synced, sync_err = sync_crontab()
                    self.send_json({"ok": True, "synced": synced, "sync_warning": sync_err})
                    return
                if method == "DELETE":
                    if not self.require_auth(write=True):
                        return
                    with db_connect() as conn:
                        conn.execute("DELETE FROM cron_jobs WHERE id=?", (job_id,))
                        conn.commit()
                    synced, sync_err = sync_crontab()
                    self.send_json({"ok": True, "synced": synced, "sync_warning": sync_err})
                    return

            # ---------- SETTINGS / API KEY ----------
            if method == "GET" and path == "/api/settings/api-key":
                if not self.require_auth():
                    return
                self.send_json({"prefix": get_meta("api_key_prefix")})
                return

            if method == "POST" and path == "/api/settings/api-key/rotate":
                if not self.require_auth(write=True):
                    return
                new_key = "sp_" + secrets.token_urlsafe(28)
                set_meta("api_key_hash", hashlib.sha256(new_key.encode()).hexdigest())
                set_meta("api_key_prefix", new_key[:10])
                self.send_json({"ok": True, "api_key": new_key, "prefix": new_key[:10]})
                return

            if method == "POST" and path == "/api/settings/password":
                if not self.require_auth(write=True):
                    return
                body = self.read_json()
                cur = str(body.get("current", ""))
                new_pw = str(body.get("new_password", ""))
                if not verify_password(cur, get_meta("password_hash")):
                    raise ValueError("Current password is incorrect.")
                if len(new_pw) < 8:
                    raise ValueError("New password must be at least 8 characters.")
                set_meta("password_hash", hash_password(new_pw))
                set_meta("session_secret", secrets.token_hex(32))
                token = sign_session("admin")
                cookie = f"{SESSION_COOKIE}={token}; Path=/panel; HttpOnly; Secure; SameSite=Strict; Max-Age={SESSION_TTL}"
                self.send_json({"ok": True}, 200, {"Set-Cookie": cookie})
                return

            self.send_json({"error": "Not found"}, 404)
        except ValueError as e:
            self.send_json({"error": str(e)}, 400)
        except sqlite3.Error as e:
            self.send_json({"error": f"SQLite error: {e}"}, 400)
        except RuntimeError as e:
            self.send_json({"error": str(e)}, 500)
        except Exception as e:
            self.send_json({"error": f"Server error: {e}"}, 500)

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
    host = str(CFG.get("panel_host", "127.0.0.1"))
    port = int(CFG.get("panel_port", 8090))
    server = ThreadingHTTPServer((host, port), PanelHandler)
    print(f"{CFG['panel_name']} listening on http://{host}:{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
