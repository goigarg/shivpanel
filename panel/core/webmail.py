"""Native webmail client powered by Mox's Unix control socket (PREAUTH IMAP4) and MIME helpers."""

from __future__ import annotations

import base64
import email
import email.header
import email.message
import email.policy
import email.utils
import imaplib
import json
import os
import re
import smtplib
import socket
import ssl
import time
import urllib.request
from contextlib import contextmanager
from datetime import timezone
from pathlib import Path

from core import config
from core.mail import _mox_public_https_ips, list_mox_mail

def _decode_mime_header(value: str | None) -> str:
    if not value:
        return ""
    try:
        parts = email.header.decode_header(value)
        out = []
        for chunk, enc in parts:
            if isinstance(chunk, bytes):
                out.append(chunk.decode(enc or "utf-8", errors="replace"))
            else:
                out.append(chunk)
        return "".join(out).strip()
    except Exception:
        return str(value).strip()


def parse_email_message(raw_bytes: bytes, uid: str = "", flags: list[str] | None = None) -> dict:
    """Parse raw RFC822 message bytes into clean JSON-safe text/HTML bodies and attachment metadata."""
    msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
    text_parts: list[str] = []
    html_parts: list[str] = []
    attachments: list[dict] = []
    att_idx = 0

    def walk_part(part: email.message.Message) -> None:
        nonlocal att_idx
        if part.is_multipart():
            for sub in part.iter_parts():
                walk_part(sub)
            return
        disp = (part.get_content_disposition() or "").lower()
        filename = part.get_filename()
        ctype = (part.get_content_type() or "application/octet-stream").lower()
        payload = part.get_payload(decode=True) or b""
        if disp == "attachment" or filename:
            attachments.append({
                "index": att_idx,
                "filename": _decode_mime_header(filename) or f"attachment-{att_idx + 1}",
                "content_type": ctype,
                "size": len(payload),
            })
            att_idx += 1
        elif ctype == "text/plain":
            charset = part.get_content_charset() or "utf-8"
            text_parts.append(payload.decode(charset, errors="replace"))
        elif ctype == "text/html":
            charset = part.get_content_charset() or "utf-8"
            html_parts.append(payload.decode(charset, errors="replace"))
        elif disp == "inline" and ctype.startswith("image/"):
            attachments.append({
                "index": att_idx,
                "filename": f"inline-{att_idx + 1}.{ctype.split('/')[-1]}",
                "content_type": ctype,
                "size": len(payload),
            })
            att_idx += 1

    walk_part(msg)
    return {
        "uid": str(uid),
        "flags": list(flags or []),
        "subject": _decode_mime_header(msg.get("Subject")) or "(no subject)",
        "from": _decode_mime_header(msg.get("From")),
        "to": _decode_mime_header(msg.get("To")),
        "cc": _decode_mime_header(msg.get("Cc")),
        "date": str(msg.get("Date") or ""),
        "message_id": str(msg.get("Message-ID") or ""),
        "references": str(msg.get("References") or ""),
        "text_body": "\n".join(text_parts),
        "html_body": "\n".join(html_parts),
        "attachments": attachments,
    }


def extract_email_attachment(raw_bytes: bytes, idx: int) -> tuple[str, str, bytes]:
    msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
    cur = 0

    def walk(part: email.message.Message) -> tuple[str, str, bytes] | None:
        nonlocal cur
        if part.is_multipart():
            for sub in part.iter_parts():
                res = walk(sub)
                if res is not None:
                    return res
            return None
        disp = (part.get_content_disposition() or "").lower()
        filename = part.get_filename()
        ctype = (part.get_content_type() or "application/octet-stream").lower()
        if disp == "attachment" or filename or (disp == "inline" and ctype.startswith("image/")):
            if cur == idx:
                payload = part.get_payload(decode=True) or b""
                safe_name = os.path.basename(_decode_mime_header(filename) or f"attachment-{idx + 1}")
                return safe_name, ctype, payload
            cur += 1
        return None

    found = walk(msg)
    if found is None:
        raise ValueError("Attachment not found.")
    return found


