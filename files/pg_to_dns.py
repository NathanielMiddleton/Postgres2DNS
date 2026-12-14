#!/usr/bin/env python3
"""
pg_to_dns.py — Convert the contents of a remote PostgreSQL database into a
BIND-format DNS zone file made of TXT records, so the data can be served over
DNS and retrieved with `dig`.

Encoding scheme (zone = $ZONE, e.g. db.example.com):

    <column>.<pk>.<table>.$ZONE   TXT  "<cell value>"

Helper / index records:

    _tables.$ZONE                 TXT  "table1" "table2" ...
    _columns.<table>.$ZONE        TXT  "col1" "col2" ...
    _pkcol.<table>.$ZONE          TXT  "<primary key column name>"
    _count.<table>.$ZONE          TXT  "<row count>"
    _row.<pk>.<table>.$ZONE       TXT  "col1=val1" "col2=val2" ...  (whole row)

DNS labels are limited to 63 bytes and a restricted charset, and TXT character
strings to 255 bytes, so this encoder sanitizes labels (hashing ones that do
not fit) and chunks long values across multiple 255-byte strings. Encoding is
therefore lossy for exotic keys — the _row.* records give you the authoritative
view of each row.

Connection parameters are read from the standard libpq environment variables
(PGHOST, PGPORT, PGDATABASE, PGUSER, PGPASSWORD, PGSSLMODE, ...), so no secrets
are ever written to disk by this script.
"""

import hashlib
import os
import re
import sys
import time
from datetime import datetime, timezone

try:
    import psycopg2
    import psycopg2.extras
except ImportError:
    sys.stderr.write(
        "psycopg2 is not installed. Install the system package "
        "'python3-psycopg2' (Debian/Ubuntu) or 'python3-psycopg2' (RHEL).\n"
    )
    sys.exit(2)

# --- configuration from environment -----------------------------------------

ZONE = os.environ.get("DNS_ZONE", "db.example.com").rstrip(".")
NS_NAME = os.environ.get("DNS_NS", f"ns1.{ZONE}").rstrip(".")
HOSTMASTER = os.environ.get("DNS_HOSTMASTER", f"hostmaster.{ZONE}").rstrip(".")
TTL = int(os.environ.get("DNS_TTL", "300"))
OUT_PATH = os.environ.get("DNS_ZONE_FILE", f"/etc/coredns/zones/db/{ZONE}.zone")
# Which schema to read. Comma-separated. Defaults to 'public'.
SCHEMAS = [s.strip() for s in os.environ.get("PG_SCHEMAS", "public").split(",") if s.strip()]
# Safety cap so a huge table can't blow up the zone file unexpectedly.
MAX_ROWS_PER_TABLE = int(os.environ.get("MAX_ROWS_PER_TABLE", "5000"))

LABEL_RE = re.compile(r"[^a-z0-9-]")


def sanitize_label(raw) -> str:
    """Turn an arbitrary value into a single valid DNS label (<=63 chars).

    If the sanitized form is empty, changed in a way that could collide, or too
    long, fall back to a short hash so records stay unique and resolvable."""
    s = "" if raw is None else str(raw)
    low = s.lower()
    cleaned = LABEL_RE.sub("-", low).strip("-")
    # Collapse runs of hyphens.
    cleaned = re.sub(r"-{2,}", "-", cleaned)
    if cleaned and cleaned == low and len(cleaned) <= 63:
        return cleaned
    # Lossy or too long: suffix with a short hash of the original for uniqueness.
    h = hashlib.sha1(s.encode("utf-8")).hexdigest()[:8]
    base = cleaned[:54].strip("-")
    return f"{base}-{h}" if base else f"x-{h}"


def txt_escape(value) -> str:
    """Escape a string for a BIND TXT character-string and split into
    <=255-byte chunks, returned as space-separated quoted strings."""
    s = "" if value is None else str(value)
    s = s.replace("\\", "\\\\").replace('"', '\\"')
    # Encode to bytes to respect the 255-*byte* limit, then re-decode chunks.
    data = s.encode("utf-8", "replace")
    chunks = []
    i = 0
    while i < len(data):
        # Avoid splitting a multibyte char: back off to a safe boundary.
        end = min(i + 255, len(data))
        while end > i and (data[end - 1] & 0xC0) == 0x80 and (end - i) > 1:
            # Don't leave a dangling continuation byte at the end of a chunk.
            if end - i >= 255:
                end -= 1
            else:
                break
        chunk = data[i:end].decode("utf-8", "replace")
        chunks.append('"' + chunk + '"')
        i = end
    if not chunks:
        chunks = ['""']
    return " ".join(chunks)


def connect():
    # All connection info comes from PG* environment variables.
    conn = psycopg2.connect()
    conn.set_session(readonly=True, autocommit=True)
    return conn


