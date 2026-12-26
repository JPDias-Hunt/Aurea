"""Recurrence, budgets, reports, forecast, CSV and sync."""
import csv
import io
import uuid
from datetime import date, timedelta

from conftest import Session, add_member
from server import config
from server.services.recurrence import occurrence_date, process_due


# ----------------------------------------------------------------------------- recurrence
def test_occurrence_math_does_not_drift():
    s = date(2026, 1, 31)
    assert [occurrence_date(s, "monthly", 1, n) for n in range(4)] == [
        date(2026, 1, 31), date(2026, 2, 28), date(2026, 3, 31), date(2026, 4, 30)]
    assert occurrence_date(date(2024, 2, 29), "yearly", 1, 1) == date(2025, 2, 28)
    assert occurrence_date(date(2026, 1, 1), "weekly", 2, 3) == date(2026, 2, 12)
    assert occurrence_date(date(2026, 1, 1), "monthly", 3, 1) == date(2026, 4, 1)


def _rule(alice, acct, **kw):
    body = {"account_id": acct["id"], "kind": "expense", "amount_cents": 1000, "frequency": "monthly",
            "start_date": "2026-01-31", **kw}
    r = alice.post("/recurring", body)
    assert r.status_code == 201, r.text
    return r.json()


def test_scheduled_processing_catches_up_and_is_idempotent(client, alice):
    acct = alice.account()
    rule = _rule(alice, acct, description="Rent")
    assert rule["next_due"] == "2026-01-31"

    res = process_due(date(2026, 4, 15), alice.hid)
    assert res["created"] == 3 and not res["failed"]
    txs = alice.get("/transactions", params={"limit": 50}).json()["items"]
    assert sorted(t["date"] for t in txs) == ["2026-01-31", "2026-02-28", "2026-03-31"]
    assert all(t["recurring_id"] == rule["id"] and t["description"] == "Rent" for t in txs)

    assert process_due(date(2026, 4, 15), alice.hid)["created"] == 0          # replay: nothing new
    assert alice.get(f"/recurring/{rule['id']}").json()["next_due"] == "2026-04-30"

    # a generated occurrence the user deleted must not come back
    jan = next(t for t in txs if t["date"] == "2026-01-31")
    alice.delete(f"/transactions/{jan['id']}")
    process_due(date(2026, 5, 15), alice.hid)
    dates = sorted(t["date"] for t in alice.get("/transactions", params={"limit": 50}).json()["items"])
    assert "2026-01-31" not in dates and "2026-04-30" in dates


def test_end_date_deactivates_rule(client, alice):
    acct = alice.account()
    rule = _rule(alice, acct, start_date="2026-01-01", end_date="2026-02-15")
    assert process_due(date(2026, 12, 1), alice.hid)["created"] == 2
    assert alice.get(f"/recurring/{rule['id']}").json()["active"] is False


def test_rule_on_deleted_account_is_removed_with_it(client, alice):
    acct = alice.account()
    rule = _rule(alice, acct)
    alice.delete(f"/accounts/{acct['id']}")
    assert alice.get(f"/recurring/{rule['id']}").status_code == 404
    assert process_due(date(2026, 12, 1), alice.hid)["created"] == 0


def test_manual_processing_endpoint(client, alice):
    acct = alice.account()
    _rule(alice, acct, start_date=(config.today() - timedelta(days=1)).isoformat(), frequency="daily")
    r = alice.post("/recurring/process")
    assert r.status_code == 200 and r.json()["created"] == 2  # yesterday and today


def test_invalid_rule_dates(client, alice):
    acct = alice.account()
    r = alice.post("/recurring", {"account_id": acct["id"], "kind": "expense", "amount_cents": 1,
                                  "frequency": "monthly", "start_date": "2026-05-01", "end_date": "2026-04-01"})
    assert r.status_code == 422


