"""Read-only analytics: summaries, category breakdowns, budgets, comparisons, forecast."""
from __future__ import annotations

import calendar
from collections import defaultdict
from datetime import date, timedelta

from sqlalchemy import case, func, select, tuple_

from .. import config
from ..db import Account, Budget, Category, Recurring, Transaction
from ..deps import Ctx
from ..errors import ApiError
from .common import (account_visible_clause, add_months_ym, month_bounds, parse_month, tx_filter,
                     ym_of)
from .recurrence import iter_upcoming


def _categories(ctx: Ctx) -> dict[str, Category]:
    rows = ctx.db.scalars(select(Category).where(Category.household_id == ctx.household_id,
                                                 Category.deleted_at.is_(None)))
    return {c.id: c for c in rows}


def _range(d1: date, d2: date) -> None:
    if d2 < d1:
        raise ApiError(422, "invalid_range", "'to' must not be before 'from'.")
    if (d2 - d1).days > 366 * 30:
        raise ApiError(422, "invalid_range", "Range too large.")


def totals(ctx: Ctx, d1: date, d2: date, scope="all", account_id=None) -> dict:
    q = select(Transaction.kind, func.coalesce(func.sum(Transaction.amount_cents), 0),
               func.count()).where(tx_filter(ctx, scope, account_id),
                                   Transaction.date.between(d1, d2)).group_by(Transaction.kind)
    by = {k: (int(s), int(n)) for k, s, n in ctx.db.execute(q)}
    inc, exp = by.get("income", (0, 0))[0], by.get("expense", (0, 0))[0]
    return {"income_cents": inc, "expense_cents": exp, "net_cents": inc - exp,
            "transactions": by.get("income", (0, 0))[1] + by.get("expense", (0, 0))[1]}


def category_breakdown(ctx: Ctx, d1: date, d2: date, kind: str, scope="all", account_id=None) -> list[dict]:
    """Totals per top-level category, with subcategories nested; uncategorized last."""
    if kind not in ("income", "expense"):
        raise ApiError(422, "invalid_kind", "kind must be income or expense.")
    q = select(Transaction.category_id, func.sum(Transaction.amount_cents)).where(
        tx_filter(ctx, scope, account_id), Transaction.kind == kind,
        Transaction.date.between(d1, d2)).group_by(Transaction.category_id)
    cats = _categories(ctx)
    tops: dict[str | None, dict] = {}
    for cid, total in ctx.db.execute(q):
        total = int(total)
        cat = cats.get(cid)
        top_id = (cat.parent_id or cat.id) if cat else None
        top = tops.setdefault(top_id, {"category_id": top_id, "name": cats[top_id].name if top_id else "Uncategorized",
                                       "total_cents": 0, "direct_cents": 0, "children": []})
        top["total_cents"] += total
        if cat and cat.parent_id:
            top["children"].append({"category_id": cat.id, "name": cat.name, "total_cents": total})
        else:
            top["direct_cents"] += total
    grand = sum(t["total_cents"] for t in tops.values()) or 1
    out = sorted((t for k, t in tops.items() if k is not None), key=lambda t: -t["total_cents"])
    if None in tops:
        out.append(tops[None])
    for t in out:
        t["share"] = round(t["total_cents"] / grand, 4)
        t["children"].sort(key=lambda c: -c["total_cents"])
    return out


def summary(ctx: Ctx, d1: date, d2: date, scope="all", account_id=None) -> dict:
    _range(d1, d2)
    return {"from": d1.isoformat(), "to": d2.isoformat(), **totals(ctx, d1, d2, scope, account_id),
            "expenses_by_category": category_breakdown(ctx, d1, d2, "expense", scope, account_id),
            "income_by_category": category_breakdown(ctx, d1, d2, "income", scope, account_id)}


def monthly_series(ctx: Ctx, months: int = 12, end_month: str | None = None, scope="all") -> list[dict]:
    if not 1 <= months <= 120:
        raise ApiError(422, "invalid_months", "months must be between 1 and 120.")
    end_ym = parse_month(end_month) if end_month else ym_of(config.today())
    start_ym = add_months_ym(end_ym, -(months - 1))
    d1, d2 = month_bounds(start_ym)[0], month_bounds(end_ym)[1]
    ym = func.strftime("%Y-%m", Transaction.date)
    q = select(ym, Transaction.kind, func.sum(Transaction.amount_cents)).where(
        tx_filter(ctx, scope), Transaction.date.between(d1, d2)).group_by(ym, Transaction.kind)
    data: dict[str, dict] = defaultdict(lambda: {"income_cents": 0, "expense_cents": 0})
    for m, kind, total in ctx.db.execute(q):
        data[m][f"{kind}_cents"] = int(total)
    out = []
    for i in range(months):
        m = add_months_ym(start_ym, i)
        inc, exp = data[m]["income_cents"], data[m]["expense_cents"]
        out.append({"month": m, "income_cents": inc, "expense_cents": exp, "net_cents": inc - exp})
    return out


