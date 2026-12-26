"""Shared helpers: visibility rules, serialization, month math."""
from __future__ import annotations

import calendar
import re
from datetime import date, datetime

from sqlalchemy import and_, or_, select

from ..db import Account, Transaction
from ..deps import Ctx
from ..errors import ApiError

SCOPES = ("all", "shared", "mine")
_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def account_visible_clause(ctx: Ctx, scope: str = "all"):
    """SQL clause: accounts this user may see. Private accounts belong to exactly one user."""
    if scope == "shared":
        return Account.owner_user_id.is_(None)
    if scope == "mine":
        return Account.owner_user_id == ctx.user.id
    if scope == "all":
        return or_(Account.owner_user_id.is_(None), Account.owner_user_id == ctx.user.id)
    raise ApiError(422, "invalid_scope", f"scope must be one of {', '.join(SCOPES)}.")


def visible_account_ids(ctx: Ctx, scope: str = "all", include_deleted: bool = False,
                        include_archived: bool = True):
    q = select(Account.id).where(Account.household_id == ctx.household_id,
                                 account_visible_clause(ctx, scope))
    if not include_deleted:
        q = q.where(Account.deleted_at.is_(None))
    if not include_archived:
        q = q.where(Account.archived.is_(False))
    return q


def tx_filter(ctx: Ctx, scope: str = "all", account_id: str | None = None):
    """Clauses selecting live transactions visible to the user."""
    clauses = [Transaction.household_id == ctx.household_id,
               Transaction.deleted_at.is_(None),
               Transaction.account_id.in_(visible_account_ids(ctx, scope))]
    if account_id:
        clauses.append(Transaction.account_id == account_id)
    return and_(*clauses)


def parse_month(value: str) -> str:
    if not _MONTH_RE.match(value or ""):
        raise ApiError(422, "invalid_month", "Month must look like YYYY-MM.")
    return value


def month_bounds(ym: str) -> tuple[date, date]:
    parse_month(ym)
    y, m = int(ym[:4]), int(ym[5:])
    return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])


def add_months_ym(ym: str, delta: int) -> str:
    y, m = int(ym[:4]), int(ym[5:])
    idx = y * 12 + (m - 1) + delta
    return f"{idx // 12:04d}-{idx % 12 + 1:02d}"


def ym_of(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def iso_dt(dt: datetime | None) -> str | None:
    return dt.isoformat(timespec="seconds") + "Z" if dt else None


def row_to_dict(obj) -> dict:
    """Serialize a syncable row. Tombstones carry only identity and version."""
    out = {"id": obj.id, "version": obj.version, "seq": obj.seq,
           "deleted": obj.deleted_at is not None, "updated_at": iso_dt(obj.updated_at)}
    if obj.deleted_at is not None:
        return out
    for col in obj.__table__.columns:
        if col.name in out or col.name in ("household_id", "created_at", "deleted_at"):
            continue
        v = getattr(obj, col.name)
        out[col.name] = v.isoformat() if isinstance(v, date) else v
    if hasattr(obj, "private"):
        out["private"] = obj.private
    return out


def cents_to_str(c: int) -> str:
    sign = "-" if c < 0 else ""
    c = abs(c)
    return f"{sign}{c // 100}.{c % 100:02d}"
