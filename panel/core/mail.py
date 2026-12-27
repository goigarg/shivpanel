"""Mox mail domain, alias, queue, suppression, DNS record, and ACME/SSL parsers."""

from __future__ import annotations

import os
import re
import socket
import ssl
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from core import config
from core.system import mox_cmd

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
    mox_conf = config.MOX_DIR / "config" / "mox.conf"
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
    acme_dir = config.MOX_DIR / "data" / "acme"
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
    mox_conf = config.MOX_DIR / "config" / "mox.conf"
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


def _short_dns_host(fqdn: str, domain: str) -> str:
    h = fqdn.strip().rstrip(".").lower()
    d = domain.strip().rstrip(".").lower()
    if h == d:
        return "@"
    suffix = "." + d
    if h.endswith(suffix):
        return h[:-len(suffix)]
    return h


def _dns_purpose(rtype: str, host: str, value: str) -> tuple[str, bool]:
    """Return (plain-English description, is_optional)."""
    v = value.lower()
    if rtype == "MX":
        return "Routes incoming mail to your server", False
    if rtype == "TXT":
        if v.startswith("v=spf1"):
            return "Authorizes this server to send mail (SPF)", False
        if v.startswith("v=dkim1"):
            return "Cryptographic mail signing key (DKIM)", False
        if v.startswith("v=dmarc1"):
            return "Policy for failed SPF/DKIM (DMARC)", False
        if v.startswith("v=stsv1"):
            return "Enforces TLS for incoming mail (MTA-STS)", False
        if v.startswith("v=tlsrptv1"):
            return "TLS failure reporting (TLSRPT)", True
    if rtype == "CNAME":
        if host.startswith("mta-sts"):
            return "MTA-STS policy host", False
        if host.startswith("autoconfig"):
            return "Thunderbird auto-setup", True
    if rtype == "SRV":
        if value.startswith("0 0 "):
            return "Explicitly disables insecure/POP3 port", True
        return "Auto-discovery for mail apps", True
    if rtype == "TLSA":
        return "DANE TLS pinning (requires DNSSEC)", True
    if rtype == "CAA":
        return "Restricts TLS issuance to Let's Encrypt", True
    if rtype in ("A", "AAAA"):
        return "Points hostname to server IP", False
    return "", False


def parse_mox_dns_records(raw_text: str, domain: str) -> list[dict]:
    """Parse `mox config dnsrecords` BIND zone output into registrar-ready copy/paste records."""
    records: list[dict] = []
    lines = raw_text.splitlines()
    i = 0
    while i < len(lines):
        raw = lines[i]
        i += 1
        stripped = raw.strip()
        if not stripped or stripped.startswith("$TTL"):
            continue
        commented_optional = False
        if stripped.startswith(";;"):
            # Commented-out optional TLSA records
            stripped = stripped.lstrip(";").strip()
            commented_optional = True
        elif stripped.startswith(";"):
            continue

        # Multi-line TXT ( ... ) block (e.g. DKIM)
        if "(" in stripped and ")" not in stripped:
            buf = [stripped]
            while i < len(lines):
                nxt = lines[i].strip()
                i += 1
                buf.append(nxt)
                if ")" in nxt:
                    break
            joined = " ".join(buf)
            m = re.match(r"^(\S+)\s+(?:IN\s+)?([A-Z]+)\s+\((.*)\)$", joined)
            if not m:
                continue
            fqdn, rtype, body = m.group(1), m.group(2), m.group(3)
            quoted = re.findall(r'"([^"]*)"', body)
            val = "".join(quoted) if quoted else body.strip()
        else:
            m = re.match(r"^(\S+)\s+(?:IN\s+)?([A-Z]+)\s+(.+)$", stripped)
            if not m:
                continue
            fqdn, rtype, body = m.group(1), m.group(2), m.group(3).strip()
            if rtype == "TXT":
                quoted = re.findall(r'"([^"]*)"', body)
                val = "".join(quoted) if quoted else body.strip('"')
            else:
                val = body.rstrip(".") if rtype in ("CNAME", "MX", "SRV") and not body.endswith(" .") else body

        host = _short_dns_host(fqdn, domain)
        purpose, opt = _dns_purpose(rtype, host, val)
        # Handle MX priority cleanly
        priority = ""
        if rtype == "MX":
            pm = re.match(r"^(\d+)\s+(.+)$", val)
            if pm:
                priority = pm.group(1)
                val = pm.group(2).rstrip(".")
        records.append({
            "type": rtype,
            "host": host,
            "fqdn": fqdn.rstrip("."),
            "value": val,
            "priority": priority,
            "purpose": purpose,
            "optional": commented_optional or opt,
        })
    return records