def compare_months(ctx: Ctx, month_a: str, month_b: str, scope="all") -> dict:
    """Month A (baseline) vs month B, per top-level category and in total."""
    a1, a2 = month_bounds(month_a)
    b1, b2 = month_bounds(month_b)
    result: dict = {"month_a": month_a, "month_b": month_b}
    for kind in ("expense", "income"):
        rows: dict[str | None, dict] = {}
        for label, (d1, d2) in (("a", (a1, a2)), ("b", (b1, b2))):
            for t in category_breakdown(ctx, d1, d2, kind, scope):
                r = rows.setdefault(t["category_id"], {"category_id": t["category_id"], "name": t["name"],
                                                       "a_cents": 0, "b_cents": 0})
                r[f"{label}_cents"] = t["total_cents"]
        items = []
        for r in rows.values():
            r["delta_cents"] = r["b_cents"] - r["a_cents"]
            r["delta_pct"] = round(r["delta_cents"] / r["a_cents"] * 100, 1) if r["a_cents"] else None
            items.append(r)
        items.sort(key=lambda r: -abs(r["delta_cents"]))
        result[f"{kind}_by_category"] = items
    ta, tb = totals(ctx, a1, a2, scope), totals(ctx, b1, b2, scope)
    result["totals"] = {
        k: {"a_cents": ta[k], "b_cents": tb[k], "delta_cents": tb[k] - ta[k],
            "delta_pct": round((tb[k] - ta[k]) / ta[k] * 100, 1) if ta[k] else None}
        for k in ("income_cents", "expense_cents", "net_cents")}
    return result


def budget_status(ctx: Ctx, month: str, scope: str = "shared") -> dict:
    """Budget vs actual spending. Default scope is 'shared': household budgets track shared
    accounts, so one member's private spending never leaks into (or distorts) them."""
    d1, d2 = month_bounds(month)
    cats = _categories(ctx)
    budgets = list(ctx.db.scalars(select(Budget).where(
        Budget.household_id == ctx.household_id, Budget.month == month, Budget.deleted_at.is_(None))))
    spent_q = select(Transaction.category_id, func.sum(Transaction.amount_cents)).where(
        tx_filter(ctx, scope), Transaction.kind == "expense",
        Transaction.date.between(d1, d2)).group_by(Transaction.category_id)
    spent_by_cat = {cid: int(t) for cid, t in ctx.db.execute(spent_q)}
    rows, total_budget, total_spent = [], 0, 0
    today = config.today()
    for b in budgets:
        cat = cats.get(b.category_id)
        if cat is None:
            continue
        covered = {cat.id} | {c.id for c in cats.values() if c.parent_id == cat.id}
        spent = sum(v for k, v in spent_by_cat.items() if k in covered)
        remaining = b.amount_cents - spent
        pct = round(spent / b.amount_cents * 100, 1) if b.amount_cents else None
        status = "over" if spent > b.amount_cents else ("warning" if pct is not None and pct >= 80 else "ok")
        rows.append({"budget_id": b.id, "category_id": cat.id, "category": cat.name,
                     "parent_id": cat.parent_id, "budget_cents": b.amount_cents, "spent_cents": spent,
                     "remaining_cents": remaining, "used_pct": pct, "status": status})
        total_budget += b.amount_cents
        total_spent += spent
    rows.sort(key=lambda r: -(r["used_pct"] or 0))
    out = {"month": month, "scope": scope, "items": rows, "total_budget_cents": total_budget,
           "total_spent_cents": total_spent, "total_remaining_cents": total_budget - total_spent}
    if d1 <= today <= d2:
        out["days_left"] = (d2 - today).days
    return out


def account_balances(ctx: Ctx, as_of: date | None = None, scope="all") -> list[dict]:
    as_of = as_of or config.today()
    signed = case((Transaction.kind == "income", Transaction.amount_cents), else_=-Transaction.amount_cents)
    mv = dict(ctx.db.execute(
        select(Transaction.account_id, func.coalesce(func.sum(signed), 0)).where(
            tx_filter(ctx, scope), Transaction.date <= as_of).group_by(Transaction.account_id)).all())
    accts = ctx.db.scalars(select(Account).where(
        Account.household_id == ctx.household_id, Account.deleted_at.is_(None),
        account_visible_clause(ctx, scope)).order_by(Account.name))
    return [{"account_id": a.id, "name": a.name, "type": a.type, "private": a.private,
             "archived": a.archived,
             "balance_cents": a.opening_balance_cents + int(mv.get(a.id, 0))} for a in accts]