def list_tables(cur):
    cur.execute(
        """
        SELECT table_schema, table_name
        FROM information_schema.tables
        WHERE table_type = 'BASE TABLE'
          AND table_schema = ANY(%s)
        ORDER BY table_schema, table_name
        """,
        (SCHEMAS,),
    )
    return cur.fetchall()


def columns_for(cur, schema, table):
    cur.execute(
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema = %s AND table_name = %s
        ORDER BY ordinal_position
        """,
        (schema, table),
    )
    return [r[0] for r in cur.fetchall()]


def primary_key_col(cur, schema, table):
    """Return the first primary-key column, or None if the table has no PK."""
    cur.execute(
        """
        SELECT a.attname
        FROM pg_index i
        JOIN pg_attribute a
          ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
        WHERE i.indrelid = %s::regclass AND i.indisprimary
        ORDER BY a.attnum
        LIMIT 1
        """,
        (f'"{schema}"."{table}"',),
    )
    row = cur.fetchone()
    return row[0] if row else None


def quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def emit_header(out):
    # DNS SOA serial is an unsigned 32-bit number, so the YYYYMMDDnn convention
    # overflows once you refresh more than ~daily. Unix epoch seconds fit in
    # 32 bits until 2106 and increase on every regeneration — ideal here.
    serial = int(time.time())
    out.write(f"$ORIGIN {ZONE}.\n")
    out.write(f"$TTL {TTL}\n")
    out.write(f"@ IN SOA {NS_NAME}. {HOSTMASTER}. (\n")
    out.write(f"    {serial} ; serial\n")
    out.write("    3600       ; refresh\n")
    out.write("    600        ; retry\n")
    out.write("    604800     ; expire\n")
    out.write(f"    {TTL}      ; minimum\n")
    out.write(")\n")
    out.write(f"@ IN NS {NS_NAME}.\n")
    out.write(f"{NS_NAME.split('.')[0] if NS_NAME.endswith(ZONE) else NS_NAME}. IN A 127.0.0.1\n")
    out.write(f"; generated {datetime.now(timezone.utc).isoformat()} from "
              f"{os.environ.get('PGDATABASE','?')}@{os.environ.get('PGHOST','?')}\n\n")


def main():
    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    tmp_path = OUT_PATH + ".tmp"

    conn = connect()
    cur = conn.cursor()
    tables = list_tables(cur)

    with open(tmp_path, "w", encoding="utf-8") as out:
        emit_header(out)

        table_labels = []
        total_records = 0

        for schema, table in tables:
            cols = columns_for(cur, schema, table)
            pk = primary_key_col(cur, schema, table)
            tlabel = sanitize_label(table if schema == "public" else f"{schema}_{table}")
            table_labels.append(tlabel)

            out.write(f"; ==== {schema}.{table} (pk={pk}) ====\n")
            out.write(f"_columns.{tlabel} IN TXT "
                      + " ".join(txt_escape(c) for c in cols) + "\n")
            out.write(f"_pkcol.{tlabel} IN TXT {txt_escape(pk or '')}\n")

            # Count
            dcur = conn.cursor()
            dcur.execute(f"SELECT count(*) FROM {quote_ident(schema)}.{quote_ident(table)}")
            rowcount = dcur.fetchone()[0]
            out.write(f"_count.{tlabel} IN TXT {txt_escape(rowcount)}\n")

            # Rows
            order = f" ORDER BY {quote_ident(pk)}" if pk else ""
            dcur = conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
            dcur.execute(
                f"SELECT * FROM {quote_ident(schema)}.{quote_ident(table)}"
                f"{order} LIMIT %s",
                (MAX_ROWS_PER_TABLE,),
            )
            for n, row in enumerate(dcur):
                pk_val = row[pk] if pk else n
                plabel = sanitize_label(pk_val)
                # Per-column records
                for c in cols:
                    clabel = sanitize_label(c)
                    out.write(f"{clabel}.{plabel}.{tlabel} IN TXT "
                              f"{txt_escape(row[c])}\n")
                    total_records += 1
                # Whole-row record (authoritative, not lossy on column names)
                pairs = [f"{c}={'' if row[c] is None else row[c]}" for c in cols]
                out.write(f"_row.{plabel}.{tlabel} IN TXT "
                          + " ".join(txt_escape(p) for p in pairs) + "\n")
                total_records += 1
            out.write("\n")

        out.write("_tables IN TXT " + " ".join(txt_escape(t) for t in table_labels) + "\n")
        out.write(f"_generated IN TXT {txt_escape(datetime.now(timezone.utc).isoformat())}\n")

    os.replace(tmp_path, OUT_PATH)
    cur.close()
    conn.close()
    sys.stderr.write(
        f"Wrote {OUT_PATH}: {len(tables)} tables, ~{total_records} data records.\n"
    )


if __name__ == "__main__":
    main()
