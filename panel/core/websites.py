"""Website domain validation, Nginx vhost generation, Mox WebHandlers syncing, and starter pages."""

from __future__ import annotations

import os
import re
import shutil
import threading
import time
from pathlib import Path

from core import config
from core.system import mox_cmd, run_cmd, service_action

def validate_domain(domain: str, allow_reserved: bool = False) -> str:
    d = domain.strip().lower().rstrip(".")
    if not config.DOMAIN_RE.match(d):
        raise ValueError("Invalid domain name.")
    if not allow_reserved and d in config.RESERVED_DOMAINS:
        raise ValueError(f"Domain '{d}' is reserved for mail/panel services.")
    return d


def render_nginx_vhost(site: dict) -> str:
    domain = site["domain"]
    stype = site["type"]
    root = site["root"]
    proxy_url = site["proxy_url"]

    header = f"""# Managed by ShivPanel — do not edit manually
server {{
    listen 127.0.0.1:{config.NGINX_INTERNAL_PORT};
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
        fastcgi_pass unix:{config.PHP_SOCK};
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
    config.NGINX_AVAIL.mkdir(parents=True, exist_ok=True)
    use_symlinks = config.NGINX_ENABLED is not None and config.NGINX_ENABLED != config.NGINX_AVAIL
    if use_symlinks and config.NGINX_ENABLED is not None:
        config.NGINX_ENABLED.mkdir(parents=True, exist_ok=True)
        managed_names = {f"sp-{s['domain']}.conf" for s in sites}
        for p in list(config.NGINX_ENABLED.glob("sp-*.conf")):
            if p.name not in managed_names:
                p.unlink(missing_ok=True)
        for p in list(config.NGINX_AVAIL.glob("sp-*.conf")):
            if p.name not in managed_names:
                p.unlink(missing_ok=True)
        for s in sites:
            avail = config.NGINX_AVAIL / f"sp-{s['domain']}.conf"
            enabled = config.NGINX_ENABLED / f"sp-{s['domain']}.conf"
            avail.write_text(render_nginx_vhost(s))
            if s["enabled"]:
                if not enabled.exists():
                    enabled.symlink_to(avail)
            else:
                enabled.unlink(missing_ok=True)
    else:
        # conf.d / http.d style: write only enabled sites directly to the included dir
        active_names = {f"sp-{s['domain']}.conf" for s in sites if s["enabled"]}
        for p in list(config.NGINX_AVAIL.glob("sp-*.conf")):
            if p.name not in active_names:
                p.unlink(missing_ok=True)
        for s in sites:
            if s["enabled"]:
                (config.NGINX_AVAIL / f"sp-{s['domain']}.conf").write_text(render_nginx_vhost(s))


def update_mox_webhandlers(conf_text: str, sites: list[dict], nginx_port: int | None = None) -> str:
    port = config.NGINX_INTERNAL_PORT if nginx_port is None else nginx_port
    pattern = re.compile(
        rf"\n?{re.escape(config.START_MARKER)}.*?{re.escape(config.END_MARKER)}\n?", re.DOTALL
    )
    cleaned = re.sub(pattern, "\n", conf_text).rstrip("\n")

    active_sites = [s for s in sites if s["enabled"]]
    block_lines: list[str] = []
    if active_sites:
        block_lines = [config.START_MARKER]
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
        block_lines.append(config.END_MARKER)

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
    with config.db_connect() as conn:
        rows = conn.execute(
            "SELECT domain, type, root, proxy_url, enabled, created_at FROM sites ORDER BY domain"
        ).fetchall()
    sites = [dict(r) for r in rows]

    write_nginx_vhosts(sites)

    code, out, err = run_cmd(["nginx", "-t"])
    if code != 0:
        raise RuntimeError(f"Nginx config test failed: {err or out}")
    service_action(config.NGINX_SERVICE, "reload")

    if not config.DOMAINS_CONF.exists():
        return

    new_conf = update_mox_webhandlers(config.DOMAINS_CONF.read_text(), sites, config.NGINX_INTERNAL_PORT)

    backup = config.DOMAINS_CONF.with_suffix(".conf.spbak")
    shutil.copy2(config.DOMAINS_CONF, backup)
    try:
        config.DOMAINS_CONF.write_text(new_conf)
        try:
            shutil.chown(config.DOMAINS_CONF, user="mox", group="root")
            os.chmod(config.DOMAINS_CONF, 0o640)
        except Exception:
            pass
        code, out, err = mox_cmd(["config", "test"])
        if code != 0:
            raise RuntimeError(f"Mox config test failed: {err or out}")
    except Exception:
        shutil.copy2(backup, config.DOMAINS_CONF)
        raise
    finally:
        backup.unlink(missing_ok=True)

    def _delayed_mox_restart() -> None:
        time.sleep(0.8)
        service_action(config.MOX_SERVICE, "restart", timeout=20)

    threading.Thread(target=_delayed_mox_restart, daemon=True).start()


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
    <p>Static site served via Nginx + Mox HTTPS. Edit files from {config.CFG['panel_name']}.</p>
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
