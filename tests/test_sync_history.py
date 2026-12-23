"""What the cache holds after several syncs, and what the tools say about it.

A fake Monzo that refuses a start older than 90 days outside the SCA window is
synced repeatedly through the registered tools, over a real cache file and a
clock the test moves.
"""

import asyncio
import contextlib
import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import pytest

import monzo_mcp.cli  # noqa: F401 - registers the tools exactly as production does
from monzo_mcp import api, db
from monzo_mcp.api import MonzoAPIError, MonzoAuthError, MonzoSCAError
from monzo_mcp.mcp_instance import mcp
from monzo_mcp.tools import analysis_tools, transaction_tools
from tests.isolated_files import write_credentials

START = datetime(2026, 6, 15, 14, 30, tzinfo=timezone.utc)
PERSONAL = {"id": "acc_p", "type": "uk_retail"}
JOINT = {"id": "acc_j", "type": "uk_retail_joint"}
NETWORK = MonzoAPIError("Network error. Check your connection.")


class Monzo:
    """`refuse_after` is how far back a start is served, in days."""

    def __init__(self):
        self.now = START
        self.accounts = [dict(PERSONAL)]
        self.transactions = {"acc_p": [], "acc_j": []}
        self.refuse_after = 90
        self.refusal = MonzoSCAError("SCA required")
        self.fail = lambda path: None
        self.starts = []

    def ago(self, days, **more):
        moment = self.now - timedelta(days=days, **more)
        return moment.strftime("%Y-%m-%dT%H:%M:%S.000Z")

    def add(self, txn_id, days_ago, *, account="acc_p", amount=-1000, settled="s", **fields):
        txn = {
            "id": f"tx_{txn_id}",
            "created": self.ago(days_ago),
            "amount": amount,
            "currency": "GBP",
            "description": "COFFEE SHOP",
            "merchant": {"name": f"Coffee Shop {txn_id}"},
            "category": "eating_out",
            "notes": "",
            "settled": settled,
        }
        txn.update(fields)
        self.transactions[account].append(txn)
        return txn

    def get(self, path):
        error = self.fail(path)
        if error:
            raise error
        query = parse_qs(urlparse(path).query)
        if path == "/accounts":
            return {"accounts": self.accounts}
        if path.startswith("/balance"):
            return {"balance": 1000, "currency": "GBP"}
        if path.startswith("/pots"):
            return {"pots": []}
        account, since = query["account_id"][0], query["since"][0]
        rows = sorted(self.transactions[account], key=lambda t: t["created"])
        if since.startswith("tx_"):
            after = [t["id"] for t in rows].index(since) + 1
            return {"transactions": rows[after : after + 100]}
        self.starts.append((account, since))
        if since < self.ago(self.refuse_after):
            raise self.refusal
        return {"transactions": [t for t in rows if t["created"] >= since][:100]}


@pytest.fixture
def monzo(monkeypatch):
    fake = Monzo()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return fake.now.astimezone(tz)

    write_credentials(tokens={}, creds={})
    monkeypatch.setattr(db, "_schema_initialized", False)
    monkeypatch.setattr(db, "datetime", Clock)
    monkeypatch.setattr(transaction_tools, "datetime", Clock)
    monkeypatch.setattr(analysis_tools, "datetime", Clock)
    monkeypatch.setattr(api, "get", fake.get)
    return fake


def call(tool, **args):
    result = asyncio.run(mcp.call_tool(tool, args))
    return json.loads(result.content[0].text)


def query(sql, *params):
    conn = db.get_db()
    try:
        rows = [tuple(row) for row in conn.execute(sql, params)]
        conn.commit()
        return rows
    finally:
        conn.close()


def cached_ids():
    return {row[0] for row in query("SELECT id FROM monzo_transactions")}


