"""Generic CRUD for accounts, categories, transactions, recurring rules and budgets,
plus reports, CSV, sync, scheduled processing and balances."""
from datetime import date

from fastapi import APIRouter, Body, Depends, File, Query, UploadFile
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select

from .. import config
from ..db import Budget, Transaction
from ..deps import Ctx, ctx_r, ctx_w
from ..errors import ApiError
from ..services import csvio, recurrence, reports, resources, sync
from ..services.common import row_to_dict, tx_filter, parse_month, add_months_ym
from ..services.resources import RESOURCES, Resource

router = APIRouter(prefix="/api/h/{hid}", tags=["data"])


def _crud(res: Resource):
    name = res.name

    @router.get(f"/{name}", name=f"list_{name}")
    def list_(ctx: Ctx = Depends(ctx_r), limit: int = Query(200, ge=1, le=500),
              offset: int = Query(0, ge=0), account_id: str | None = None,
              category_id: str | None = None, kind: str | None = None,
              date_from: date | None = None, date_to: date | None = None,
              q: str | None = Query(None, max_length=100), scope: str = "all", month: str | None = None):
        query = res.list_query(ctx)
        if res.model is Transaction:
            query = select(Transaction).where(tx_filter(ctx, scope, account_id)).order_by(
                Transaction.date.desc(), Transaction.created_at.desc())
            if category_id:
                query = query.where(Transaction.category_id == category_id)
            if kind in ("income", "expense"):
                query = query.where(Transaction.kind == kind)
            if date_from:
                query = query.where(Transaction.date >= date_from)
            if date_to:
                query = query.where(Transaction.date <= date_to)
            if q:
                query = query.where(Transaction.description.contains(q, autoescape=True))
            total = ctx.db.scalar(select(func.count()).select_from(query.order_by(None).subquery()))
            items = [row_to_dict(r) for r in ctx.db.scalars(query.limit(limit).offset(offset))]
            return {"items": items, "total": total, "limit": limit, "offset": offset}
        if res.model is Budget and month:
            query = query.where(Budget.month == parse_month(month))
        return {"items": [row_to_dict(r) for r in ctx.db.scalars(query.limit(limit).offset(offset))]}

    @router.get(f"/{name}/{{rid}}", name=f"get_{name}")
    def get_(rid: str, ctx: Ctx = Depends(ctx_r)):
        obj = resources.get_row(ctx, res, rid)
        if obj is None:
            raise ApiError(404, "not_found", "Record not found.")
        return row_to_dict(obj)

    @router.post(f"/{name}", status_code=201, name=f"create_{name}")
    def create_(payload: dict = Body(...), ctx: Ctx = Depends(ctx_w)):
        payload = dict(payload)
        rid = payload.pop("id", None) or resources.new_id()  # clients may pre-assign ids (offline create)
        obj = resources.upsert(ctx, res, rid, payload, mode="create")
        ctx.db.commit()
        return row_to_dict(obj)

    @router.put(f"/{name}/{{rid}}", name=f"replace_{name}")
    def replace_(rid: str, payload: dict = Body(...), base_version: int | None = Query(None, ge=0),
                 ctx: Ctx = Depends(ctx_w)):
        obj = resources.upsert(ctx, res, rid, payload, base_version=base_version, mode="update")
        ctx.db.commit()
        return row_to_dict(obj)

    @router.patch(f"/{name}/{{rid}}", name=f"patch_{name}")
    def patch_(rid: str, payload: dict = Body(...), base_version: int | None = Query(None, ge=0),
               ctx: Ctx = Depends(ctx_w)):
        current = resources.get_row(ctx, res, rid)
        if current is None:
            raise ApiError(404, "not_found", "Record not found.")
        merged = {**res.to_input(current), **payload}
        obj = resources.upsert(ctx, res, rid, merged, base_version=base_version, mode="update")
        ctx.db.commit()
        return row_to_dict(obj)

    @router.delete(f"/{name}/{{rid}}", status_code=204, name=f"delete_{name}")
    def delete_(rid: str, base_version: int | None = Query(None, ge=0), ctx: Ctx = Depends(ctx_w)):
        resources.delete(ctx, res, rid, base_version=base_version)
        ctx.db.commit()


for _res in RESOURCES.values():
    _crud(_res)


