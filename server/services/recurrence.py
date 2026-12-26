"""Recurrence maths and the scheduled-processing job.

Occurrence N is computed from the start date (never by repeatedly adding to the previous one),
so a monthly rule starting on Jan 31 yields Jan 31, Feb 28, Mar 31 rather than drifting to the 28th.

Processing is idempotent: a unique index on (recurring_id, occurrence_date) means running the job
twice, concurrently, or after a crash can never create a duplicate transaction.
"""
from __future__ import annotations

import calendar
import logging
from datetime import date, timedelta
from typing import Iterator

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ..db import Account, Category, ReadSession, Recurring, Transaction, WriteSession

log = logging.getLogger("fm.recurrence")


def add_months(d: date, months: int, anchor_day: int) -> date:
    idx = d.year * 12 + (d.month - 1) + months
    y, m = idx // 12, idx % 12 + 1
    return date(y, m, min(anchor_day, calendar.monthrange(y, m)[1]))


def occurrence_date(start: date, frequency: str, interval: int, n: int) -> date:
    if frequency == "daily":
        return start + timedelta(days=interval * n)
    if frequency == "weekly":
        return start + timedelta(weeks=interval * n)
    if frequency == "monthly":
        return add_months(start, interval * n, start.day)
    if frequency == "yearly":
        return add_months(start, 12 * interval * n, start.day)
    raise ValueError(f"unknown frequency {frequency!r}")


def first_index_on_or_after(start: date, frequency: str, interval: int, target: date) -> int:
    n = 0
    while occurrence_date(start, frequency, interval, n) < target and n < 100_000:
        n += 1
    return n


def iter_upcoming(rule: Recurring, until: date) -> Iterator[date]:
    """Occurrence dates not yet generated (from rule.next_due) up to and including `until`."""
    n = rule.occurrences
    while True:
        d = occurrence_date(rule.start_date, rule.frequency, rule.interval, n)
        if d > until or (rule.end_date and d > rule.end_date):
            return
        yield d
        n += 1


def _process_rule(s, rule_id: str, today: date, max_per_rule: int) -> int:
    rule = s.get(Recurring, rule_id)
    if rule is None or rule.deleted_at or not rule.active or rule.next_due > today:
        return 0  # changed since we listed it
    acct = s.get(Account, rule.account_id)
    if acct is None or acct.deleted_at or acct.archived:
        log.warning("recurring rule deactivated: account gone/archived",
                    extra={"rule_id": rule.id})
        rule.active = False
        return 0
    category_id = rule.category_id
    if category_id:
        cat = s.get(Category, category_id)
        if cat is None or cat.deleted_at:
            category_id = None

    created = 0
    while created < max_per_rule:
        d = occurrence_date(rule.start_date, rule.frequency, rule.interval, rule.occurrences)
        if d > today or (rule.end_date and d > rule.end_date):
            break
        s.add(Transaction(household_id=rule.household_id, account_id=rule.account_id,
                          category_id=category_id, kind=rule.kind, amount_cents=rule.amount_cents,
                          date=d, description=rule.description, recurring_id=rule.id,
                          occurrence_date=d, created_by=rule.created_by))
        rule.occurrences += 1
        created += 1
    rule.next_due = occurrence_date(rule.start_date, rule.frequency, rule.interval, rule.occurrences)
    if rule.end_date and rule.next_due > rule.end_date:
        rule.active = False
    return created


def process_due(today: date, household_id: str | None = None, max_per_rule: int = 500) -> dict:
    """Generate every transaction that is due. Each rule commits on its own, so one bad rule
    never blocks the others, and a crash mid-run is simply resumed by the next run."""
    with ReadSession() as s:
        q = select(Recurring.id).where(Recurring.active.is_(True), Recurring.deleted_at.is_(None),
                                       Recurring.next_due <= today)
        if household_id:
            q = q.where(Recurring.household_id == household_id)
        ids = list(s.scalars(q))
    created, failed = 0, []
    for rid in ids:
        try:
            with WriteSession() as s:
                created += _process_rule(s, rid, today, max_per_rule)
                s.commit()
        except IntegrityError:
            log.warning("duplicate occurrence skipped", extra={"rule_id": rid})
            failed.append(rid)
        except Exception:
            log.exception("recurring rule failed", extra={"rule_id": rid})
            failed.append(rid)
    return {"rules_due": len(ids), "created": created, "failed": failed, "as_of": today.isoformat()}
