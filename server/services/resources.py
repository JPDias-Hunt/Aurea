"""Resource definitions and the single write path (upsert / delete).

REST routes and sync push both go through `upsert` and `delete`, so validation, authorization
and conflict rules cannot drift between them. Only fields in each pydantic schema are ever
assigned to a row (an allow-list), so clients cannot set seq/version/household_id/etc.
"""
from __future__ import annotations

import uuid
from datetime import date
from typing import Literal

from pydantic import BaseModel, Field, StrictBool, StrictInt, ValidationError, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ..db import (ACCOUNT_TYPES, MAX_CENTS, Account, Budget, Category, Recurring, Transaction, new_id,
                  utcnow)
from ..deps import Ctx
from ..errors import ApiError, VersionConflict
from .common import parse_month, row_to_dict, visible_account_ids
from .recurrence import first_index_on_or_after, occurrence_date

Name = Field(min_length=1, max_length=80)
Cents = Field(ge=1, le=MAX_CENTS)
DATE_MIN, DATE_MAX = date(1970, 1, 1), date(2200, 12, 31)


def _check_date(v: date | None) -> date | None:
    if v is not None and not (DATE_MIN <= v <= DATE_MAX):
        raise ValueError("date out of supported range")
    return v


# ----------------------------------------------------------------------------- schemas
class AccountIn(BaseModel):
    name: str = Name
    type: Literal["checking", "savings", "cash", "credit_card", "investment", "other"] = "checking"
    opening_balance_cents: StrictInt = Field(default=0, ge=-MAX_CENTS, le=MAX_CENTS)
    private: StrictBool = False
    archived: StrictBool = False

    @field_validator("name")
    @classmethod
    def _strip(cls, v):
        v = v.strip()
        if not v:
            raise ValueError("name must not be blank")
        return v


class CategoryIn(BaseModel):
    name: str = Name
    kind: Literal["income", "expense"]
    parent_id: str | None = None

    @field_validator("name")
    @classmethod
    def _strip(cls, v):
        v = v.strip()
        if not v:
            raise ValueError("name must not be blank")
        return v


class TransactionIn(BaseModel):
    account_id: str
    category_id: str | None = None
    kind: Literal["income", "expense"]
    amount_cents: StrictInt = Cents
    date: date
    description: str = Field(default="", max_length=200)

    _d = field_validator("date")(lambda cls, v: _check_date(v))


class BudgetIn(BaseModel):
    category_id: str
    month: str
    amount_cents: StrictInt = Field(ge=0, le=MAX_CENTS)

    @field_validator("month")
    @classmethod
    def _month(cls, v):
        try:
            return parse_month(v)
        except ApiError as e:
            raise ValueError(e.message)


class RecurringIn(BaseModel):
    account_id: str
    category_id: str | None = None
    kind: Literal["income", "expense"]
    amount_cents: StrictInt = Cents
    description: str = Field(default="", max_length=200)
    frequency: Literal["daily", "weekly", "monthly", "yearly"]
    interval: StrictInt = Field(default=1, ge=1, le=366)
    start_date: date
    end_date: date | None = None
    active: StrictBool = True

    _d = field_validator("start_date", "end_date")(lambda cls, v: _check_date(v))


# ----------------------------------------------------------------------------- helpers
def _not_found(what: str = "Record") -> ApiError:
    return ApiError(404, "not_found", f"{what} not found.")


def live_account(ctx: Ctx, account_id: str, *, for_new_activity: bool) -> Account:
    """An account in this household that the user can see (and, for new activity, not archived)."""
    acct = ctx.db.scalar(select(Account).where(
        Account.id == account_id, Account.household_id == ctx.household_id,
        Account.deleted_at.is_(None), Account.id.in_(visible_account_ids(ctx))))
    if acct is None:
        raise ApiError(422, "account_not_found", "Account not found.")
    if for_new_activity and acct.archived:
        raise ApiError(422, "account_archived", "Account is archived.")
    return acct


