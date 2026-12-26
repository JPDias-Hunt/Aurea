#!/usr/bin/env python3
"""Ledger command-line client. Standard library only: runs on Windows, Linux and Android (Termux).

  fm.py login --server http://host:8000 --email you@example.com
  fm.py expense 12.50 -a Checking -c Food/Groceries -d "milk"
  fm.py list --month 2026-03
  fm.py budget | report | compare | forecast | import FILE | export | process
"""
import argparse
import getpass
import json
import mimetypes
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import date
from pathlib import Path

CONFIG = (Path(os.environ.get("APPDATA", "")) / "ledger" / "config.json" if os.name == "nt"
          else Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "ledger" / "config.json")


class CliError(Exception):
    pass


def load_cfg() -> dict:
    try:
        return json.loads(CONFIG.read_text())
    except (OSError, ValueError):
        return {}


def save_cfg(cfg: dict) -> None:
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(json.dumps(cfg, indent=2))
    try:
        CONFIG.chmod(0o600)  # the file holds a login token
    except OSError:
        pass


def request(cfg, method, path, body=None, query=None, raw=False, multipart=None):
    if not cfg.get("server"):
        raise CliError("Not logged in. Run: fm.py login --server URL --email EMAIL")
    url = cfg["server"].rstrip("/") + path
    if query:
        url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
    headers, data = {}, None
    if cfg.get("token"):
        headers["Authorization"] = "Bearer " + cfg["token"]
    if multipart:
        name, content = multipart
        boundary = uuid.uuid4().hex
        ctype = mimetypes.guess_type(name)[0] or "text/csv"
        data = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{Path(name).name}"\r\n'
                f"Content-Type: {ctype}\r\n\r\n").encode() + content + f"\r\n--{boundary}--\r\n".encode()
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    elif body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            payload = r.read()
            return payload if raw else (json.loads(payload) if payload else None)
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read())["error"]
            detail = "; ".join(f"{d['field']}: {d['message']}" for d in err.get("details", []))
            raise CliError(f"{err['message']} {detail}".strip())
        except (ValueError, KeyError):
            raise CliError(f"HTTP {e.code}")
    except urllib.error.URLError as e:
        raise CliError(f"Cannot reach {cfg['server']}: {e.reason}")


def hpath(cfg, p):
    if not cfg.get("household"):
        raise CliError("No household selected. Run: fm.py households, then fm.py use NAME")
    return f"/api/h/{cfg['household']}{p}"


def money(c):
    return f"{c / 100:,.2f}"


def to_cents(text: str) -> int:
    t = text.strip().replace(" ", "")
    if "," in t and "." in t:
        t = t.replace(".", "").replace(",", ".") if t.rfind(",") > t.rfind(".") else t.replace(",", "")
    else:
        t = t.replace(",", ".")
    try:
        cents = round(float(t) * 100)
    except ValueError:
        raise CliError(f"Invalid amount: {text}")
    if cents <= 0:
        raise CliError("Amount must be greater than zero.")
    return cents


def table(rows, headers, right=()):
    rows = [[str(c) for c in r] for r in rows]
    w = [max(len(h), *(len(r[i]) for r in rows)) if rows else len(h) for i, h in enumerate(headers)]
    fmt_row = lambda r: "  ".join(c.rjust(w[i]) if i in right else c.ljust(w[i]) for i, c in enumerate(r))
    print(fmt_row(headers)); print("  ".join("-" * x for x in w))
    for r in rows:
        print(fmt_row(r))


def lookup(items, name, what, key="name"):
    hits = [i for i in items if i[key].lower() == name.lower()]
    if not hits:
        raise CliError(f"No {what} named '{name}'. Available: {', '.join(i[key] for i in items) or '(none)'}")
    return hits[0]


def find_category(cfg, path, kind):
    cats = request(cfg, "GET", hpath(cfg, "/categories"), query={"limit": 500})["items"]
    byid = {c["id"]: c for c in cats}
    want = [p.strip().lower() for p in path.split("/")]
    for c in cats:
        if c["kind"] != kind:
            continue
        parent = byid.get(c.get("parent_id"))
        have = [parent["name"].lower(), c["name"].lower()] if parent else [c["name"].lower()]
        if have == want:
            return c["id"]
    raise CliError(f"No {kind} category '{path}'. Use Parent or Parent/Child as shown by: fm.py categories")


