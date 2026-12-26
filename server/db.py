"""SQLite engine, schema and the change-stamping hook that powers sync.

Invariants live in the schema (CHECK / UNIQUE / composite FKs) rather than only in app code.
Every syncable row gets, on each write: a bumped `version`, a per-household monotonic `seq`
and `updated_at`. SQLite has a single writer, so commit order == seq order and a pull cursor
can never skip a row.
"""
from __future__ import annotations

import uuid
from datetime import date, datetime, timezone

from sqlalchemy import (Boolean, CheckConstraint, Column, Date, DateTime, ForeignKey,
                        ForeignKeyConstraint, Index, Integer, String, Table, UniqueConstraint,
                        create_engine, event, func, text)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from . import config


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def new_id() -> str:
    return str(uuid.uuid4())


engine = create_engine(config.DB_URL, connect_args={"check_same_thread": False}, future=True)


@event.listens_for(engine, "connect")
def _sqlite_connect(dbapi_conn, _):
    # Take manual control of transactions so SAVEPOINTs and BEGIN IMMEDIATE work (SQLAlchemy docs).
    dbapi_conn.isolation_level = None
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA foreign_keys=ON")
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA synchronous=NORMAL")
    cur.execute("PRAGMA busy_timeout=10000")
    cur.close()


@event.listens_for(engine, "begin")
def _sqlite_begin(conn):
    # Write sessions start IMMEDIATE: avoids read->write upgrade failures (SQLITE_BUSY_SNAPSHOT).
    immediate = conn.get_execution_options().get("immediate", False)
    conn.exec_driver_sql("BEGIN IMMEDIATE" if immediate else "BEGIN")


ReadSession = sessionmaker(bind=engine, expire_on_commit=False, autoflush=True)
WriteSession = sessionmaker(bind=engine.execution_options(immediate=True),
                            expire_on_commit=False, autoflush=True)


class Base(DeclarativeBase):
    pass


ROLES = ("viewer", "member", "admin", "owner")
ACCOUNT_TYPES = ("checking", "savings", "cash", "credit_card", "investment", "other")
FREQUENCIES = ("daily", "weekly", "monthly", "yearly")
MAX_CENTS = 10**12


class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    email: Mapped[str] = mapped_column(String(254), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    pw_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    tokens_valid_after: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class Household(Base):
    __tablename__ = "households"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="USD")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class Membership(Base):
    __tablename__ = "memberships"
    household_id: Mapped[str] = mapped_column(ForeignKey("households.id"), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), primary_key=True)
    role: Mapped[str] = mapped_column(String(10), nullable=False)
    joined_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    __table_args__ = (CheckConstraint("role IN ('viewer','member','admin','owner')", name="ck_role"),)


household_seq = Table(
    "household_seq", Base.metadata,
    Column("household_id", String(36), ForeignKey("households.id"), primary_key=True),
    Column("seq", Integer, nullable=False),
)


