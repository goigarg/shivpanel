"""Website file manager API routes (list, edit, mkdir, streaming upload, download, rename, copy, chmod, zip, unzip)."""

from __future__ import annotations

import base64
import mimetypes
import os
import re
import secrets
import shutil
import stat
import urllib.parse
import zipfile
from pathlib import Path

from core import config
from core.file_manager import IMAGE_EXTS, TEXT_EXTS, safe_site_path, safe_unzip, validate_chmod_mode
from core.security import log_event, safe_content_disposition
from core.websites import validate_domain


def handle(h, method: str, path: str, qs: dict[str, list[str]]) -> bool:
    m = re.match(r"^/api/sites/([^/]+)/files$", path)
    if method == "GET" and m:
        if not h.require_auth():
            return True
        domain = validate_domain(urllib.parse.unquote(m.group(1)))
        rel = qs.get("path", ["public"])[0]
        target = safe_site_path(domain, rel)
        base = (config.WEB_ROOT_BASE / domain).resolve()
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
        h.send_json({"domain": domain, "path": str(target.relative_to(base)), "entries": entries})
        return True

    m = re.match(r"^/api/sites/([^/]+)/file$", path)
    if m:
        domain = validate_domain(urllib.parse.unquote(m.group(1)))
        if method == "GET":
            if not h.require_auth():
                return True
            rel = qs.get("path", [""])[0]
            target = safe_site_path(domain, rel)
            if not target.is_file():
                raise ValueError("File not found.")
            if target.stat().st_size > 2 * 1024 * 1024:
                raise ValueError("File too large to edit in browser (>2 MB).")
            h.send_json({"path": rel, "content": target.read_text(encoding="utf-8", errors="replace")})
            return True
        if method == "PUT":
            if not h.require_auth(write=True):
                return True
            body = h.read_json()
            rel = str(body.get("path", "")).strip()
            content = str(body.get("content", ""))
            target = safe_site_path(domain, rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            config.chown_web(target)
            h.send_json({"ok": True})
            return True
        if method == "DELETE":
            if not h.require_auth(write=True):
                return True
            rel = qs.get("path", [""])[0]
            target = safe_site_path(domain, rel)
            base = (config.WEB_ROOT_BASE / domain).resolve()
            if target == base or target == base / "public":
                raise ValueError("Cannot delete site root directory.")
            if target.is_dir():
                shutil.rmtree(target)
            elif target.exists():
                target.unlink()
            h.send_json({"ok": True})
            return True

    m = re.match(r"^/api/sites/([^/]+)/mkdir$", path)
    if method == "POST" and m:
        if not h.require_auth(write=True):
            return True
        domain = validate_domain(urllib.parse.unquote(m.group(1)))
        body = h.read_json()
        rel = str(body.get("path", "")).strip()
        target = safe_site_path(domain, rel)
        target.mkdir(parents=True, exist_ok=True)
        config.chown_web(target)
        h.send_json({"ok": True})
        return True

    m = re.match(r"^/api/sites/([^/]+)/upload$", path)
    if method == "POST" and m:
        if not h.require_auth(write=True):
            return True
        domain = validate_domain(urllib.parse.unquote(m.group(1)))
        ctype = (h.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        is_json = ctype == "application/json"
        auto_unzip = False
        delete_zip = False
        dest_rel = ""
        if is_json:
            body = h.read_json()
            rel = str(body.get("path", "")).strip()
            auto_unzip = bool(body.get("unzip", False))
            delete_zip = bool(body.get("delete_zip", False))
            dest_rel = str(body.get("dest", "")).strip()
            data = base64.b64decode(str(body.get("data_b64", "")))
            if len(data) > config.MAX_UPLOAD_BYTES:
                raise ValueError(f"Upload exceeds {config.MAX_UPLOAD_BYTES // (1024 * 1024)} MB limit.")
            target = safe_site_path(domain, rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            written = len(data)
        else:
            rel = qs.get("path", [""])[0].strip()
            auto_unzip = qs.get("unzip", ["0"])[0] in ("1", "true", "yes")
            delete_zip = qs.get("delete_zip", ["0"])[0] in ("1", "true", "yes")
            dest_rel = qs.get("dest", [""])[0].strip()
            if not rel or rel.endswith("/"):
                raise ValueError("Upload filename path is required.")
            length = int(h.headers.get("Content-Length") or -1)
            if length < 0:
                raise ValueError("Content-Length header is required.")
            if length > config.MAX_UPLOAD_BYTES:
                raise ValueError(f"Upload exceeds {config.MAX_UPLOAD_BYTES // (1024 * 1024)} MB limit.")
            target = safe_site_path(domain, rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = target.with_name(f".sp-up-{secrets.token_hex(6)}.tmp")
            written = 0
            try:
                with open(tmp_path, "wb") as out_f:
                    remaining = length
                    while remaining > 0:
                        chunk = h.rfile.read(min(65536, remaining))
                        if not chunk:
                            raise ValueError("Upload stream ended unexpectedly.")
                        written += len(chunk)
                        if written > config.MAX_UPLOAD_BYTES:
                            raise ValueError(f"Upload exceeds {config.MAX_UPLOAD_BYTES // (1024 * 1024)} MB limit.")
                        out_f.write(chunk)
                        remaining -= len(chunk)
                os.replace(tmp_path, target)
            finally:
                if tmp_path.exists():
                    tmp_path.unlink(missing_ok=True)
        config.chown_web(target)
        resp: dict = {"ok": True, "size": written, "path": rel}
        if auto_unzip:
            if target.suffix.lower() != ".zip":
                raise ValueError("Uploaded file is not a .zip archive.")
            base = (config.WEB_ROOT_BASE / domain).resolve()
            dest_dir = safe_site_path(domain, dest_rel) if dest_rel else target.parent
            try:
                count = safe_unzip(target, dest_dir, base)
            except Exception:
                target.unlink(missing_ok=True)
                raise
            if delete_zip:
                target.unlink(missing_ok=True)
            resp["extracted"] = count
            resp["deleted_zip"] = delete_zip
        log_event("info", "file_upload", f"{domain}/{rel} ({written}B" + (f", unzipped {resp['extracted']}" if auto_unzip else "") + ")", ip=h.client_ip(), actor=getattr(h, "_auth_mode", "admin"))
        h.send_json(resp)
        return True

    m = re.match(r"^/api/sites/([^/]+)/download$", path)
    if method == "GET" and m:
        if not h.require_auth():
            return True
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
        h.send_response(200)
        h.send_header("Content-Type", ctype)
        h.send_header("Content-Disposition", safe_content_disposition(disp, target.name))
        h.send_header("Content-Length", str(len(data)))
        h.send_security_headers()
        h.end_headers()
        h.wfile.write(data)
        return True

    m = re.match(r"^/api/sites/([^/]+)/rename$", path)
    if method == "POST" and m:
        if not h.require_auth(write=True):
            return True
        domain = validate_domain(urllib.parse.unquote(m.group(1)))
        body = h.read_json()
        src = safe_site_path(domain, str(body.get("from", "")).strip())
        dst = safe_site_path(domain, str(body.get("to", "")).strip())
        base = (config.WEB_ROOT_BASE / domain).resolve()
        if src == base or src == base / "public":
            raise ValueError("Cannot rename or move site root directory.")
        if not src.exists():
            raise ValueError("Source not found.")
        if dst.exists():
            raise ValueError("Destination already exists.")
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        config.chown_web(dst)
        h.send_json({"ok": True})
        return True

    m = re.match(r"^/api/sites/([^/]+)/copy$", path)
    if method == "POST" and m:
        if not h.require_auth(write=True):
            return True
        domain = validate_domain(urllib.parse.unquote(m.group(1)))
        body = h.read_json()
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
                config.chown_web(p)
        else:
            shutil.copy2(src, dst)
            config.chown_web(dst)
        h.send_json({"ok": True})
        return True

    m = re.match(r"^/api/sites/([^/]+)/chmod$", path)
    if method == "POST" and m:
        if not h.require_auth(write=True):
            return True
        domain = validate_domain(urllib.parse.unquote(m.group(1)))
        body = h.read_json()
        target = safe_site_path(domain, str(body.get("path", "")).strip())
        if not target.exists():
            raise ValueError("Target not found.")
        mode = validate_chmod_mode(str(body.get("mode", "")))
        os.chmod(target, mode)
        h.send_json({"ok": True, "mode": format(mode, "04o")})
        return True

    m = re.match(r"^/api/sites/([^/]+)/unzip$", path)
    if method == "POST" and m:
        if not h.require_auth(write=True):
            return True
        domain = validate_domain(urllib.parse.unquote(m.group(1)))
        body = h.read_json()
        rel = str(body.get("path", "")).strip()
        dest_rel = str(body.get("dest", "")).strip()
        delete_after = bool(body.get("delete_after", False))
        zp = safe_site_path(domain, rel)
        if not zp.is_file() or zp.suffix.lower() != ".zip":
            raise ValueError("Not a .zip file.")
        base = (config.WEB_ROOT_BASE / domain).resolve()
        dest_dir = safe_site_path(domain, dest_rel) if dest_rel else zp.parent
        count = safe_unzip(zp, dest_dir, base)
        if delete_after:
            zp.unlink(missing_ok=True)
        h.send_json({"ok": True, "extracted": count, "deleted_zip": delete_after, "dest": str(dest_dir.relative_to(base)) if dest_dir != base else ""})
        return True

    m = re.match(r"^/api/sites/([^/]+)/zip$", path)
    if method == "POST" and m:
        if not h.require_auth(write=True):
            return True
        domain = validate_domain(urllib.parse.unquote(m.group(1)))
        body = h.read_json()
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
        config.chown_web(zip_target)
        h.send_json({"ok": True, "name": name, "path": f"{dir_rel}/{name}"})
        return True

    m = re.match(r"^/api/sites/([^/]+)/delete-batch$", path)
    if method == "POST" and m:
        if not h.require_auth(write=True):
            return True
        domain = validate_domain(urllib.parse.unquote(m.group(1)))
        body = h.read_json()
        paths = body.get("paths") or []
        base = (config.WEB_ROOT_BASE / domain).resolve()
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
        h.send_json({"ok": True, "deleted": deleted})
        return True


    return False