class TestARoutineSyncRereadsWhatMonzoStillServes:
    def _next_day(self, monzo):
        monzo.now += timedelta(days=1)
        return call("monzo_sync")

    def test_a_cached_pending_payment_takes_its_final_amount(self, monzo):
        fuel = monzo.add("fuel", 80, amount=-10000, settled="")
        monzo.add("newest", 1)
        call("monzo_sync")
        fuel.update(amount=-3500, settled="s")
        self._next_day(monzo)
        assert query("SELECT amount, settled FROM monzo_transactions WHERE id = 'tx_fuel'") == [
            (-3500, "s")
        ]

    def test_an_account_quiet_for_over_90_days_syncs_again(self, monzo):
        monzo.add("old", 100)
        monzo.refuse_after = 400
        call("monzo_sync")
        monzo.refuse_after = 90
        monzo.add("new", 0)
        detail = self._next_day(monzo)["details"][0]
        assert cached_ids() == {"tx_old", "tx_new"}
        assert "sca_note" not in detail
        # Refused at 335 days, then straight to the re-read: the cached row is
        # itself a start Monzo would refuse.
        assert [since for _, since in monzo.starts[-2:]] == [
            "2025-07-16T00:00:00Z",
            "2026-03-19T14:30:00Z",
        ]

    def test_a_hole_left_by_an_earlier_version_is_filled(self, monzo):
        for txn_id, days_ago in (("old", 40), ("missed", 20), ("recent", 3)):
            monzo.add(txn_id, days_ago)
        call("monzo_sync")
        query("DELETE FROM monzo_transactions WHERE id = 'tx_missed'")
        self._next_day(monzo)
        assert "tx_missed" in cached_ids()

    def test_new_transactions_arrive_even_when_the_reread_fails(self, monzo):
        for i in range(150):
            monzo.add(f"{i:03}", 85 - i / 2)
        call("monzo_sync")
        monzo.add("new", 0)
        monzo.fail = lambda path: NETWORK if "since=tx_" in path else None
        detail = self._next_day(monzo)["details"][0]
        assert detail["transactions_error"] == str(NETWORK)
        assert "tx_new" in cached_ids()

    def test_a_row_read_twice_is_counted_once(self, monzo):
        monzo.add("only", 1)
        call("monzo_sync")
        assert self._next_day(monzo)["transactions_upserted"] == 1


class TestTheStartActuallyUsed:
    def _beyond_history(self, monzo):
        monzo.refuse_after = 340
        monzo.refusal = MonzoAPIError("Monzo API error 400", status=400)

    def test_a_since_beyond_the_history_gets_the_oldest_start_served(self, monzo):
        self._beyond_history(monzo)
        monzo.add("deep", 300)
        monzo.add("recent", 2)
        detail = call("monzo_sync", since="2020-01-01")["details"][0]
        assert cached_ids() == {"tx_deep", "tx_recent"}
        assert detail["since_used"] == "2025-07-15T00:00:00Z"
        assert "since_note" not in detail

    def test_a_since_outside_the_sca_window_reports_the_89_day_start(self, monzo):
        recent = monzo.add("recent", 2)
        call("monzo_sync")
        monzo.starts.clear()
        detail = call("monzo_sync", since="2026-01-01")["details"][0]
        assert detail["since_used"] == "2026-03-18T14:30:00Z"
        # 335 days is further back than this `since`, so it is not asked for.
        assert [since for _, since in monzo.starts] == [
            "2026-01-01T00:00:00Z",
            recent["created"],
            "2026-03-18T14:30:00Z",
        ]

    def test_a_since_that_was_served_is_not_reported(self, monzo):
        assert "since_used" not in call("monzo_sync", since="2026-06-01")["details"][0]

    def test_a_routine_sync_does_not_report_its_start(self, monzo):
        assert "since_used" not in call("monzo_sync")["details"][0]


def coverage(account="acc_p"):
    rows = query("SELECT covered_from, covered_to FROM coverage WHERE account_id = ?", account)
    return rows[0] if rows else None


