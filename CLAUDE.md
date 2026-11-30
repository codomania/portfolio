# CLAUDE.md – notes for AI coding agents

A personal portfolio dashboard: a Python standard-library HTTP server (`app.py`) plus a single-page vanilla-JS UI
(`dashboard.html`). It runs on the user's own computer (Mac, or an always-on Linux VM) and reads their brokerage data
from CSV exports, SnapTrade, or hand-entered holdings. Users are individual investors, often not developers.

## Ground rules (read first)

- **The user's financial data must never leave their machine or enter git.** Data lives in gitignored files
  (`portfolio.db`, `settings.json`, `manual_holdings.json`, `auth.json`, `snaptrade.json`, `snaptrade_state.json`,
  `notified.json`, `data/`, `inbox/`, …). Never `git add -f` them, never paste their contents into commits, issues,
  examples, tests or docs. Use made-up accounts (`Demo Brokerage …1111`) in examples.
- Don't hard-code anything about one person: no real account numbers or names, employers, tickers they hold,
  targets, income, state of residence. Anything personal is a setting with a neutral default.
- Before committing, run `python3 tools/leak_check.py --staged` (install it as the pre-commit hook – see the file's
  docstring). It derives the user's account numbers/names from their local data and blocks matching text.
- Never read or print `snaptrade.json` or `auth.json` (API keys, PIN hash). Never type a user's PIN or brokerage
  password anywhere. SnapTrade keys are entered by the user in the Setup guide or with `--snaptrade-setup`.
- Don't add network calls to new services. Today the app only talks to Yahoo Finance (ticker symbols) and,
  if the user connected it, SnapTrade with their own keys.
- Not financial advice: UI text states facts and estimates, not recommendations.

## Run & test

```
./start.command                                # creates .venv (yfinance), opens http://127.0.0.1:8765
PORTFOLIO_MOCK=1 python3 app.py --no-browser   # no network: fake quotes/fund data, good for UI work and tests
python3 app.py --check                         # parse every CSV and print positions, then exit
PORTFOLIO_PORT=8801 …                          # second instance on another port (separate data only if run from a copy)
```

- Use a **scratch copy** of the folder for experiments (`cp *.py dashboard.html /tmp/pt/`) so the user's
  `portfolio.db` isn't touched. Demo data: `POST /api/demo {"on": true}` (and `false` to remove it and its history).
- POST requests need the header `X-Portfolio: 1` (CSRF guard), e.g.
  `curl -H 'X-Portfolio: 1' -H 'Content-Type: application/json' -d '{"on":true}' localhost:8765/api/demo`.
