"""SQLite-backed cron job validation, crontab rendering, and syncing."""

from __future__ import annotations

import re
import shutil

from core import config
from core.system import _find_service_pids, run_cmd, service_state

def validate_cron_schedule(schedule: str) -> str:
    s = " ".join(schedule.strip().split())
    if not s:
        raise ValueError("Cron schedule cannot be empty.")
    if s.startswith("@"):
        low = s.lower()
        if low not in config.CRON_SPECIALS:
            raise ValueError(f"Unsupported cron special schedule '{s}'.")
        return low
    parts = s.split(" ")
    if len(parts) != 5 or not all(config.CRON_FIELD_RE.match(p) for p in parts):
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
        rf"\n?{re.escape(config.CRON_START_MARKER)}.*?{re.escape(config.CRON_END_MARKER)}\n?", re.DOTALL
    )
    cleaned = re.sub(pattern, "\n", existing_text).strip("\n")
    active = [j for j in jobs if j["enabled"]]
    if not active:
        return (cleaned + "\n") if cleaned else ""
    block = [config.CRON_START_MARKER]
    for j in active:
        safe_name = " ".join(str(j["name"]).splitlines()).strip()[:80]
        block.append(f"# shivpanel-job:{j['id']} {safe_name}")
        block.append(f"{j['schedule']} {j['command']}")
    block.append(config.CRON_END_MARKER)
    return ((cleaned + "\n\n") if cleaned else "") + "\n".join(block) + "\n"


def list_cron_jobs() -> list[dict]:
    with config.db_connect() as conn:
        rows = conn.execute(
            "SELECT id, name, schedule, command, enabled, created_at, last_run, last_status FROM cron_jobs ORDER BY id"
        ).fetchall()
    return [dict(r) for r in rows]


def cron_service_state() -> str:
    if config.INIT_SYSTEM == "docker":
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