class TestCoverage:
    """The stretch of each account's history that was read from end to end."""

    NOW = "2026-06-15T14:30:00Z"
    TOMORROW = "2026-06-16T14:30:00Z"
    DAY_89 = "2026-03-18T14:30:00Z"

    def _sync_ok_then_deep(self, monzo):
        monzo.refuse_after = 400
        call("monzo_sync")
        monzo.refuse_after = 90
        monzo.now += timedelta(days=1)

    def test_a_first_sync_covers_from_its_start(self, monzo):
        call("monzo_sync")
        assert coverage() == (self.DAY_89, self.NOW)

    def test_a_start_inside_the_covered_stretch_extends_it(self, monzo):
        self._sync_ok_then_deep(monzo)
        call("monzo_sync")
        assert coverage() == ("2025-07-15T00:00:00Z", self.TOMORROW)

    def test_a_start_before_the_covered_stretch_moves_it_back(self, monzo):
        call("monzo_sync")
        monzo.refuse_after = 400
        call("monzo_sync")
        assert coverage() == ("2025-07-15T00:00:00Z", self.NOW)

    def test_a_real_gap_replaces_it_and_is_reported(self, monzo):
        monzo.accounts.append(dict(JOINT))
        monzo.add("older", 60)
        old = monzo.add("old", 40)
        monzo.add("joint", 20, account="acc_j")
        call("monzo_sync")
        monzo.now += timedelta(days=100)
        detail = call("monzo_sync", since="2026-09-20")["details"][0]
        assert coverage() == ("2026-06-26T14:30:00Z", "2026-09-23T14:30:00Z")
        assert detail["gap"] == {"after": old["created"], "before": "2026-06-26T14:30:00Z"}
        assert detail["since_used"] == "2026-06-26T14:30:00Z"

    def test_a_late_since_starts_where_the_last_read_ended(self, monzo):
        monzo.add("deep", 300)
        self._sync_ok_then_deep(monzo)
        monzo.add("between", 0, created="2026-06-15T18:00:00.000Z")
        detail = call("monzo_sync", since="2026-06-16")["details"][0]
        assert detail["since_used"] == self.NOW
        assert "tx_between" in cached_ids()
        assert coverage() == ("2025-07-15T00:00:00Z", self.TOMORROW)
        monzo.now += timedelta(days=1)
        assert "gap" not in call("monzo_sync")["details"][0]
        assert "warning" not in call("monzo_list_transactions", since="2025-08-01")

    def test_a_late_since_as_the_first_sync_after_an_upgrade_keeps_the_history(self, monzo):
        oldest = monzo.add("oldest", 300)
        newest = monzo.add("newest", 20)
        self._sync_ok_then_deep(monzo)
        query("DELETE FROM coverage")
        detail = call("monzo_sync", since="2026-06-14")["details"][0]
        assert detail["since_used"] == newest["created"]
        assert "gap" not in detail
        assert coverage() == (oldest["created"], self.TOMORROW)

    def test_what_arrives_during_a_run_is_not_counted_as_read(self, monzo):
        def an_hour_passes(path):
            monzo.now += timedelta(hours=1)

        monzo.fail = an_hour_passes
        call("monzo_sync")
        assert coverage()[1] == self.NOW

    @pytest.mark.parametrize(
        "opened, covered_from",
        [
            ("2026-01-10T09:00:00.000Z", ""),
            ("2026-01-01T09:00:00.000Z", "2026-01-14T09:00:00.000Z"),
        ],
    )
    def test_a_cache_reaching_back_to_the_opening_is_seeded_whole(
        self, monzo, opened, covered_from
    ):
        monzo.accounts[0]["created"] = opened
        monzo.add("first", 0, created="2026-01-14T09:00:00.000Z")
        monzo.add("recent", 5)
        self._sync_ok_then_deep(monzo)
        query("DELETE FROM coverage")
        call("monzo_sync")
        assert coverage()[0] == covered_from

    def test_a_start_at_the_very_edge_touches_the_stretch(self, monzo):
        call("monzo_sync")
        monzo.now += timedelta(days=1)
        call("monzo_sync", since=self.NOW)
        assert coverage() == (self.DAY_89, self.TOMORROW)
        monzo.accounts[0]["created"] = self.DAY_89
        call("monzo_sync")
        assert coverage() == ("", self.TOMORROW)

    def test_the_gap_goes_once_a_sync_has_read_across_it(self, monzo):
        monzo.add("old", 40)
        call("monzo_sync")
        monzo.now += timedelta(days=100)
        assert "gap" in call("monzo_sync")["details"][0]
        monzo.refuse_after = 400
        assert "gap" not in call("monzo_sync")["details"][0]

    def test_an_automatic_sync_that_leaves_a_gap_is_reported_by_the_next(self, monzo):
        monzo.add("old", 5)
        call("monzo_sync")
        monzo.now += timedelta(days=100)
        call("monzo_list_transactions")
        assert "gap" in call("monzo_sync")["details"][0]

    @pytest.mark.parametrize("error", [NETWORK, MonzoSCAError("SCA required")])
    def test_paging_that_stops_early_covers_nothing(self, monzo, error):
        self._sync_ok_then_deep(monzo)
        before = coverage()
        for i in range(100):
            monzo.add(f"{i:03}", 80 - i / 2)
        monzo.fail = lambda path: error if "since=tx_" in path else None
        call("monzo_sync")
        assert coverage() == before

    def test_a_cache_from_an_earlier_version_starts_from_its_own_rows(self, monzo):
        oldest = monzo.add("oldest", 300)
        monzo.add("newest", 2)
        self._sync_ok_then_deep(monzo)
        query("DROP TABLE coverage")
        db._schema_initialized = False
        call("monzo_sync")
        assert coverage() == (oldest["created"], self.TOMORROW)

    def test_a_closed_account_is_not_seeded(self, monzo):
        # Nothing will read it again, so a warning about it could never be cleared.
        monzo.accounts = [dict(PERSONAL), dict(JOINT)]
        monzo.add("closing", 5, account="acc_j")
        call("monzo_sync")
        query("DELETE FROM coverage")
        monzo.accounts[1]["closed"] = True
        call("monzo_sync")
        assert coverage("acc_j") is None
        assert coverage("acc_p") is not None

    def test_an_old_cache_that_stopped_syncing_shows_its_gap(self, monzo):
        newest = monzo.add("newest", 100)
        self._sync_ok_then_deep(monzo)
        query("DELETE FROM coverage")
        detail = call("monzo_sync")["details"][0]
        assert coverage() == ("2026-03-19T14:30:00Z", self.TOMORROW)
        assert detail["gap"] == {"after": newest["created"], "before": "2026-03-19T14:30:00Z"}

    def test_two_interrupted_syncs_are_not_taken_for_one_stretch(self, monzo):
        for i in range(330):
            monzo.add(f"{i:03}", 330 - i)
        monzo.refuse_after = 400
        monzo.fail = lambda path: NETWORK if "since=tx_" in path else None
        call("monzo_sync")  # 330 to 231 days back
        monzo.refuse_after = 90
        call("monzo_sync")  # 89 days back
        monzo.fail = lambda path: None
        assert "gap" in call("monzo_sync")["details"][0]

    def test_a_start_before_the_account_opened_covers_it_from_the_beginning(self, monzo):
        monzo.accounts[0]["created"] = monzo.ago(60)
        call("monzo_sync")
        assert coverage() == ("", self.NOW)

    def test_a_start_after_the_account_opened_does_not(self, monzo):
        monzo.accounts[0]["created"] = monzo.ago(200)
        call("monzo_sync")
        assert coverage() == (self.DAY_89, self.NOW)

    def test_a_since_in_the_future_is_not_recorded(self, monzo):
        call("monzo_sync", since="2027-01-01")
        assert coverage() is None
        call("monzo_sync")
        call("monzo_sync", since="2027-01-01")
        assert coverage() == (self.DAY_89, self.NOW)

    def test_the_cache_is_not_locked_while_monzo_answers(self, monzo):
        monzo.accounts.append({"id": "acc_r", "type": "uk_rewards"})
        monzo.add("old", 5)
        call("monzo_sync")
        query("DELETE FROM coverage")
        waiting = []

        def write_elsewhere(path):
            if path.startswith("/balance"):
                other = sqlite3.connect(db.DB_PATH, timeout=0)
                waiting.append(other.execute("BEGIN IMMEDIATE"))
                other.close()

        monzo.fail = write_elsewhere
        assert "balance_error" not in call("monzo_sync")["details"][0]
        assert waiting


