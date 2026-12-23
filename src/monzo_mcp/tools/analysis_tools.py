"""Spending analysis tools."""

from datetime import datetime, timedelta, timezone

import anyio

from ..db import get_db
from ..helpers import AccountType, format_response, parse_month, pence_to_pounds, require_auth
from ..mcp_instance import mcp
from .transaction_tools import (
    CATEGORY,
    CATEGORY_MATCHES,
    auto_sync_if_stale,
    cache_status,
    no_transactions_error,
    unknown_category_error,
)

# Monzo describes a move to or from a pot by the pot's id. GLOB, because in
# LIKE the `_` matches any character. COALESCE, because one NULL would make the
# negation below NULL and drop the row from spending.
_POT_MOVE = (
    "(COALESCE(description, '') GLOB 'pot_*' AND COALESCE(merchant_name, '') = '' "
    "AND COALESCE(counterparty_name, '') = '')"
)
_SPENT = f"amount < 0 AND NOT {_POT_MOVE}"


@mcp.tool(structured_output=False)
@require_auth
async def monzo_spending(
    month: str | None = None,
    category: str | None = None,
    account_type: AccountType | None = None,
    detail: bool = False,
) -> str:
    """Analyse spending from cached Monzo transactions.

    Auto-syncs if the cache is stale (last sync before today).

    Spending is money out, less moves to and from pots. Those are in
    `pot_transfers`: `in` is money put into pots, `out` is money taken back out.
    `refunds` is money received from merchants. It is counted in the month it
    arrives and is not taken off any total. Both follow the same filters as the
    spending.

    With no `month`, `vs_previous` compares this month so far with the same days
    of the month before, up to and including `previous_through`. Months and days
    are in UTC.

    Every result carries `account_type`, echoing the filter applied and null
    when unfiltered, so a zero total says which account it measured. `last_sync`
    says when the cache was last synced and how that ended. A `warning` means
    transactions may be missing, and says why: pass it on with the answer.

    Args:
        month: Month in YYYY-MM format (default: current month)
        category: Filter by category, any case, e.g. "groceries", "eating_out",
            "transport", or "(uncategorised)"
        account_type: "personal" or "joint" (default: all)
        detail: If true, return individual transactions instead of category summary
    """
    if month is not None:
        month = parse_month(month)

    def _analyse():
        auto_sync_if_stale()
        db = get_db()
        try:
            count = db.execute("SELECT COUNT(*) FROM monzo_transactions").fetchone()[0]
            if count == 0:
                return format_response(no_transactions_error(db))

            today = datetime.now(timezone.utc).date()
            target_month = month or today.strftime("%Y-%m")

            conditions = ["created LIKE ?"]
            filters = []
            if category:
                unknown = unknown_category_error(db, category)
                if unknown:
                    return format_response(unknown)
                conditions.append(CATEGORY_MATCHES)
                filters.append(category)
            if account_type:
                conditions.append("account_type = ?")
                filters.append(account_type)
            # The month is the first parameter, so another month can take its place.
            where = " AND ".join(conditions)
            params = [f"{target_month}%", *filters]

            pot_in, pot_out, refund_count, refund_total = db.execute(
                f"""SELECT COALESCE(SUM(CASE WHEN amount < 0 AND {_POT_MOVE} THEN -amount END), 0),
                           COALESCE(SUM(CASE WHEN amount > 0 AND {_POT_MOVE} THEN amount END), 0),
                           COUNT(CASE WHEN amount > 0 AND merchant_name != '' THEN 1 END),
                           COALESCE(SUM(CASE WHEN amount > 0 AND merchant_name != ''
                                             THEN amount END), 0)
                    FROM monzo_transactions WHERE {where}""",
                params,
            ).fetchone()
            common = {
                "pot_transfers": {"in": pence_to_pounds(pot_in), "out": pence_to_pounds(pot_out)},
                "refunds": {"count": refund_count, "total": pence_to_pounds(refund_total)},
            }
            period_start = f"{target_month}-01"

            if detail:
                rows = db.execute(
                    f"""SELECT created, amount, description, merchant_name, category, account_type
                        FROM monzo_transactions WHERE {where} AND {_SPENT}
                        ORDER BY created ASC, amount ASC""",
                    params,
                ).fetchall()
                return format_response(
                    {
                        "month": target_month,
                        "account_type": account_type,
                        "transactions": [
                            {
                                "date": r["created"][:10],
                                "amount": pence_to_pounds(r["amount"]),
                                "description": r["description"],
                                "merchant": r["merchant_name"],
                                "category": r["category"],
                                "account_type": r["account_type"],
                            }
                            for r in rows
                        ],
                        "count": len(rows),
                        "total": pence_to_pounds(sum(r["amount"] for r in rows)),
                        **common,
                        **cache_status(db, account_type, period_start),
                    }
                )

            rows = db.execute(
                f"""SELECT {CATEGORY} AS label, COUNT(*) as cnt, SUM(amount) as total
                    FROM monzo_transactions WHERE {where} AND {_SPENT}
                    GROUP BY label ORDER BY total ASC""",
                params,
            ).fetchall()
            grand_total = abs(pence_to_pounds(sum(r["total"] for r in rows)))

            merchants = db.execute(
                f"""SELECT merchant_name, COUNT(*) as cnt, SUM(amount) as total
                    FROM monzo_transactions
                    WHERE {where} AND {_SPENT} AND merchant_name IS NOT NULL
                    GROUP BY merchant_name ORDER BY total ASC LIMIT 15""",
                params,
            ).fetchall()

            result = {
                "month": target_month,
                "account_type": account_type,
                "categories": [
                    {
                        "category": r["label"],
                        "count": r["cnt"],
                        "total": abs(pence_to_pounds(r["total"])),
                    }
                    for r in rows
                ],
                "grand_total": grand_total,
                "top_merchants": [
                    {
                        "merchant": m["merchant_name"],
                        "count": m["cnt"],
                        "total": abs(pence_to_pounds(m["total"])),
                    }
                    for m in merchants
                ],
                **common,
            }

            if not month:
                prev_end = today.replace(day=1) - timedelta(days=1)
                prev_month = prev_end.strftime("%Y-%m")
                through = prev_end.replace(day=min(today.day, prev_end.day)).isoformat()
                # The same category and account filters as the month above it.
                # Comparing a filtered month against an unfiltered one reports
                # the difference between two different questions as a change.
                prev_total = db.execute(
                    f"SELECT SUM(amount) FROM monzo_transactions WHERE {where} AND {_SPENT} "
                    "AND SUBSTR(created, 1, 10) <= ?",
                    [f"{prev_month}%", *filters, through],
                ).fetchone()[0]

                if prev_total:
                    period_start = f"{prev_month}-01"
                    prev = abs(pence_to_pounds(prev_total))
                    diff = grand_total - prev
                    result["vs_previous"] = {
                        "previous_month": prev_month,
                        "previous_through": through,
                        "previous_total": prev,
                        "change": round(diff, 2),
                        "change_pct": round(diff / prev * 100, 1),
                    }

            return format_response({**result, **cache_status(db, account_type, period_start)})
        finally:
            db.close()

    return await anyio.to_thread.run_sync(_analyse)