# ----------------------------------------------------------------------------- budgets
def test_budget_status_rolls_up_subcategories(client, alice):
    acct = alice.account()
    food = alice.category("Food")
    groc = alice.category("Groceries", parent_id=food["id"])
    fun = alice.category("Fun")
    assert alice.post("/budgets", {"category_id": food["id"], "month": "2026-03", "amount_cents": 50000}).status_code == 201
    alice.tx(acct["id"], 20000, "2026-03-05", category_id=groc["id"])
    alice.tx(acct["id"], 5000, "2026-03-06", category_id=food["id"])
    alice.tx(acct["id"], 9999, "2026-03-07", category_id=fun["id"])     # unbudgeted
    alice.tx(acct["id"], 7777, "2026-04-01", category_id=food["id"])    # other month

    st = alice.get("/reports/budget", params={"month": "2026-03"}).json()
    item = st["items"][0]
    assert (item["budget_cents"], item["spent_cents"], item["remaining_cents"]) == (50000, 25000, 25000)
    assert item["used_pct"] == 50.0 and item["status"] == "ok"
    assert st["total_budget_cents"] == 50000 and st["total_spent_cents"] == 25000

    alice.tx(acct["id"], 30000, "2026-03-20", category_id=groc["id"])
    assert alice.get("/reports/budget", params={"month": "2026-03"}).json()["items"][0]["status"] == "over"


def test_budget_overlap_and_validation(client, alice):
    food = alice.category("Food")
    groc = alice.category("Groceries", parent_id=food["id"])
    salary = alice.category("Salary", kind="income")
    assert alice.post("/budgets", {"category_id": food["id"], "month": "2026-03", "amount_cents": 100}).status_code == 201
    for cat in (food, groc):  # same category, or a child of an already-budgeted parent
        r = alice.post("/budgets", {"category_id": cat["id"], "month": "2026-03", "amount_cents": 5})
        assert r.status_code == 409, r.text
    assert alice.post("/budgets", {"category_id": groc["id"], "month": "2026-04", "amount_cents": 5}).status_code == 201
    assert alice.post("/budgets", {"category_id": salary["id"], "month": "2026-03", "amount_cents": 5}).status_code == 422
    assert alice.post("/budgets", {"category_id": food["id"], "month": "2026-13", "amount_cents": 5}).status_code == 422


def test_copy_budgets(client, alice):
    a, b = alice.category("A"), alice.category("B")
    for c in (a, b):
        alice.post("/budgets", {"category_id": c["id"], "month": "2026-01", "amount_cents": 1000})
    alice.post("/budgets", {"category_id": a["id"], "month": "2026-02", "amount_cents": 7})
    r = alice.post("/budgets/copy", params={"source": "2026-01", "target": "2026-02"}).json()
    assert r == {"copied": 1, "skipped": 1}
    items = alice.get("/budgets", params={"month": "2026-02"}).json()["items"]
    assert sorted(i["amount_cents"] for i in items) == [7, 1000]
    r = alice.post("/budgets/copy", params={"source": "2026-01", "target": "2026-02", "overwrite": True}).json()
    assert r == {"copied": 2, "skipped": 0}


def test_budgets_ignore_private_spending_by_default(client, alice, bob):
    add_member(alice, bob, "member")
    bob = bob.on(alice)
    cat = alice.category("Fun")
    alice.post("/budgets", {"category_id": cat["id"], "month": "2026-03", "amount_cents": 10000})
    shared = alice.account()
    priv = bob.account("Mine", private=True)
    alice.tx(shared["id"], 1000, "2026-03-01", category_id=cat["id"])
    bob.tx(priv["id"], 4000, "2026-03-02", category_id=cat["id"])
    for who in (alice, bob):
        assert who.get("/reports/budget", params={"month": "2026-03"}).json()["total_spent_cents"] == 1000
    assert bob.get("/reports/budget", params={"month": "2026-03", "scope": "all"}).json()["total_spent_cents"] == 5000