def live_category(ctx: Ctx, category_id: str) -> Category:
    cat = ctx.db.scalar(select(Category).where(
        Category.id == category_id, Category.household_id == ctx.household_id,
        Category.deleted_at.is_(None)))
    if cat is None:
        raise ApiError(422, "category_not_found", "Category not found.")
    return cat


def _check_category_kind(ctx: Ctx, category_id: str | None, kind: str) -> None:
    if category_id:
        cat = live_category(ctx, category_id)
        if cat.kind != kind:
            raise ApiError(422, "category_kind_mismatch",
                           f"Category '{cat.name}' is an {cat.kind} category.")


# ----------------------------------------------------------------------------- resources
class Resource:
    name: str
    model: type
    schema: type[BaseModel]
    order_by: tuple = ()

    def visible(self, ctx: Ctx, obj) -> bool:
        return True

    def authorize_delete(self, ctx: Ctx, obj) -> None:
        raise NotImplementedError

    def prepare(self, ctx: Ctx, data, existing) -> dict:
        raise NotImplementedError

    def on_delete(self, ctx: Ctx, obj) -> None:
        pass

    def to_input(self, obj) -> dict:
        return {f: getattr(obj, f) for f in self.schema.model_fields}

    def list_query(self, ctx: Ctx):
        return select(self.model).where(self.model.household_id == ctx.household_id,
                                        self.model.deleted_at.is_(None))


class AccountRes(Resource):
    name, model, schema = "accounts", Account, AccountIn

    def visible(self, ctx, obj):
        return obj.owner_user_id in (None, ctx.user.id)

    def list_query(self, ctx):
        return super().list_query(ctx).where(
            Account.id.in_(visible_account_ids(ctx))).order_by(Account.name)

    def _authorize(self, ctx, obj):
        if obj.owner_user_id is None:
            ctx.require("admin")
        elif obj.owner_user_id != ctx.user.id:
            raise _not_found("Account")

    def authorize_delete(self, ctx, obj):
        self._authorize(ctx, obj)

    def prepare(self, ctx, d: AccountIn, existing):
        if existing is None:
            ctx.require("member" if d.private else "admin")
            owner = ctx.user.id if d.private else None
        else:
            self._authorize(ctx, existing)
            if d.private != existing.private:
                raise ApiError(422, "immutable_field", "An account cannot change between private and shared.")
            owner = existing.owner_user_id
        return dict(name=d.name, type=d.type, opening_balance_cents=d.opening_balance_cents,
                    archived=d.archived, owner_user_id=owner)

    def on_delete(self, ctx, acct):
        for model in (Transaction, Recurring):
            for row in ctx.db.scalars(select(model).where(
                    model.account_id == acct.id, model.deleted_at.is_(None))):
                row.deleted_at = utcnow()


class CategoryRes(Resource):
    name, model, schema = "categories", Category, CategoryIn

    def list_query(self, ctx):
        return super().list_query(ctx).order_by(Category.kind, Category.name)

    def authorize_delete(self, ctx, obj):
        ctx.require("admin")

    def prepare(self, ctx, d: CategoryIn, existing):
        ctx.require("admin")
        if existing is not None and d.kind != existing.kind:
            raise ApiError(422, "immutable_field", "A category's kind cannot be changed.")
        if d.parent_id:
            parent = live_category(ctx, d.parent_id)
            if existing is not None and parent.id == existing.id:
                raise ApiError(422, "invalid_parent", "A category cannot be its own parent.")
            if parent.parent_id:
                raise ApiError(422, "too_deep", "Only one level of subcategories is supported.")
            if parent.kind != d.kind:
                raise ApiError(422, "category_kind_mismatch", "A subcategory must match its parent's kind.")
            if existing is not None and ctx.db.scalar(select(Category.id).where(
                    Category.parent_id == existing.id, Category.deleted_at.is_(None)).limit(1)):
                raise ApiError(422, "too_deep", "A category with subcategories cannot become a subcategory.")
        return dict(name=d.name, kind=d.kind, parent_id=d.parent_id)

    def on_delete(self, ctx, cat):
        if ctx.db.scalar(select(Category.id).where(
                Category.parent_id == cat.id, Category.deleted_at.is_(None)).limit(1)):
            raise ApiError(409, "has_children", "Delete or move its subcategories first.")
        for model in (Transaction, Recurring):
            for row in ctx.db.scalars(select(model).where(
                    model.category_id == cat.id, model.deleted_at.is_(None))):
                row.category_id = None
        for b in ctx.db.scalars(select(Budget).where(
                Budget.category_id == cat.id, Budget.deleted_at.is_(None))):
            b.deleted_at = utcnow()