def forecast(ctx: Ctx, months: int = 6, scope: str = "all", history_months: int = 3) -> dict:
    """Project balances month by month.

    Per month: known items (future-dated transactions + exact projected recurring occurrences)
    plus an estimate of day-to-day activity = average of the last `history_months` complete
    months of non-recurring transactions. The result is a projection, not a promise; the
    assumptions used are returned alongside the numbers.
    """
    if not 1 <= months <= 36:
        raise ApiError(422, "invalid_months", "months must be between 1 and 36.")
    today = config.today()
    cur_ym = ym_of(today)
    end_ym = add_months_ym(cur_ym, months - 1)
    horizon = month_bounds(end_ym)[1]

    balance = sum(a["balance_cents"] for a in account_balances(ctx, today, scope) if not a["archived"])

    # Active rules, loaded once: they are projected exactly below AND used to keep manually-entered
    # look-alikes (e.g. rent typed in by hand before the rule existed) out of the estimate.
    rules = list(ctx.db.scalars(select(Recurring).where(
        Recurring.household_id == ctx.household_id, Recurring.deleted_at.is_(None),
        Recurring.active.is_(True), Recurring.account_id.in_(
            select(Account.id).where(Account.household_id == ctx.household_id,
                                     Account.deleted_at.is_(None), Account.archived.is_(False),
                                     account_visible_clause(ctx, scope))))))
    sigs = {(r.account_id, r.kind, r.amount_cents, r.category_id or "") for r in rules}

    def not_a_rule_lookalike():
        if not sigs:
            return Transaction.id.is_not(None)
        return tuple_(Transaction.account_id, Transaction.kind, Transaction.amount_cents,
                      func.coalesce(Transaction.category_id, "")).not_in(sigs)

    # Variable (non-recurring) baseline from complete months before the current one.
    h_start = month_bounds(add_months_ym(cur_ym, -history_months))[0]
    h_end = month_bounds(add_months_ym(cur_ym, -1))[1]
    q = select(Transaction.kind, func.sum(Transaction.amount_cents)).where(
        tx_filter(ctx, scope), Transaction.recurring_id.is_(None), not_a_rule_lookalike(),
        Transaction.date.between(h_start, h_end)).group_by(Transaction.kind)
    hist = {k: int(v) for k, v in ctx.db.execute(q)}
    first_tx = ctx.db.scalar(select(func.min(Transaction.date)).where(tx_filter(ctx, scope)))
    months_of_data = 0
    if first_tx:
        months_of_data = max(0, min(history_months, (today.year * 12 + today.month) -
                                    (first_tx.year * 12 + first_tx.month)))
    avg = {k: (hist.get(k, 0) // months_of_data if months_of_data else 0) for k in ("income", "expense")}

    # Variable activity already posted this month (so we don't double count it).
    c1, _ = month_bounds(cur_ym)
    posted = {k: int(v) for k, v in ctx.db.execute(
        select(Transaction.kind, func.sum(Transaction.amount_cents)).where(
            tx_filter(ctx, scope), Transaction.recurring_id.is_(None), not_a_rule_lookalike(),
            Transaction.date.between(c1, today)).group_by(Transaction.kind))}

    # Known future-dated one-off transactions.
    future = defaultdict(lambda: {"income": 0, "expense": 0})
    for ym_s, kind, total in ctx.db.execute(
            select(func.strftime("%Y-%m", Transaction.date), Transaction.kind,
                   func.sum(Transaction.amount_cents)).where(
                tx_filter(ctx, scope), Transaction.date > today, Transaction.date <= horizon,
                Transaction.recurring_id.is_(None)).group_by(func.strftime("%Y-%m", Transaction.date),
                                                              Transaction.kind)):
        future[ym_s][kind] += int(total)

    # Exact projected occurrences of active recurring rules (not yet generated).
    rec = defaultdict(lambda: {"income": 0, "expense": 0})
    for rule in rules:
        for d in iter_upcoming(rule, horizon):
            rec[ym_of(d)][rule.kind] += rule.amount_cents

    out, running = [], balance
    for i in range(months):
        ym_s = add_months_ym(cur_ym, i)
        v_inc, v_exp = avg["income"], avg["expense"]
        if i == 0:  # current month: only the part not already posted
            v_inc, v_exp = max(v_inc - posted.get("income", 0), 0), max(v_exp - posted.get("expense", 0), 0)
        income = rec[ym_s]["income"] + future[ym_s]["income"] + v_inc
        expense = rec[ym_s]["expense"] + future[ym_s]["expense"] + v_exp
        running += income - expense
        out.append({"month": ym_s, "recurring_income_cents": rec[ym_s]["income"],
                    "recurring_expense_cents": rec[ym_s]["expense"],
                    "scheduled_income_cents": future[ym_s]["income"],
                    "scheduled_expense_cents": future[ym_s]["expense"],
                    "estimated_income_cents": v_inc, "estimated_expense_cents": v_exp,
                    "income_cents": income, "expense_cents": expense, "net_cents": income - expense,
                    "end_balance_cents": running, "negative": running < 0})
    return {"as_of": today.isoformat(), "starting_balance_cents": balance, "months": out,
            "assumptions": {"history_months_used": months_of_data,
                            "avg_monthly_variable_income_cents": avg["income"],
                            "avg_monthly_variable_expense_cents": avg["expense"],
                            "note": "Recurring rules are projected exactly; everything else uses the "
                                    "average of recent non-recurring activity. Manual entries that "
                                    "match a rule's account, amount and category are treated as that "
                                    "rule and not counted twice."}}