# ------------------------------------------------------------------ budgets helper
@router.post("/budgets/copy")
def copy_budgets(ctx: Ctx = Depends(ctx_w), source: str = Query(...), target: str = Query(...),
                 overwrite: bool = False):
    """Copy every budget from one month to another (existing target budgets are kept)."""
    ctx.require("admin")
    parse_month(source), parse_month(target)
    if source == target:
        raise ApiError(422, "invalid_month", "source and target must differ.")
    res = RESOURCES["budgets"]
    src = list(ctx.db.scalars(select(Budget).where(
        Budget.household_id == ctx.household_id, Budget.month == source, Budget.deleted_at.is_(None))))
    have = {b.category_id: b for b in ctx.db.scalars(select(Budget).where(
        Budget.household_id == ctx.household_id, Budget.month == target, Budget.deleted_at.is_(None)))}
    copied = skipped = 0
    for b in src:
        existing = have.get(b.category_id)
        if existing and not overwrite:
            skipped += 1
            continue
        data = {"category_id": b.category_id, "month": target, "amount_cents": b.amount_cents}
        if existing:
            resources.upsert(ctx, res, existing.id, data, mode="update")
        else:
            resources.upsert(ctx, res, resources.new_id(), data, mode="create")
        copied += 1
    ctx.db.commit()
    return {"copied": copied, "skipped": skipped}


# ------------------------------------------------------------------ reports
@router.get("/reports/summary")
def report_summary(ctx: Ctx = Depends(ctx_r), date_from: date = Query(..., alias="from"),
                   date_to: date = Query(..., alias="to"), scope: str = "all", account_id: str | None = None):
    return reports.summary(ctx, date_from, date_to, scope, account_id)


@router.get("/reports/monthly")
def report_monthly(ctx: Ctx = Depends(ctx_r), months: int = 12, end: str | None = None, scope: str = "all"):
    return reports.monthly_series(ctx, months, end, scope)


@router.get("/reports/compare")
def report_compare(ctx: Ctx = Depends(ctx_r), a: str | None = None, b: str | None = None, scope: str = "all"):
    b = b or config.today().strftime("%Y-%m")
    a = a or add_months_ym(b, -1)
    return reports.compare_months(ctx, a, b, scope)


@router.get("/reports/budget")
def report_budget(ctx: Ctx = Depends(ctx_r), month: str | None = None, scope: str = "shared"):
    return reports.budget_status(ctx, month or config.today().strftime("%Y-%m"), scope)


@router.get("/reports/forecast")
def report_forecast(ctx: Ctx = Depends(ctx_r), months: int = 6, scope: str = "all"):
    return reports.forecast(ctx, months, scope)


@router.get("/balances")
def balances(ctx: Ctx = Depends(ctx_r), scope: str = "all"):
    items = reports.account_balances(ctx, scope=scope)
    return {"items": items, "total_cents": sum(i["balance_cents"] for i in items if not i["archived"])}


# ------------------------------------------------------------------ CSV
@router.get("/csv/export")
def csv_export(ctx: Ctx = Depends(ctx_r), date_from: date | None = Query(None, alias="from"),
               date_to: date | None = Query(None, alias="to"), scope: str = "all",
               account_id: str | None = None):
    gen = csvio.export_rows(ctx, date_from, date_to, scope, account_id)
    return StreamingResponse(gen, media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition": 'attachment; filename="transactions.csv"'})


@router.post("/csv/import")
async def csv_import(ctx: Ctx = Depends(ctx_w), file: UploadFile = File(...),
                     date_format: str = Query("%Y-%m-%d", max_length=20), decimal: str = ".",
                     default_account_id: str | None = None, create_categories: bool = True,
                     dry_run: bool = False):
    data = await file.read(config.MAX_UPLOAD_BYTES + 1)
    result = csvio.import_csv(ctx, data, date_format=date_format, decimal=decimal,
                              default_account_id=default_account_id,
                              create_categories=create_categories, dry_run=dry_run)
    if not dry_run:
        ctx.db.commit()
    return result


# ------------------------------------------------------------------ scheduled processing + sync
@router.post("/recurring/process")
def process_now(ctx: Ctx = Depends(ctx_r)):
    """Run the scheduled job for this household now (the server also runs it periodically)."""
    ctx.require("member")
    ctx.db.rollback()  # release the read snapshot; process_due uses its own write sessions
    return recurrence.process_due(config.today(), ctx.household_id)


@router.get("/sync/pull")
def sync_pull(ctx: Ctx = Depends(ctx_r), since: int = Query(0, ge=0), limit: int = Query(500, ge=1, le=1000)):
    return sync.pull(ctx, since, limit)


@router.post("/sync/push")
def sync_push(body: sync.PushBody, ctx: Ctx = Depends(ctx_w)):
    ctx.require("viewer")
    results = sync.push(ctx, body)
    ctx.db.commit()
    return {"results": results}