- Python **3.9+** (macOS's system python3 is 3.9): no `match`, no `X | Y` types at runtime, no PEP 701 f-strings
  (no reused quotes inside f-string braces). Check with `python3.9 -m py_compile *.py` when possible.
- Only third-party dependency: `yfinance` (requirements.txt). Keep everything else standard library.
- UI checks: Playwright/Chromium screenshots of `http://127.0.0.1:<port>/#/<view>` at 1280px and 390px wide;
  watch the console for errors.

## Versioning & deploy

- Bump **both** `VERSION` in `app.py` and `APP_VERSION` in `dashboard.html` on every user-visible change. An open tab
  reloads itself once when the server is newer; if the server is older than the page it shows a "restart the app" banner.
- After changing Python code the server must be restarted (`Ctrl+C` + `./start.command`, or
  `sudo systemctl restart portfolio` on a Linux VM installed with `install.sh`). `dashboard.html` is re-read per request.
- Users update with `git pull`; data files are untouched by updates. Keep file formats backward compatible (new
  settings keys get defaults in `load_settings()`; DB changes go in `DB.__init__` as additive migrations).

## Layout

| File | What it does |
|---|---|
| `app.py` | HTTP server, CSV parsers, quotes (yfinance), `build()` that assembles everything the page shows, settings, manual holdings, import/auto-import, SnapTrade glue, auth (PIN / Tailscale), CLI flags |
| `dashboard.html` | The whole UI: CSS, markup and JS in one file. Hash routes `#/overview`, `#/alerts`, `#/holdings`, `#/allocation` (exposure, location, crash card), `#/ladder` (bonds, CDs & cash), `#/performance` (+ scorecard, fees, income), `#/invest` (new cash + rebalance), `#/harvest`, `#/taxyear` (realized gains & tax), `#/setup`. Old route names redirect via `OLD` |
| `db.py` | SQLite (`portfolio.db`): `account_daily`, `snapshots`, `exports`, `export_positions`, `changes`, `bench`, `activities` |
| `alerts.py` | Pure `compute()` → alert list (risk, drift, calendar, tax, stale data). `DEFAULTS` = alert settings |
| `planner.py` | Pure functions: rebalance plan (tax-aware), income estimate, account types, new-cash suggestion, asset-location grid + opportunities, bond/CD ladder, fees |
| `scorecard.py` | Managed vs self-managed returns after fees vs a same-mix index benchmark: rebuilds past account values from trade history + Yahoo closes (Modified Dietz), background thread, cached in `scorecard_cache.json` |
| `harvest.py` | Tax-loss-harvest candidates, replacement pairs, wash-sale checks |
| `realized.py` | Realized gain/loss + tax-summary parsers, federal tax estimate (brackets by year/filing status) |
| `exposure.py` | Look-through of funds (Yahoo top holdings/sectors, cached weekly in `fund_data.json`) |
| `snaptrade.py` | SnapTrade Personal API client (HMAC-signed), writes one CSV per brokerage into `data/snaptrade/` |
| `backup.py`, `install.sh`, `make_vm_bundle.command` | Linux-VM install (systemd, Tailscale, firewall), nightly DB backup |
| `tools/leak_check.py` | Pre-commit / pre-push check against the user's own personal terms |

## How data flows

1. **Sources → positions.** Every CSV in `data/` (+ `data/snaptrade/`, `data/demo/`) is parsed by `parse_file()`
   → `_parse_rows()`, which detects the format: SnapTrade marker → Vanguard → Schwab → Fidelity → E*TRADE →
   generic (`account,symbol,quantity,cost_basis`, optional description/price/value). Each parser returns dicts:
   `broker, account, symbol, desc, qty, cost (total), csv_price, csv_value, cash, option, fixed (bond/CD), unlisted`.
   Manual holdings (`manual_holdings.json`) are merged in. **Newest file wins per account**, so re-importing never
   double counts. Account names end in `…NNNN` (last 4 digits) – SnapTrade accounts are matched to existing ones by
   those digits (`known_accounts()`, `snaptrade.match_by_name`).
2. **Quotes.** yfinance, refreshed every 60 s, including pre/post-market. Funds without a ticker (529 portfolios,
   401(k) trusts) are priced from the export and estimated between exports via a proxy ETF mix.
3. **`build()`** produces the JSON for `GET /api/data`: `positions` (one row per holding per account with
   `value, cost, gain, day, ext_move, sector` (asset class), `stress`, …), `alerts`, `plan`, `harvest`, `gains`,
   `history`, `perf`, `exposure`, `income`, `snaptrade`, `settings`, `setup`, `lock`. It also writes the day's
   snapshot to the DB and sends notifications for new alerts.
4. **The page** fetches `/api/data`, then `render()` draws the current view. Writes go through `api(path, body)`
   (POST with `X-Portfolio: 1`).

## Adding a broker CSV format

Add `parse_<broker>(rows, …)` next to the others in `app.py`, return the dict shape above (`cost` = total cost,
cash/money-market lines as `symbol="CASH", cash=True`), add a detection rule in `_parse_rows()` **before** the
generic fallback (and before E*TRADE if its header could match there), add the filename pattern to `WATCH_RE` for
auto-import, and mention it in the Setup guide (`renderSetup()` in `dashboard.html`) and README. Test with a
synthetic sample file – never commit a real export.

## Security model

- Binds `127.0.0.1` unless remote access is on (`settings.alerts.phone_access` or env `PORTFOLIO_REMOTE=1`); then
  only loopback and Tailscale addresses (100.64.0.0/10, fd7a:115c:a1e0::/48) are allowed (`client_allowed()`).
- Optional PIN for non-local devices (`auth.json`, salted hash, rate-limited); trusted Tailscale devices can skip it.
- Endpoints that set secrets (`/api/snaptrade/keys`, `/api/snaptrade/remove`) are **local-only** (`is_local()`).
- Never weaken these, add CORS, or expose the app publicly (no Tailscale Funnel, no port forwarding).

## UI conventions

- One file, no framework, no build step. Helpers: `$`, `esc` (always escape user/broker text), `usd`, `sgn`,
  `pct`, `sum`, `api`, `setMsg`, `hoverTips`. Colors via CSS variables (light/dark themes); `PRIV` hides amounts.
- New page: add a `<section … data-view="name" hidden>`, a sidebar link with `data-nav`, the name in `VIEWS`
  (and `GROUPS` for the phone tab bar), and a render function called from `render()` / `showView()`.
- Keep text plain and short; amounts formatted with `usd()`; estimates labelled as estimates.

## Domain notes

- Asset classes come from `asset_class()` (keywords in Yahoo category/name/description). Allocation targets:
  `alerts.stock_pct` (% of everything in stocks) and `alerts.intl_pct` (% of stocks that is international).
- Tax-advantaged detection (`is_ira` in app.py, `is_taxable` in alerts.py) is by account-name keywords (IRA, Roth, 401(k),
  HSA, 529…). Wash-sale logic must treat IRA purchases as permanent disallowance.
- Bonds/CDs: quantities come in mixed units (face dollars vs $100 units) – use `planner.bond_face()` / `scorecard.face()`, never `qty` directly.
- Wash-sale safety: anything that suggests buys must avoid `harvest_syms` (harvestable losses, recorded harvests and loss sales found in the trade history within 30 days).
- IRS limits/brackets are per tax year (`realized.py`, `LIMITS` in dashboard.html) – update them each January.
