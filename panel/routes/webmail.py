"""Native webmail API routes (folders, messages, attachments, flags, move, delete, draft, send)."""

from __future__ import annotations

import base64
import imaplib
import re
import time
import urllib.parse

from core.mail import list_mox_mail
from core.security import log_event, safe_content_disposition
from core.webmail import (
    _build_outbound_message,
    _fetch_raw_message,
    _imap_quote,
    _valid_webmail_address,
    extract_email_attachment,
    open_mox_imap,
    parse_email_message,
    webmail_list_folders,
    webmail_list_messages,
    webmail_send_message,
)


def handle(h, method: str, path: str, qs: dict[str, list[str]]) -> bool:
    if method == "GET" and path == "/api/webmail/accounts":
        if not h.require_auth():
            return True
        mail = list_mox_mail()
        addrs = []
        for acc in mail["accounts"]:
            for ad in acc["addresses"]:
                if "@" in ad and not ad.startswith("@"):
                    addrs.append({"account": acc["name"], "address": ad})
        h.send_json({"accounts": addrs})
        return True

    if method == "GET" and path == "/api/webmail/folders":
        if not h.require_auth():
            return True
        addr = _valid_webmail_address(qs.get("address", [""])[0])
        h.send_json({"address": addr, "folders": webmail_list_folders(addr)})
        return True

    if method == "GET" and path == "/api/webmail/messages":
        if not h.require_auth():
            return True
        addr = _valid_webmail_address(qs.get("address", [""])[0])
        folder = qs.get("folder", ["Inbox"])[0]
        limit = int(qs.get("limit", ["30"])[0] or 30)
        offset = int(qs.get("offset", ["0"])[0] or 0)
        search = qs.get("search", [""])[0]
        h.send_json(webmail_list_messages(addr, folder, limit, offset, search))
        return True

    if method == "GET" and path == "/api/webmail/message":
        if not h.require_auth():
            return True
        addr = _valid_webmail_address(qs.get("address", [""])[0])
        folder = qs.get("folder", ["Inbox"])[0]
        uid = qs.get("uid", [""])[0]
        with open_mox_imap(addr) as m:
            raw, flags = _fetch_raw_message(m, folder, uid, mark_seen=True)
        h.send_json(parse_email_message(raw, uid=uid, flags=flags))
        return True

    if method == "GET" and path == "/api/webmail/attachment":
        if not h.require_auth():
            return True
        addr = _valid_webmail_address(qs.get("address", [""])[0])
        folder = qs.get("folder", ["Inbox"])[0]
        uid = qs.get("uid", [""])[0]
        idx = int(qs.get("idx", ["0"])[0])
        with open_mox_imap(addr) as m:
            raw, _ = _fetch_raw_message(m, folder, uid, mark_seen=False)
        fname, ctype, payload = extract_email_attachment(raw, idx)
        h.send_response(200)
        h.send_header("Content-Type", ctype)
        h.send_header("Content-Disposition", safe_content_disposition("attachment", fname))
        h.send_header("Content-Length", str(len(payload)))
        h.send_security_headers()
        h.end_headers()
        h.wfile.write(payload)
        return True

    if method == "POST" and path == "/api/webmail/flags":
        if not h.require_auth(write=True):
            return True
        body = h.read_json()
        addr = _valid_webmail_address(str(body.get("address", "")))
        folder = str(body.get("folder", "Inbox"))
        uid = str(body.get("uid", ""))
        flag = str(body.get("flag", ""))
        if flag not in ("\\Seen", "\\Flagged", "\\Answered"):
            raise ValueError("Unsupported flag.")
        if not uid.isdigit():
            raise ValueError("Invalid UID.")
        op = "+FLAGS.SILENT" if body.get("value") else "-FLAGS.SILENT"
        with open_mox_imap(addr) as m:
            m.select(_imap_quote(folder), readonly=False)
            m.uid("STORE", uid, op, f"({flag})")
        h.send_json({"ok": True})
        return True

    if method == "POST" and path == "/api/webmail/move":
        if not h.require_auth(write=True):
            return True
        body = h.read_json()
        addr = _valid_webmail_address(str(body.get("address", "")))
        folder = str(body.get("folder", "Inbox"))
        dest = str(body.get("dest", "Trash"))
        uid = str(body.get("uid", ""))
        if not uid.isdigit():
            raise ValueError("Invalid UID.")
        with open_mox_imap(addr) as m:
            m.select(_imap_quote(folder), readonly=False)
            st, _ = m.uid("MOVE", uid, _imap_quote(dest))
            if st != "OK":
                m.uid("COPY", uid, _imap_quote(dest))
                m.uid("STORE", uid, "+FLAGS.SILENT", "(\\Deleted)")
                m.expunge()
        h.send_json({"ok": True})
        return True

    if method == "POST" and path == "/api/webmail/delete":
        if not h.require_auth(write=True):
            return True
        body = h.read_json()
        addr = _valid_webmail_address(str(body.get("address", "")))
        folder = str(body.get("folder", "Inbox"))
        uid = str(body.get("uid", ""))
        if not uid.isdigit():
            raise ValueError("Invalid UID.")
        with open_mox_imap(addr) as m:
            m.select(_imap_quote(folder), readonly=False)
            if folder.lower() == "trash":
                m.uid("STORE", uid, "+FLAGS.SILENT", "(\\Deleted)")
                m.expunge()
            else:
                st, _ = m.uid("MOVE", uid, _imap_quote("Trash"))
                if st != "OK":
                    m.uid("COPY", uid, _imap_quote("Trash"))
                    m.uid("STORE", uid, "+FLAGS.SILENT", "(\\Deleted)")
                    m.expunge()
        h.send_json({"ok": True})
        return True

    if method == "POST" and path == "/api/webmail/draft":
        if not h.require_auth(write=True):
            return True
        body = h.read_json()
        addr = _valid_webmail_address(str(body.get("address", "")))
        msg = _build_outbound_message(
            addr,
            str(body.get("to", "")),
            str(body.get("subject", "")),
            str(body.get("body", "")),
            str(body.get("cc", "")),
        )
        with open_mox_imap(addr) as m:
            m.append(_imap_quote("Drafts"), "(\\Draft \\Seen)", imaplib.Time2Internaldate(time.time()), msg.as_bytes())
        h.send_json({"ok": True})
        return True

    if method == "POST" and path == "/api/webmail/send":
        if not h.require_auth(write=True):
            return True
        body = h.read_json()
        addr = _valid_webmail_address(str(body.get("address", "")))
        res = webmail_send_message(
            addr,
            str(body.get("password", "")),
            str(body.get("to", "")),
            str(body.get("subject", "")),
            str(body.get("body", "")),
            str(body.get("cc", "")),
            str(body.get("in_reply_to", "")),
            str(body.get("references", "")),
        )
        h.send_json(res)
        return True

    # ---------- WEBSITES ----------

    return False
