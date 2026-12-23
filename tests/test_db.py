"""Tests for database helpers and schema."""

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from monzo_mcp import db as db_module
from monzo_mcp.db import (
    SCHEMA,
    get_db,
    get_last_sync_attempt,
    log_sync,
    migrate,
    save_balance,
)


def make_test_db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


class TestSchema(unittest.TestCase):
    def test_creates_all_tables(self):
        db = make_test_db()
        tables = {
            r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        self.assertIn("monzo_transactions", tables)
        self.assertIn("balances", tables)
        self.assertIn("sync_log", tables)

    def test_creates_indexes(self):
        db = make_test_db()
        indexes = {
            r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        self.assertIn("idx_txn_created", indexes)
        self.assertIn("idx_txn_account_type", indexes)
        self.assertIn("idx_txn_category", indexes)


# The transaction table as it existed before the counterparty columns were
# added, for exercising the ALTER TABLE migration path.
_OLD_SCHEMA = """
CREATE TABLE monzo_transactions (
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
    settled TEXT
);
"""

_COUNTERPARTY_COLUMNS = {
    "counterparty_name",
    "counterparty_sort_code",
    "counterparty_account_number",
    "counterparty_user_id",
}


def _columns(db):
    return {r[1] for r in db.execute("PRAGMA table_info(monzo_transactions)").fetchall()}


class TestMigrate(unittest.TestCase):
    def test_adds_counterparty_columns_to_old_schema(self):
        db = sqlite3.connect(":memory:")
        db.executescript(_OLD_SCHEMA)
        db.execute("INSERT INTO monzo_transactions (id) VALUES ('tx_old')")
        self.assertFalse(_COUNTERPARTY_COLUMNS & _columns(db))

        migrate(db)

        self.assertTrue(_COUNTERPARTY_COLUMNS <= _columns(db))
        # Pre-existing rows survive with NULL counterparty fields
        row = db.execute("SELECT id, counterparty_name FROM monzo_transactions").fetchone()
        self.assertEqual(row[0], "tx_old")
        self.assertIsNone(row[1])

    def test_sync_rows_from_an_older_schema_count_as_full_syncs(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.executescript(
            """CREATE TABLE sync_log (id INTEGER PRIMARY KEY AUTOINCREMENT, synced_at TEXT,
               status TEXT, records_added INTEGER, notes TEXT);
               INSERT INTO sync_log (synced_at, status) VALUES ('2026-02-01T00:00:00+00:00', 'ok');
            """
        )
        db.executescript(SCHEMA)
        migrate(db)
        self.assertEqual(get_last_sync_attempt(db), "2026-02-01T00:00:00+00:00")
        log_sync(db, "ok", 0, "", "joint")
        self.assertEqual(get_last_sync_attempt(db), "2026-02-01T00:00:00+00:00")

    def test_idempotent_on_current_schema(self):
        db = make_test_db()
        migrate(db)
        migrate(db)
        self.assertTrue(_COUNTERPARTY_COLUMNS <= _columns(db))

    def test_fresh_schema_already_has_counterparty_columns(self):
        db = make_test_db()
        self.assertTrue(_COUNTERPARTY_COLUMNS <= _columns(db))


@unittest.skipIf(os.name == "nt", "Windows has no POSIX file modes")
class TestTheCacheFileIsOwnerOnly(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "monzo.db"
        self.addCleanup(os.umask, os.umask(0o022))
        for name, value in (("DB_PATH", self.path), ("_schema_initialized", False)):
            patcher = patch.object(db_module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _mode(self):
        return oct(self.path.stat().st_mode & 0o777)

    def test_a_new_file_is_owner_only_before_sqlite_opens_it(self):
        modes = []
        connect = sqlite3.connect

        def recording_connect(path):
            modes.append(self._mode() if self.path.exists() else "absent")
            return connect(path)

        with patch.object(db_module.sqlite3, "connect", recording_connect):
            get_db().close()
        self.assertEqual(modes, ["0o600"])
        self.assertEqual(self._mode(), "0o600")

    def test_an_existing_file_keeps_its_mode_and_its_rows(self):
        old = sqlite3.connect(self.path)
        old.executescript(SCHEMA)
        log_sync(old, "ok", 1)
        old.close()
        self.path.chmod(0o640)
        db = get_db()
        self.addCleanup(db.close)
        self.assertEqual(self._mode(), "0o640")
        self.assertEqual(db.execute("SELECT COUNT(*) FROM sync_log").fetchone()[0], 1)


class TestSaveBalance(unittest.TestCase):
    def test_saves_snapshot(self):
        db = make_test_db()
        save_balance(db, "personal", "Monzo Personal", 123456)
        row = db.execute("SELECT * FROM balances").fetchone()
        self.assertEqual(row["account_type"], "personal")
        self.assertEqual(row["name"], "Monzo Personal")
        self.assertEqual(row["balance"], 123456)
        self.assertEqual(row["currency"], "GBP")
        self.assertIsNotNone(row["captured_at"])

    def test_multiple_snapshots(self):
        db = make_test_db()
        save_balance(db, "joint", "Monzo Joint", 100000)
        save_balance(db, "joint", "Monzo Joint", 200000)
        count = db.execute("SELECT COUNT(*) FROM balances").fetchone()[0]
        self.assertEqual(count, 2)


class TestLogSync(unittest.TestCase):
    def test_logs_sync(self):
        db = make_test_db()
        log_sync(db, "ok", 42, "test notes")
        row = db.execute("SELECT * FROM sync_log").fetchone()
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["records_added"], 42)
        self.assertEqual(row["notes"], "test notes")
        self.assertIsNotNone(row["synced_at"])


if __name__ == "__main__":
    unittest.main()