# ------------------------------------------------------------------ commands
def cmd_login(a, cfg):
    cfg = {**cfg, "server": a.server or cfg.get("server")}
    if not cfg["server"]:
        raise CliError("--server is required the first time.")
    email = a.email or input("Email: ")
    password = os.environ.get("FM_PASSWORD") or getpass.getpass("Password: ")
    body = {"email": email, "password": password}
    if a.register:
        body["name"] = a.name or input("Your name: ")
    r = request({**cfg, "token": None}, "POST", "/api/auth/register" if a.register else "/api/auth/login", body)
    cfg["token"] = r["token"]
    me = request(cfg, "GET", "/api/auth/me")
    cfg["household"] = cfg.get("household") if any(h["id"] == cfg.get("household") for h in me["households"]) else me["households"][0]["id"]
    save_cfg(cfg)
    print(f"Signed in as {me['name']} <{me['email']}>. Household: "
          f"{next(h['name'] for h in me['households'] if h['id'] == cfg['household'])}")


def cmd_households(a, cfg):
    me = request(cfg, "GET", "/api/auth/me")
    for h in me["households"]:
        print(("* " if h["id"] == cfg.get("household") else "  ") + f"{h['name']}  [{h['role']}, {h['currency']}]  {h['id']}")


def cmd_use(a, cfg):
    me = request(cfg, "GET", "/api/auth/me")
    h = next((h for h in me["households"] if a.name.lower() in (h["name"].lower(), h["id"])), None)
    if not h:
        raise CliError("No such household.")
    cfg["household"] = h["id"]; save_cfg(cfg); print("Using", h["name"])


def cmd_accounts(a, cfg):
    if a.add:
        r = request(cfg, "POST", hpath(cfg, "/accounts"), {"name": a.add, "type": a.type, "private": a.private,
                                                           "opening_balance_cents": round(float(a.opening) * 100)})
        print("Created", r["name"]); return
    bal = request(cfg, "GET", hpath(cfg, "/balances"))
    table([(i["name"], i["type"], "private" if i["private"] else "shared", money(i["balance_cents"])) for i in bal["items"]],
          ["Account", "Type", "Visibility", "Balance"], right=(3,))
    print(f"\nTotal: {money(bal['total_cents'])}")


def cmd_categories(a, cfg):
    if a.add:
        kind = "income" if a.income else "expense"
        parent = find_category(cfg, a.parent, kind) if a.parent else None
        r = request(cfg, "POST", hpath(cfg, "/categories"), {"name": a.add, "kind": kind, "parent_id": parent})
        print("Created", r["name"]); return
    cats = request(cfg, "GET", hpath(cfg, "/categories"), query={"limit": 500})["items"]
    for kind in ("expense", "income"):
        print(kind.upper())
        for t in (c for c in cats if c["kind"] == kind and not c["parent_id"]):
            print("  " + t["name"])
            for s in (c for c in cats if c["parent_id"] == t["id"]):
                print("      " + s["name"])


def add_tx(a, cfg, kind):
    accts = request(cfg, "GET", hpath(cfg, "/accounts"), query={"limit": 500})["items"]
    acct = lookup([x for x in accts if not x["archived"]], a.account, "account") if a.account else \
        next(iter([x for x in accts if not x["archived"]]), None)
    if acct is None:
        raise CliError("No account yet. Create one: fm.py accounts --add Checking")
    body = {"account_id": acct["id"], "kind": kind, "amount_cents": to_cents(a.amount), "date": a.date or date.today().isoformat(),
            "description": a.description or "", "category_id": find_category(cfg, a.category, kind) if a.category else None}
    # Client-chosen id + create-only: a retry after a dropped connection can't create a duplicate.
    body["id"] = str(uuid.uuid4())
    r = request(cfg, "POST", hpath(cfg, "/transactions"), body)
    print(f"Recorded {kind} {money(r['amount_cents'])} on {r['date']} ({acct['name']})")