# ----------------------------------------------------------------------------- reports
def test_summary_series_and_compare(client, alice):
    acct = alice.account(opening_balance_cents=100000)
    food, rent = alice.category("Food"), alice.category("Rent")
    groc = alice.category("Groceries", parent_id=food["id"])
    pay = alice.category("Salary", kind="income")
    alice.tx(acct["id"], 300000, "2026-01-05", kind="income", category_id=pay["id"])
    alice.tx(acct["id"], 80000, "2026-01-06", category_id=rent["id"])
    alice.tx(acct["id"], 20000, "2026-01-07", category_id=groc["id"])
    alice.tx(acct["id"], 300000, "2026-02-05", kind="income", category_id=pay["id"])
    alice.tx(acct["id"], 80000, "2026-02-06", category_id=rent["id"])
    alice.tx(acct["id"], 35000, "2026-02-07", category_id=groc["id"])
    alice.tx(acct["id"], 500, "2026-02-08")  # uncategorized

    s = alice.get("/reports/summary", params={"from": "2026-01-01", "to": "2026-01-31"}).json()
    assert (s["income_cents"], s["expense_cents"], s["net_cents"]) == (300000, 100000, 200000)
    top = s["expenses_by_category"]
    assert [t["name"] for t in top] == ["Rent", "Food"] and top[0]["share"] == 0.8
    assert top[1]["children"] == [{"category_id": groc["id"], "name": "Groceries", "total_cents": 20000}]

    assert alice.get("/reports/summary", params={"from": "2026-02-01", "to": "2026-01-01"}).status_code == 422

    series = alice.get("/reports/monthly", params={"months": 2, "end": "2026-02"}).json()
    assert [(m["month"], m["income_cents"], m["expense_cents"]) for m in series] == [
        ("2026-01", 300000, 100000), ("2026-02", 300000, 115500)]

    cmp = alice.get("/reports/compare", params={"a": "2026-01", "b": "2026-02"}).json()
    food_row = next(r for r in cmp["expense_by_category"] if r["name"] == "Food")
    assert (food_row["a_cents"], food_row["b_cents"], food_row["delta_cents"], food_row["delta_pct"]) == (20000, 35000, 15000, 75.0)
    unc = next(r for r in cmp["expense_by_category"] if r["name"] == "Uncategorized")
    assert unc["a_cents"] == 0 and unc["delta_pct"] is None   # no baseline → no percentage
    assert cmp["totals"]["expense_cents"]["delta_cents"] == 15500

    bal = alice.get("/balances").json()
    assert bal["total_cents"] == 100000 + 600000 - 215500


# ----------------------------------------------------------------------------- forecast
def test_forecast_projects_recurring_exactly(client, alice):
    from server.services.common import add_months_ym, month_bounds, ym_of
    acct = alice.account(opening_balance_cents=1_000_000)
    today = config.today()
    start = today + timedelta(days=1)
    _rule(alice, acct, start_date=start.isoformat(), amount_cents=10_000)
    _rule(alice, acct, start_date=start.isoformat(), amount_cents=250_000, kind="income")

    f = alice.get("/reports/forecast", params={"months": 3}).json()
    assert f["starting_balance_cents"] == 1_000_000 and len(f["months"]) == 3
    horizon = month_bounds(add_months_ym(ym_of(today), 2))[1]
    expected = 0
    n = 0
    while (d := occurrence_date(start, "monthly", 1, n)) <= horizon:
        n += 1
    assert sum(m["recurring_expense_cents"] for m in f["months"]) == 10_000 * n
    assert sum(m["recurring_income_cents"] for m in f["months"]) == 250_000 * n
    assert f["months"][-1]["end_balance_cents"] == 1_000_000 + 240_000 * n
    assert f["assumptions"]["history_months_used"] == 0   # no history yet → no guessed spending


def test_forecast_uses_history_and_flags_negative(client, alice):
    from server.services.common import add_months_ym, month_bounds, ym_of
    acct = alice.account(opening_balance_cents=0)
    cur = ym_of(config.today())
    for back in (1, 2, 3):   # 3 complete months of 60.00 spending each
        d = month_bounds(add_months_ym(cur, -back))[0].isoformat()
        alice.tx(acct["id"], 6000, d)
    f = alice.get("/reports/forecast", params={"months": 2}).json()
    assert f["assumptions"]["avg_monthly_variable_expense_cents"] == 6000
    assert f["months"][1]["estimated_expense_cents"] == 6000
    assert f["months"][1]["negative"] is True
    assert alice.get("/reports/forecast", params={"months": 0}).status_code == 422


