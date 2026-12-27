"""Cron job CRUD, toggle, and run-now routes."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time

from core import config
from core.cron import (
    cron_service_state,
    list_cron_jobs,
    sync_crontab,
    validate_cron_command,
    validate_cron_schedule,
)
from core.security import log_event


def handle(h, method: str, path: str, qs: dict[str, list[str]]) -> bool:
    if method == "GET" and path == "/api/cron":
        if not h.require_auth():
            return True
        h.send_json({
            "jobs": list_cron_jobs(),
            "crontab_available": bool(shutil.which("crontab")),
            "cron_service": cron_service_state(),
        })
        return True

    if method == "POST" and path == "/api/cron":
        if not h.require_auth(write=True):
            return True
        body = h.read_json()
        name = " ".join(str(body.get("name", "")).splitlines()).strip()[:80]
        if not name:
            raise ValueError("Job name is required.")
        schedule = validate_cron_schedule(str(body.get("schedule", "")))
        command = validate_cron_command(str(body.get("command", "")))
        enabled = 1 if body.get("enabled", True) else 0
        with config.db_connect() as conn:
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
        log_event("info", "cron_create", f"Added cron job #{row['id']}: {row['name']} ({row['schedule']})", ip=h.client_ip(), actor=getattr(h, "_auth_mode", "admin"))
        h.send_json({"ok": True, "job": dict(row), "synced": synced, "sync_warning": sync_err})
        return True

    m = re.match(r"^/api/cron/(\d+)/toggle$", path)
    if method == "POST" and m:
        if not h.require_auth(write=True):
            return True
        job_id = int(m.group(1))
        body = h.read_json()
        enabled = 1 if body.get("enabled") else 0
        with config.db_connect() as conn:
            cur = conn.execute("UPDATE cron_jobs SET enabled=? WHERE id=?", (enabled, job_id))
            conn.commit()
            if cur.rowcount == 0:
                h.send_json({"error": "Cron job not found."}, 404)
                return True
        synced, sync_err = sync_crontab()
        h.send_json({"ok": True, "synced": synced, "sync_warning": sync_err})
        return True

    m = re.match(r"^/api/cron/(\d+)/run$", path)
    if method == "POST" and m:
        if not h.require_auth(write=True):
            return True
        job_id = int(m.group(1))
        with config.db_connect() as conn:
            row = conn.execute("SELECT id, name, command FROM cron_jobs WHERE id=?", (job_id,)).fetchone()
        if not row:
            h.send_json({"error": "Cron job not found."}, 404)
            return True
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
        with config.db_connect() as conn:
            conn.execute(
                "UPDATE cron_jobs SET last_run=?, last_status=? WHERE id=?",
                (int(time.time()), status, job_id),
            )
            conn.commit()
        h.send_json({
            "ok": exit_code == 0,
            "exit_code": exit_code,
            "status": status,
            "output": output[:8000],
            "duration_ms": duration_ms,
        })
        return True

    m = re.match(r"^/api/cron/(\d+)$", path)
    if m:
        job_id = int(m.group(1))
        if method == "PUT":
            if not h.require_auth(write=True):
                return True
            body = h.read_json()
            name = " ".join(str(body.get("name", "")).splitlines()).strip()[:80]
            if not name:
                raise ValueError("Job name is required.")
            schedule = validate_cron_schedule(str(body.get("schedule", "")))
            command = validate_cron_command(str(body.get("command", "")))
            enabled = 1 if body.get("enabled", True) else 0
            with config.db_connect() as conn:
                cur = conn.execute(
                    "UPDATE cron_jobs SET name=?, schedule=?, command=?, enabled=? WHERE id=?",
                    (name, schedule, command, enabled, job_id),
                )
                conn.commit()
                if cur.rowcount == 0:
                    h.send_json({"error": "Cron job not found."}, 404)
                    return True
            synced, sync_err = sync_crontab()
            log_event("info", "cron_update", f"Updated cron job #{job_id}: {name}", ip=h.client_ip(), actor=getattr(h, "_auth_mode", "admin"))
            h.send_json({"ok": True, "synced": synced, "sync_warning": sync_err})
            return True
        if method == "DELETE":
            if not h.require_auth(write=True):
                return True
            with config.db_connect() as conn:
                conn.execute("DELETE FROM cron_jobs WHERE id=?", (job_id,))
                conn.commit()
            synced, sync_err = sync_crontab()
            log_event("warn", "cron_delete", f"Deleted cron job #{job_id}", ip=h.client_ip(), actor=getattr(h, "_auth_mode", "admin"))
            h.send_json({"ok": True, "synced": synced, "sync_warning": sync_err})
            return True

    # ---------- SETTINGS / API KEY ----------

    return False