class TransactionRes(Resource):
    name, model, schema = "transactions", Transaction, TransactionIn

    def visible(self, ctx, tx):
        return ctx.db.scalar(select(Account.id).where(
            Account.id == tx.account_id, Account.id.in_(visible_account_ids(ctx, include_deleted=True)))) is not None

    def authorize_delete(self, ctx, tx):
        ctx.require("member")

    def prepare(self, ctx, d: TransactionIn, existing):
        ctx.require("member")
        moved = existing is None or existing.account_id != d.account_id
        live_account(ctx, d.account_id, for_new_activity=moved)
        _check_category_kind(ctx, d.category_id, d.kind)
        values = dict(account_id=d.account_id, category_id=d.category_id, kind=d.kind,
                      amount_cents=d.amount_cents, date=d.date, description=d.description.strip())
        if existing is None:
            values["created_by"] = ctx.user.id
        return values


class RecurringRes(Resource):
    name, model, schema = "recurring", Recurring, RecurringIn

    def visible(self, ctx, rule):
        return TransactionRes.visible(self, ctx, rule)  # same account-visibility rule

    def list_query(self, ctx):
        return super().list_query(ctx).where(
            Recurring.account_id.in_(visible_account_ids(ctx))).order_by(Recurring.next_due)

    def authorize_delete(self, ctx, obj):
        ctx.require("member")

    def prepare(self, ctx, d: RecurringIn, existing):
        ctx.require("member")
        moved = existing is None or existing.account_id != d.account_id
        live_account(ctx, d.account_id, for_new_activity=moved)
        _check_category_kind(ctx, d.category_id, d.kind)
        if d.end_date and d.end_date < d.start_date:
            raise ApiError(422, "invalid_dates", "end_date must not be before start_date.")
        values = dict(account_id=d.account_id, category_id=d.category_id, kind=d.kind,
                      amount_cents=d.amount_cents, description=d.description.strip(),
                      frequency=d.frequency, interval=d.interval, start_date=d.start_date,
                      end_date=d.end_date, active=d.active)
        schedule_changed = existing is None or (
            (existing.frequency, existing.interval, existing.start_date) !=
            (d.frequency, d.interval, d.start_date))
        if schedule_changed:
            if existing is None:
                n = 0  # a past start date is deliberately back-filled on the next run
            else:  # edited schedule: continue from today, don't rewrite history
                from .. import config
                n = first_index_on_or_after(d.start_date, d.frequency, d.interval, config.today())
            values["occurrences"] = n
            values["next_due"] = occurrence_date(d.start_date, d.frequency, d.interval, n)
        if existing is None:
            values["created_by"] = ctx.user.id
        next_due = values.get("next_due") or existing.next_due
        if d.end_date and next_due > d.end_date:
            values["active"] = False  # nothing left to generate
        return values


class BudgetRes(Resource):
    name, model, schema = "budgets", Budget, BudgetIn

    def list_query(self, ctx):
        return super().list_query(ctx).order_by(Budget.month, Budget.category_id)

    def authorize_delete(self, ctx, obj):
        ctx.require("admin")

    def prepare(self, ctx, d: BudgetIn, existing):
        ctx.require("admin")
        cat = live_category(ctx, d.category_id)
        if cat.kind != "expense":
            raise ApiError(422, "category_kind_mismatch", "Budgets apply to expense categories.")
        # A budget on a parent covers its subcategories, so parent+child in one month would double count.
        related = {cat.id}
        if cat.parent_id:
            related.add(cat.parent_id)
        related.update(ctx.db.scalars(select(Category.id).where(
            Category.parent_id == cat.id, Category.deleted_at.is_(None))))
        q = select(Budget).where(Budget.household_id == ctx.household_id, Budget.month == d.month,
                                 Budget.deleted_at.is_(None), Budget.category_id.in_(related))
        for other in ctx.db.scalars(q):
            if existing is None or other.id != existing.id:
                raise ApiError(409, "budget_overlap",
                               "This month already has a budget on this category, its parent or its subcategories.")
        return dict(category_id=d.category_id, month=d.month, amount_cents=d.amount_cents)