# ----------------------------------------------------------------------------- CSV
def _upload(who, text, **params):
    return who.post("/csv/import", files={"file": ("t.csv", text.encode() if isinstance(text, str) else text, "text/csv")},
                    params=params)


def test_csv_roundtrip_and_formula_injection(client, alice):
    acct = alice.account("Main")
    food = alice.category("Food")
    groc = alice.category("Groceries", parent_id=food["id"])
    alice.tx(acct["id"], 1234, "2026-01-02", category_id=groc["id"], description='=HYPERLINK("http://evil")')
    alice.tx(acct["id"], 99, "2026-01-03", kind="income", description="-5 refund, with comma")
    out = alice.get("/csv/export")
    assert out.status_code == 200 and out.content.startswith(b"\xef\xbb\xbf")
    rows = list(csv.reader(io.StringIO(out.content.decode("utf-8-sig"))))
    assert rows[0] == ["date", "type", "amount", "account", "category", "subcategory", "description"]
    assert rows[1][2] == "12.34" and rows[1][4:6] == ["Food", "Groceries"]
    assert rows[1][6].startswith("'=")       # neutralised for Excel/Sheets
    assert rows[2][6].startswith("'-5")

    # Import into a fresh household: accounts must exist, categories are created, text restored.
    bob = Session(client, name="Bob")
    bob.account("Main")
    r = _upload(bob, out.content).json()
    assert (r["imported"], r["error_count"], r["categories_created"]) == (2, 0, 2)
    items = bob.get("/transactions").json()["items"]
    assert sorted(t["description"] for t in items) == ['-5 refund, with comma', '=HYPERLINK("http://evil")']
    # re-import is idempotent
    r = _upload(bob, out.content).json()
    assert (r["imported"], r["duplicates_skipped"]) == (0, 2)


def test_csv_import_reports_bad_rows_and_dedups_by_multiplicity(client, alice):
    alice.account("Main")
    text = ("date,type,amount,account,category,description\n"
            "2026-01-01,expense,10.00,Main,Food,coffee\n"
            "2026-01-01,expense,10.00,Main,Food,coffee\n"       # legit repeat
            "2026-13-45,expense,1.00,Main,,bad date\n"
            "2026-01-02,expense,abc,Main,,bad amount\n"
            "2026-01-02,expense,1.005,Main,,too precise\n"
            "2026-01-02,expense,1.00,Nope,,unknown account\n"
            "2026-01-02,spend,1.00,Main,,unknown type\n"
            "2026-01-02,expense,0,Main,,zero\n")
    r = _upload(alice, text).json()
    assert r["imported"] == 2 and r["error_count"] == 6
    assert [e["line"] for e in r["errors"]] == [4, 5, 6, 7, 8, 9]
    assert alice.get("/transactions").json()["total"] == 2
    # a file with 3 identical rows only adds the one that isn't in the DB yet
    text3 = "date,type,amount,account,description\n" + "2026-01-01,expense,10.00,Main,coffee\n" * 3
    r = _upload(alice, text3).json()
    assert (r["imported"], r["duplicates_skipped"]) == (1, 2)


def test_csv_dry_run_changes_nothing(client, alice):
    alice.account("Main")
    r = _upload(alice, "date,amount,account,category\n2026-01-01,-5.00,Main,Brand New\n", dry_run="true").json()
    assert r["dry_run"] and r["imported"] == 1 and r["categories_created"] == 1
    assert alice.get("/transactions").json()["total"] == 0
    assert alice.get("/categories").json()["items"] == []


def test_csv_regional_formats(client, alice):
    alice.account("Conta")
    text = "data;tipo;valor;conta;categoria;descrição\n05/03/2026;despesa;1.234,56;Conta;Mercado;compras\n"
    r = _upload(alice, text, date_format="%d/%m/%Y", decimal=",").json()
    assert r["imported"] == 1, r
    t = alice.get("/transactions").json()["items"][0]
    assert (t["date"], t["amount_cents"], t["kind"]) == ("2026-03-05", 123456, "expense")


