"""Security helpers: audit logging, persistent login throttling, safe IP/Origin/header guards."""

from __future__ import annotations

import ipaddress
import re
import sys
import threading
import time
import urllib.parse

from core import config

_LOG_LOCK = threading.Lock()
_VALID_LEVELS = {"info", "warn", "error"}
_CTRL_RE = re.compile(r"[\r\n\x00-\x1f\x7f]+")


def _clean_text(s: str, max_len: int = 400) -> str:
    return _CTRL_RE.sub(" ", str(s or "")).strip()[:max_len]


def log_event(level: str, event: str, detail: str = "", ip: str = "", actor: str = "") -> None:
    """Persist a structured security/audit event in SQLite (bounded) and echo to stderr."""
    lvl = level.lower() if level.lower() in _VALID_LEVELS else "info"
    ev = _clean_text(event, 64)
    det = _clean_text(detail, 500)
    ip_s = _clean_text(ip, 64)
    act = _clean_text(actor, 32)
    now = int(time.time())
    try:
        with _LOG_LOCK, config.db_connect() as conn:
            conn.execute(
                "INSERT INTO logs(ts, level, event, ip, actor, detail) VALUES(?, ?, ?, ?, ?, ?)",
                (now, lvl, ev, ip_s, act, det),
            )
            conn.execute(
                "DELETE FROM logs WHERE id NOT IN (SELECT id FROM logs ORDER BY id DESC LIMIT ?)",
                (config.MAX_LOG_ROWS,),
            )
            conn.commit()
    except Exception:
        pass
    parts = [f"[{lvl.upper()}]", ev]
    if ip_s:
        parts.append(f"ip={ip_s}")
    if act:
        parts.append(f"actor={act}")
    if det:
        parts.append(det)
    try:
        sys.stderr.write(" ".join(parts) + "\n")
    except Exception:
        pass


def list_logs(level: str = "", event: str = "", q: str = "", limit: int = 100) -> list[dict]:
    limit = max(1, min(500, int(limit or 100)))
    clauses: list[str] = []
    params: list = []
    if level and level.lower() in _VALID_LEVELS:
        clauses.append("level = ?")
        params.append(level.lower())
    if event.strip():
        clauses.append("event = ?")
        params.append(event.strip())
    if q.strip():
        like = f"%{q.strip()}%"
        clauses.append("(event LIKE ? OR detail LIKE ? OR ip LIKE ? OR actor LIKE ?)")
        params.extend([like, like, like, like])
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    with config.db_connect() as conn:
        rows = conn.execute(
            f"SELECT id, ts, level, event, ip, actor, detail FROM logs{where} ORDER BY id DESC LIMIT ?",
            [*params, limit],
        ).fetchall()
    return [dict(r) for r in rows]


def clear_logs() -> int:
    with _LOG_LOCK, config.db_connect() as conn:
        cur = conn.execute("DELETE FROM logs")
        conn.commit()
        return cur.rowcount or 0


def _is_loopback_ip(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip).is_loopback
    except ValueError:
        return False


def resolve_client_ip(headers, peer_ip: str) -> str:
    """Return real client IP without trusting spoofable X-Forwarded-For from public peers."""
    peer = (peer_ip or "").strip()
    if _is_loopback_ip(peer):
        xff = headers.get("X-Forwarded-For", "")
        if xff:
            # Walk rightmost -> leftmost so a proxy-appended IP is preferred over client-supplied prefix
            candidates = [part.strip() for part in xff.split(",") if part.strip()]
            for cand in reversed(candidates):
                try:
                    addr = ipaddress.ip_address(cand)
                    if not addr.is_loopback:
                        return str(addr)
                except ValueError:
                    continue
            if candidates:
                return candidates[-1][:64]
    return peer[:64] or "unknown"


def check_login_allowed(ip: str, now: int | None = None) -> tuple[bool, int, str]:
    """SQLite-backed per-IP and global login throttle. Returns (allowed, retry_after_sec, reason)."""
    ts = int(now if now is not None else time.time())
    ip_cutoff = ts - config.LOGIN_WINDOW_SEC
    global_cutoff = ts - config.LOGIN_GLOBAL_WINDOW_SEC
    with _LOG_LOCK, config.db_connect() as conn:
        conn.execute("DELETE FROM login_attempts WHERE ts < ?", (min(ip_cutoff, global_cutoff),))
        conn.commit()
        rows = conn.execute(
            "SELECT ts FROM login_attempts WHERE ip = ? AND ts >= ? ORDER BY ts ASC",
            (ip, ip_cutoff),
        ).fetchall()
        if len(rows) >= config.LOGIN_MAX_FAILS:
            oldest = int(rows[0]["ts"])
            retry_after = max(1, (oldest + config.LOGIN_WINDOW_SEC) - ts)
            return False, retry_after, "ip_locked"
        global_cnt = conn.execute(
            "SELECT COUNT(*) FROM login_attempts WHERE ts >= ?",
            (global_cutoff,),
        ).fetchone()[0]
        if global_cnt >= config.LOGIN_GLOBAL_MAX_FAILS:
            return False, config.LOGIN_GLOBAL_COOLDOWN_SEC, "global_throttled"
    return True, 0, ""


def record_login_failure(ip: str, now: int | None = None) -> tuple[int, float]:
    """Record a failed login and return (recent_ip_failures, backoff_delay_seconds)."""
    ts = int(now if now is not None else time.time())
    cutoff = ts - config.LOGIN_WINDOW_SEC
    with _LOG_LOCK, config.db_connect() as conn:
        conn.execute("INSERT INTO login_attempts(ip, ts) VALUES(?, ?)", (ip, ts))
        cnt = conn.execute(
            "SELECT COUNT(*) FROM login_attempts WHERE ip = ? AND ts >= ?",
            (ip, cutoff),
        ).fetchone()[0]
        conn.commit()
    delay = min(4.0, 0.5 * (2 ** min(max(0, cnt - 1), 3)))
    return int(cnt), delay


def clear_login_failures(ip: str) -> None:
    with _LOG_LOCK, config.db_connect() as conn:
        conn.execute("DELETE FROM login_attempts WHERE ip = ?", (ip,))
        conn.commit()


def check_same_origin(headers) -> bool:
    """Reject cross-origin cookie-authenticated writes when Origin or Sec-Fetch-Site is present."""
    sec_site = (headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sec_site == "cross-site":
        return False
    origin = (headers.get("Origin") or "").strip()
    if not origin:
        return True
    try:
        parsed = urllib.parse.urlparse(origin)
        origin_host = (parsed.hostname or "").lower()
    except Exception:
        return False
    if not origin_host:
        return False
    host_hdr = (headers.get("Host") or "").strip().lower()
    host_only = host_hdr.split(":")[0] if not host_hdr.startswith("[") else host_hdr.split("]")[0].lstrip("[")
    allowed = {host_only, str(config.CFG.get("panel_domain", "")).strip().lower()}
    allowed.discard("")
    return origin_host in allowed


def safe_content_disposition(disp: str, filename: str) -> str:
    """Build a header-injection-safe Content-Disposition header value."""
    mode = "inline" if disp == "inline" else "attachment"
    cleaned = _CTRL_RE.sub("", str(filename or "download")).replace('"', "").replace("\\", "").strip()
    if not cleaned:
        cleaned = "download"
    ascii_name = cleaned.encode("ascii", errors="replace").decode("ascii")
    encoded = urllib.parse.quote(cleaned, safe="")
    return f'{mode}; filename="{ascii_name}"; filename*=UTF-8\'\'{encoded}'
