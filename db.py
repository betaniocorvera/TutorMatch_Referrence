# ============================================================
# db.py — database helpers (MySQL or PostgreSQL)
#
# Pick the engine in .env:
#   DB_BACKEND=mysql      (default, uses DB_* settings)
#   DB_BACKEND=postgres   (uses PG_* settings)
#
# Rules for this file:
#   1. Every value goes through the `params` tuple.
#   2. Never build SQL with f-strings or string concatenation.
#      That is how SQL injection happens.
#   3. Connections are short-lived. Open, use, close.
# ============================================================

import os
from contextlib import contextmanager
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")

BACKEND = os.getenv("DB_BACKEND", "mysql").strip().lower()
IS_POSTGRES = BACKEND == "postgres"

if IS_POSTGRES:
    import psycopg
    from psycopg.rows import dict_row
else:
    import pymysql
    from pymysql.cursors import DictCursor


def get_connection():
    """Open one connection that returns rows as dictionaries."""
    if IS_POSTGRES:
        # options sets the session time zone before the first query,
        # so TIMESTAMP columns keep the same UTC values as MySQL.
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

    connection = pymysql.connect(
        host=os.getenv("DB_HOST", "127.0.0.1"),
        port=int(os.getenv("DB_PORT", "3306")),
        user=os.getenv("DB_USER", "root"),
        password=os.getenv("DB_PASSWORD", ""),
        database=os.getenv("DB_NAME", "tutormatch"),
        charset="utf8mb4",
        cursorclass=DictCursor,
        autocommit=False,
    )

    # Store every DATETIME in UTC so timestamps are consistent.
    with connection.cursor() as cursor:
        cursor.execute("SET time_zone = '+00:00'")

    return connection


def query_one(sql, params=()):
    """Run a SELECT and return the first row, or None."""
    connection = get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.fetchone()
    finally:
        connection.close()


def query_all(sql, params=()):
    """Run a SELECT and return all rows as a list of dictionaries."""
    connection = get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.fetchall()
    finally:
        connection.close()


def execute(sql, params=()):
    """Run INSERT/UPDATE/DELETE, commit, and return lastrowid."""
    connection = get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            connection.commit()
            return None if IS_POSTGRES else cursor.lastrowid
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def insert_returning_id(sql, params=()):
    """Run an INSERT and return the new row id on both engines."""
    if not IS_POSTGRES:
        return execute(sql, params)

    connection = get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute(sql.rstrip().rstrip(";") + " RETURNING id", params)
            row = cursor.fetchone()
            connection.commit()
            return row["id"] if row else None
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def insert_ignore(sql):
    """Adapt a plain INSERT so duplicate keys are skipped on this engine.

    The SQL text is a fixed statement from our own code, never user
    input, so rewriting the keyword is safe.
    """
    if IS_POSTGRES:
        return sql.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
    return sql.replace("INSERT INTO", "INSERT IGNORE INTO", 1)


def last_id(cursor):
    """Return the id of the row just inserted on this cursor."""
    if IS_POSTGRES:
        # lastval() is the PostgreSQL equivalent of lastrowid.
        cursor.execute("SELECT lastval() AS id")
        return cursor.fetchone()["id"]
    return cursor.lastrowid


@contextmanager
def transaction():
    """
    Group several statements into one transaction.

    Usage:
        with db.transaction() as connection:
            with connection.cursor() as cursor:
                cursor.execute(...)
    """
    connection = get_connection()
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def test_connection():
    """Return True when the configured database is reachable."""
    try:
        row = query_one("SELECT 1 AS ok")
        return bool(row and row["ok"] == 1)
    except Exception:
        return False
