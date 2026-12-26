# Ledger — self-hosted household finance manager

One small server holds the data. Windows, Linux and Android devices talk to it over HTTP.

| Piece | What it is | Runs on |
|---|---|---|
| **Server** (`server/`) | FastAPI + SQLite. REST API, sync endpoints, scheduled processing. | Any machine with Python 3.11+ (PC, Raspberry Pi, VPS, Docker) |
| **Web app** (`web/`) | Installable PWA served by the server. Responsive; works offline for new transactions. | Windows / Linux (Chrome, Edge, Firefox) and Android (Chrome → *Install app*) |
| **CLI** (`cli/fm.py`) | Standard-library-only command line client. | Windows, Linux, Android via Termux |

## Just run it on this computer (no server)

```bash
./local.sh            # Linux / macOS / Termux      (Windows: double-click local.bat)
# or, if you've already installed requirements.txt:  python local.py
```

It starts a small background process that only your own computer can reach (`127.0.0.1`), keeps your data in a per-user folder (printed on start; `%LOCALAPPDATA%\Ledger` on Windows, `~/.local/share/ledger` elsewhere) and opens the app in your browser. Running it again just reopens the existing instance. Press Ctrl+C in the window to stop. Recurring transactions are processed whenever the app is running, and any missed days are back-filled the next time you start it.

The first time, click **Create an account** (your email and a password are stored only on this computer). To move to a real server later, copy that data folder to the server's `FM_DATA_DIR`.

## Quick start (server for several devices)

```bash
./run.sh            # Linux / macOS / Termux      (Windows: run.bat)
# or: docker compose up -d
```

Open <http://localhost:8000>, create an account (the first user is always allowed), add an account and a few categories, and start recording.

To use it from other devices, open `http://<server-ip>:8000` on the same network. **Installing the web app on Android/Windows and offline mode require HTTPS** (browsers only allow service workers on `https://` or `localhost`). Easiest options: a reverse proxy with a certificate (Caddy, nginx), or a private network such as Tailscale with `tailscale serve`.

