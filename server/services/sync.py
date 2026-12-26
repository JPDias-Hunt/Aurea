"""Delta sync between a device's local replica and the server.

Protocol (see README):
  pull: GET  /sync/pull?since=<cursor>   -> rows changed after the cursor, tombstones included
  push: POST /sync/push {ops:[...]}      -> per-op results; each op carries an idempotency key

Clients push first, then pull. Updates carry `base_version`; if the server row moved on, the op
is reported as a conflict with the server's row and nothing is overwritten (the client decides).
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import select

from ..db import Account, AppliedOp, Budget, Category, Recurring, Transaction
from ..deps import Ctx
from ..errors import ApiError, VersionConflict
from .common import row_to_dict, visible_account_ids
from .resources import RESOURCES, delete, get_row, upsert

TABLES = ("accounts", "categories", "budgets", "recurring", "transactions")
MAX_PULL = 1000
MAX_OPS = 200


class PushOp(BaseModel):
    op_id: str = Field(min_length=36, max_length=36)
    table: Literal["accounts", "categories", "budgets", "recurring", "transactions"]
    op: Literal["upsert", "delete"]
    id: str
    base_version: int | None = Field(default=None, ge=0)
    data: dict = Field(default_factory=dict)


class PushBody(BaseModel):
    ops: list[PushOp] = Field(max_length=MAX_OPS)


def pull(ctx: Ctx, since: int, limit: int) -> dict:
    limit = max(1, min(limit, MAX_PULL))
    visible = visible_account_ids(ctx, include_deleted=True)
    changes: dict[str, list] = {}
    merged = []
    saturated = False
    for name in TABLES:
        model = RESOURCES[name].model
        q = select(model).where(model.household_id == ctx.household_id, model.seq > since)
        if model in (Transaction, Recurring):
            q = q.where(model.account_id.in_(visible))
        elif model is Account:
            q = q.where(Account.id.in_(visible))
        rows = list(ctx.db.scalars(q.order_by(model.seq).limit(limit)))
        saturated = saturated or len(rows) == limit
        merged.extend((r.seq, name, r) for r in rows)
    merged.sort(key=lambda t: t[0])
    # Each table was read up to `limit` rows, so the first `limit` rows overall are complete.
    # If any table filled its page there may be more beyond it (worst case: one empty extra pull).
    has_more = len(merged) > limit or saturated
    merged = merged[:limit]
    for name in TABLES:
        changes[name] = []
    for seq, name, row in merged:
        changes[name].append(row_to_dict(row))
    cursor = merged[-1][0] if merged else since
    return {"cursor": cursor, "has_more": has_more, "changes": changes}


def push(ctx: Ctx, body: PushBody) -> list[dict]:
    results = []
    for op in body.ops:
        res = RESOURCES[op.table]
        done = ctx.db.get(AppliedOp, op.op_id)
        if done is not None:
            if done.household_id != ctx.household_id or done.user_id != ctx.user.id:
                results.append({"op_id": op.op_id, "status": "error", "code": "op_id_conflict",
                                "message": "op_id already used."})
            else:  # replay of an op we already applied
                results.append({"op_id": op.op_id, "id": done.row_id, "status": "ok",
                                "version": done.version, "replayed": True})
            continue
        try:
            with ctx.db.begin_nested():
                if op.op == "delete":
                    delete(ctx, res, op.id, base_version=op.base_version)
                    row = get_row(ctx, res, op.id, include_deleted=True)
                else:
                    existing = ctx.db.get(res.model, op.id)
                    if existing is not None and existing.household_id == ctx.household_id \
                            and op.base_version is None and existing.deleted_at is None:
                        raise VersionConflict(row_to_dict(existing))
                    row = upsert(ctx, res, op.id, op.data, base_version=op.base_version)
                ctx.db.add(AppliedOp(op_id=op.op_id, household_id=ctx.household_id, user_id=ctx.user.id,
                                     row_id=row.id, version=row.version))
                ctx.db.flush()
            results.append({"op_id": op.op_id, "id": row.id, "status": "ok", "version": row.version})
        except VersionConflict as e:
            results.append({"op_id": op.op_id, "id": op.id, "status": "conflict",
                            "server_row": e.extra["server_row"]})
        except ApiError as e:
            results.append({"op_id": op.op_id, "id": op.id, "status": "error", "code": e.code,
                            "message": e.message, **({"details": e.extra["details"]} if "details" in e.extra else {})})
    return results
