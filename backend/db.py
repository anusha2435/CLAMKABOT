# backend/db.py — Database module with 5-table schema
# Bug #6 fix: DB_PATH reads from env var so Render persistent disk works.
import sqlite3
import os

# On Render: set DB_PATH=/data/clamkabot.db (matches render.yaml disk mountPath)
# Locally: defaults to clamkabot.db in backend/
DB_PATH = os.getenv("DB_PATH", "clamkabot.db")


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # returns dict-like rows
    return conn


def init_db():
    conn = get_db()
    c = conn.cursor()

    # ── TABLE 1: users ──────────────────────────────────────
    c.execute("""
    CREATE TABLE IF NOT EXISTS users (
        id        INTEGER PRIMARY KEY AUTOINCREMENT,
        name      TEXT NOT NULL DEFAULT '',
        email     TEXT UNIQUE NOT NULL,
        password  TEXT NOT NULL,
        created   TEXT NOT NULL
    )
    """)

    # ── TABLE 2: datasets ────────────────────────────────────
    c.execute("""
    CREATE TABLE IF NOT EXISTS datasets (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        email        TEXT NOT NULL,
        table_name   TEXT NOT NULL,
        original_name TEXT NOT NULL,
        row_count    INTEGER,
        col_count    INTEGER,
        columns_json TEXT,
        uploaded_at  TEXT NOT NULL
    )
    """)

    # ── TABLE 3: query_history ───────────────────────────────
    c.execute("""
    CREATE TABLE IF NOT EXISTS query_history (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        email        TEXT NOT NULL,
        session_id   TEXT,
        nl_query     TEXT NOT NULL,
        sql_query    TEXT NOT NULL,
        table_name   TEXT NOT NULL,
        row_count    INTEGER,
        intent       TEXT,
        executed     INTEGER DEFAULT 0,
        created_at   TEXT NOT NULL
    )
    """)

    # ── TABLE 4: artifacts ───────────────────────────────────
    c.execute("""
    CREATE TABLE IF NOT EXISTS artifacts (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        email        TEXT NOT NULL,
        history_id   INTEGER REFERENCES query_history(id),
        filename     TEXT NOT NULL,
        format       TEXT NOT NULL,
        created_at   TEXT NOT NULL
    )
    """)

    # ── TABLE 5: execution_log ───────────────────────────────
    c.execute("""
    CREATE TABLE IF NOT EXISTS execution_log (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        email        TEXT NOT NULL,
        history_id   INTEGER REFERENCES query_history(id),
        sql_query    TEXT NOT NULL,
        row_count    INTEGER,
        exec_time_ms INTEGER,
        blocked      INTEGER DEFAULT 0,
        block_reason TEXT,
        executed_at  TEXT NOT NULL
    )
    """)

    conn.commit()
    conn.close()
    print("✅ DB initialised — 5 tables ready")
