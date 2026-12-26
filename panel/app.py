#!/usr/bin/env python3
"""ShivPanel — Portable Lightweight Hosting, Mail (Mox), Website (Nginx+PHP-FPM) & SQLite Panel.
Zero external dependencies (Python 3 stdlib only). Configured via /opt/shivpanel/config.json.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import signal
import socket
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP_VERSION = "1.2.1"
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
        "disk_total": disk.total,
        "disk_used": disk.used,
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


def safe_db_path(name: str) -> Path:
    clean = name.strip().lower()
    if clean.endswith(".db"):
        clean = clean[:-3]
    if not DBNAME_RE.match(clean):
        raise ValueError("Invalid database name (use a-z, 0-9, -, _).")
    return DB_DIR / f"{clean}.db"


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
                self.send_json({"domain": domain, "records": recs or rec_err, "check": chk or chk_err})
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
                    entries.append({
                        "name": item.name,
                        "path": str(item.relative_to(base)),
                        "is_dir": item.is_dir(),
                        "size": st.st_size,
                        "modified": int(st.st_mtime),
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
            if method == "GET" and m:
                if not self.require_auth():
                    return
                dbp = safe_db_path(urllib.parse.unquote(m.group(1)))
                if not dbp.exists():
                    raise ValueError("Database not found.")
                tables = []
                with sqlite3.connect(dbp, timeout=5) as c:
                    rows = c.execute(
                        "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                    ).fetchall()
                    for name, sql in rows:
                        cnt = c.execute(f'SELECT COUNT(*) FROM "{name.replace(chr(34), chr(34)*2)}"').fetchone()[0]
                        tables.append({"name": name, "sql": sql or "", "rows": cnt})
                self.send_json({"name": dbp.stem, "path": str(dbp), "tables": tables})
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
