"""CSV export and import.

Export neutralises spreadsheet formula injection (cells starting with = + - @ get a leading
apostrophe); import strips that apostrophe again so round-trips are lossless.

Import is row-tolerant: a bad row is reported (with its line number) and skipped, it never aborts
the batch. Re-importing the same file is safe: rows already present are counted and skipped, but
legitimate repeats (two identical coffees on one day) still import when the file has more of
them than the database.
"""
from __future__ import annotations

import csv
import io
from collections import Counter
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Iterator

from sqlalchemy import select

from .. import config
from ..db import Account, Category, Transaction
from ..deps import Ctx
from ..errors import ApiError
from .common import cents_to_str, tx_filter, visible_account_ids

COLUMNS = ["date", "type", "amount", "account", "category", "subcategory", "description"]
ALIASES = {
    "date": "date", "data": "date",
    "type": "type", "tipo": "type",
    "amount": "amount", "valor": "amount",
    "account": "account", "conta": "account",
    "category": "category", "categoria": "category",
    "subcategory": "subcategory", "subcategoria": "subcategory",
    "description": "description", "descricao": "description", "descrição": "description",
    "memo": "description",
}
KIND_WORDS = {"income": "income", "receita": "income", "entrada": "income", "credit": "income", "+": "income",
              "expense": "expense", "despesa": "expense", "saida": "expense", "saída": "expense",
              "debit": "expense", "-": "expense"}
_DANGEROUS = ("=", "+", "-", "@", "\t", "\r")


def _safe_out(value: str) -> str:
    return "'" + value if value.startswith(_DANGEROUS) else value


def _safe_in(value: str) -> str:
    if len(value) > 1 and value[0] == "'" and value[1] in _DANGEROUS:
        return value[1:]
    return value


def export_rows(ctx: Ctx, d1: date | None = None, d2: date | None = None, scope="all",
                account_id: str | None = None) -> Iterator[str]:
    """Yield CSV text chunks (UTF-8 with BOM so Excel on Windows opens accents correctly)."""
    cats = {c.id: c for c in ctx.db.scalars(select(Category).where(Category.household_id == ctx.household_id))}
    accts = {a.id: a.name for a in ctx.db.scalars(select(Account).where(Account.household_id == ctx.household_id))}
    q = select(Transaction).where(tx_filter(ctx, scope, account_id)).order_by(Transaction.date, Transaction.created_at)
    if d1:
        q = q.where(Transaction.date >= d1)
    if d2:
        q = q.where(Transaction.date <= d2)
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(COLUMNS)
    yield "﻿" + buf.getvalue()
    for tx in ctx.db.scalars(q.execution_options(yield_per=1000)):
        cat = cats.get(tx.category_id)
        top, sub = ("", "")
        if cat:
            top, sub = (cats[cat.parent_id].name, cat.name) if cat.parent_id and cat.parent_id in cats else (cat.name, "")
        buf = io.StringIO()
        csv.writer(buf, lineterminator="\r\n").writerow([
            tx.date.isoformat(), tx.kind, cents_to_str(tx.amount_cents), _safe_out(accts.get(tx.account_id, "")),
            _safe_out(top), _safe_out(sub), _safe_out(tx.description)])
        yield buf.getvalue()


def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    raise ApiError(422, "invalid_encoding", "File must be UTF-8 or Windows-1252 text.")


def _parse_amount(raw: str, decimal: str) -> Decimal:
    s = raw.strip().replace(" ", "").replace(" ", "")
    for sym in ("R$", "$", "€", "£", "US"):
        s = s.replace(sym, "")
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()")
    s = s.replace(".", "").replace(",", ".") if decimal == "," else s.replace(",", "")
    try:
        v = Decimal(s)
    except InvalidOperation:
        raise ValueError(f"invalid amount '{raw}'")
    if not v.is_finite() or v != v.quantize(Decimal("0.01")):
        raise ValueError(f"amount '{raw}' must have at most 2 decimal places")
    return -v if neg else v