def test_csv_import_permissions_and_limits(client, alice, bob):
    add_member(alice, bob, "member")
    alice.account("Main")
    b = bob.on(alice)
    r = _upload(b, "date,amount,account,category\n2026-01-01,-5,Main,Unknown\n").json()
    assert r["imported"] == 0 and "only admins" in r["errors"][0]["message"]
    r = _upload(b, "date,amount,account\n2026-01-01,-5,Main\n").json()
    assert r["imported"] == 1
    add_member(alice, Session(client), "viewer")
    viewer = Session(client)
    add_member(alice, viewer, "viewer")
    assert _upload(viewer.on(alice), "date,amount,account\n2026-01-01,-5,Main\n").status_code == 403
    assert _upload(alice, "foo,bar\n1,2\n").status_code == 422
    assert _upload(alice, b"").status_code == 422
    assert _upload(alice, b"date,amount\n" + b"x" * (config.MAX_UPLOAD_BYTES + 10)).status_code == 413


# ----------------------------------------------------------------------------- sync
def _op(table, rid, data=None, op="upsert", base=None, op_id=None):
    return {"op_id": op_id or str(uuid.uuid4()), "table": table, "op": op, "id": rid,
            "base_version": base, "data": data or {}}


def test_offline_create_replay_conflict_and_tombstones(client, alice):
    acct_id, tx_id = str(uuid.uuid4()), str(uuid.uuid4())
    ops = [_op("accounts", acct_id, {"name": "Phone cash", "type": "cash"}),
           _op("transactions", tx_id, {"account_id": acct_id, "amount_cents": 450, "date": "2026-03-01",
                                       "kind": "expense", "description": "bus"})]
    r = alice.post("/sync/push", {"ops": ops}).json()["results"]
    assert [x["status"] for x in r] == ["ok", "ok"] and r[1]["version"] == 1

    # replaying the same ops (lost response, retry) is a no-op that returns the first result
    r2 = alice.post("/sync/push", {"ops": ops}).json()["results"]
    assert all(x["status"] == "ok" and x["replayed"] for x in r2)
    assert alice.get("/transactions").json()["total"] == 1

    # another device edits; ours (stale base_version) must be reported, not silently applied
    assert alice.patch(f"/transactions/{tx_id}", {"amount_cents": 500}).status_code == 200
    stale = _op("transactions", tx_id, {"account_id": acct_id, "amount_cents": 999, "date": "2026-03-01",
                                        "kind": "expense"}, base=1)
    r = alice.post("/sync/push", {"ops": [stale]}).json()["results"][0]
    assert r["status"] == "conflict" and r["server_row"]["amount_cents"] == 500 and r["server_row"]["version"] == 2
    # updating an existing row without a base_version is also refused
    r = alice.post("/sync/push", {"ops": [_op("transactions", tx_id, {"account_id": acct_id, "amount_cents": 1,
                                                                       "date": "2026-03-01", "kind": "expense"})]}).json()["results"][0]
    assert r["status"] == "conflict"
    # good update with the current version succeeds
    ok = _op("transactions", tx_id, {"account_id": acct_id, "amount_cents": 777, "date": "2026-03-01",
                                     "kind": "expense"}, base=2)
    assert alice.post("/sync/push", {"ops": [ok]}).json()["results"][0]["status"] == "ok"

    # delete → tombstone is delivered to pullers
    d = _op("transactions", tx_id, op="delete", base=3)
    assert alice.post("/sync/push", {"ops": [d]}).json()["results"][0]["status"] == "ok"
    pulled = alice.get("/sync/pull", params={"since": 0}).json()
    tomb = next(t for t in pulled["changes"]["transactions"] if t["id"] == tx_id)
    assert tomb["deleted"] is True and "amount_cents" not in tomb


