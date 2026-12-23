"""SQLite database for Monzo transaction cache and balance history."""

import os
import sqlite3
from datetime import datetime, timezone

from .config import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS monzo_transactions (
    id TEXT PRIMARY KEY,
    account_id TEXT,
    account_type TEXT,
    created TEXT,
    amount INTEGER,
    currency TEXT,
    description TEXT,
    merchant_name TEXT,
    category TEXT,
    notes TEXT,
    settled TEXT,
    counterparty_name TEXT,
    counterparty_sort_code TEXT,
    counterparty_account_number TEXT,
    counterparty_user_id TEXT
);

CREATE INDEX IF NOT EXISTS idx_txn_created ON monzo_transactions(created);
CREATE INDEX IF NOT EXISTS idx_txn_account_type ON monzo_transactions(account_type);
CREATE INDEX IF NOT EXISTS idx_txn_category ON monzo_transactions(category);

CREATE TABLE IF NOT EXISTS balances (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_type TEXT,
    name TEXT,
    balance INTEGER,
    currency TEXT,
    captured_at TEXT
);

CREATE TABLE IF NOT EXISTS sync_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    synced_at TEXT,
    status TEXT,
    records_added INTEGER,
    notes TEXT,
    account_type TEXT
);

CREATE TABLE IF NOT EXISTS coverage (
    account_id TEXT PRIMARY KEY,
    account_type TEXT,
    covered_from TEXT,
    covered_to TEXT
);
"""

_schema_initialized = False

# Columns added after the original schema; CREATE TABLE IF NOT EXISTS does not
# extend existing tables, so these are applied via ALTER TABLE on first open.
_ADDED_COLUMNS = {
    "monzo_transactions": (
        "counterparty_name",
        "counterparty_sort_code",
        "counterparty_account_number",
        "counterparty_user_id",
    ),
    "sync_log": ("account_type",),
}


def migrate(db: sqlite3.Connection) -> None:
    """Add any missing columns to a database created with an older schema."""
    for table, columns in _ADDED_COLUMNS.items():
        existing = {row[1] for row in db.execute(f"PRAGMA table_info({table})").fetchall()}
        for col in columns:
            if col in existing:
                continue
            try:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT")
            except sqlite3.OperationalError:
                pass  # another process added the column concurrently
    db.commit()


def get_db() -> sqlite3.Connection:
    """Open monzo.db, ensure schema exists on first call, return connection."""
    global _schema_initialized
    try:
        os.close(os.open(DB_PATH, os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        pass
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    if not _schema_initialized:
        db.executescript(SCHEMA)
        migrate(db)
        _schema_initialized = True
    return db


def save_balance(
    db: sqlite3.Connection,
    account_type: str,
    name: str,
    balance_pence: int,
    currency: str = "GBP",
):
    """Record a balance snapshot."""
    db.execute(
        "INSERT INTO balances (account_type, name, balance, currency, captured_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (
            account_type,
            name,
            balance_pence,
            currency,
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    db.commit()


def log_sync(
    db: sqlite3.Connection,
    status: str,
    records_added: int,
    notes: str = "",
    account_type: str | None = None,
):
    """Record a sync event. `account_type` is the one it was limited to, if any."""
    db.execute(
        "INSERT INTO sync_log (synced_at, status, records_added, notes, account_type) "
        "VALUES (?, ?, ?, ?, ?)",
        (datetime.now(timezone.utc).isoformat(), status, records_added, notes, account_type),
    )
    db.commit()


def seed_coverage(
    db: sqlite3.Connection, account_id: str, account_type: str, opened: str | None
) -> None:
    """Take an account's oldest and newest rows as its coverage, if it has none yet.

    An oldest row within a week of `opened` counts as the beginning: a new
    account is often not used at once.
    """
    db.execute(
        "INSERT OR IGNORE INTO coverage (account_id, account_type, covered_from, covered_to) "
        "SELECT account_id, ?, "
        "CASE WHEN JULIANDAY(MIN(created)) - JULIANDAY(?) < 7 THEN '' ELSE MIN(created) END, "
        "MAX(created) FROM monzo_transactions WHERE account_id = ? GROUP BY account_id",
        (account_type, opened, account_id),
    )


def record_coverage(
    db: sqlite3.Connection,
    account_id: str,
    account_type: str,
    start: str,
    end: str,
    opened: str | None,
) -> None:
    """Record that an account was read in full from `start` to `end`.

    An empty `covered_from` means from the beginning: nothing precedes `opened`.
    """
    row = db.execute(
        "SELECT covered_from, covered_to FROM coverage WHERE account_id = ?", (account_id,)
    ).fetchone()
    if row and start <= row[1]:
        start = min(start, row[0])
    if opened and start <= opened:
        start = ""
    db.execute(
        "INSERT OR REPLACE INTO coverage (account_id, account_type, covered_from, covered_to) "
        "VALUES (?, ?, ?, ?)",
        (account_id, account_type, start, end),
    )
    db.commit()


def coverage_gap(db: sqlite3.Connection, account_id: str) -> dict | None:
    """The stretch before an account's coverage, back to the last row cached before it."""
    after, before = db.execute(
        "SELECT MAX(t.created), c.covered_from FROM coverage c JOIN monzo_transactions t "
        "ON t.account_id = c.account_id AND t.created < c.covered_from WHERE c.account_id = ?",
        (account_id,),
    ).fetchone()
    return {"after": after, "before": before} if after else None


def get_last_sync_attempt(db: sqlite3.Connection) -> str | None:
    """Return the ISO timestamp of the latest sync of every account, any status, or None."""
    row = db.execute(
        "SELECT MAX(synced_at) AS t FROM sync_log WHERE account_type IS NULL"
    ).fetchone()
    if row and row["t"]:
        return row["t"]
    return None