def parse_mox_dnscheck_summary(raw_text: str) -> dict:
    """Summarize `mox config dnscheck` output into easy-to-scan status items."""
    issues: list[str] = []
    warnings: list[str] = []
    for line in raw_text.splitlines():
        s = line.strip()
        if not s:
            continue
        low = s.lower()
        if low.startswith("error") or "mismatch" in low or "does not match" in low or "not found" in low or "missing" in low or "nxdomain" in low or "fail" in low:
            issues.append(s)
        elif low.startswith("warn") or "not dnssec" in low:
            warnings.append(s)
    status = "ok" if not issues and not warnings else ("error" if issues else "warn")
    return {
        "status": status,
        "issues": issues[:12],
        "warnings": warnings[:8],
    }


def parse_mox_domains() -> list[dict]:
    domains: list[dict] = []
    if not config.DOMAINS_CONF.exists():
        return domains
    in_domains = False
    current: dict | None = None
    for raw in config.DOMAINS_CONF.read_text().splitlines():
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


def list_mox_aliases() -> list[dict]:
    domains = parse_mox_domains()
    aliases: list[dict] = []
    for dm in domains:
        dname = dm["name"]
        code, out, _ = mox_cmd(["config", "alias", "list", dname])
        if code != 0 or not out.strip():
            continue
        for line in out.splitlines():
            alias_addr = line.strip().split()[0] if line.strip() else ""
            if not alias_addr or "@" not in alias_addr:
                continue
            pc, pout, _ = mox_cmd(["config", "alias", "print", alias_addr])
            members: list[str] = []
            post_public = False
            if pc == 0:
                in_members = False
                for pl in pout.splitlines():
                    ps = pl.strip()
                    if not ps:
                        continue
                    if ps.startswith("# postpublic "):
                        post_public = ps.split()[-1].lower() == "true"
                    elif ps == "# members:":
                        in_members = True
                    elif ps.startswith("#"):
                        in_members = False
                    elif in_members and "@" in ps:
                        members.append(ps)
            aliases.append({
                "alias": alias_addr,
                "domain": dname,
                "addresses": members,
                "post_public": post_public,
            })
    return aliases


def parse_mox_queue(raw_text: str) -> list[dict]:
    items: list[dict] = []
    cur: dict | None = None
    for raw in raw_text.splitlines():
        s = raw.strip()
        if not s or s.lower() in ("messages:", "(none)"):
            continue
        if s.startswith("- "):
            if cur:
                items.append(cur)
            first = s[2:].strip()
            parts = first.split()
            qid = parts[0].rstrip(":") if parts else ""
            cur = {"id": qid, "summary": first, "details": [], "hold": "hold" in first.lower()}
        elif cur is not None:
            cur["details"].append(s)
            if "hold" in s.lower() and "true" in s.lower():
                cur["hold"] = True
    if cur:
        items.append(cur)
    return items


def parse_mox_suppressions(raw_text: str) -> list[dict]:
    items: list[dict] = []
    for raw in raw_text.splitlines():
        s = raw.strip()
        if not s or s.lower().startswith("suppressions") or s.lower() == "(none)":
            continue
        parts = s.split("\t") if "\t" in s else s.split(None, 5)
        if len(parts) >= 2:
            items.append({
                "account": parts[0].strip(),
                "address": parts[1].strip(),
                "manual": parts[2].strip() if len(parts) > 2 else "",
                "added": parts[3].strip() if len(parts) > 3 else "",
                "base_address": parts[4].strip() if len(parts) > 4 else "",
                "reason": parts[5].strip() if len(parts) > 5 else "",
            })
    return items


def list_mox_mail() -> dict:
    domains = parse_mox_domains()
    code, out, _ = mox_cmd(["config", "account", "list"])
    accounts: list[dict] = []
    if code == 0:
        for acc in [x.strip() for x in out.splitlines() if x.strip()]:
            ac, aout, _ = mox_cmd(["config", "account", "addresses", acc])
            addrs = [x.strip() for x in aout.splitlines() if x.strip()] if ac == 0 else []
            accounts.append({"name": acc, "addresses": addrs})
    return {"domains": domains, "accounts": accounts, "primary_domain": config.PRIMARY_MAIL_DOMAIN}
