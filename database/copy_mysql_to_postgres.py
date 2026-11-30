"""Copy every TutorMatch table from MySQL into PostgreSQL.

The PostgreSQL schema must exist first:
    psql -U postgres -d tutormatch -f database/schema_postgres.sql
(or paste database/schema_postgres.sql in pgAdmin's Query Tool)

Usage:
    py -3 database/copy_mysql_to_postgres.py             # copy, skip existing rows
    py -3 database/copy_mysql_to_postgres.py --truncate  # wipe PostgreSQL first
    py -3 database/copy_mysql_to_postgres.py --check     # row counts only

Credentials come from .env: DB_* for MySQL, PG_* for PostgreSQL.
Ids are preserved, then every identity sequence is resynced so new
inserts continue after the imported ids.
"""

import argparse
import os
import sys
from datetime import timedelta
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

import psycopg  # noqa: E402
import pymysql  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402
from pymysql.cursors import DictCursor  # noqa: E402

# Parent tables first so foreign keys are always satisfied.
TABLES = [
    "users",
    "email_otps",
    "password_resets",
    "user_security_questions",
    "security_events",
    "profiles",
    "subjects",
    "profile_subjects",
    "availability_slots",
    "match_requests",
    "conversations",
    "messages",
    "session_proposals",
    "reports",
    "blocks",
    "analytics_events",
    "notifications",
]

RESYNC_SQL = """
DO $$
DECLARE
  r        record;
  max_id   bigint;
  has_rows boolean;
BEGIN
  FOR r IN
    SELECT c.table_name
    FROM information_schema.columns c
    WHERE c.table_schema = 'public'
      AND c.is_identity = 'YES'
      AND c.column_name = 'id'
  LOOP
    EXECUTE format('SELECT COALESCE(MAX(id), 0), COUNT(*) > 0 FROM %I', r.table_name)
      INTO max_id, has_rows;
    IF has_rows THEN
      PERFORM setval(pg_get_serial_sequence(r.table_name, 'id'), max_id);
    END IF;
  END LOOP;
END $$;
"""


def mysql_connection():
    return pymysql.connect(
        host=os.getenv("DB_HOST", "127.0.0.1"),
        port=int(os.getenv("DB_PORT", "3306")),
        user=os.getenv("DB_USER", "root"),
        password=os.getenv("DB_PASSWORD", ""),
        database=os.getenv("DB_NAME", "tutormatch"),
        charset="utf8mb4",
        cursorclass=DictCursor,
        autocommit=True,
    )


def postgres_connection():
    return psycopg.connect(
        host=os.getenv("PG_HOST", "127.0.0.1"),
        port=int(os.getenv("PG_PORT", "5432")),
        user=os.getenv("PG_USER", "postgres"),
        password=os.getenv("PG_PASSWORD", ""),
        dbname=os.getenv("PG_NAME", "tutormatch"),
        row_factory=dict_row,
        options="-c timezone=UTC",
        autocommit=False,
    )


def convert(value):
    """Translate MySQL-only Python values into PostgreSQL-friendly ones."""
    if isinstance(value, timedelta):
        # MySQL TIME -> datetime.time (PostgreSQL has no timedelta).
        total = int(value.total_seconds()) % (24 * 3600)
        return f"{total // 3600:02d}:{(total % 3600) // 60:02d}:{total % 60:02d}"
    if isinstance(value, (bytearray, memoryview)):
        return bytes(value)
    return value


def table_counts_mysql(conn):
    counts = {}
    with conn.cursor() as cur:
        for table in TABLES:
            cur.execute(f"SELECT COUNT(*) AS n FROM `{table}`")
            counts[table] = cur.fetchone()["n"]
    return counts


def table_counts_postgres(conn):
    counts = {}
    with conn.cursor() as cur:
        for table in TABLES:
            cur.execute(f"SELECT COUNT(*) AS n FROM {table}")
            counts[table] = cur.fetchone()["n"]
    return counts


def print_counts(mysql_counts, pg_counts):
    width = max(len(t) for t in TABLES) + 2
    print(f"{'table'.ljust(width)}{'mysql':>10}{'postgres':>10}   status")
    print("-" * (width + 34))
    ok = True
    for table in TABLES:
        a, b = mysql_counts.get(table, 0), pg_counts.get(table, 0)
        status = "ok" if a == b else "MISMATCH"
        if a != b:
            ok = False
        print(f"{table.ljust(width)}{a:>10}{b:>10}   {status}")
    return ok


def truncate_postgres(conn):
    with conn.cursor() as cur:
        cur.execute(
            "TRUNCATE " + ", ".join(reversed(TABLES)) + " RESTART IDENTITY CASCADE"
        )
    conn.commit()


def copy_table(mysql_conn, pg_conn, table):
    with mysql_conn.cursor() as src:
        src.execute(f"SELECT * FROM `{table}`")
        rows = src.fetchall()
    if not rows:
        return 0

    columns = list(rows[0].keys())
    placeholders = ", ".join(["%s"] * len(columns))
    sql = (
        f"INSERT INTO {table} ({', '.join(columns)}) "
        f"VALUES ({placeholders}) ON CONFLICT DO NOTHING"
    )
    values = [tuple(convert(row[c]) for c in columns) for row in rows]

    with pg_conn.cursor() as dst:
        dst.executemany(sql, values)
    pg_conn.commit()
    return len(rows)


def main():
    parser = argparse.ArgumentParser(description="Copy MySQL data into PostgreSQL")
    parser.add_argument("--truncate", action="store_true", help="empty PostgreSQL first")
    parser.add_argument("--check", action="store_true", help="only compare row counts")
    args = parser.parse_args()

    mysql_conn = mysql_connection()
    pg_conn = postgres_connection()

    try:
        with pg_conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.users') AS t")
            if cur.fetchone()["t"] is None:
                print("ERROR: PostgreSQL has no tables yet.")
                print("Run database/schema_postgres.sql first, then retry.")
                return 1
        pg_conn.rollback()

        if args.check:
            print_counts(table_counts_mysql(mysql_conn), table_counts_postgres(pg_conn))
            return 0

        if args.truncate:
            truncate_postgres(pg_conn)
            print("PostgreSQL tables truncated.")

        for table in TABLES:
            copied = copy_table(mysql_conn, pg_conn, table)
            print(f"copied {copied:>4} rows from {table}")

        with pg_conn.cursor() as cur:
            cur.execute(RESYNC_SQL)
        pg_conn.commit()
        print("identity sequences resynced")

        print()
        ok = print_counts(table_counts_mysql(mysql_conn), table_counts_postgres(pg_conn))
        return 0 if ok else 2
    finally:
        mysql_conn.close()
        pg_conn.close()


if __name__ == "__main__":
    sys.exit(main())