READERS = [
    ("monzo_list_transactions", {}),
    ("monzo_search_transactions", {"query": "coffee"}),
    ("monzo_spending", {}),
    ("monzo_spending", {"detail": True}),
    ("monzo_spending", {"month": "2026-06", "category": "eating_out"}),
]


@pytest.mark.parametrize("tool, args", READERS)
class TestEveryCacheReadingToolSaysHowFreshItIs:
    def _cached_then_next_day(self, monzo):
        monzo.add("old", 5)
        call("monzo_sync")
        monzo.now += timedelta(days=1)

    def test_a_clean_sync_is_reported_without_a_warning(self, monzo, tool, args):
        self._cached_then_next_day(monzo)
        result = call(tool, **args)
        assert result["last_sync"] == {"time": "2026-06-16T14:30:00+00:00", "status": "ok"}
        assert "warning" not in result

    @pytest.mark.parametrize(
        "error, status, says",
        [
            (NETWORK, "error", "Run monzo_sync to retry"),
            (MonzoAuthError("Access token invalid."), "auth_error", "credentials were refused"),
            (MonzoSCAError("SCA required"), "sca_required", "approved in the Monzo app"),
        ],
    )
    def test_a_sync_that_was_not_clean_warns(self, monzo, tool, args, error, status, says):
        self._cached_then_next_day(monzo)
        monzo.fail = lambda path: error if path.startswith("/transactions") else None
        result = call(tool, **args)
        assert result["last_sync"]["status"] == status
        assert says in result["warning"]

    def test_an_empty_answer_carries_it_too(self, monzo, tool, args):
        self._cached_then_next_day(monzo)
        monzo.accounts.append(dict(JOINT))
        monzo.fail = lambda path: NETWORK if "transactions?account_id=acc_j" in path else None
        result = call(tool, **args, account_type="joint")
        assert "Run monzo_sync to retry" in result["warning"]


