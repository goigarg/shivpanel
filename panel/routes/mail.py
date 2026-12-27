"""Mail administration routes (domains, accounts, aliases, queue, suppressions, DNS, server)."""

from __future__ import annotations

import re
import secrets
import urllib.parse

from core import config
from core.mail import (
    list_mox_aliases,
    list_mox_mail,
    parse_mox_dns_records,
    parse_mox_dnscheck_summary,
    parse_mox_queue,
    parse_mox_suppressions,
)
from core.system import mox_cmd, service_action, service_state
from core.websites import validate_domain


def handle(h, method: str, path: str, qs: dict[str, list[str]]) -> bool:
    if method == "GET" and path == "/api/mail":
        if not h.require_auth():
            return True
        h.send_json(list_mox_mail())
        return True

    if method == "POST" and path == "/api/mail/domains":
        if not h.require_auth(write=True):
            return True
        body = h.read_json()
        domain = validate_domain(str(body.get("domain", "")), allow_reserved=True)
        account = str(body.get("account", "admin")).strip().lower()
        if not config.ACCOUNT_RE.match(account):
            raise ValueError("Invalid postmaster account name.")
        code, out, err = mox_cmd(["config", "domain", "add", domain, account])
        if code != 0:
            raise RuntimeError(err.strip() or out.strip() or "Failed to add domain.")
        _, dns_out, _ = mox_cmd(["config", "dnsrecords", domain])
        h.send_json({"ok": True, "domain": domain, "dns_records": dns_out})
        return True

    m = re.match(r"^/api/mail/domains/([^/]+)/toggle$", path)
    if method == "POST" and m:
        if not h.require_auth(write=True):
            return True
        domain = validate_domain(urllib.parse.unquote(m.group(1)), allow_reserved=True)
        body = h.read_json()
        action = "enable" if body.get("enabled") else "disable"
        code, out, err = mox_cmd(["config", "domain", action, domain])
        if code != 0:
            raise RuntimeError(err.strip() or out.strip())
        h.send_json({"ok": True})
        return True

    m = re.match(r"^/api/mail/domains/([^/]+)/dns$", path)
    if method == "GET" and m:
        if not h.require_auth():
            return True
        domain = validate_domain(urllib.parse.unquote(m.group(1)), allow_reserved=True)
        _, recs, rec_err = mox_cmd(["config", "dnsrecords", domain])
        _, chk, chk_err = mox_cmd(["config", "dnscheck", domain], timeout=30)
        raw_recs = recs or rec_err
        raw_chk = chk or chk_err
        h.send_json({
            "domain": domain,
            "records": raw_recs,
            "parsed_records": parse_mox_dns_records(raw_recs, domain),
            "check": raw_chk,
            "check_summary": parse_mox_dnscheck_summary(raw_chk),
        })
        return True

    m = re.match(r"^/api/mail/domains/([^/]+)$", path)
    if method == "DELETE" and m:
        if not h.require_auth(write=True):
            return True
        domain = validate_domain(urllib.parse.unquote(m.group(1)), allow_reserved=True)
        if config.PRIMARY_MAIL_DOMAIN and domain == config.PRIMARY_MAIL_DOMAIN:
            raise ValueError(f"Refusing to delete primary mail hostname domain {config.PRIMARY_MAIL_DOMAIN}.")
        code, out, err = mox_cmd(["config", "domain", "rm", domain])
        if code != 0:
            raise RuntimeError(err.strip() or out.strip())
        h.send_json({"ok": True})
        return True

    if method == "POST" and path == "/api/mail/accounts":
        if not h.require_auth(write=True):
            return True
        body = h.read_json()
        account = str(body.get("account", "")).strip().lower()
        email = str(body.get("email", "")).strip().lower()
        password = str(body.get("password", "")).strip()
        if not config.ACCOUNT_RE.match(account):
            raise ValueError("Invalid account name (a-z, 0-9, ., _, -).")
        if "@" not in email:
            raise ValueError("Invalid email address.")
        lp, dom = email.split("@", 1)
        if not config.LOCALPART_RE.match(lp):
            raise ValueError("Invalid email local part.")
        validate_domain(dom, allow_reserved=True)
        if len(password) < 8:
            raise ValueError("Password must be at least 8 characters.")
        code, out, err = mox_cmd(["config", "account", "add", account, f"{lp}@{dom}"])
        if code != 0:
            raise RuntimeError(err.strip() or out.strip())
        pcode, pout, perr = mox_cmd(["setaccountpassword", account], stdin_text=password + "\n")
        if pcode != 0:
            raise RuntimeError(perr.strip() or pout.strip())
        h.send_json({"ok": True, "account": account, "email": f"{lp}@{dom}"})
        return True

    m = re.match(r"^/api/mail/accounts/([^/]+)/password$", path)
    if method == "POST" and m:
        if not h.require_auth(write=True):
            return True
        account = urllib.parse.unquote(m.group(1)).strip().lower()
        if not config.ACCOUNT_RE.match(account):
            raise ValueError("Invalid account name.")
        body = h.read_json()
        password = str(body.get("password", "")).strip()
        if len(password) < 8:
            raise ValueError("Password must be at least 8 characters.")
        code, out, err = mox_cmd(["setaccountpassword", account], stdin_text=password + "\n")
        if code != 0:
            raise RuntimeError(err.strip() or out.strip())
        h.send_json({"ok": True})
        return True

    m = re.match(r"^/api/mail/accounts/([^/]+)$", path)
    if method == "DELETE" and m:
        if not h.require_auth(write=True):
            return True
        account = urllib.parse.unquote(m.group(1)).strip().lower()
        if not config.ACCOUNT_RE.match(account):
            raise ValueError("Invalid account name.")
        if account == "admin":
            raise ValueError("Refusing to delete the postmaster 'admin' account.")
        code, out, err = mox_cmd(["config", "account", "rm", account])
        if code != 0:
            raise RuntimeError(err.strip() or out.strip())
        h.send_json({"ok": True})
        return True

    if method == "POST" and path == "/api/mail/addresses":
        if not h.require_auth(write=True):
            return True
        body = h.read_json()
        address = str(body.get("address", "")).strip().lower()
        account = str(body.get("account", "")).strip().lower()
        if not config.ACCOUNT_RE.match(account):
            raise ValueError("Invalid account name.")
        if "@" not in address:
            raise ValueError("Use user@domain or @domain (for catch-all).")
        lp, dom = address.split("@", 1)
        if lp and not config.LOCALPART_RE.match(lp):
            raise ValueError("Invalid email local part.")
        validate_domain(dom, allow_reserved=True)
        code, out, err = mox_cmd(["config", "address", "add", f"{lp}@{dom}", account])
        if code != 0:
            raise RuntimeError(err.strip() or out.strip())
        h.send_json({"ok": True})
        return True

    if method == "DELETE" and path == "/api/mail/addresses":
        if not h.require_auth(write=True):
            return True
        body = h.read_json()
        address = str(body.get("address", "")).strip().lower()
        if "@" not in address:
            raise ValueError("Invalid address.")
        lp, dom = address.split("@", 1)
        if lp and not config.LOCALPART_RE.match(lp):
            raise ValueError("Invalid local part.")
        validate_domain(dom, allow_reserved=True)
        code, out, err = mox_cmd(["config", "address", "rm", f"{lp}@{dom}"])
        if code != 0:
            raise RuntimeError(err.strip() or out.strip())
        h.send_json({"ok": True})
        return True

    m = re.match(r"^/api/mail/accounts/([^/]+)/toggle$", path)
    if method == "POST" and m:
        if not h.require_auth(write=True):
            return True
        account = urllib.parse.unquote(m.group(1)).strip().lower()
        if not config.ACCOUNT_RE.match(account):
            raise ValueError("Invalid account name.")
        body = h.read_json()
        if body.get("enabled"):
            code, out, err = mox_cmd(["config", "account", "enable", account])
        else:
            if account == "admin":
                raise ValueError("Refusing to disable the postmaster 'admin' account.")
            reason = " ".join(str(body.get("reason", "Disabled by administrator")).splitlines()).strip()[:120]
            code, out, err = mox_cmd(["config", "account", "disable", account, reason])
        if code != 0:
            raise RuntimeError(err.strip() or out.strip())
        h.send_json({"ok": True})
        return True

    # ---------- MAIL ALIASES / LISTS ----------
    if method == "GET" and path == "/api/mail/aliases":
        if not h.require_auth():
            return True
        h.send_json({"aliases": list_mox_aliases()})
        return True

    if method == "POST" and path == "/api/mail/aliases":
        if not h.require_auth(write=True):
            return True
        body = h.read_json()
        alias_addr = str(body.get("alias", "")).strip().lower()
        if "@" not in alias_addr:
            raise ValueError("Alias must be an email address (e.g. team@example.com).")
        lp, dom = alias_addr.split("@", 1)
        if not config.LOCALPART_RE.match(lp):
            raise ValueError("Invalid alias local part.")
        validate_domain(dom, allow_reserved=True)
        raw_members = body.get("addresses") or []
        if isinstance(raw_members, str):
            raw_members = [x.strip() for x in re.split(r"[,\s]+", raw_members) if x.strip()]
        members = []
        for mem in raw_members:
            ma = str(mem).strip().lower()
            if "@" not in ma:
                raise ValueError(f"Invalid member address: {ma}")
            mlp, mdom = ma.split("@", 1)
            if not config.LOCALPART_RE.match(mlp):
                raise ValueError(f"Invalid member local part: {ma}")
            validate_domain(mdom, allow_reserved=True)
            members.append(f"{mlp}@{mdom}")
        if not members:
            raise ValueError("Provide at least one destination member address.")
        code, out, err = mox_cmd(["config", "alias", "add", f"{lp}@{dom}", *members])
        if code != 0:
            raise RuntimeError(err.strip() or out.strip())
        h.send_json({"ok": True})
        return True

    if method == "DELETE" and path == "/api/mail/aliases":
        if not h.require_auth(write=True):
            return True
        body = h.read_json()
        alias_addr = str(body.get("alias", "")).strip().lower()
        if "@" not in alias_addr:
            raise ValueError("Invalid alias address.")
        lp, dom = alias_addr.split("@", 1)
        if not config.LOCALPART_RE.match(lp):
            raise ValueError("Invalid alias local part.")
        validate_domain(dom, allow_reserved=True)
        code, out, err = mox_cmd(["config", "alias", "rm", f"{lp}@{dom}"])
        if code != 0:
            raise RuntimeError(err.strip() or out.strip())
        h.send_json({"ok": True})
        return True

    if path == "/api/mail/aliases/members" and method in ("POST", "DELETE"):
        if not h.require_auth(write=True):
            return True
        body = h.read_json()
        alias_addr = str(body.get("alias", "")).strip().lower()
        member = str(body.get("address", "")).strip().lower()
        for a in (alias_addr, member):
            if "@" not in a:
                raise ValueError(f"Invalid email address: {a}")
            alp, adom = a.split("@", 1)
            if not config.LOCALPART_RE.match(alp):
                raise ValueError(f"Invalid email local part: {a}")
            validate_domain(adom, allow_reserved=True)
        sub = "addaddr" if method == "POST" else "rmaddr"
        code, out, err = mox_cmd(["config", "alias", sub, alias_addr, member])
        if code != 0:
            raise RuntimeError(err.strip() or out.strip())
        h.send_json({"ok": True})
        return True

    # ---------- MAIL QUEUE ----------
    if method == "GET" and path == "/api/mail/queue":
        if not h.require_auth():
            return True
        code, out, err = mox_cmd(["queue", "list"])
        raw = out if code == 0 else (err or out)
        h.send_json({"items": parse_mox_queue(raw), "raw": raw, "ok": code == 0})
        return True

    if method == "POST" and path == "/api/mail/queue/action":
        if not h.require_auth(write=True):
            return True
        body = h.read_json()
        action = str(body.get("action", "")).strip().lower()
        qid = str(body.get("id", "")).strip()
        if qid and not qid.isdigit():
            raise ValueError("Invalid queue message ID.")
        if action == "retry":
            args = ["queue", "schedule", "-now", *(["-ids", qid] if qid else []), "0s"]
        elif action in ("hold", "unhold", "drop", "fail"):
            args = ["queue", action, *(["-ids", qid] if qid else [])]
        else:
            raise ValueError("Unsupported queue action.")
        code, out, err = mox_cmd(args)
        if code != 0:
            raise RuntimeError(err.strip() or out.strip())
        h.send_json({"ok": True, "output": (out or err).strip()})
        return True

    m = re.match(r"^/api/mail/queue/(\d+)/dump$", path)
    if method == "GET" and m:
        if not h.require_auth():
            return True
        code, out, err = mox_cmd(["queue", "dump", m.group(1)])
        if code != 0:
            raise RuntimeError(err.strip() or out.strip())
        h.send_json({"id": m.group(1), "dump": out})
        return True

    # ---------- MAIL SUPPRESSIONS ----------
    if method == "GET" and path == "/api/mail/suppressions":
        if not h.require_auth():
            return True
        code, out, err = mox_cmd(["queue", "suppress", "list"])
        raw = out if code == 0 else (err or out)
        h.send_json({"items": parse_mox_suppressions(raw), "raw": raw, "ok": code == 0})
        return True

    if method == "POST" and path == "/api/mail/suppressions":
        if not h.require_auth(write=True):
            return True
        body = h.read_json()
        account = str(body.get("account", "")).strip().lower()
        address = str(body.get("address", "")).strip().lower()
        reason = " ".join(str(body.get("reason", "Manually suppressed")).splitlines()).strip()[:120]
        if not config.ACCOUNT_RE.match(account):
            raise ValueError("Invalid account name.")
        if "@" not in address:
            raise ValueError("Invalid email address.")
        alp, adom = address.split("@", 1)
        if not config.LOCALPART_RE.match(alp):
            raise ValueError("Invalid email local part.")
        validate_domain(adom, allow_reserved=True)
        code, out, err = mox_cmd(["queue", "suppress", "add", "-reason", reason, account, address])
        if code != 0:
            raise RuntimeError(err.strip() or out.strip())
        h.send_json({"ok": True})
        return True

    if method == "DELETE" and path == "/api/mail/suppressions":
        if not h.require_auth(write=True):
            return True
        body = h.read_json()
        account = str(body.get("account", "")).strip().lower()
        address = str(body.get("address", "")).strip().lower()
        if not config.ACCOUNT_RE.match(account):
            raise ValueError("Invalid account name.")
        if "@" not in address:
            raise ValueError("Invalid email address.")
        code, out, err = mox_cmd(["queue", "suppress", "remove", account, address])
        if code != 0:
            raise RuntimeError(err.strip() or out.strip())
        h.send_json({"ok": True})
        return True

    # ---------- MAIL SERVER ACTIONS ----------
    if method == "GET" and path == "/api/mail/server":
        if not h.require_auth():
            return True
        vc, vout, verr = mox_cmd(["version"])
        tc, tout, terr = mox_cmd(["config", "test"])
        h.send_json({
            "version": (vout or verr).strip(),
            "config_ok": tc == 0,
            "config_output": (tout or terr).strip(),
        })
        return True

    if method == "POST" and path == "/api/mail/server/action":
        if not h.require_auth(write=True):
            return True
        body = h.read_json()
        action = str(body.get("action", "")).strip().lower()
        if action == "configtest":
            code, out, err = mox_cmd(["config", "test"])
        elif action == "retrain":
            code, out, err = mox_cmd(["retrain"], timeout=60)
        elif action == "checkupdate":
            code, out, err = mox_cmd(["checkupdate"], timeout=30)
        else:
            raise ValueError("Unsupported server action.")
        h.send_json({"ok": code == 0, "output": (out + "\n" + err).strip()})
        return True

    # ---------- NATIVE WEBMAIL (MOX IMAP PREAUTH) ----------

    return False
