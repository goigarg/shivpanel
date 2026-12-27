"""Website CRUD, toggle, DNS check, and Let's Encrypt SSL status routes."""

from __future__ import annotations

import re
import shutil
import time
import urllib.parse
from pathlib import Path

from core import config
from core.mail import inspect_site_ssl, parse_mox_acme
from core.security import log_event
from core.system import check_domain_dns, resolve_server_ip
from core.websites import starter_html, starter_php, sync_nginx_and_mox, validate_domain


def handle(h, method: str, path: str, qs: dict[str, list[str]]) -> bool:
    if method == "GET" and path == "/api/sites":
        if not h.require_auth():
            return True
        with config.db_connect() as conn:
            rows = conn.execute(
                "SELECT domain, type, root, proxy_url, enabled, created_at FROM sites ORDER BY domain"
            ).fetchall()
        sites = []
        for r in rows:
            item = dict(r)
            cert = inspect_site_ssl(item["domain"], live=False)
            item["ssl"] = {"status": cert.get("status", "pending"), "days_left": cert.get("days_left")}
            sites.append(item)
        h.send_json({"sites": sites})
        return True

    m = re.match(r"^/api/sites/([^/]+)/ssl$", path)
    if method == "GET" and m:
        if not h.require_auth():
            return True
        domain = validate_domain(urllib.parse.unquote(m.group(1)))
        h.send_json({
            "domain": domain,
            "ssl": inspect_site_ssl(domain, live=True, timeout=4.0),
            "dns": check_domain_dns(domain),
            "acme": parse_mox_acme(),
        })
        return True

    m = re.match(r"^/api/sites/([^/]+)/ssl/check$", path)
    if method == "POST" and m:
        if not h.require_auth(write=True):
            return True
        domain = validate_domain(urllib.parse.unquote(m.group(1)))
        # Connecting with SNI triggers Mox's on-demand ACME issuance/renewal when DNS points here.
        cert = inspect_site_ssl(domain, live=True, timeout=15.0)
        h.send_json({
            "ok": cert.get("status") in ("active", "expiring"),
            "domain": domain,
            "ssl": cert,
            "dns": check_domain_dns(domain),
            "acme": parse_mox_acme(),
        })
        return True

    if method == "POST" and path == "/api/sites":
        if not h.require_auth(write=True):
            return True
        body = h.read_json()
        domain = validate_domain(str(body.get("domain", "")))
        stype = str(body.get("type", "php")).strip().lower()
        if stype not in ("php", "static", "proxy"):
            raise ValueError("Type must be php, static, or proxy.")
        proxy_url = ""
        root = str(config.WEB_ROOT_BASE / domain / "public")
        if stype == "proxy":
            proxy_url = str(body.get("proxy_url", "")).strip()
            if not config.PROXY_RE.match(proxy_url):
                raise ValueError("Invalid proxy URL (e.g. http://127.0.0.1:3000).")
            root = ""
        else:
            pub = Path(root)
            pub.mkdir(parents=True, exist_ok=True)
            if stype == "php" and not (pub / "index.php").exists():
                (pub / "index.php").write_text(starter_php(domain))
            elif stype == "static" and not (pub / "index.html").exists():
                (pub / "index.html").write_text(starter_html(domain))
            for p in [config.WEB_ROOT_BASE / domain, pub, *pub.iterdir()]:
                config.chown_web(p)

        with config.db_connect() as conn:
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
                with config.db_connect() as conn:
                    conn.execute("DELETE FROM sites WHERE domain=?", (domain,))
                    conn.commit()
            raise
        log_event("info", "site_create", f"Created {domain} ({stype})", ip=h.client_ip(), actor=getattr(h, "_auth_mode", "admin"))
        h.send_json({"ok": True, "domain": domain, "type": stype, "root": root, "proxy_url": proxy_url})
        return True

    m = re.match(r"^/api/sites/([^/]+)/toggle$", path)
    if method == "POST" and m:
        if not h.require_auth(write=True):
            return True
        domain = validate_domain(urllib.parse.unquote(m.group(1)))
        body = h.read_json()
        enabled = 1 if body.get("enabled") else 0
        with config.db_connect() as conn:
            conn.execute("UPDATE sites SET enabled=? WHERE domain=?", (enabled, domain))
            conn.commit()
        sync_nginx_and_mox()
        log_event("info", "site_toggle", f"Toggled {domain}", ip=h.client_ip(), actor=getattr(h, "_auth_mode", "admin"))
        h.send_json({"ok": True})
        return True


    m = re.match(r"^/api/sites/([^/]+)$", path)
    if method == "DELETE" and m:
        if not h.require_auth(write=True):
            return True
        domain = validate_domain(urllib.parse.unquote(m.group(1)))
        delete_files = qs.get("delete_files", ["0"])[0] == "1"
        with config.db_connect() as conn:
            conn.execute("DELETE FROM sites WHERE domain=?", (domain,))
            conn.commit()
        sync_nginx_and_mox()
        if delete_files:
            site_dir = config.WEB_ROOT_BASE / domain
            if site_dir.exists():
                shutil.rmtree(site_dir)
        log_event("warn", "site_delete", f"Deleted {domain}", ip=h.client_ip(), actor=getattr(h, "_auth_mode", "admin"))
        h.send_json({"ok": True})
        return True

    # ---------- SQLITE DATABASES ----------

    return False