def cmd_list(a, cfg):
    month = a.month or date.today().strftime("%Y-%m")
    y, m = map(int, month.split("-"))
    last = (date(y + (m == 12), m % 12 + 1, 1) - date.resolution).isoformat()
    r = request(cfg, "GET", hpath(cfg, "/transactions"), query={"date_from": f"{month}-01", "date_to": last, "limit": a.limit, "q": a.search})
    accts = {x["id"]: x["name"] for x in request(cfg, "GET", hpath(cfg, "/accounts"), query={"limit": 500})["items"]}
    table([(t["date"], ("+" if t["kind"] == "income" else "-") + money(t["amount_cents"]), accts.get(t["account_id"], "?"), t["description"]) for t in r["items"]],
          ["Date", "Amount", "Account", "Description"], right=(1,))
    print(f"\n{len(r['items'])} of {r['total']} shown")


def cmd_budget(a, cfg):
    r = request(cfg, "GET", hpath(cfg, "/reports/budget"), query={"month": a.month})
    table([(i["category"], money(i["budget_cents"]), money(i["spent_cents"]), money(i["remaining_cents"]), f"{i['used_pct']}%" if i["used_pct"] is not None else "-", i["status"]) for i in r["items"]],
          ["Category", "Budget", "Spent", "Left", "Used", "Status"], right=(1, 2, 3, 4))
    print(f"\n{r['month']}: budget {money(r['total_budget_cents'])}, spent {money(r['total_spent_cents'])}, left {money(r['total_remaining_cents'])}")


def cmd_report(a, cfg):
    month = a.month or date.today().strftime("%Y-%m")
    y, m = map(int, month.split("-"))
    last = (date(y + (m == 12), m % 12 + 1, 1) - date.resolution).isoformat()
    r = request(cfg, "GET", hpath(cfg, "/reports/summary"), query={"from": f"{month}-01", "to": last})
    print(f"{month}: income {money(r['income_cents'])}  expenses {money(r['expense_cents'])}  net {money(r['net_cents'])}\n")
    for t in r["expenses_by_category"]:
        print(f"  {t['name']:<24}{money(t['total_cents']):>14}  {t['share'] * 100:5.1f}%")
        for c in t["children"]:
            print(f"      {c['name']:<20}{money(c['total_cents']):>14}")


def cmd_compare(a, cfg):
    r = request(cfg, "GET", hpath(cfg, "/reports/compare"), query={"a": a.a, "b": a.b})
    print(f"{r['month_a']} -> {r['month_b']}")
    for label, k in (("Income", "income_cents"), ("Expenses", "expense_cents"), ("Net", "net_cents")):
        t = r["totals"][k]
        pct = "n/a" if t["delta_pct"] is None else f"{t['delta_pct']:+.1f}%"
        print(f"  {label:<10}{money(t['a_cents']):>14}{money(t['b_cents']):>14}{money(t['delta_cents']):>14}  {pct}")
    print("\nBiggest expense changes:")
    table([(x["name"], money(x["a_cents"]), money(x["b_cents"]), money(x["delta_cents"]), "n/a" if x["delta_pct"] is None else f"{x['delta_pct']:+.1f}%") for x in r["expense_by_category"][:10]],
          ["Category", r["month_a"], r["month_b"], "Change", "%"], right=(1, 2, 3, 4))


def cmd_forecast(a, cfg):
    r = request(cfg, "GET", hpath(cfg, "/reports/forecast"), query={"months": a.months})
    print(f"Starting balance {money(r['starting_balance_cents'])} as of {r['as_of']}")
    table([(m["month"], money(m["income_cents"]), money(m["expense_cents"]), money(m["net_cents"]), money(m["end_balance_cents"]) + (" !" if m["negative"] else "")) for m in r["months"]],
          ["Month", "In", "Out", "Net", "End balance"], right=(1, 2, 3, 4))
    print("\n" + r["assumptions"]["note"])