### Configuration (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `FM_DATA_DIR` | `./data` | Database and generated secret key live here — **back this up** |
| `FM_TIMEZONE` | *(this computer's clock)* | Defines "today" for recurring processing, budgets and forecasts. Set it on servers/Docker (e.g. `America/Sao_Paulo`); the container default is UTC |
| `FM_ALLOW_REGISTRATION` | `1` | Set `0` to close sign-up once everyone has an account; add users with `python -m server.manage create-user` |
| `FM_SCHEDULER_INTERVAL` | `3600` | Seconds between scheduled-processing runs |
| `FM_SECRET_KEY` | generated | Token signing key (otherwise created in `FM_DATA_DIR/secret.key`) |
| `FM_TOKEN_TTL_HOURS` | `336` | Login lifetime |
| `FM_MAX_UPLOAD_BYTES`, `FM_MAX_IMPORT_ROWS` | 5 MB, 50 000 | CSV import limits |

## Features and where they live

- **Income & expense tracking** — transactions with account, category, date, description. Amounts are stored as integer cents (no floating-point money).
- **Categories & subcategories** — two levels (Parent › Child), separate trees for income and expense; a transaction's type must match its category's type (enforced by the database).
- **Monthly budgets** — per category and month. A budget on a parent covers its subcategories (setting both for the same month is rejected to prevent double counting). *Copy from last month* in one click.
- **Recurring transactions** — daily / weekly / monthly / yearly with an interval ("every 2 weeks"), optional end date. Month-end dates are clamped without drifting (Jan 31 → Feb 28 → Mar 31).
- **Scheduled processing** — a background job generates due transactions at startup and every hour. It is **catch-up safe** (missed days are back-filled after downtime) and **idempotent** (a unique database constraint makes duplicates impossible, even if two runs overlap). A generated transaction you delete is never regenerated. *Run now* is available in the UI, CLI and API; `/healthz` reports the last successful run.
- **Reports** — summary with category/subcategory breakdown, 12-month trend, account balances.
- **Monthly comparisons** — any month vs any month, per category and in total, with change and percentage.
- **Forecasting** — month-by-month projected balance. Recurring rules and future-dated entries are projected **exactly**; everything else uses the average of the last three full months. Manual entries that match a rule (same account, amount, category) are treated as that rule, never double counted. The assumptions are returned with the numbers, and months projected below zero are flagged.
- **CSV import/export** — export opens cleanly in Excel (UTF-8 BOM) and neutralises spreadsheet formula injection. Import accepts `,` `;` or tab delimiters, `1.234,56` or `1,234.56` numbers, any of three date formats, English or Portuguese headers, and unknown rows are reported by line number instead of aborting. **Preview** (dry run) shows what would happen; re-importing the same file is safe (existing rows are skipped, genuine repeats are kept).
- **Multi-user** — users belong to *households* with roles: `owner`, `admin` (accounts, categories, budgets, members), `member` (transactions, recurring), `viewer` (read-only). Any member can also create **private accounts** that nobody else — not even the owner — can see; their transactions are excluded from everyone else's reports, balances, exports and sync. One user can belong to several households.
- **Cross-device sync** — see below.

## How devices communicate

All clients use the same HTTP API (`/docs` serves interactive OpenAPI documentation). For offline-capable clients there is a delta-sync protocol:

```
GET  /api/h/{hid}/sync/pull?since=<cursor>&limit=500
     → {cursor, has_more, changes: {accounts, categories, budgets, recurring, transactions}}
POST /api/h/{hid}/sync/push   {ops: [{op_id, table, op: "upsert"|"delete", id, base_version, data}]}
     → {results: [{op_id, status: "ok"|"conflict"|"error", ...}]}
```

- Every row has a client-generatable UUID, a `version`, and a per-household `seq`. Pull everything after your saved `cursor`; deletions arrive as tombstones (`deleted: true`).
- **Idempotent pushes:** each op carries an `op_id`. If a response is lost and the client retries, the server recognises the `op_id` and returns the original result instead of applying it twice.
- **Conflicts are never silently overwritten:** an update sends the `base_version` it was based on; if the server row moved on you get `conflict` plus the server's row and decide what to keep. One bad op never blocks the others in a batch.
- Push first, then pull. Order ops so accounts/categories precede the transactions that use them.

The bundled web app uses this for **adding transactions offline** (queued on the device, sent when the connection returns). Other edits require a connection.

## Command line

```bash
python cli/fm.py login --server https://ledger.example.com --email you@example.com
python cli/fm.py accounts --add Checking --opening 1500
python cli/fm.py categories --add Food ; python cli/fm.py categories --add Groceries --parent Food
python cli/fm.py expense 23.90 -a Checking -c Food/Groceries -d "milk"
python cli/fm.py list --month 2026-03 ; python cli/fm.py budget ; python cli/fm.py report
python cli/fm.py compare 2026-02 2026-03 ; python cli/fm.py forecast --months 12
python cli/fm.py import bank.csv --account Checking --date-format %d/%m/%Y --decimal , --dry-run
python cli/fm.py export -o all.csv ; python cli/fm.py process
```

On Android, install Termux and run the same commands. The token is saved with owner-only permissions in `~/.config/ledger/config.json` (`%APPDATA%\ledger` on Windows). Set `FM_PASSWORD` to avoid the password prompt in scripts.

## Operations

- **Backups:** `python -m server.manage backup /path/backup.db` makes a consistent copy while the server runs. Also keep `secret.key`/`FM_SECRET_KEY` if you want existing logins to survive a restore.
- **Health:** `GET /healthz` → 200 `ok`, or 503 `degraded` if the database is unreachable or the scheduler hasn't succeeded in 3 intervals. Logs are JSON lines on stderr with a request id (also returned as `X-Request-ID`).
- **Tests:** `pip install -r requirements-dev.txt && pytest` (37 tests covering permissions, privacy, validation, recurrence, budgets, reports, forecast, CSV and sync).

## Design notes and known limits

- **One server process, SQLite (WAL).** Right for a household (tested with 20 concurrent clients, 500 writes, zero errors). Run a single worker; the scheduler and the sync cursor guarantee both assume one writer. Scaling beyond that means moving to PostgreSQL, which touches `db.py` and the sequence allocator.
- **Schema changes:** tables are created on first start (`create_all`). There is no migration tool yet; add Alembic before the first schema change you need to apply to existing data.
- **Deleted rows are kept as tombstones** so offline devices learn about deletions. They are not purged, so a device offline for months still syncs correctly; this costs a little space.
- **Tokens** are stateless JWTs (14 days). *Sign out everywhere* and *change password* invalidate all of them. Failed logins are rate-limited per IP+email in memory (resets on restart).
- **Multi-currency** is per household (one currency each); there are no transfers between accounts or currency conversion. Record a transfer as an expense in one account and income in the other.
- **Offline editing** in the web app covers *new* transactions only. Editing or deleting offline would need conflict UI; the server side (`base_version`, tombstones) already supports it.
- **Native Android app** is not included: the installable PWA covers Android today. The sync API above is what a native or Flutter client would use.
