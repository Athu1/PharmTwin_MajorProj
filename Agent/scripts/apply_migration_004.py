"""Apply migration 004 (billing + backup bookkeeping) idempotently.

  py -3 scripts/apply_migration_004.py

Safe to re-run. Column additions are guarded by an information_schema check
rather than ``ADD COLUMN IF NOT EXISTS``, because MariaDB accepts that syntax
and **MySQL 8 does not** — and the project targets MySQL 8 first. The new
tables use ``CREATE TABLE IF NOT EXISTS``, which both accept.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SQL_PATH = ROOT / "db" / "migrations" / "004_billing.sql"

# Columns added to existing tables: (table, column, definition)
NEW_COLUMNS = [
    ("medicines", "hsn_code",
     "VARCHAR(12) NULL COMMENT 'GST tariff heading, e.g. 3004'"),
    ("medicines", "gst_rate",
     "DECIMAL(5,2) NOT NULL DEFAULT 5.00 COMMENT 'Percent. Most medicines 5.'"),
    ("medicine_batches", "unit_mrp",
     "DECIMAL(12,2) NULL COMMENT 'MRP printed on this batch; NULL falls back to medicines.unit_mrp'"),
]

# Shop identity used on the printed invoice. In app_meta so Settings can change
# it without a code change.
SHOP_DEFAULTS = {
    "shop_name": "Bhagyashree Medical",
    "shop_address": "Juinagar, Navi Mumbai, Maharashtra",
    "shop_gstin": "",            # blank until the sponsor provides it
    "shop_state_code": "27",     # Maharashtra
    "invoice_prefix": "BM",
    "default_gst_rate": "5.00",
}


def _column_exists(cur, table: str, column: str) -> bool:
    cur.execute(
        "SELECT COUNT(*) AS n FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME=%s",
        (table, column),
    )
    row = cur.fetchone()
    return int(row["n"] if isinstance(row, dict) else row[0]) > 0


def _split_sql(sql: str) -> list[str]:
    """Split on ';' but not inside a quoted string.

    COMMENT 'GST state code; decides CGST+SGST vs IGST' contains a semicolon,
    so a naive split chops the statement in half. Doubled quotes ('') inside a
    literal are handled too.
    """
    body = re.sub(r"^\s*--.*$", "", sql, flags=re.MULTILINE)
    out: list[str] = []
    buf: list[str] = []
    in_str = False
    i = 0
    while i < len(body):
        ch = body[i]
        if in_str:
            if ch == "'":
                if i + 1 < len(body) and body[i + 1] == "'":   # escaped quote
                    buf.append("''")
                    i += 2
                    continue
                in_str = False
            buf.append(ch)
        elif ch == "'":
            in_str = True
            buf.append(ch)
        elif ch == ";":
            out.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
        i += 1
    if "".join(buf).strip():
        out.append("".join(buf).strip())
    return [s for s in out if s]


def _create_table_statements(sql: str) -> list[str]:
    """Just the CREATE TABLE blocks from the migration file."""
    return [s for s in _split_sql(sql) if s.upper().startswith("CREATE TABLE")]


def apply() -> None:
    from services.db import get_connection

    conn = get_connection()
    cur = conn.cursor()
    try:
        print("Applying migration 004 (billing + backup)...")

        for table, column, ddl in NEW_COLUMNS:
            if _column_exists(cur, table, column):
                print(f"  = {table}.{column} already present")
                continue
            cur.execute(f"ALTER TABLE `{table}` ADD COLUMN `{column}` {ddl}")
            print(f"  + {table}.{column}")

        for stmt in _create_table_statements(SQL_PATH.read_text(encoding="utf-8")):
            cur.execute(stmt)
            name = re.search(r"CREATE TABLE IF NOT EXISTS\s+(\w+)", stmt, re.I)
            print(f"  = table {name.group(1) if name else '?'} present")

        # 3004 is the tariff heading for packaged medicaments. Only fills rows
        # that have never been given one, so a real value is never overwritten.
        cur.execute("UPDATE medicines SET hsn_code='3004' WHERE hsn_code IS NULL OR hsn_code=''")
        print(f"  = hsn_code backfilled on {cur.rowcount} medicines")

        for key, val in SHOP_DEFAULTS.items():
            cur.execute(
                "INSERT INTO app_meta (meta_key, meta_value) VALUES (%s,%s) "
                "ON DUPLICATE KEY UPDATE meta_value = meta_value",  # never clobber a real value
                (key, val),
            )
        print(f"  = shop identity defaults present ({len(SHOP_DEFAULTS)} keys)")

        cur.execute(
            "INSERT INTO app_meta (meta_key, meta_value) VALUES ('schema_version','004') "
            "ON DUPLICATE KEY UPDATE meta_value='004'"
        )
        conn.commit()
        print("Migration 004 complete.")
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


if __name__ == "__main__":
    apply()