def import_csv(ctx: Ctx, data: bytes, *, date_format: str = "%Y-%m-%d", decimal: str = ".",
               default_account_id: str | None = None, create_categories: bool = True,
               dry_run: bool = False) -> dict:
    ctx.require("member")
    if decimal not in (".", ","):
        raise ApiError(422, "invalid_option", "decimal must be '.' or ','.")
    if len(data) > config.MAX_UPLOAD_BYTES:
        raise ApiError(413, "file_too_large", f"File exceeds {config.MAX_UPLOAD_BYTES} bytes.")
    text = _decode(data)
    first = text.split("\n", 1)[0]
    delim = max((",", ";", "\t"), key=first.count)
    reader = csv.reader(io.StringIO(text), delimiter=delim)
    try:
        header = [ALIASES.get(h.strip().lower()) for h in next(reader)]
    except StopIteration:
        raise ApiError(422, "empty_file", "The file is empty.")
    if "date" not in header or "amount" not in header:
        raise ApiError(422, "missing_columns", "The file needs at least 'date' and 'amount' columns.")

    db = ctx.db
    accts = list(db.scalars(select(Account).where(
        Account.household_id == ctx.household_id, Account.deleted_at.is_(None),
        Account.archived.is_(False), Account.id.in_(visible_account_ids(ctx)))))
    by_name: dict[str, Account] = {}
    for a in sorted(accts, key=lambda a: a.owner_user_id is None):  # own private account wins over shared
        by_name[a.name.lower()] = a
    default_acct = None
    if default_account_id:
        default_acct = next((a for a in accts if a.id == default_account_id), None)
        if default_acct is None:
            raise ApiError(422, "account_not_found", "default_account_id not found.")

    errors: list[dict] = []
    parsed: list[tuple] = []
    for line_no, row in enumerate(reader, start=2):
        if not any(c.strip() for c in row):
            continue
        if len(parsed) + len(errors) >= config.MAX_IMPORT_ROWS:
            raise ApiError(413, "too_many_rows", f"At most {config.MAX_IMPORT_ROWS} rows per import.")
        rec = {h: _safe_in(row[i].strip()) for i, h in enumerate(header) if h and i < len(row)}
        try:
            try:
                d = datetime.strptime(rec["date"], date_format).date()
            except (ValueError, KeyError):
                raise ValueError(f"invalid date '{rec.get('date', '')}' (expected {date_format})")
            amt = _parse_amount(rec.get("amount", ""), decimal)
            kind = KIND_WORDS.get(rec.get("type", "").lower())
            if rec.get("type") and kind is None:
                raise ValueError(f"unknown type '{rec['type']}'")
            if kind is None:
                kind = "expense" if amt < 0 else "income"
            cents = int(abs(amt) * 100)
            if cents < 1:
                raise ValueError("amount must not be zero")
            if cents > 10**12:
                raise ValueError("amount too large")
            acct_name = rec.get("account", "")
            acct = by_name.get(acct_name.lower()) if acct_name else default_acct
            if acct is None:
                raise ValueError(f"unknown account '{acct_name}'" if acct_name else "no account given and no default account")
            parsed.append((line_no, d, kind, cents, acct, rec.get("category", ""), rec.get("subcategory", ""),
                           rec.get("description", "")[:200]))
        except ValueError as e:
            errors.append({"line": line_no, "message": str(e)})

    imported = dups = cats_created = 0
    sp = db.begin_nested()
    try:
        cats = {(c.parent_id, c.name.lower(), c.kind): c for c in db.scalars(select(Category).where(
            Category.household_id == ctx.household_id, Category.deleted_at.is_(None)))}

        def resolve(kind, top, sub, line_no):
            nonlocal cats_created
            if not top:
                return None
            parent_id = None
            node = None
            for name in (top, sub):
                if not name:
                    break
                node = cats.get((parent_id, name.lower(), kind))
                if node is None:
                    if not create_categories:
                        raise ValueError(f"unknown category '{name}'")
                    if ctx.role not in ("admin", "owner"):
                        raise ValueError(f"unknown category '{name}' (only admins can create categories)")
                    node = Category(household_id=ctx.household_id, name=name, kind=kind, parent_id=parent_id)
                    db.add(node)
                    db.flush()
                    cats[(parent_id, name.lower(), kind)] = node
                    cats_created += 1
                parent_id = node.id
            return node.id if node else None

        existing = Counter()
        if parsed:
            lo, hi = min(p[1] for p in parsed), max(p[1] for p in parsed)
            ids = {p[4].id for p in parsed}
            for tx in db.scalars(select(Transaction).where(
                    Transaction.household_id == ctx.household_id, Transaction.deleted_at.is_(None),
                    Transaction.account_id.in_(ids), Transaction.date.between(lo, hi))):
                existing[(tx.account_id, tx.date, tx.kind, tx.amount_cents, tx.description.lower())] += 1
        for line_no, d, kind, cents, acct, top, sub, desc in parsed:
            fp = (acct.id, d, kind, cents, desc.lower())
            if existing[fp] > 0:
                existing[fp] -= 1
                dups += 1
                continue
            try:
                cat_id = resolve(kind, top, sub, line_no)
            except ValueError as e:
                errors.append({"line": line_no, "message": str(e)})
                continue
            db.add(Transaction(household_id=ctx.household_id, account_id=acct.id, category_id=cat_id,
                               kind=kind, amount_cents=cents, date=d, description=desc,
                               created_by=ctx.user.id))
            imported += 1
        db.flush()
        if dry_run:
            sp.rollback()
        else:
            sp.commit()
    except Exception:
        sp.rollback()
        raise
    errors.sort(key=lambda e: e["line"])
    return {"dry_run": dry_run, "rows_read": len(parsed) + len(errors), "imported": imported,
            "duplicates_skipped": dups, "categories_created": cats_created,
            "error_count": len(errors), "errors": errors[:100]}