class AppliedOp(Base):
    """Idempotency record for sync pushes: replaying an op_id returns the first result."""
    __tablename__ = "applied_ops"
    op_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    household_id: Mapped[str] = mapped_column(ForeignKey("households.id"), nullable=False)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False)
    row_id: Mapped[str] = mapped_column(String(36), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class SyncMixin:
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    household_id: Mapped[str] = mapped_column(ForeignKey("households.id"), nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Account(SyncMixin, Base):
    __tablename__ = "accounts"
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    type: Mapped[str] = mapped_column(String(20), nullable=False, default="checking")
    opening_balance_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    owner_user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    archived: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    __table_args__ = (
        UniqueConstraint("id", "household_id", name="uq_account_id_hh"),
        CheckConstraint("type IN ('checking','savings','cash','credit_card','investment','other')",
                        name="ck_account_type"),
        CheckConstraint(f"abs(opening_balance_cents) <= {MAX_CENTS}", name="ck_account_opening"),
        Index("ix_accounts_hh_seq", "household_id", "seq"),
    )

    @property
    def private(self) -> bool:
        return self.owner_user_id is not None


Index("uq_account_name", Account.household_id, func.coalesce(Account.owner_user_id, ""),
      func.lower(Account.name), unique=True, sqlite_where=Account.deleted_at.is_(None))


class Category(SyncMixin, Base):
    __tablename__ = "categories"
    parent_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    kind: Mapped[str] = mapped_column(String(7), nullable=False)

    __table_args__ = (
        UniqueConstraint("id", "household_id", name="uq_category_id_hh"),
        UniqueConstraint("id", "household_id", "kind", name="uq_category_id_hh_kind"),
        ForeignKeyConstraint(["parent_id", "household_id"], ["categories.id", "categories.household_id"]),
        CheckConstraint("kind IN ('income','expense')", name="ck_category_kind"),
        CheckConstraint("parent_id IS NULL OR parent_id <> id", name="ck_category_not_own_parent"),
        Index("ix_categories_hh_seq", "household_id", "seq"),
    )


Index("uq_category_name", Category.household_id, func.coalesce(Category.parent_id, ""),
      func.lower(Category.name), Category.kind, unique=True,
      sqlite_where=Category.deleted_at.is_(None))


class Recurring(SyncMixin, Base):
    __tablename__ = "recurring"
    account_id: Mapped[str] = mapped_column(String(36), nullable=False)
    category_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    kind: Mapped[str] = mapped_column(String(7), nullable=False)
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    description: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    frequency: Mapped[str] = mapped_column(String(10), nullable=False)
    interval: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    # Server-managed: occurrences already generated, and the date of the next one.
    occurrences: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_due: Mapped[date] = mapped_column(Date, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)

    __table_args__ = (
        UniqueConstraint("id", "household_id", name="uq_recurring_id_hh"),
        ForeignKeyConstraint(["account_id", "household_id"], ["accounts.id", "accounts.household_id"]),
        ForeignKeyConstraint(["category_id", "household_id", "kind"],
                             ["categories.id", "categories.household_id", "categories.kind"]),
        CheckConstraint("kind IN ('income','expense')", name="ck_recurring_kind"),
        CheckConstraint(f"amount_cents BETWEEN 1 AND {MAX_CENTS}", name="ck_recurring_amount"),
        CheckConstraint("frequency IN ('daily','weekly','monthly','yearly')", name="ck_recurring_freq"),
        CheckConstraint("interval BETWEEN 1 AND 366", name="ck_recurring_interval"),
        CheckConstraint("end_date IS NULL OR end_date >= start_date", name="ck_recurring_dates"),
        Index("ix_recurring_hh_seq", "household_id", "seq"),
        Index("ix_recurring_due", "active", "next_due"),
    )


class Transaction(SyncMixin, Base):
    __tablename__ = "transactions"
    account_id: Mapped[str] = mapped_column(String(36), nullable=False)
    category_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    kind: Mapped[str] = mapped_column(String(7), nullable=False)
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    date: Mapped[date] = mapped_column(Date, nullable=False)
    description: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    recurring_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    occurrence_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    created_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)

    __table_args__ = (
        ForeignKeyConstraint(["account_id", "household_id"], ["accounts.id", "accounts.household_id"]),
        ForeignKeyConstraint(["category_id", "household_id", "kind"],
                             ["categories.id", "categories.household_id", "categories.kind"]),
        ForeignKeyConstraint(["recurring_id", "household_id"],
                             ["recurring.id", "recurring.household_id"]),
        CheckConstraint("kind IN ('income','expense')", name="ck_tx_kind"),
        CheckConstraint(f"amount_cents BETWEEN 1 AND {MAX_CENTS}", name="ck_tx_amount"),
        CheckConstraint("(recurring_id IS NULL) = (occurrence_date IS NULL)", name="ck_tx_occurrence"),
        Index("ix_tx_hh_date", "household_id", "date"),
        Index("ix_tx_account_date", "account_id", "date"),
        Index("ix_tx_category", "household_id", "category_id"),
        Index("ix_tx_hh_seq", "household_id", "seq"),
        # Idempotency of scheduled processing; deliberately includes soft-deleted rows so that a
        # generated occurrence the user deleted is never regenerated.
        Index("uq_tx_occurrence", "recurring_id", "occurrence_date", unique=True,
              sqlite_where=text("recurring_id IS NOT NULL")),
    )


class Budget(SyncMixin, Base):
    __tablename__ = "budgets"
    category_id: Mapped[str] = mapped_column(String(36), nullable=False)
    month: Mapped[str] = mapped_column(String(7), nullable=False)  # YYYY-MM
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (
        ForeignKeyConstraint(["category_id", "household_id"],
                             ["categories.id", "categories.household_id"]),
        CheckConstraint(f"amount_cents BETWEEN 0 AND {MAX_CENTS}", name="ck_budget_amount"),
        CheckConstraint("month GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]'", name="ck_budget_month"),
        Index("ix_budgets_hh_month", "household_id", "month"),
        Index("ix_budgets_hh_seq", "household_id", "seq"),
    )


Index("uq_budget_cat_month", Budget.household_id, Budget.category_id, Budget.month,
      unique=True, sqlite_where=Budget.deleted_at.is_(None))

SYNC_MODELS = (Account, Category, Budget, Recurring, Transaction)


def next_seq(session: Session, household_id: str) -> int:
    row = session.connection().execute(
        text("INSERT INTO household_seq(household_id, seq) VALUES (:h, 1) "
             "ON CONFLICT(household_id) DO UPDATE SET seq = seq + 1 RETURNING seq"),
        {"h": household_id})
    return row.scalar_one()


@event.listens_for(Session, "before_flush")
def _stamp_changes(session: Session, flush_context, instances):
    now = utcnow()
    for obj in list(session.new) + list(session.dirty):
        if not isinstance(obj, SyncMixin):
            continue
        if obj in session.dirty and obj not in session.new and not session.is_modified(obj):
            continue
        obj.seq = next_seq(session, obj.household_id)
        obj.version = (obj.version or 0) + 1
        obj.updated_at = now


def init_db() -> None:
    Base.metadata.create_all(engine)


def ping() -> bool:
    with ReadSession() as s:
        return s.execute(text("SELECT 1")).scalar_one() == 1
