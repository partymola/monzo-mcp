"""Transaction sync, listing, and search tools."""

import logging
import threading
from datetime import datetime, timedelta, timezone

import anyio

from .. import api
from ..api import MonzoAPIError, MonzoAuthError, MonzoSCAError
from ..db import (
    coverage_gap,
    get_db,
    get_last_sync_attempt,
    log_sync,
    record_coverage,
    save_balance,
    seed_coverage,
)
from ..helpers import (
    ACCOUNT_TYPES,
    AccountType,
    Limit,
    format_response,
    parse_day,
    pence_to_pounds,
    require_auth,
)
from ..mcp_instance import mcp

logger = logging.getLogger(__name__)

SCA_REQUIRED_NOTE = "SCA required - approve in Monzo app"
# In the sync_log row's notes. An SCA refusal is logged ok, so the status
# alone cannot tell an empty cache it was refused rather than empty.
SCA_REQUIRED_MARK = "sca_required"


def _clean_mark(account_type: str) -> str:
    """In the notes of a run that was not clean, for each account type that was."""
    return f"clean={account_type}"


def _clean_marks(sync_details: list[dict]) -> str:
    return "".join(
        f", {_clean_mark(d['account_type'])}"
        for d in sync_details
        if "account_type" in d
        and not d.get("transactions_error")
        and d.get("sca_note") != SCA_REQUIRED_NOTE
    )


def _format_transaction(row) -> dict:
    """Format a DB row as a transaction dict with amounts in pounds."""
    result = {
        "id": row["id"],
        "account_type": row["account_type"],
        "date": row["created"][:10],
        "created": row["created"],
        "amount": pence_to_pounds(row["amount"]),
        "currency": row["currency"],
        "description": row["description"],
        "merchant": row["merchant_name"],
        "category": row["category"],
        "notes": row["notes"] or None,
        "settled": row["settled"] or None,
    }
    if row["counterparty_name"]:
        result["counterparty"] = {
            key: row[f"counterparty_{key}"]
            for key in ("name", "sort_code", "account_number")
            if row[f"counterparty_{key}"]
        }
    return result


def _coerce_since(value: str) -> str:
    """Coerce an ISO date or datetime to RFC3339 (``YYYY-MM-DDTHH:MM:SSZ``).

    Accepts a bare date (``2026-01-01``) or a full ISO datetime
    (``2026-01-01T14:30:00Z`` or ``...+00:00``). Naive values are treated as UTC.
    Raises ``ValueError`` if the value cannot be parsed.
    """
    dt = datetime.fromisoformat(value.strip())
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _commit_without_duplicate_holds(db) -> set[str]:
    """Commit, first removing each pending row whose settled twin is cached. Returns their ids."""
    holds = db.execute("""
        SELECT DISTINCT a.id
        FROM monzo_transactions a
        JOIN monzo_transactions b ON a.amount = b.amount
            AND a.merchant_name = b.merchant_name
            AND a.account_type = b.account_type
            AND a.id != b.id
            AND ABS(JULIANDAY(a.created) - JULIANDAY(b.created)) < 0.01
        WHERE a.merchant_name IS NOT NULL
        AND (a.settled = '' OR a.settled IS NULL)
        AND b.settled != ''
    """).fetchall()
    db.executemany("DELETE FROM monzo_transactions WHERE id = ?", [(row[0],) for row in holds])
    db.commit()
    return {row[0] for row in holds}


def _get_page(account_id: str, since: str) -> list[dict]:
    return api.get(
        f"/transactions?account_id={account_id}&since={since}&limit=100&expand[]=merchant"
    ).get("transactions", [])


