"""Security & audit log API routes."""

from __future__ import annotations

from core.security import clear_logs, list_logs, log_event


def handle(h, method: str, path: str, qs: dict[str, list[str]]) -> bool:
    if method == "GET" and path == "/api/logs":
        if not h.require_auth():
            return True
        level = qs.get("level", [""])[0]
        event = qs.get("event", [""])[0]
        q = qs.get("q", [""])[0]
        try:
            limit = int(qs.get("limit", ["150"])[0])
        except ValueError:
            limit = 150
        h.send_json({"logs": list_logs(level=level, event=event, q=q, limit=limit)})
        return True

    if method == "POST" and path == "/api/logs/clear":
        if not h.require_auth(write=True):
            return True
        deleted = clear_logs()
        log_event("warn", "logs_cleared", f"Cleared {deleted} log entry(ies)", ip=h.client_ip(), actor="admin")
        h.send_json({"ok": True, "deleted": deleted})
        return True

    return False