def test_push_isolates_failures_per_op(client, alice, bob):
    acct = alice.account()
    foreign = str(uuid.uuid4())
    ops = [_op("transactions", str(uuid.uuid4()), {"account_id": acct["id"], "amount_cents": -1,
                                                   "date": "2026-01-01", "kind": "expense"}),     # invalid
           _op("transactions", str(uuid.uuid4()), {"account_id": acct["id"], "amount_cents": 5,
                                                   "date": "2026-01-01", "kind": "expense"}),     # fine
           _op("accounts", foreign, {"name": "ok"}),
           _op("transactions", "not-a-uuid", {})]
    r = alice.post("/sync/push", {"ops": ops}).json()["results"]
    assert [x["status"] for x in r] == ["error", "ok", "ok", "error"]
    assert r[0]["code"] == "validation_error" and r[3]["code"] == "invalid_id"
    # ids already used in another household are refused, not hijacked
    r = bob.post("/sync/push", {"ops": [_op("accounts", foreign, {"name": "steal"})]}).json()["results"][0]
    assert r["status"] == "error" and r["code"] == "id_conflict"
    # viewers can't write via sync either
    viewer = Session(client)
    add_member(alice, viewer, "viewer")
    r = viewer.on(alice).post("/sync/push", {"ops": [_op("accounts", str(uuid.uuid4()), {"name": "x"})]}).json()["results"][0]
    assert r["status"] == "error" and r["code"] == "forbidden"
    assert alice.post("/sync/push", {"ops": [_op("accounts", str(uuid.uuid4()), {})] * 201}).status_code == 422


def test_pull_cursor_pagination_and_privacy(client, alice, bob):
    add_member(alice, bob, "member")
    bob = bob.on(alice)
    shared, priv = alice.account("Joint"), bob.account("Bob only", private=True)
    for i in range(7):
        alice.tx(shared["id"], 100 + i, "2026-01-01")
    bob.tx(priv["id"], 1, "2026-01-01")

    seen, cursor, pages = [], 0, 0
    while True:
        p = alice.get("/sync/pull", params={"since": cursor, "limit": 3}).json()
        pages += 1
        for rows in p["changes"].values():
            seen += [r["id"] for r in rows]
        assert p["cursor"] >= cursor
        cursor = p["cursor"]
        if not p["has_more"]:
            break
        assert pages < 20
    assert len(seen) == len(set(seen)) == 1 + 7        # shared account + 7 transactions, no dupes
    assert priv["id"] not in seen
    # nothing new → empty page, cursor unchanged
    p = alice.get("/sync/pull", params={"since": cursor}).json()
    assert p["cursor"] == cursor and not p["has_more"] and all(not v for v in p["changes"].values())
    # bob sees his private data too
    all_bob = bob.get("/sync/pull", params={"since": 0, "limit": 1000}).json()["changes"]
    assert any(a["id"] == priv["id"] for a in all_bob["accounts"]) and len(all_bob["transactions"]) == 8
    # scheduled processing is visible to sync as ordinary changes
    _rule(alice, shared, start_date="2026-01-01", frequency="daily", end_date="2026-01-02")
    before = cursor
    process_due(date(2026, 6, 1), alice.hid)
    p = alice.get("/sync/pull", params={"since": before}).json()
    assert len(p["changes"]["transactions"]) == 2 and p["changes"]["recurring"]


def test_forecast_does_not_double_count_manual_lookalikes_of_rules(client, alice):
    from server.services.common import add_months_ym, month_bounds, ym_of
    acct = alice.account(opening_balance_cents=0)
    rent = alice.category("Rent")
    cur = ym_of(config.today())
    for back in (1, 2, 3):   # rent typed in by hand, plus 40.00 of genuinely variable spending
        d = month_bounds(add_months_ym(cur, -back))[0].isoformat()
        alice.tx(acct["id"], 150_000, d, category_id=rent["id"])
        alice.tx(acct["id"], 4_000, d, description="coffee")
    # before the rule exists, the rent counts as ordinary spending...
    before = alice.get("/reports/forecast", params={"months": 2}).json()
    assert before["assumptions"]["avg_monthly_variable_expense_cents"] == 154_000
    # ...once a rule for it exists, it is projected exactly and removed from the estimate
    _rule(alice, acct, start_date=(config.today() + timedelta(days=1)).isoformat(), amount_cents=150_000,
          category_id=rent["id"])
    after = alice.get("/reports/forecast", params={"months": 2}).json()
    assert after["assumptions"]["avg_monthly_variable_expense_cents"] == 4_000
    assert after["months"][1]["estimated_expense_cents"] == 4_000
