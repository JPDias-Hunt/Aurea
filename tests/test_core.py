"""Auth, authorization, validation and invariants."""
from conftest import PASSWORD, Session, add_member


def test_login_and_me(client, alice):
    r = client.post("/api/auth/login", json={"email": alice.email, "password": PASSWORD})
    assert r.status_code == 200
    me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {r.json()['token']}"}).json()
    assert me["email"] == alice.email and me["households"][0]["role"] == "owner"


def test_bad_login_is_generic_and_rate_limited(client, alice):
    for _ in range(8):
        r = client.post("/api/auth/login", json={"email": alice.email, "password": "wrong-password"})
        assert r.status_code == 401
    assert client.post("/api/auth/login", json={"email": alice.email, "password": PASSWORD}).status_code == 429
    # unknown email gets the same answer as a wrong password
    r = client.post("/api/auth/login", json={"email": "nobody@example.com", "password": "x"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_credentials"


def test_requires_auth(client, alice):
    assert client.get(alice.url("/accounts")).status_code == 401
    assert client.get(alice.url("/accounts"), headers={"Authorization": "Bearer junk"}).status_code == 401


def test_other_household_is_404(client, alice, bob):
    assert bob.c.get(alice.url("/accounts"), headers=bob.h).status_code == 404
    acct = alice.account()
    assert bob.c.get(alice.url(f"/accounts/{acct['id']}"), headers=bob.h).status_code == 404
    # bob's own household can't touch alice's row by guessing its id
    assert bob.patch(f"/accounts/{acct['id']}", {"name": "pwned"}).status_code == 404


def test_password_change_revokes_tokens(client, alice):
    old = alice.token
    import time; time.sleep(1.1)
    r = client.post("/api/auth/password", headers=alice.h,
                    json={"current_password": PASSWORD, "new_password": "another-long-password"})
    assert r.status_code == 204
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {old}"}).status_code == 401


def test_roles(client, alice, bob):
    acct = alice.account("Joint")
    add_member(alice, bob, "viewer")
    bob = bob.on(alice)
    # viewer can read but not write
    assert bob.get("/accounts").status_code == 200
    assert bob.post("/transactions", {"account_id": acct["id"], "amount_cents": 100, "date": "2026-01-01",
                                      "kind": "expense"}).status_code == 403
    assert alice.patch(f"/members/{bob.user_id}", {"role": "member"}).status_code == 200
    assert bob.post("/transactions", {"account_id": acct["id"], "amount_cents": 100, "date": "2026-01-01",
                                      "kind": "expense"}).status_code == 201
    # members can't manage shared accounts / categories / budgets or members
    assert bob.post("/accounts", {"name": "X"}).status_code == 403
    assert bob.post("/categories", {"name": "X", "kind": "expense"}).status_code == 403
    assert bob.post("/members", {"email": "a@b.co", "role": "member"}).status_code == 403


def test_private_accounts_are_invisible_to_others(client, alice, bob):
    add_member(alice, bob, "member")
    bob = bob.on(alice)
    secret = bob.account("Bob secret", private=True)
    shared = alice.account("Joint")
    bob.tx(secret["id"], 5000, "2026-02-01")
    alice.tx(shared["id"], 1000, "2026-02-01")
    # alice (owner!) can't see bob's private account, its transactions, or fetch them by id
    assert [a["name"] for a in alice.get("/accounts").json()["items"]] == ["Joint"]
    assert alice.get(f"/accounts/{secret['id']}").status_code == 404
    assert alice.get("/transactions").json()["total"] == 1
    assert alice.post("/transactions", {"account_id": secret["id"], "amount_cents": 1, "date": "2026-02-01",
                                        "kind": "expense"}).status_code == 422
    assert alice.delete(f"/accounts/{secret['id']}").status_code == 404
    # reports and balances exclude it for alice but include it for bob
    s = alice.get("/reports/summary", params={"from": "2026-02-01", "to": "2026-02-28"}).json()
    assert s["expense_cents"] == 1000
    s = bob.get("/reports/summary", params={"from": "2026-02-01", "to": "2026-02-28"}).json()
    assert s["expense_cents"] == 6000
    assert bob.get("/reports/summary", params={"from": "2026-02-01", "to": "2026-02-28", "scope": "mine"}
                   ).json()["expense_cents"] == 5000
    # an account can't switch between private and shared
    assert bob.patch(f"/accounts/{secret['id']}", {"private": False}).status_code == 422


def test_validation(client, alice):
    acct = alice.account()
    base = {"account_id": acct["id"], "amount_cents": 100, "date": "2026-01-01", "kind": "expense"}
    for bad in ({"amount_cents": 0}, {"amount_cents": -5}, {"amount_cents": 1.5}, {"amount_cents": "10"},
                {"amount_cents": 10**13}, {"kind": "transfer"}, {"date": "not-a-date"}, {"date": "1900-01-01"},
                {"account_id": "00000000-0000-0000-0000-000000000000"}):
        r = alice.post("/transactions", {**base, **bad})
        assert r.status_code == 422, (bad, r.text)
        assert "error" in r.json()


def test_mass_assignment_is_ignored(client, alice, bob):
    acct = alice.account()
    t = alice.post("/transactions", {"account_id": acct["id"], "amount_cents": 100, "date": "2026-01-01",
                                     "kind": "expense", "household_id": bob.hid, "version": 99, "seq": 1,
                                     "deleted_at": "2020-01-01T00:00:00", "created_by": bob.user_id}).json()
    assert t["version"] == 1 and not t["deleted"]
    assert alice.get(f"/transactions/{t['id']}").status_code == 200


def test_category_rules(client, alice):
    food = alice.category("Food")
    groceries = alice.category("Groceries", parent_id=food["id"])
    # only two levels
    assert alice.post("/categories", {"name": "Deep", "kind": "expense", "parent_id": groceries["id"]}).status_code == 422
    # subcategory kind must match parent
    assert alice.post("/categories", {"name": "Sal", "kind": "income", "parent_id": food["id"]}).status_code == 422
    # duplicate names (case-insensitive) conflict
    assert alice.post("/categories", {"name": "food", "kind": "expense"}).status_code == 409
    # kind is immutable
    assert alice.patch(f"/categories/{food['id']}", {"kind": "income"}).status_code == 422
    # can't delete a category that still has children
    assert alice.delete(f"/categories/{food['id']}").status_code == 409
    # transaction kind must match category kind
    acct = alice.account()
    r = alice.post("/transactions", {"account_id": acct["id"], "amount_cents": 1, "date": "2026-01-01",
                                     "kind": "income", "category_id": groceries["id"]})
    assert r.status_code == 422 and r.json()["error"]["code"] == "category_kind_mismatch"
    # deleting a category detaches its transactions rather than losing them
    t = alice.tx(acct["id"], 500, "2026-01-02", category_id=groceries["id"])
    assert alice.delete(f"/categories/{groceries['id']}").status_code == 204
    assert alice.get(f"/transactions/{t['id']}").json()["category_id"] is None


def test_delete_account_cascades(client, alice):
    acct = alice.account("Old")
    t = alice.tx(acct["id"], 100, "2026-01-01")
    assert alice.delete(f"/accounts/{acct['id']}").status_code == 204
    assert alice.get(f"/transactions/{t['id']}").status_code == 404
    assert alice.delete(f"/accounts/{acct['id']}").status_code == 204  # idempotent


def test_archived_account_rejects_new_activity(client, alice):
    acct = alice.account()
    assert alice.patch(f"/accounts/{acct['id']}", {"archived": True}).status_code == 200
    r = alice.post("/transactions", {"account_id": acct["id"], "amount_cents": 1, "date": "2026-01-01", "kind": "expense"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "account_archived"


def test_optimistic_concurrency_on_rest(client, alice):
    acct = alice.account()
    t = alice.tx(acct["id"], 100, "2026-01-01")
    assert alice.patch(f"/transactions/{t['id']}", {"amount_cents": 200}, params={"base_version": 1}).status_code == 200
    r = alice.patch(f"/transactions/{t['id']}", {"amount_cents": 300}, params={"base_version": 1})
    assert r.status_code == 409 and r.json()["error"]["server_row"]["amount_cents"] == 200


def test_transaction_filters_and_search(client, alice):
    acct = alice.account()
    alice.tx(acct["id"], 100, "2026-01-01", description="Coffee 50% off")
    alice.tx(acct["id"], 200, "2026-02-01", description="Rent")
    assert alice.get("/transactions", params={"q": "50%"}).json()["total"] == 1  # % is literal, not a wildcard
    assert alice.get("/transactions", params={"date_from": "2026-02-01"}).json()["total"] == 1
    assert alice.get("/transactions", params={"limit": 1}).json()["total"] == 2


def test_members_management(client, alice, bob):
    add_member(alice, bob, "admin")
    bob = bob.on(alice)
    assert alice.post("/members", {"email": bob.email, "role": "member"}).status_code == 409
    assert alice.post("/members", {"email": "ghost@example.com"}).status_code == 404
    # the owner can't be removed or demoted; a member may leave
    assert bob.delete(f"/members/{alice.user_id}").status_code == 409
    assert bob.delete(f"/members/{bob.user_id}").status_code == 204
    assert bob.get("/accounts").status_code == 404


def test_today_works_without_a_timezone_database(monkeypatch):
    """Windows ships no tz database: UTC and 'local' must not need one; bad names fail at startup."""
    import pytest
    from server import config

    def boom(name):
        raise config.ZoneInfoNotFoundError(name)
    monkeypatch.setattr(config, "ZoneInfo", boom)
    assert config.resolve_tz("") is None and config.resolve_tz("UTC") is config.timezone.utc
    assert config.resolve_tz("utc") is config.timezone.utc
    with pytest.raises(RuntimeError, match="tzdata"):
        config.resolve_tz("America/Sao_Paulo")
    assert config.today() is not None


def test_pages_that_depend_on_today_work_on_an_empty_account(client, alice):
    for p in ("/balances", "/reports/budget", "/reports/forecast", "/reports/monthly", "/reports/compare"):
        assert alice.get(p).status_code == 200, p