RESOURCES: dict[str, Resource] = {r.name: r for r in (
    AccountRes(), CategoryRes(), TransactionRes(), RecurringRes(), BudgetRes())}


# ----------------------------------------------------------------------------- write path
def _validate_uuid(rid: str) -> str:
    try:
        return str(uuid.UUID(rid))
    except (ValueError, AttributeError, TypeError):
        raise ApiError(422, "invalid_id", "id must be a UUID.")


def _validate(res: Resource, raw: dict):
    try:
        return res.schema.model_validate(raw)
    except ValidationError as e:
        errs = [{"field": ".".join(str(p) for p in err["loc"]), "message": err["msg"]}
                for err in e.errors()]
        raise ApiError(422, "validation_error", "Invalid data.", details=errs)


def get_row(ctx: Ctx, res: Resource, rid: str, *, include_deleted: bool = False):
    obj = ctx.db.get(res.model, rid)
    if obj is None or obj.household_id != ctx.household_id or not res.visible(ctx, obj):
        return None
    if obj.deleted_at and not include_deleted:
        return None
    return obj


def upsert(ctx: Ctx, res: Resource, rid: str, raw: dict, *, base_version: int | None = None,
           mode: str = "upsert"):
    """mode: 'create' (409 if the id exists), 'update' (404 if missing), or 'upsert'."""
    rid = _validate_uuid(rid)
    db = ctx.db
    obj = db.get(res.model, rid)
    if obj is not None and (obj.household_id != ctx.household_id or not res.visible(ctx, obj)):
        # The id belongs to another household or to someone's private account.
        if mode == "update":
            raise _not_found()
        raise ApiError(409, "id_conflict", "That id is already in use.")
    if obj is None and mode == "update":
        raise _not_found()
    if obj is not None and mode == "create":
        raise ApiError(409, "id_conflict", "That id is already in use.")
    if obj is not None and obj.deleted_at is not None:
        if mode == "update":
            raise _not_found()
        raise VersionConflict(row_to_dict(obj))  # edited offline, deleted on the server
    if obj is not None and base_version is not None and obj.version != base_version:
        raise VersionConflict(row_to_dict(obj))

    parsed = _validate(res, raw)
    values = res.prepare(ctx, parsed, obj)
    try:
        with db.begin_nested():
            if obj is None:
                obj = res.model(id=rid, household_id=ctx.household_id, **values)
                db.add(obj)
            else:
                for k, v in values.items():
                    setattr(obj, k, v)
            db.flush()
    except IntegrityError as e:
        msg = str(e.orig).lower()
        if "unique" in msg:
            raise ApiError(409, "duplicate", "A record with the same identity already exists.")
        raise ApiError(422, "constraint_violation", "The data violates a database constraint.")
    return obj


def delete(ctx: Ctx, res: Resource, rid: str, *, base_version: int | None = None) -> None:
    """Soft delete (tombstone) so other devices learn about it. Idempotent."""
    rid = _validate_uuid(rid)
    obj = get_row(ctx, res, rid, include_deleted=True)
    if obj is None:
        raise _not_found()
    if obj.deleted_at is not None:
        return
    res.authorize_delete(ctx, obj)
    if base_version is not None and obj.version != base_version:
        raise VersionConflict(row_to_dict(obj))
    with ctx.db.begin_nested():
        res.on_delete(ctx, obj)
        obj.deleted_at = utcnow()
        ctx.db.flush()