def ensure_mox_ctl_link() -> None:
    """Mox `admin imapserve` expects config/ctl; symlink to ../data/ctl if missing."""
    data_ctl = config.MOX_DIR / "data" / "ctl"
    cfg_ctl = config.MOX_DIR / "config" / "ctl"
    if data_ctl.exists() and not cfg_ctl.exists():
        try:
            cfg_ctl.symlink_to("../data/ctl")
        except Exception:
            pass


def _valid_webmail_address(address: str) -> str:
    addr = address.strip().lower()
    if "@" not in addr:
        raise ValueError("Invalid email address.")
    mail = list_mox_mail()
    all_addrs = {a.lower() for acc in mail["accounts"] for a in acc["addresses"] if "@" in a and not a.startswith("@")}
    if addr not in all_addrs:
        raise ValueError(f"Address '{addr}' is not configured in Mox.")
    return addr


def _imap_quote(name: str) -> str:
    if any(ch in name for ch in ("\r", "\n", "\x00")):
        raise ValueError("Invalid mailbox name.")
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _parse_imap_list_line(raw: bytes) -> tuple[list[str], str] | None:
    line = raw.decode("utf-8", errors="replace").strip()
    m = re.match(r'^\(([^)]*)\)\s+(?:"[^"]*"|NIL)\s+(.+)$', line)
    if not m:
        return None
    flags = [f.strip() for f in m.group(1).split() if f.strip()]
    name = m.group(2).strip()
    if name.startswith('"') and name.endswith('"'):
        name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return flags, name


def _parse_imap_flags(meta: bytes) -> list[str]:
    m = re.search(rb"FLAGS\s*\(([^)]*)\)", meta)
    if not m:
        return []
    return [f.decode("utf-8", errors="ignore") for f in m.group(1).split() if f]


def find_mox_ctl_socket() -> Path:
    for candidate in (config.MOX_DIR / "data" / "ctl", config.MOX_DIR / "config" / "ctl"):
        if candidate.exists():
            return candidate
    raise RuntimeError(f"Mox control socket not found under {config.MOX_DIR}/data/ctl")


class _MoxCtlIMAP4(imaplib.IMAP4):
    """Direct Unix-socket IMAP4 client for Mox's data/ctl `imapserve` protocol.

    Avoids `mox admin imapserve`'s 4 KB bufio bug that discards the buffered
    `* PREAUTH ...` greeting when `ok\\n` and the greeting arrive together.
    """

    def __init__(self, ctl_path: Path, address: str, timeout: float = 30.0) -> None:
        self._ctl_path = str(ctl_path)
        self._preauth_address = address
        super().__init__(host="", port=0, timeout=timeout)

    def open(self, host: str = "", port: int = 0, timeout: float | None = None) -> None:
        self.host = self._ctl_path
        self.port = 0
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout if timeout is not None else 30.0)
        try:
            sock.connect(self._ctl_path)
            sock.sendall(f"imapserve\n{self._preauth_address}\n".encode("utf-8"))
            # Read exactly up to the first '\n' one byte at a time so any
            # coalesced `* PREAUTH ...` bytes stay unread in the kernel buffer.
            def _readline_exact() -> str:
                buf = bytearray()
                while True:
                    ch = sock.recv(1)
                    if not ch:
                        raise RuntimeError("Mox control socket closed before replying.")
                    if ch == b"\n":
                        return buf.decode("utf-8", errors="replace").strip()
                    if len(buf) > 4096:
                        raise RuntimeError("Unexpected response from Mox control socket.")
                    buf.extend(ch)

            reply = _readline_exact()
            # Mox v0.0.18+ sends a `ctlv0\n` protocol banner before `ok\n`.
            if reply == "ctlv0":
                reply = _readline_exact()
            if reply != "ok":
                raise RuntimeError(f"Mox imapserve error: {reply or 'empty response'}")
            self.sock = sock
            self.file = sock.makefile("rb")
        except Exception:
            try:
                sock.close()
            except Exception:
                pass
            raise


@contextmanager
def open_mox_imap(address: str, timeout: float = 30.0):
    ctl_path = find_mox_ctl_socket()
    conn = _MoxCtlIMAP4(ctl_path, address, timeout=timeout)
    try:
        yield conn
    finally:
        try:
            conn.logout()
        except Exception:
            try:
                conn.shutdown()
            except Exception:
                pass


