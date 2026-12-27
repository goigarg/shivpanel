"""Subprocess helpers, service control (systemd/OpenRC/Docker), resource stats, and server IP checks."""

from __future__ import annotations

import ipaddress
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import time
import urllib.request
from pathlib import Path

from core import config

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
    if not config.MOX_BIN.exists():
        return 1, "", f"Mox binary not found at {config.MOX_BIN}"
    return run_cmd([str(config.MOX_BIN), *subargs], cwd=config.MOX_DIR, stdin_text=stdin_text, timeout=timeout)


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
    if config.INIT_SYSTEM == "docker":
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
    if config.INIT_SYSTEM == "openrc":
        return run_cmd(["rc-service", name, action], timeout=timeout)
    return run_cmd(["systemctl", action, name], timeout=timeout)


def service_state(name: str) -> str:
    if config.INIT_SYSTEM == "docker":
        return "active" if _find_service_pids(name) else "inactive"
    if config.INIT_SYSTEM == "openrc":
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
    targets = dirs if dirs is not None else [config.MOX_DIR, config.BASE_DIR, config.DB_DIR, config.WEB_ROOT_BASE]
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
    if config.INIT_SYSTEM == "docker":
        cg_mem = get_container_memory(mem_total)
        if cg_mem is not None:
            mem_used, mem_total = cg_mem
    disk = shutil.disk_usage("/")
    disk_total = disk.total
    disk_used = disk.used
    if config.INIT_SYSTEM == "docker":
        disk_used = get_container_disk_used()
        raw_lim = os.environ.get("DISK_LIMIT_MB") or config.CFG.get("disk_limit_mb")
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
        "mox": service_state(config.MOX_SERVICE),
        "nginx": service_state(config.NGINX_SERVICE),
        config.PHP_SERVICE: service_state(config.PHP_SERVICE),
        "unbound": service_state(config.UNBOUND_SERVICE),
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


_SERVER_IP_CACHE: tuple[float, str] = (0.0, "")


def _is_global_ip(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip).is_global
    except ValueError:
        return False


def resolve_server_ip() -> str:
    """Return configured server_ip, or auto-detect the public IP from Mox or api.ipify.org."""
    global _SERVER_IP_CACHE
    configured = str(config.CFG.get("server_ip", "")).strip()
    if configured and configured not in ("127.0.0.1", "::1", "0.0.0.0"):
        return configured
    from core.mail import _mox_public_https_ips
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