def cmd_import(a, cfg):
    content = Path(a.file).read_bytes()
    q = {"date_format": a.date_format, "decimal": a.decimal, "dry_run": str(a.dry_run).lower()}
    if a.account:
        accts = request(cfg, "GET", hpath(cfg, "/accounts"), query={"limit": 500})["items"]
        q["default_account_id"] = lookup(accts, a.account, "account")["id"]
    r = request(cfg, "POST", hpath(cfg, "/csv/import") + "?" + urllib.parse.urlencode(q), multipart=(a.file, content))
    print(("PREVIEW (nothing saved): " if r["dry_run"] else "") + f"{r['imported']} imported, {r['duplicates_skipped']} already present, "
          f"{r['categories_created']} categories created, {r['error_count']} problem rows")
    for e in r["errors"]:
        print(f"  line {e['line']}: {e['message']}")
    return 1 if r["error_count"] else 0


def cmd_export(a, cfg):
    data = request(cfg, "GET", hpath(cfg, "/csv/export"), query={"from": a.date_from, "to": a.date_to}, raw=True)
    if a.output == "-":
        sys.stdout.buffer.write(data)
    else:
        Path(a.output).write_bytes(data); print(f"Wrote {a.output} ({len(data)} bytes)")


def cmd_process(a, cfg):
    r = request(cfg, "POST", hpath(cfg, "/recurring/process"))
    print(f"{r['created']} transaction(s) generated from {r['rules_due']} due rule(s).")


def build_parser():
    p = argparse.ArgumentParser(prog="fm.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = p.add_subparsers(dest="cmd", required=True)
    s = sp.add_parser("login"); s.add_argument("--server"); s.add_argument("--email"); s.add_argument("--register", action="store_true"); s.add_argument("--name"); s.set_defaults(fn=cmd_login)
    sp.add_parser("households").set_defaults(fn=cmd_households)
    s = sp.add_parser("use"); s.add_argument("name"); s.set_defaults(fn=cmd_use)
    s = sp.add_parser("accounts"); s.add_argument("--add"); s.add_argument("--type", default="checking"); s.add_argument("--private", action="store_true"); s.add_argument("--opening", default="0"); s.set_defaults(fn=cmd_accounts)
    s = sp.add_parser("categories"); s.add_argument("--add"); s.add_argument("--parent"); s.add_argument("--income", action="store_true"); s.set_defaults(fn=cmd_categories)
    for kind in ("expense", "income"):
        s = sp.add_parser(kind); s.add_argument("amount"); s.add_argument("-a", "--account"); s.add_argument("-c", "--category"); s.add_argument("-d", "--description"); s.add_argument("--date")
        s.set_defaults(fn=lambda a, cfg, k=kind: add_tx(a, cfg, k))
    s = sp.add_parser("list"); s.add_argument("--month"); s.add_argument("--limit", type=int, default=30); s.add_argument("-q", "--search"); s.set_defaults(fn=cmd_list)
    s = sp.add_parser("budget"); s.add_argument("--month", default=date.today().strftime("%Y-%m")); s.set_defaults(fn=cmd_budget)
    s = sp.add_parser("report"); s.add_argument("--month"); s.set_defaults(fn=cmd_report)
    s = sp.add_parser("compare"); s.add_argument("a", metavar="MONTH_A"); s.add_argument("b", metavar="MONTH_B"); s.set_defaults(fn=cmd_compare)
    s = sp.add_parser("forecast"); s.add_argument("--months", type=int, default=6); s.set_defaults(fn=cmd_forecast)
    s = sp.add_parser("import"); s.add_argument("file"); s.add_argument("--account"); s.add_argument("--date-format", default="%Y-%m-%d"); s.add_argument("--decimal", default="."); s.add_argument("--dry-run", action="store_true"); s.set_defaults(fn=cmd_import)
    s = sp.add_parser("export"); s.add_argument("-o", "--output", default="transactions.csv"); s.add_argument("--from", dest="date_from"); s.add_argument("--to", dest="date_to"); s.set_defaults(fn=cmd_export)
    sp.add_parser("process").set_defaults(fn=cmd_process)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args, load_cfg()) or 0
    except CliError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
