"""SQLite access and schema. Tables are created idempotently; new columns are added by _ensure_columns."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from .config import DB_PATH

JOBS_COLUMNS = {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "source": "TEXT NOT NULL",
    "external_id": "TEXT",
    "url": "TEXT NOT NULL UNIQUE",
    "title": "TEXT NOT NULL",
    "company": "TEXT NOT NULL",
    "company_norm": "TEXT NOT NULL",
    "title_norm": "TEXT NOT NULL",
    "company_domain": "TEXT",
    "location_text": "TEXT",
    "remote_scope": "TEXT",            # filled in Phase 2
    "employment_type": "TEXT",         # full_time / contract / part_time / internship / unknown (comma list)
    "salary": "TEXT",                  # human-readable as published
    "salary_min": "REAL",
    "salary_max": "REAL",
    "salary_currency": "TEXT",
    "salary_period": "TEXT",           # year / month / hour / ...
    "tags": "TEXT",                    # JSON list
    "description": "TEXT",             # plain text, truncated to fetch.description_max_chars
    "post_emails": "TEXT",             # JSON list of emails published in the post (extracted before truncation)
    "apply_url": "TEXT",
    "extra": "TEXT",                   # JSON: source-specific structured data (e.g. himalayas restrictions)
    "posted_at": "TEXT",               # ISO-8601 UTC
    "fetched_at": "TEXT NOT NULL",     # first time we saw it
    "last_seen_at": "TEXT NOT NULL",
    "seen_in_sources": "TEXT",         # JSON list of sources that listed this job (dedup provenance)
    # ---- Phase 2 (filter.py)
    "scope_reason": "TEXT",            # why remote_scope was chosen
    "score": "INTEGER",                # 0-100 fit against profile
    "score_reasons": "TEXT",           # JSON list of "component +points: why"
    "matched_skills": "TEXT",          # JSON list of CONFIRMED profile skills found in the post
    "seniority": "TEXT",               # junior / mid / senior / intern / lead+
    "status": "TEXT",                  # kept / review (country_restricted.csv) / dropped
    "drop_reason": "TEXT",
    "flags": "TEXT",                   # JSON: unknown_scope, country_restricted_contractor, audio_music, french, ...
    "filtered_at": "TEXT",
}

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS jobs (
    {", ".join(f"{k} {v}" for k, v in JOBS_COLUMNS.items())},
    UNIQUE (company_norm, title_norm)
);
CREATE INDEX IF NOT EXISTS idx_jobs_posted ON jobs(posted_at);
CREATE INDEX IF NOT EXISTS idx_jobs_source ON jobs(source);

CREATE TABLE IF NOT EXISTS source_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_at TEXT NOT NULL,
    source TEXT NOT NULL,
    status TEXT NOT NULL,              -- ok / error / skipped / disabled
    fetched INTEGER DEFAULT 0,         -- raw items returned by the source
    kept INTEGER DEFAULT 0,            -- software-relevant and within the age cutoff
    inserted INTEGER DEFAULT 0,        -- new rows
    duplicates INTEGER DEFAULT 0,      -- already known (by url or company+title)
    requests INTEGER DEFAULT 0,
    duration_s REAL DEFAULT 0,
    message TEXT
);
"""


def connect(path: Path | str = DB_PATH) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    init_schema(conn)
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    _ensure_columns(conn, "jobs", JOBS_COLUMNS)
    conn.commit()


def _ensure_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    for name, decl in columns.items():
        if name not in have:
            decl = decl.replace("NOT NULL", "").replace("UNIQUE", "").replace("PRIMARY KEY AUTOINCREMENT", "")
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


def tables_referencing_jobs(conn: sqlite3.Connection) -> list[str]:
    """Tables (other than jobs) that have a job_id column; used so pruning never orphans history."""
    out = []
    for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"):
        if name == "jobs":
            continue
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({name})")}
        if "job_id" in cols:
            out.append(name)
    return out
