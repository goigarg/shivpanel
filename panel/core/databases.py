"""SQLite database management and lightweight phpMyAdmin-style DDL/row helpers."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

from core import config

def safe_db_path(name: str) -> Path:
    clean = name.strip().lower()
    if clean.endswith(".db"):
        clean = clean[:-3]
    if not config.DBNAME_RE.match(clean):
        raise ValueError("Invalid database name (use a-z, 0-9, -, _).")
    return config.DB_DIR / f"{clean}.db"


SQL_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
SQL_TYPES = {"INTEGER", "TEXT", "REAL", "BLOB", "NUMERIC"}


def quote_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def validate_sql_ident(name: str, kind: str = "identifier") -> str:
    s = name.strip()
    if not SQL_IDENT_RE.match(s):
        raise ValueError(f"Invalid {kind} name (use A-Z, a-z, 0-9, _; must not start with a digit).")
    return s


def sqlite_table_columns(conn: sqlite3.Connection, table: str) -> list[dict]:
    rows = conn.execute(f"PRAGMA table_info({quote_ident(table)})").fetchall()
    if not rows:
        raise ValueError(f"Table '{table}' not found.")
    return [
        {
            "cid": r[0],
            "name": r[1],
            "type": r[2] or "",
            "notnull": bool(r[3]),
            "default": r[4],
            "pk": int(r[5]),
        }
        for r in rows
    ]


def sqlite_table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? AND name NOT LIKE 'sqlite_%'",
        (table,),
    ).fetchone()
    return row is not None


def _format_cell(val):
    if isinstance(val, (bytes, bytearray)):
        return f"<BLOB {len(val)}B>"
    return val


def sqlite_create_table_sql(table: str, columns: list[dict]) -> str:
    tname = validate_sql_ident(table, "table")
    if not columns or not isinstance(columns, list):
        raise ValueError("At least one column is required.")
    col_defs: list[str] = []
    pk_cols: list[str] = []
    for col in columns:
        cname = validate_sql_ident(str(col.get("name", "")), "column")
        ctype = str(col.get("type", "TEXT")).strip().upper()
        if ctype not in SQL_TYPES:
            raise ValueError(f"Unsupported column type '{ctype}'.")
        is_pk = bool(col.get("pk"))
        is_ai = bool(col.get("autoincrement")) and is_pk and ctype == "INTEGER"
        is_nn = bool(col.get("notnull")) and not is_pk
        default_val = col.get("default")
        parts = [quote_ident(cname), ctype]
        if is_ai:
            parts.append("PRIMARY KEY AUTOINCREMENT")
        elif is_pk:
            pk_cols.append(cname)
        if is_nn:
            parts.append("NOT NULL")
        if default_val is not None and str(default_val).strip() != "":
            d = str(default_val).strip()
            if re.match(r"^-?\d+(?:\.\d+)?$", d) or d.upper() in ("NULL", "CURRENT_TIMESTAMP", "CURRENT_DATE", "CURRENT_TIME"):
                parts.append(f"DEFAULT {d}")
            else:
                parts.append("DEFAULT '" + d.replace("'", "''") + "'")
        col_defs.append(" ".join(parts))
    if len(pk_cols) == 1 and not any("PRIMARY KEY AUTOINCREMENT" in cd for cd in col_defs):
        col_defs = [
            (cd + " PRIMARY KEY" if cd.startswith(quote_ident(pk_cols[0]) + " ") else cd)
            for cd in col_defs
        ]
    elif len(pk_cols) > 1:
        col_defs.append("PRIMARY KEY (" + ", ".join(quote_ident(c) for c in pk_cols) + ")")
    return f"CREATE TABLE {quote_ident(tname)} ({', '.join(col_defs)})"


def list_sqlite_dbs() -> list[dict]:
    config.DB_DIR.mkdir(parents=True, exist_ok=True)
    result = []
    for p in sorted(config.DB_DIR.glob("*.db")):
        tables = 0
        try:
            with sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=3) as c:
                row = c.execute(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchone()
                tables = int(row[0]) if row else 0
        except Exception:
            pass
        result.append({
            "name": p.stem,
            "filename": p.name,
            "path": str(p),
            "size": p.stat().st_size,
            "tables": tables,
            "modified": int(p.stat().st_mtime),
        })
    return result
