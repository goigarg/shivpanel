"""Website file manager safety guards, chmod validation, and safe zip extraction."""

from __future__ import annotations

import os
import re
import shutil
import zipfile
from pathlib import Path

from core import config

def safe_site_path(domain: str, rel_path: str) -> Path:
    base = (config.WEB_ROOT_BASE / domain).resolve()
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


def safe_unzip(zip_path: Path, dest_dir: Path, base_dir: Path, max_bytes: int = config.MAX_UNZIP_BYTES) -> int:
    """Safely extract a zip archive preventing Zip-Slip traversal and huge expansions."""
    dest_resolved = dest_dir.resolve()
    base_resolved = base_dir.resolve()
    if dest_resolved != base_resolved and not str(dest_resolved).startswith(str(base_resolved) + os.sep):
        raise ValueError("Destination directory escapes site root.")
    total_size = 0
    extracted = 0
    try:
        zf = zipfile.ZipFile(zip_path, "r")
    except zipfile.BadZipFile as exc:
        raise ValueError("Invalid or corrupted .zip archive.") from exc
    with zf:
        infos = zf.infolist()
        for info in infos:
            member_name = info.filename
            if "\x00" in member_name or member_name.startswith("/") or "\\" in member_name:
                raise ValueError(f"Unsafe zip entry path: {member_name}")
            target = (dest_resolved / member_name).resolve()
            if target != base_resolved and not str(target).startswith(str(base_resolved) + os.sep):
                raise ValueError(f"Zip-Slip path rejected: {member_name}")
            if target != dest_resolved and not str(target).startswith(str(dest_resolved) + os.sep):
                raise ValueError(f"Zip entry escapes destination directory: {member_name}")
            total_size += info.file_size
            if total_size > max_bytes:
                raise ValueError(f"Archive exceeds {max_bytes // (1024 * 1024)} MB uncompressed safety limit.")
        dest_resolved.mkdir(parents=True, exist_ok=True)
        config.chown_web(dest_resolved)
        for info in infos:
            member_name = info.filename
            if not member_name or member_name == ".":
                continue
            target = (dest_resolved / member_name).resolve()
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                config.chown_web(target)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                config.chown_web(target)
                extracted += 1
    return extracted


TEXT_EXTS = {
    ".php", ".html", ".htm", ".css", ".js", ".mjs", ".cjs", ".ts", ".json", ".xml", ".svg",
    ".txt", ".md", ".csv", ".ini", ".conf", ".env", ".yml", ".yaml", ".toml", ".sh", ".py",
    ".sql", ".htaccess", ".log", ".gitignore", ".lock",
}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".avif"}