def webmail_list_folders(address: str) -> list[dict]:
    order = {"Inbox": 0, "Drafts": 1, "Sent": 2, "Archive": 3, "Junk": 4, "Trash": 5}
    folders: list[dict] = []
    with open_mox_imap(address) as m:
        typ, data = m.list()
        if typ != "OK":
            raise RuntimeError("Failed to list mailboxes.")
        for raw in data or []:
            if not isinstance(raw, bytes):
                continue
            parsed = _parse_imap_list_line(raw)
            if not parsed:
                continue
            flags, name = parsed
            total = unread = 0
            st_typ, st_data = m.status(_imap_quote(name), "(MESSAGES UNSEEN)")
            if st_typ == "OK" and st_data and isinstance(st_data[0], bytes):
                sline = st_data[0].decode("utf-8", errors="ignore")
                mm = re.search(r"MESSAGES\s+(\d+)", sline)
                mu = re.search(r"UNSEEN\s+(\d+)", sline)
                total = int(mm.group(1)) if mm else 0
                unread = int(mu.group(1)) if mu else 0
            folders.append({"name": name, "flags": flags, "total": total, "unread": unread})
    folders.sort(key=lambda f: (order.get(f["name"], 50), f["name"].lower()))
    return folders


def _message_sort_ts(msg_date: str, meta: bytes) -> float:
    """Return Unix timestamp preferring IMAP INTERNALDATE (true arrival time), falling back to Date header."""
    im = re.search(rb'INTERNALDATE\s+"([^"]+)"', meta)
    if im:
        try:
            dt = email.utils.parsedate_to_datetime(im.group(1).decode("ascii", errors="ignore"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except Exception:
            pass
    if msg_date:
        try:
            dt = email.utils.parsedate_to_datetime(msg_date)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except Exception:
            pass
    return 0.0


def webmail_list_messages(address: str, folder: str, limit: int = 30, offset: int = 0, search: str = "") -> dict:
    limit = max(1, min(100, limit))
    offset = max(0, offset)
    with open_mox_imap(address) as m:
        typ, _ = m.select(_imap_quote(folder), readonly=True)
        if typ != "OK":
            raise ValueError(f"Mailbox '{folder}' not found.")
        if search.strip():
            q = _imap_quote(search.strip())
            st, uid_data = m.uid("SEARCH", "TEXT", q)
            if st != "OK":
                st, uid_data = m.uid("SEARCH", "ALL")
        else:
            st, uid_data = m.uid("SEARCH", "ALL")
        all_uids = [
            u for u in (uid_data[0].decode("ascii", errors="ignore").split() if st == "OK" and uid_data and uid_data[0] else [])
            if u.isdigit()
        ]
        # RFC 3501 does not guarantee SEARCH returns UIDs sorted ascending — sort numerically newest first.
        all_uids.sort(key=int, reverse=True)
        total = len(all_uids)
        page_uids = all_uids[offset:offset + limit]
        messages: list[dict] = []
        if page_uids:
            uid_set = ",".join(page_uids)
            ft, fdata = m.uid(
                "FETCH",
                uid_set,
                "(UID FLAGS INTERNALDATE BODY.PEEK[HEADER.FIELDS (SUBJECT FROM TO DATE MESSAGE-ID)] BODYSTRUCTURE)",
            )
            if ft == "OK" and fdata:
                for item in fdata:
                    if not isinstance(item, tuple) or len(item) < 2:
                        continue
                    meta, hdr_bytes = item[0], item[1]
                    um = re.search(rb"UID\s+(\d+)", meta)
                    if not um:
                        continue
                    uid_s = um.group(1).decode("ascii")
                    flags = _parse_imap_flags(meta)
                    hdr = email.message_from_bytes(hdr_bytes, policy=email.policy.default)
                    date_s = str(hdr.get("Date") or "")
                    has_att = b'"attachment"' in meta.lower() or b'"ATTACHMENT"' in meta
                    messages.append({
                        "uid": uid_s,
                        "flags": flags,
                        "seen": "\\Seen" in flags,
                        "flagged": "\\Flagged" in flags,
                        "subject": _decode_mime_header(hdr.get("Subject")) or "(no subject)",
                        "from": _decode_mime_header(hdr.get("From")),
                        "to": _decode_mime_header(hdr.get("To")),
                        "date": date_s,
                        "has_attachment": has_att,
                        "_ts": _message_sort_ts(date_s, meta),
                    })
                messages.sort(key=lambda x: (x["_ts"], int(x["uid"])), reverse=True)
                for msg in messages:
                    msg.pop("_ts", None)
        return {"folder": folder, "messages": messages, "total": total, "limit": limit, "offset": offset}


def _fetch_raw_message(m: imaplib.IMAP4, folder: str, uid: str, mark_seen: bool = False) -> tuple[bytes, list[str]]:
    if not uid.isdigit():
        raise ValueError("Invalid message UID.")
    typ, _ = m.select(_imap_quote(folder), readonly=not mark_seen)
    if typ != "OK":
        raise ValueError(f"Mailbox '{folder}' not found.")
    fetch_cmd = "(FLAGS BODY[])" if mark_seen else "(FLAGS BODY.PEEK[])"
    ft, fdata = m.uid("FETCH", uid, fetch_cmd)
    if ft != "OK" or not fdata:
        raise ValueError("Message not found.")
    for item in fdata:
        if isinstance(item, tuple) and len(item) >= 2:
            return item[1], _parse_imap_flags(item[0])
    raise ValueError("Message not found.")


def _build_outbound_message(from_addr: str, to_addr: str, subject: str, body: str, cc: str = "", in_reply_to: str = "", references: str = "") -> email.message.EmailMessage:
    msg = email.message.EmailMessage()
    msg["From"] = from_addr
    msg["To"] = to_addr
    if cc.strip():
        msg["Cc"] = cc.strip()
    msg["Subject"] = subject.strip() or "(no subject)"
    msg["Date"] = email.utils.formatdate(localtime=True)
    msg["Message-ID"] = email.utils.make_msgid(domain=from_addr.split("@", 1)[1])
    if in_reply_to.strip():
        msg["In-Reply-To"] = in_reply_to.strip()
    if references.strip():
        msg["References"] = references.strip()
    msg.set_content(body)
    return msg


def webmail_send_message(from_addr: str, password: str, to_addr: str, subject: str, body: str, cc: str = "", in_reply_to: str = "", references: str = "") -> dict:
    if not password:
        raise ValueError("Mailbox password is required to send email.")
    if not to_addr.strip():
        raise ValueError("Recipient (To) is required.")
    msg = _build_outbound_message(from_addr, to_addr.strip(), subject, body, cc, in_reply_to, references)
    raw = msg.as_bytes()
    rcpts = [addr for _, addr in email.utils.getaddresses([to_addr, cc]) if addr]
    if not rcpts:
        raise ValueError("No valid recipient email addresses found.")

    sent_via = ""
    last_err = ""
    # 1. Try SMTPS (465) on Mox's listener IP
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    for host_ip in _mox_public_https_ips():
        try:
            with smtplib.SMTP_SSL(host_ip, 465, timeout=15, context=ctx) as smtp:
                smtp.login(from_addr, password)
                smtp.sendmail(from_addr, rcpts, raw)
            sent_via = "smtps"
            break
        except smtplib.SMTPAuthenticationError:
            raise ValueError("Authentication failed — check the mailbox password.")
        except Exception as e:
            last_err = str(e)

    # 2. Fallback: Mox WebAPIHTTP on localhost (works even without public TLS cert)
    if not sent_via:
        try:
            auth_b64 = base64.b64encode(f"{from_addr}:{password}".encode("utf-8")).decode("ascii")
            payload = json.dumps({
                "From": [{"Address": from_addr}],
                "To": [{"Address": r} for r in rcpts],
                "Subject": msg["Subject"],
                "Text": body,
            }).encode("utf-8")
            req = urllib.request.Request(
                "http://127.0.0.1/webapi/v0/Send",
                data=payload,
                headers={"Content-Type": "application/json", "Authorization": f"Basic {auth_b64}"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                resp.read()
            sent_via = "webapi"
        except Exception as e:
            raise RuntimeError(f"Failed to send email ({last_err or e}).")

    # Save a copy to Sent via IMAP PREAUTH
    try:
        with open_mox_imap(from_addr) as m:
            m.append(_imap_quote("Sent"), "(\\Seen)", imaplib.Time2Internaldate(time.time()), raw)
    except Exception:
        pass
    return {"ok": True, "via": sent_via, "message_id": msg["Message-ID"]}