class TestTheWarningIsAboutTheAccountsAskedFor:
    def _joint_fails(self, monzo, error=NETWORK):
        monzo.accounts = [dict(PERSONAL), dict(JOINT)]
        monzo.add("one", 5)
        monzo.fail = lambda path: error if "transactions?account_id=acc_j" in path else None
        call("monzo_sync")

    @pytest.mark.parametrize("error", [NETWORK, MonzoSCAError("SCA required")])
    def test_one_account_failing_warns_for_it_and_for_all_but_not_the_other(self, monzo, error):
        self._joint_fails(monzo, error)
        personal = call("monzo_list_transactions", account_type="personal")
        assert "warning" not in personal
        assert personal["last_sync"]["status"] == "ok"
        assert "warning" in call("monzo_list_transactions", account_type="joint")
        assert "warning" in call("monzo_list_transactions")

    def test_a_clean_sync_of_that_account_clears_it(self, monzo):
        self._joint_fails(monzo)
        monzo.fail = lambda path: None
        call("monzo_sync", account_type="joint")
        assert "warning" not in call("monzo_list_transactions")

    def test_it_clears_it_after_a_run_that_stopped_at_that_account(self, monzo):
        self._joint_fails(monzo)
        monzo.fail = lambda path: MonzoAuthError("no") if "account_id=acc_j" in path else None
        with pytest.raises(Exception, match="no"):
            call("monzo_sync")
        assert "warning" not in call("monzo_list_transactions", account_type="personal")
        assert "warning" in call("monzo_list_transactions")
        monzo.fail = lambda path: None
        call("monzo_sync", account_type="joint")
        assert "warning" not in call("monzo_list_transactions")

    def test_it_clears_it_for_a_login_with_no_other_account(self, monzo):
        monzo.accounts += [dict(JOINT, closed=True), {"id": "acc_r", "type": "uk_rewards"}]
        monzo.add("one", 5)
        call("monzo_sync")
        monzo.fail = lambda path: MonzoAuthError("no")
        with pytest.raises(Exception, match="no"):
            call("monzo_sync")
        assert "warning" in call("monzo_list_transactions")
        monzo.fail = lambda path: None
        call("monzo_sync", account_type="personal")
        assert "warning" not in call("monzo_list_transactions")

    def test_an_account_a_stopped_run_never_reached_still_warns(self, monzo):
        monzo.accounts.append(dict(JOINT))
        monzo.add("one", 5)
        call("monzo_sync")
        monzo.fail = lambda path: MonzoAuthError("no") if "/transactions" in path else None
        with pytest.raises(Exception, match="no"):
            call("monzo_sync")
        monzo.fail = lambda path: None
        call("monzo_sync", account_type="personal")
        assert "warning" in call("monzo_list_transactions")

    def test_a_clean_sync_of_the_other_account_does_not(self, monzo):
        self._joint_fails(monzo)
        call("monzo_sync", account_type="personal")
        assert "warning" in call("monzo_list_transactions", account_type="joint")
        assert "warning" in call("monzo_list_transactions")

    def test_the_older_of_two_clean_syncs_is_the_one_reported(self, monzo):
        monzo.accounts.append(dict(JOINT))
        monzo.add("one", 5)
        call("monzo_sync")
        monzo.now += timedelta(hours=2)
        call("monzo_sync", account_type="personal")
        assert call("monzo_list_transactions")["last_sync"]["time"] == "2026-06-15T14:30:00+00:00"