def _store_from(db, account_id, account_type, txns, stored: set, removed: set) -> None:
    """Store a page and every page after it, adding the ids stored and the holds removed."""
    while txns:
        for tx in txns:
            if tx.get("decline_reason"):
                db.execute("DELETE FROM monzo_transactions WHERE id = ?", (tx["id"],))
                continue

            merchant_name = None
            if isinstance(tx.get("merchant"), dict):
                merchant_name = tx["merchant"].get("name")

            # Bank transfers (faster payments, p2p, bacs) carry the payee
            # in a counterparty object instead of a merchant
            counterparty = tx.get("counterparty")
            if not isinstance(counterparty, dict):
                counterparty = {}

            db.execute(
                """INSERT OR REPLACE INTO monzo_transactions
                   (id, account_id, account_type, created, amount, currency,
                    description, merchant_name, category, notes, settled,
                    counterparty_name, counterparty_sort_code,
                    counterparty_account_number, counterparty_user_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    tx["id"],
                    account_id,
                    account_type,
                    tx["created"],
                    tx["amount"],
                    tx["currency"],
                    tx.get("description", ""),
                    merchant_name,
                    tx.get("category", ""),
                    tx.get("notes", ""),
                    tx.get("settled", ""),
                    counterparty.get("name"),
                    counterparty.get("sort_code"),
                    counterparty.get("account_number"),
                    counterparty.get("user_id"),
                ),
            )
            stored.add(tx["id"])

        removed |= _commit_without_duplicate_holds(db)
        if len(txns) < 100:
            return
        txns = _get_page(account_id, txns[-1]["id"])


def run_sync(account_type: str | None = None, since: str | None = None) -> dict:
    """Sync transactions, balances, and pots from the Monzo API into the local cache.

    Fetches up to 11 months of history (within SCA window) or the last 89 days.
    Handles pagination and auth-hold deduplication automatically. Declined card
    attempts are not stored.

    Args:
        account_type: "personal", "joint", or None to sync both
        since: Optional ISO date ("2026-01-01") or datetime ("2026-01-01T14:30:00Z")
            to start from instead. A later one than the end of the last read starts
            there, so that no hole is left. Where the start used is another one,
            because of that or because Monzo refused it, the result names it as
            `since_used`.
    """
    since_override = None
    if since is not None:
        try:
            since_override = _coerce_since(since)
        except ValueError:
            return {
                "error": (
                    f"Invalid 'since' value: {since!r}. "
                    "Use an ISO date (2026-01-01) or datetime (2026-01-01T14:30:00Z)."
                )
            }

    run_start = datetime.now(timezone.utc)
    sync_details = []
    db = get_db()
    try:
        # Opened before the first API call, not after it: /accounts is where a
        # token failure surfaces, and a row cannot be written on a connection
        # that does not exist yet.
        accounts_data = api.get("/accounts")
        accounts = accounts_data.get("accounts", [])
        if not accounts:
            log_sync(db, "error", 0, "no accounts", account_type)
            return {"error": "No Monzo accounts found"}

        # Limited to the only account there is, a run has covered them all.
        open_types = {ACCOUNT_TYPES.get(a.get("type")) for a in accounts if not a.get("closed")}
        if not open_types - {None, account_type}:
            account_type = None

        total_added = 0
        accounts_synced = 0

        # A rewards account pays its balance out to the current account, so
        # rows cached from it double-count as spending. Its own pass, because
        # the sync loop skips closed accounts and a closed one needs this too.
        for acct in accounts:
            if acct.get("type") == "uk_rewards":
                db.execute("DELETE FROM monzo_transactions WHERE account_id = ?", (acct["id"],))
            elif acct.get("type") in ACCOUNT_TYPES and not acct.get("closed"):
                seed_coverage(db, acct["id"], ACCOUNT_TYPES[acct["type"]], acct.get("created"))
        removed = _commit_without_duplicate_holds(db)

        for acct in accounts:
            if acct.get("closed"):
                continue
            acct_id = acct["id"]
            atype = ACCOUNT_TYPES.get(acct.get("type"))
            if atype is None:
                sync_details.append({"skipped_account_type": acct.get("type")})
                continue

            if account_type and atype != account_type:
                continue

            detail = {"account_type": atype}

            try:
                bal = api.get(f"/balance?account_id={acct_id}")
                save_balance(
                    db,
                    atype,
                    f"Monzo {atype.title()}",
                    bal["balance"],
                    bal.get("currency", "GBP"),
                )
                detail["balance"] = pence_to_pounds(bal["balance"])
            except Exception as e:
                # Type only, as the catch-all below. A bare except cannot know
                # what its message set contains, and this reaches the model.
                detail["balance_error"] = type(e).__name__

            try:
                pots_data = api.get(f"/pots?current_account_id={acct_id}")
                pot_count = 0
                for pot in pots_data.get("pots", []):
                    if not pot.get("deleted"):
                        save_balance(
                            db,
                            atype,
                            pot["name"],
                            pot["balance"],
                            pot.get("currency", "GBP"),
                        )
                        pot_count += 1
                detail["pots_synced"] = pot_count
            except Exception as e:
                detail["pots_error"] = type(e).__name__

            deepest = (run_start - timedelta(days=335)).strftime("%Y-%m-%dT00:00:00Z")
            asked = since_override or deepest
            covered = db.execute(
                "SELECT covered_to FROM coverage WHERE account_id = ?", (acct_id,)
            ).fetchone()
            # A later start would leave a hole between the two reads.
            if covered and covered[0] < asked:
                asked = covered[0]
            stored = set()
            try:
                for start in [asked, deepest] if asked < deepest else [asked]:
                    try:
                        txns = _get_page(acct_id, start)
                        break
                    except (MonzoSCAError, MonzoAPIError) as e:
                        # Monzo refuses a start it will not serve, outside the
                        # SCA window or beyond its history, with a 403 or a
                        # 400. Anything else is a failure, not a reason to
                        # fetch less and report success.
                        if not (isinstance(e, MonzoSCAError) or e.status == 400):
                            raise
                        refusal = e
                else:
                    start = (run_start - timedelta(days=89)).strftime("%Y-%m-%dT%H:%M:%SZ")
                    newest = db.execute(
                        "SELECT MAX(created) FROM monzo_transactions WHERE account_id = ?",
                        (acct_id,),
                    ).fetchone()[0]
                    # New transactions first, in case the longer re-read fails.
                    if newest and newest >= start:
                        _store_from(db, acct_id, atype, _get_page(acct_id, newest), stored, removed)
                    txns = _get_page(acct_id, start)
                    if not newest and isinstance(refusal, MonzoSCAError):
                        detail["sca_note"] = "SCA window expired, fetched last 89 days only"
                    elif not newest:
                        detail["since_note"] = (
                            "Monzo refused the start date, fetched last 89 days only"
                        )
                if since_override and start != since_override:
                    detail["since_used"] = start
                _store_from(db, acct_id, atype, txns, stored, removed)
                end = run_start.strftime("%Y-%m-%dT%H:%M:%SZ")
                if start <= end:
                    record_coverage(db, acct_id, atype, start, end, acct.get("created"))
            except MonzoSCAError:
                detail["sca_note"] = SCA_REQUIRED_NOTE
            except MonzoAPIError as e:
                # Only an SCA refusal earns the SCA note. Telling the user to
                # approve something in the app is the wrong answer to a dropped
                # connection or an unreadable response, and it hides the cause.
                detail["transactions_error"] = str(e)

            total_added += len(stored)
            total_in_db = db.execute(
                "SELECT COUNT(*) FROM monzo_transactions WHERE account_type = ?",
                (atype,),
            ).fetchone()[0]
            detail["transactions_upserted"] = len(stored)
            detail["total_in_db"] = total_in_db
            gap = coverage_gap(db, acct_id)
            if gap:
                detail["gap"] = gap
            accounts_synced += 1
            sync_details.append(detail)

        # An SCA refusal is deliberately not a failure: only the user
        # approving in the Monzo app changes the outcome.
        failed = [d for d in sync_details if d.get("transactions_error")]
        refused = [d for d in sync_details if d.get("sca_note") == SCA_REQUIRED_NOTE]
        status = "error" if failed else "ok"
        notes = f"accounts={accounts_synced}, dupes_removed={len(removed)}"
        if refused:
            notes += f", {SCA_REQUIRED_MARK}"
        if failed or refused:
            notes += _clean_marks(sync_details)
        log_sync(db, status, total_added, notes, account_type)

        return {
            "accounts_synced": accounts_synced,
            "transactions_upserted": total_added,
            "duplicates_removed": len(removed),
            "details": sync_details,
        }
    except Exception as e:
        # Type only: these paths carry API responses. Its own try, so a
        # database that cannot take the row does not replace the exception
        # that caused it.
        status = "auth_error" if isinstance(e, MonzoAuthError) else "error"
        try:
            # log_sync commits, which would keep part of a page it could not store.
            db.rollback()
            notes = f"unexpected {type(e).__name__}{_clean_marks(sync_details)}"
            log_sync(db, status, 0, notes, account_type)
        except Exception:
            logger.error("Could not record a failed sync")
        raise
    finally:
        db.close()


def _outcome(status: str, notes: str | None) -> str:
    """How a sync ended, telling an SCA refusal, which is logged ok, from a clean run."""
    return "sca_required" if status == "ok" and SCA_REQUIRED_MARK in (notes or "") else status


# Only credentials that were refused or cannot be used, or an SCA refusal, send
# the user to `monzo-mcp auth`, which replaces credentials that may still work.
NOT_CLEAN = {
    "auth_error": (
        "The stored credentials were refused or cannot be used. "
        "Run monzo-mcp auth, then monzo_sync."
    ),
    "sca_required": (
        "Monzo needs the login approved in the Monzo app. Run monzo-mcp auth, "
        "approve it in the app within 5 minutes, then run monzo_sync."
    ),
    "error": "The last sync failed. Run monzo_sync to retry and see why.",
}


def no_transactions_error(db) -> dict:
    """The answer to an empty cache, saying why from the last sync's row."""
    row = db.execute("SELECT status, notes FROM sync_log ORDER BY id DESC LIMIT 1").fetchone()
    if row is None:
        reason = "No sync has run yet. Run monzo_sync."
    else:
        reason = NOT_CLEAN.get(_outcome(*row), "The last sync found none.")
    return {"error": f"No transaction data available. {reason}"}


def _last_sync(db, account_type: str) -> dict | None:
    """The last sync that covered an account type, and how it ended for that type."""
    row = db.execute(
        "SELECT synced_at, status, notes FROM sync_log "
        "WHERE account_type IS NULL OR account_type = ? ORDER BY id DESC LIMIT 1",
        (account_type,),
    ).fetchone()
    if row is None:
        return None
    clean = _clean_mark(account_type) in (row[2] or "")
    return {"time": row[0], "status": "ok" if clean else _outcome(row[1], row[2])}


def cache_status(db, account_type: str | None, start: str | None) -> dict:
    """`last_sync`, and a `warning` where the cache may be missing transactions.

    With no account type, the last sync is the least good of the accounts'.
    `start` is the day the period asked for begins, or None for no period.
    """
    types = [account_type] if account_type else ACCOUNT_TYPES.values()
    syncs = [sync for sync in (_last_sync(db, t) for t in types) if sync]
    last = min(syncs, key=lambda s: (s["status"] == "ok", s["time"]), default=None)
    warnings = []
    if last and last["status"] in NOT_CLEAN:
        warnings.append(f"Recent transactions may be missing. {NOT_CLEAN[last['status']]}")
    covered_from = db.execute(
        "SELECT MAX(covered_from) FROM coverage WHERE ? IS NULL OR account_type = ?",
        (account_type, account_type),
    ).fetchone()[0]
    if start and covered_from and covered_from > f"{start}T00:00:00Z":
        warnings.append(
            f"The cache is complete only from {covered_from}, "
            "so earlier transactions may be missing."
        )
    status = {"last_sync": last}
    if warnings:
        status["warning"] = " ".join(warnings)
    return status


_auto_sync_lock = threading.Lock()


def auto_sync_if_stale() -> None:
    """Run a sync if the cache has not been synced today, or wait for one that is running.

    Silently swallows all errors.
    """
    with _auto_sync_lock:
        try:
            conn = get_db()
            try:
                last_attempt = get_last_sync_attempt(conn)
            finally:
                conn.close()
            # Both sides UTC. log_sync stores a UTC timestamp, so comparing it
            # against a local date leaves a window each night where the row just
            # written is dated behind today and the throttle never fires.
            today = datetime.now(timezone.utc).date().isoformat()
            if last_attempt is None or last_attempt[:10] < today:
                run_sync()
        except Exception:
            pass


@mcp.tool(structured_output=False)
@require_auth
async def monzo_sync(account_type: AccountType | None = None, since: str | None = None) -> str:
    """Sync transactions, balances, and pots from the Monzo API into the local cache.

    Fetches up to 11 months of history (within SCA window) or the last 89 days,
    and updates cached transactions that changed. Handles pagination and
    auth-hold deduplication automatically. Declined card attempts are not
    stored. Only current and joint accounts are synced; any other is listed as
    skipped. `transactions_upserted` counts every transaction read, most of them
    already cached, so it is not a count of new ones.

    Args:
        account_type: "personal", "joint", or None to sync both
        since: Optional ISO date ("2026-01-01") or datetime ("2026-01-01T14:30:00Z")
            to start from instead. Reaching beyond ~90 days only works inside the
            post-auth SCA window.

    Per account, the result may carry `since_used`, the start used instead of
    `since`: earlier, to leave no hole after the last sync, or later, when Monzo
    refused it. It may also carry `gap`, a stretch of history that was never read, so
    transactions made then may be missing. A sync inside the SCA window
    reads back 11 months and can fill it.
    """
    result = await anyio.to_thread.run_sync(lambda: run_sync(account_type, since))
    return format_response(result)


# A row's category as the tools show it, with '' and NULL under one label.
CATEGORY = "COALESCE(NULLIF(category, ''), '(uncategorised)')"
CATEGORY_MATCHES = f"{CATEGORY} = ? COLLATE NOCASE"


def unknown_category_error(db, category: str) -> dict | None:
    """The answer to a category no cached transaction has, or None if one does."""
    found = db.execute(
        f"SELECT 1 FROM monzo_transactions WHERE {CATEGORY_MATCHES} LIMIT 1", (category,)
    ).fetchone()
    if found:
        return None
    known = db.execute(
        f"SELECT {CATEGORY} AS label FROM monzo_transactions "
        "GROUP BY label ORDER BY COUNT(*) DESC, label LIMIT 30"
    ).fetchall()
    return {
        "error": f"No cached transaction has the category {category!r}.",
        "known_categories": [row[0] for row in known],
    }


def _list_response(db, where, params, limit, account_type, start) -> str:
    """The newest rows matching `where`, as the listing and search tools return them."""
    matches = db.execute(f"SELECT COUNT(*) FROM monzo_transactions WHERE {where}", params)
    total = matches.fetchone()[0]
    rows = db.execute(
        f"SELECT * FROM monzo_transactions WHERE {where} ORDER BY created DESC LIMIT ?",
        [*params, limit],
    ).fetchall()
    return format_response(
        {
            "account_type": account_type,
            "transactions": [_format_transaction(r) for r in rows],
            "total_matches": total,
            **cache_status(db, account_type, start),
        }
    )


@mcp.tool(structured_output=False)
@require_auth
async def monzo_list_transactions(
    account_type: AccountType | None = None,
    since: str | None = None,
    before: str | None = None,
    category: str | None = None,
    merchant: str | None = None,
    limit: Limit = 50,
) -> str:
    """List transactions from the local cache.

    Auto-syncs if the cache is stale (last sync before today).

    Queries the synced transaction database, not the live API. Bank transfers
    (faster payments, p2p, bacs) include a `counterparty` object with the payee
    name and, where the scheme provides them, sort code and account number.

    Returns `{"account_type": ..., "transactions": [...]}`, where account_type
    echoes the filter applied and is null when unfiltered. `last_sync` says when
    the cache was last synced and how that ended. A `warning` means
    transactions may be missing, and says why: pass it on with the answer.

    Args:
        account_type: "personal" or "joint" (default: all)
        since: Start date, e.g. "2026-01-01" (inclusive)
        before: End date, e.g. "2026-02-01" (exclusive)
        category: Whole category, any case, e.g. "groceries", "eating_out",
            "transport", or "(uncategorised)"
        merchant: Merchant name search (case-insensitive, partial match)
        limit: Max results (default 50), newest first. `total_matches` counts
            every match, so a larger one means some were left out
    """
    if since is not None:
        since = parse_day(since, "since")
    if before is not None:
        before = parse_day(before, "before")

    def _query():
        auto_sync_if_stale()
        db = get_db()
        try:
            count = db.execute("SELECT COUNT(*) FROM monzo_transactions").fetchone()[0]
            if count == 0:
                return format_response(no_transactions_error(db))

            conditions = []
            params = []

            if account_type:
                conditions.append("account_type = ?")
                params.append(account_type)
            if since:
                conditions.append("created >= ?")
                params.append(since)
            if before:
                conditions.append("created < ?")
                params.append(before)
            if category:
                unknown = unknown_category_error(db, category)
                if unknown:
                    return format_response(unknown)
                conditions.append(CATEGORY_MATCHES)
                params.append(category)
            if merchant:
                conditions.append("merchant_name LIKE ?")
                params.append(f"%{merchant}%")

            where = " AND ".join(conditions) if conditions else "1=1"
            return _list_response(db, where, params, limit, account_type, since or before)
        finally:
            db.close()

    return await anyio.to_thread.run_sync(_query)


@mcp.tool(structured_output=False)
@require_auth
async def monzo_search_transactions(
    query: str,
    account_type: AccountType | None = None,
    since: str | None = None,
    before: str | None = None,
    limit: Limit = 30,
) -> str:
    """Search cached transactions by merchant, counterparty (payee), description, or notes.

    Auto-syncs if the cache is stale (last sync before today).

    Case-insensitive partial match across merchant_name, counterparty_name,
    description, and notes fields. Counterparty matching finds bank transfers
    (faster payments, p2p, bacs) by payee name.

    Returns `{"account_type": ..., "transactions": [...]}`, where account_type
    echoes the filter applied and is null when unfiltered. `last_sync` says when
    the cache was last synced and how that ended. A `warning` means
    transactions may be missing, and says why: pass it on with the answer.

    Args:
        query: Search term
        account_type: "personal" or "joint" (default: all)
        since: Start date, e.g. "2026-01-01" (inclusive)
        before: End date, e.g. "2026-02-01" (exclusive)
        limit: Max results (default 30), newest first. `total_matches` counts
            every match, so a larger one means some were left out
    """
    if since is not None:
        since = parse_day(since, "since")
    if before is not None:
        before = parse_day(before, "before")

    def _query_db():
        auto_sync_if_stale()
        db = get_db()
        try:
            count = db.execute("SELECT COUNT(*) FROM monzo_transactions").fetchone()[0]
            if count == 0:
                return format_response(no_transactions_error(db))

            conditions = [
                "(merchant_name LIKE ? OR counterparty_name LIKE ? "
                "OR description LIKE ? OR notes LIKE ?)"
            ]
            params = [f"%{query}%"] * 4

            if account_type:
                conditions.append("account_type = ?")
                params.append(account_type)
            if since:
                conditions.append("created >= ?")
                params.append(since)
            if before:
                conditions.append("created < ?")
                params.append(before)

            where = " AND ".join(conditions)
            return _list_response(db, where, params, limit, account_type, since or before)
        finally:
            db.close()

    return await anyio.to_thread.run_sync(_query_db)
