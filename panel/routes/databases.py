"""SQLite database management and browser-based table/row/SQL editor routes."""

from __future__ import annotations

import base64
import os
import re
import sqlite3
import urllib.parse
from pathlib import Path

from core import config
from core.databases import (
    SQL_TYPES,
    _format_cell,
    list_sqlite_dbs,
    quote_ident,
    safe_db_path,
    sqlite_create_table_sql,
    sqlite_table_columns,
    sqlite_table_exists,
    validate_sql_ident,
)
from core.security import log_event, safe_content_disposition


def handle(h, method: str, path: str, qs: dict[str, list[str]]) -> bool:
    if method == "GET" and path == "/api/dbs":
        if not h.require_auth():
            return True
        h.send_json({"databases": list_sqlite_dbs(), "dir": str(config.DB_DIR)})
        return True

    if method == "POST" and path == "/api/dbs":
        if not h.require_auth(write=True):
            return True
        body = h.read_json()
        dbp = safe_db_path(str(body.get("name", "")))
        if dbp.exists():
            raise ValueError("Database already exists.")
        with sqlite3.connect(dbp) as c:
            c.execute("PRAGMA journal_mode=WAL;")
            c.commit()
        config.chown_web(dbp)
        try:
            os.chmod(dbp, 0o664)
        except Exception:
            pass
        h.send_json({"ok": True, "name": dbp.stem, "path": str(dbp)})
        return True

    m = re.match(r"^/api/dbs/([^/]+)/tables$", path)
    if m:
        dbp = safe_db_path(urllib.parse.unquote(m.group(1)))
        if not dbp.exists():
            raise ValueError("Database not found.")
        if method == "GET":
            if not h.require_auth():
                return True
            tables = []
            with sqlite3.connect(dbp, timeout=5) as c:
                rows = c.execute(
                    "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                ).fetchall()
                for name, sql in rows:
                    cnt = c.execute(f"SELECT COUNT(*) FROM {quote_ident(name)}").fetchone()[0]
                    tables.append({"name": name, "sql": sql or "", "rows": cnt})
            h.send_json({"name": dbp.stem, "path": str(dbp), "size": dbp.stat().st_size, "tables": tables})
            return True
        if method == "POST":
            if not h.require_auth(write=True):
                return True
            body = h.read_json()
            ddl = sqlite_create_table_sql(str(body.get("name", "")), body.get("columns") or [])
            with sqlite3.connect(dbp, timeout=10) as c:
                c.execute(ddl)
                c.commit()
            h.send_json({"ok": True, "sql": ddl})
            return True

    m = re.match(r"^/api/dbs/([^/]+)/table/([^/]+)/schema$", path)
    if method == "GET" and m:
        if not h.require_auth():
            return True
        dbp = safe_db_path(urllib.parse.unquote(m.group(1)))
        table = urllib.parse.unquote(m.group(2))
        if not dbp.exists():
            raise ValueError("Database not found.")
        with sqlite3.connect(dbp, timeout=5) as c:
            if not sqlite_table_exists(c, table):
                raise ValueError(f"Table '{table}' not found.")
            cols = sqlite_table_columns(c, table)
            sql_row = c.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            idx_rows = c.execute(f"PRAGMA index_list({quote_ident(table)})").fetchall()
            indexes = []
            for ir in idx_rows:
                icols = [x[2] for x in c.execute(f"PRAGMA index_info({quote_ident(ir[1])})").fetchall()]
                indexes.append({"name": ir[1], "unique": bool(ir[2]), "columns": icols})
            row_count = c.execute(f"SELECT COUNT(*) FROM {quote_ident(table)}").fetchone()[0]
        h.send_json({
            "table": table,
            "columns": cols,
            "indexes": indexes,
            "sql": (sql_row[0] if sql_row else "") or "",
            "rows": row_count,
        })
        return True

    m = re.match(r"^/api/dbs/([^/]+)/table/([^/]+)/rows$", path)
    if m:
        dbp = safe_db_path(urllib.parse.unquote(m.group(1)))
        table = urllib.parse.unquote(m.group(2))
        if not dbp.exists():
            raise ValueError("Database not found.")
        if method == "GET":
            if not h.require_auth():
                return True
            limit = max(1, min(200, int(qs.get("limit", ["50"])[0] or 50)))
            offset = max(0, int(qs.get("offset", ["0"])[0] or 0))
            search = qs.get("search", [""])[0].strip()
            sort_col = qs.get("sort", [""])[0].strip()
            sort_dir = "DESC" if qs.get("dir", ["asc"])[0].lower() == "desc" else "ASC"
            with sqlite3.connect(dbp, timeout=5) as c:
                if not sqlite_table_exists(c, table):
                    raise ValueError(f"Table '{table}' not found.")
                cols = sqlite_table_columns(c, table)
                col_names = [col["name"] for col in cols]
                where_sql = ""
                params: list = []
                if search:
                    like = f"%{search}%"
                    where_sql = " WHERE " + " OR ".join(f"CAST({quote_ident(cn)} AS TEXT) LIKE ?" for cn in col_names)
                    params.extend([like] * len(col_names))
                order_sql = ""
                if sort_col and sort_col in col_names:
                    order_sql = f" ORDER BY {quote_ident(sort_col)} {sort_dir}"
                else:
                    order_sql = " ORDER BY rowid ASC"
                qt = quote_ident(table)
                total = c.execute(f"SELECT COUNT(*) FROM {qt}{where_sql}", params).fetchone()[0]
                select_cols = ", ".join(quote_ident(cn) for cn in col_names)
                raw_rows = c.execute(
                    f"SELECT rowid AS _sp_rowid, {select_cols} FROM {qt}{where_sql}{order_sql} LIMIT ? OFFSET ?",
                    [*params, limit, offset],
                ).fetchall()
                rows = [
                    {"rowid": r[0], "values": [_format_cell(v) for v in r[1:]]}
                    for r in raw_rows
                ]
            h.send_json({
                "table": table,
                "columns": cols,
                "rows": rows,
                "total": total,
                "limit": limit,
                "offset": offset,
            })
            return True
        if method == "POST":
            if not h.require_auth(write=True):
                return True
            body = h.read_json()
            values = body.get("values") or {}
            with sqlite3.connect(dbp, timeout=10) as c:
                if not sqlite_table_exists(c, table):
                    raise ValueError(f"Table '{table}' not found.")
                valid_cols = {col["name"] for col in sqlite_table_columns(c, table)}
                insert_cols = [k for k in values.keys() if k in valid_cols]
                if not insert_cols:
                    cur = c.execute(f"INSERT INTO {quote_ident(table)} DEFAULT VALUES")
                else:
                    cols_sql = ", ".join(quote_ident(k) for k in insert_cols)
                    placeholders = ", ".join("?" for _ in insert_cols)
                    cur = c.execute(
                        f"INSERT INTO {quote_ident(table)} ({cols_sql}) VALUES ({placeholders})",
                        [values[k] for k in insert_cols],
                    )
                c.commit()
            h.send_json({"ok": True, "rowid": cur.lastrowid})
            return True
        if method == "PUT":
            if not h.require_auth(write=True):
                return True
            body = h.read_json()
            rowid = int(body["rowid"])
            values = body.get("values") or {}
            with sqlite3.connect(dbp, timeout=10) as c:
                if not sqlite_table_exists(c, table):
                    raise ValueError(f"Table '{table}' not found.")
                valid_cols = {col["name"] for col in sqlite_table_columns(c, table)}
                upd_cols = [k for k in values.keys() if k in valid_cols]
                if not upd_cols:
                    raise ValueError("No valid columns to update.")
                set_sql = ", ".join(f"{quote_ident(k)} = ?" for k in upd_cols)
                cur = c.execute(
                    f"UPDATE {quote_ident(table)} SET {set_sql} WHERE rowid = ?",
                    [values[k] for k in upd_cols] + [rowid],
                )
                c.commit()
            h.send_json({"ok": True, "changes": cur.rowcount})
            return True
        if method == "DELETE":
            if not h.require_auth(write=True):
                return True
            body = h.read_json()
            rowid = int(body["rowid"])
            with sqlite3.connect(dbp, timeout=10) as c:
                if not sqlite_table_exists(c, table):
                    raise ValueError(f"Table '{table}' not found.")
                cur = c.execute(f"DELETE FROM {quote_ident(table)} WHERE rowid = ?", (rowid,))
                c.commit()
            h.send_json({"ok": True, "changes": cur.rowcount})
            return True

    m = re.match(r"^/api/dbs/([^/]+)/table/([^/]+)/column$", path)
    if method == "POST" and m:
        if not h.require_auth(write=True):
            return True
        dbp = safe_db_path(urllib.parse.unquote(m.group(1)))
        table = urllib.parse.unquote(m.group(2))
        if not dbp.exists():
            raise ValueError("Database not found.")
        body = h.read_json()
        cname = validate_sql_ident(str(body.get("name", "")), "column")
        ctype = str(body.get("type", "TEXT")).strip().upper()
        if ctype not in SQL_TYPES:
            raise ValueError(f"Unsupported column type '{ctype}'.")
        default_val = body.get("default")
        parts = [quote_ident(cname), ctype]
        if body.get("notnull"):
            parts.append("NOT NULL")
        if default_val is not None and str(default_val).strip() != "":
            d = str(default_val).strip()
            if re.match(r"^-?\d+(?:\.\d+)?$", d) or d.upper() in ("NULL", "CURRENT_TIMESTAMP", "CURRENT_DATE", "CURRENT_TIME"):
                parts.append(f"DEFAULT {d}")
            else:
                parts.append("DEFAULT '" + d.replace("'", "''") + "'")
        with sqlite3.connect(dbp, timeout=10) as c:
            if not sqlite_table_exists(c, table):
                raise ValueError(f"Table '{table}' not found.")
            c.execute(f"ALTER TABLE {quote_ident(table)} ADD COLUMN {' '.join(parts)}")
            c.commit()
        h.send_json({"ok": True})
        return True

    m = re.match(r"^/api/dbs/([^/]+)/table/([^/]+)$", path)
    if method == "DELETE" and m:
        if not h.require_auth(write=True):
            return True
        dbp = safe_db_path(urllib.parse.unquote(m.group(1)))
        table = urllib.parse.unquote(m.group(2))
        if not dbp.exists():
            raise ValueError("Database not found.")
        with sqlite3.connect(dbp, timeout=10) as c:
            if not sqlite_table_exists(c, table):
                raise ValueError(f"Table '{table}' not found.")
            c.execute(f"DROP TABLE {quote_ident(table)}")
            c.commit()
        log_event("warn", "db_table_drop", f"Dropped {dbp.stem}.{table}", ip=h.client_ip(), actor=getattr(h, "_auth_mode", "admin"))
        h.send_json({"ok": True})
        return True

    m = re.match(r"^/api/dbs/([^/]+)/export$", path)
    if method == "GET" and m:
        if not h.require_auth():
            return True
        dbp = safe_db_path(urllib.parse.unquote(m.group(1)))
        if not dbp.exists():
            raise ValueError("Database not found.")
        with sqlite3.connect(dbp, timeout=10) as c:
            dump = "\n".join(c.iterdump()) + "\n"
        data = dump.encode("utf-8")
        h.send_response(200)
        h.send_header("Content-Type", "application/sql; charset=utf-8")
        h.send_header("Content-Disposition", safe_content_disposition("attachment", f"{dbp.stem}.sql"))
        h.send_header("Content-Length", str(len(data)))
        h.send_security_headers()
        h.end_headers()
        h.wfile.write(data)
        return True

    m = re.match(r"^/api/dbs/([^/]+)/import$", path)
    if method == "POST" and m:
        if not h.require_auth(write=True):
            return True
        dbp = safe_db_path(urllib.parse.unquote(m.group(1)))
        if not dbp.exists():
            raise ValueError("Database not found.")
        body = h.read_json()
        sql_script = str(body.get("sql", ""))
        if not sql_script.strip():
            raise ValueError("SQL script is empty.")
        if len(sql_script.encode("utf-8")) > 5 * 1024 * 1024:
            raise ValueError("SQL import exceeds 5 MB limit.")
        with sqlite3.connect(dbp, timeout=15) as c:
            c.executescript(sql_script)
            c.commit()
        log_event("warn", "db_import", f"Imported SQL into {dbp.stem}.db ({len(sql_script)} chars)", ip=h.client_ip(), actor=getattr(h, "_auth_mode", "admin"))
        h.send_json({"ok": True})
        return True

    m = re.match(r"^/api/dbs/([^/]+)/query$", path)
    if method == "POST" and m:
        if not h.require_auth(write=True):
            return True
        dbp = safe_db_path(urllib.parse.unquote(m.group(1)))
        if not dbp.exists():
            raise ValueError("Database not found.")
        body = h.read_json()
        sql = str(body.get("sql", "")).strip()
        if not sql:
            raise ValueError("SQL query is empty.")
        with sqlite3.connect(dbp, timeout=10) as c:
            cur = c.execute(sql)
            if cur.description:
                cols = [d[0] for d in cur.description]
                rows = cur.fetchmany(500)
                safe_rows = [
                    [(f"<BLOB {len(v)}B>" if isinstance(v, (bytes, bytearray)) else v) for v in r]
                    for r in rows
                ]
                h.send_json({"columns": cols, "rows": safe_rows, "truncated": len(rows) == 500})
            else:
                c.commit()
                h.send_json({"columns": [], "rows": [], "changes": cur.rowcount})
        return True

    m = re.match(r"^/api/dbs/([^/]+)/download$", path)
    if method == "GET" and m:
        if not h.require_auth():
            return True
        dbp = safe_db_path(urllib.parse.unquote(m.group(1)))
        if not dbp.exists():
            raise ValueError("Database not found.")
        data = dbp.read_bytes()
        h.send_response(200)
        h.send_header("Content-Type", "application/octet-stream")
        h.send_header("Content-Disposition", safe_content_disposition("attachment", dbp.name))
        h.send_header("Content-Length", str(len(data)))
        h.send_security_headers()
        h.end_headers()
        h.wfile.write(data)
        return True

    m = re.match(r"^/api/dbs/([^/]+)$", path)
    if method == "DELETE" and m:
        if not h.require_auth(write=True):
            return True
        dbp = safe_db_path(urllib.parse.unquote(m.group(1)))
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(dbp) + suffix)
            if p.exists():
                p.unlink()
        log_event("warn", "db_delete", f"Deleted database {dbp.stem}.db", ip=h.client_ip(), actor=getattr(h, "_auth_mode", "admin"))
        h.send_json({"ok": True})
        return True

    # ---------- CRON JOBS ----------

    return False