class TestAPeriodThatStartsBeforeTheCoverageWarns:
    """Coverage starts at 2026-03-18T14:30:00Z here."""

    SAYS = "complete only from 2026-03-18"

    @pytest.fixture(autouse=True)
    def _synced(self, monzo):
        monzo.add("one", 5)
        call("monzo_sync")

    @pytest.mark.parametrize("tool", ["monzo_list_transactions", "monzo_search_transactions"])
    @pytest.mark.parametrize(
        "period, warns",
        [
            ({"since": "2026-03-18"}, True),
            ({"since": "2026-03-19"}, False),
            ({"before": "2026-01-01"}, True),
            ({"before": "2026-06-01"}, False),
            ({"since": "2026-06-01", "before": "2026-06-10"}, False),
            ({}, False),
        ],
    )
    def test_the_listing_tools(self, monzo, tool, period, warns):
        args = {"query": "coffee"} if "search" in tool else {}
        assert (self.SAYS in call(tool, **args, **period).get("warning", "")) is warns

    @pytest.mark.parametrize("month, warns", [("2026-03", True), ("2026-04", False)])
    def test_spending(self, monzo, month, warns):
        assert (self.SAYS in call("monzo_spending", month=month).get("warning", "")) is warns

    def test_a_start_at_the_very_beginning_of_the_coverage_is_covered(self, monzo):
        query("UPDATE coverage SET covered_from = '2026-03-18T00:00:00Z'")
        assert "warning" not in call("monzo_list_transactions", since="2026-03-18")

    def test_only_the_account_asked_for_counts(self, monzo):
        monzo.accounts.append(dict(JOINT, created="2026-03-20T00:00:00Z"))
        call("monzo_sync")
        assert "warning" not in call(
            "monzo_list_transactions", since="2026-01-01", account_type="joint"
        )
        assert "warning" in call("monzo_list_transactions", since="2026-01-01")

    def test_both_reasons_share_one_warning(self, monzo):
        monzo.now += timedelta(days=1)
        monzo.fail = lambda path: NETWORK
        warning = call("monzo_list_transactions", since="2026-01-01")["warning"]
        assert "Run monzo_sync to retry" in warning
        assert self.SAYS in warning


class TestAnAbortedRunLeavesNoDuplicates:
    """A hold and its settled twin count the same purchase twice."""

    def _hold_and_twin(self, monzo):
        shop = {"merchant": {"name": "Coffee Shop"}}
        monzo.add("hold", 40, settled="", **shop)
        monzo.add("twin", 40, **shop)

    def test_a_later_account_failing(self, monzo):
        monzo.accounts.append(dict(JOINT))
        self._hold_and_twin(monzo)
        monzo.fail = lambda path: MonzoAuthError("no") if "account_id=acc_j" in path else None
        monzo.refuse_after = 400
        with pytest.raises(Exception, match="no"):
            call("monzo_sync")
        assert cached_ids() == {"tx_twin"}

    def test_a_page_that_cannot_be_stored_is_not_kept_in_part(self, monzo):
        monzo.refuse_after = 400
        self._hold_and_twin(monzo)
        del monzo.add("broken", 1)["amount"]
        with pytest.raises(Exception, match="monzo_sync"):
            call("monzo_sync")
        assert cached_ids() == set()
        assert query("SELECT status FROM sync_log") == [("error",)]

    def test_duplicates_an_earlier_version_left_go_with_no_page_to_store(self, monzo):
        self._hold_and_twin(monzo)
        monzo.refuse_after = 400
        call("monzo_sync")
        query(
            """INSERT INTO monzo_transactions
               (id, account_type, created, amount, merchant_name, settled)
               SELECT 'tx_left', account_type, created, amount, merchant_name, ''
               FROM monzo_transactions"""
        )
        monzo.transactions["acc_p"] = []
        assert call("monzo_sync")["duplicates_removed"] == 1
        assert cached_ids() == {"tx_twin"}


def test_calls_made_together_share_one_automatic_sync(monzo):
    monzo.add("one", 5)
    both_syncing = threading.Barrier(2)
    lookups, answers = [], []

    def wait_for_a_second_sync(path):
        if path == "/accounts":
            lookups.append(path)
            with contextlib.suppress(threading.BrokenBarrierError):
                both_syncing.wait(timeout=0.3)

    def first_call_of_the_day():
        transaction_tools.auto_sync_if_stale()
        answers.append(cached_ids())

    monzo.fail = wait_for_a_second_sync
    threads = [threading.Thread(target=first_call_of_the_day) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(lookups) == 1
    # The call that did not sync waited for the one that did.
    assert answers == [{"tx_one"}, {"tx_one"}]


class TestASyncLimitedToOneAccount:
    def test_the_other_account_still_gets_its_automatic_sync(self, monzo):
        monzo.accounts.append(dict(JOINT))
        monzo.add("joint", 1, account="acc_j")
        call("monzo_sync", account_type="personal")
        call("monzo_list_transactions", account_type="joint")
        assert "tx_joint" in cached_ids()

    def test_a_full_sync_still_stops_the_automatic_one_for_the_day(self, monzo):
        call("monzo_sync")
        call("monzo_sync", account_type="personal")
        before = len(monzo.starts)
        call("monzo_list_transactions")
        assert len(monzo.starts) == before

    @pytest.mark.parametrize("ending", ["ok", "no accounts", "exception"])
    def test_every_exit_marks_the_run(self, monzo, ending):
        if ending == "no accounts":
            monzo.accounts = []
        if ending == "exception":
            monzo.fail = lambda path: MonzoAuthError("Access token invalid.")
        try:
            call("monzo_sync", account_type="joint")
        except Exception:  # noqa: BLE001 - the row is what is under test
            assert ending == "exception"
        assert query("SELECT account_type FROM sync_log") == [("joint",)]

    def test_a_full_sync_is_not_marked(self, monzo):
        call("monzo_sync")
        assert query("SELECT account_type FROM sync_log") == [(None,)]
