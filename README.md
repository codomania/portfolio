# Portfolio dashboard

A private dashboard for all your investment accounts. It runs **on your own Mac**, and your holdings never leave it.
It shows net worth, allocation, live prices, alerts, rebalancing ideas, tax-loss harvesting, realized gains and a year-end checklist.

> A personal tool shared between friends, not financial advice. Check important numbers against your brokerage statements.

## Install (Mac, about 5 minutes)

1. **Get the code.** Open Terminal and run:

       git clone <this repo's URL> ~/Portfolio
       cd ~/Portfolio
       ./start.command

   If macOS asks to install the "command line developer tools" (for `git` or `python3`), click Install and run the commands again.
   Or click **Code → Download ZIP** on GitHub, unzip it into a folder, and run `./start.command` in that folder from Terminal.
   Double-clicking a downloaded `.command` file is blocked by macOS until you right-click it → Open once.
2. The first start takes about 30 seconds while it sets up a private Python environment in `.venv`. After that,
   the dashboard opens in your browser at **http://127.0.0.1:8765** with the **Setup guide**.
3. Leave the Terminal window open while you use the dashboard, and close it (or press Ctrl+C) to stop.
   Next time, double-click `start.command` again.

Needs Python 3.9 or newer (`python3 --version`); macOS's command line tools include it, or get it from python.org.

## Setup guide (in the app)

The guide opens on the first run and stays in the sidebar under **Setup guide**:

1. **Your targets:** % in stocks, % international, max in one company, and tax filing status.
2. **Add your accounts.** Use any mix of these three:
   - **Import CSV files.** Download a positions file from each brokerage and drop it in. Supported:
     **Fidelity**, **Schwab**, **Vanguard**, **E\*TRADE**, and any CSV with columns `account,symbol,quantity,cost_basis`
     (the guide has a template). Re-download every week or two, or after you trade; a newer file for an account replaces the older one.
   - **Sync automatically with SnapTrade (optional).** Create your own free SnapTrade Personal account at
     https://dashboard.snaptrade.com, connect your brokerages **there**, then paste your Client ID and Consumer key into the guide.
     The dashboard then refreshes about every 3 hours, and SnapTrade updates from brokerages about once a day.
     Not every brokerage connects; use CSV files for the ones that don't.
   - **Type them in.** Use this for a 401(k) with no export, RSUs, bank cash (`CASH`) and CDs (`CD`).
3. **Demo data (optional):** four made-up accounts, so you can explore every page before adding your own.

## Privacy and security

- Everything is stored in this folder: `portfolio.db`, `settings.json`, `manual_holdings.json`, `data/`, and `snaptrade.json` if you use SnapTrade.
  None of it is in git, and `.gitignore` keeps it that way. Back up the folder with Time Machine.
- The app talks to **Yahoo Finance** for prices (ticker symbols only) and, only if you connect it, to **SnapTrade** with your own keys.
  Nothing else is sent anywhere.
- The dashboard only accepts connections from this Mac. Phone access is off unless you turn it on (see below).
- SnapTrade keys are saved with owner-only permissions and can only be entered from the Mac itself.
  To stop syncing, click **Disconnect** in the guide, then delete the API key in SnapTrade.

## Updating

    cd ~/Portfolio && git pull

Then stop the dashboard and start it again. Your data isn't touched by updates.

## Day to day

- **Import / add & settings** (sidebar): import files, add or edit holdings, alert limits, app lock (PIN), and phone access.
- **Auto-import:** with this on (the default), exports you save to Downloads are picked up within about 20 seconds.
  macOS asks once to let Terminal read Downloads; click Allow.
- **Privacy mode:** the eye button hides every dollar amount.

## Pages

- **Overview:** net worth, today's and after-hours moves, movers, allocation vs your targets, holdings map.
- **Alerts:** concentration, drift from targets, drawdowns, earnings dates, maturities, tax-loss candidates, wash-sale conflicts, stale data.
- **Accounts / Holdings / Exposure / Performance:**
  - per-account and combined views;
  - look-through of your funds (real US/international split, biggest companies);
  - time-weighted return vs the S&P 500.
- **Rebalance:** tax-aware trades to reach your targets. It uses cash and swaps inside IRAs/HSAs first.
- **New cash:** enter an amount and an account; it suggests which funds to buy to move you toward your targets, steering around wash sales.
- **Location:** which kind of account (taxable / IRA / Roth) holds what, and swaps that keep the same mix with less tax.
- **Bonds & CDs:** your maturity ladder, what's coming due, and today's Treasury yields.
- **Performance → Scorecard / What you pay:** managed vs self-managed returns after fees against an index mix (needs SnapTrade trade history), fund expense ratios and advisory fees.
- **Projection / Stress test / Income:** Monte Carlo projection, 2008/COVID/AI-bust scenarios, estimated dividends and interest.
- **Tax harvest / Gains & tax / Year-end:**
  - loss candidates with replacement funds and a 31-day wash-sale tracker;
  - realized gains from your broker's gain/loss export with an estimated federal tax;
  - a year-end checklist against this year's IRS limits.

## Phone access (optional, Tailscale)

1. Install **Tailscale** on the Mac and your phone, and sign in to both with the same account.
2. In the dashboard: **Import / add → settings → Remote access via Tailscale**, then Save. **Restart the app.**
3. On the phone (Tailscale on), open the address shown there, then Share → Add to Home Screen.
   Set a PIN under **App lock** first.

Only your own Tailscale devices can connect. Never turn on Tailscale Funnel for this app.

## Advanced

- `./.venv/bin/python app.py --check` shows how each file was parsed.
- Using an AI coding agent (Claude Code etc.)? It should read `CLAUDE.md` first: architecture, test commands, and the rules that keep your data out of git.
- `--snaptrade-setup`, `--snaptrade-sync` and `--snaptrade-remove` do the same SnapTrade steps from Terminal.
- `--set-pin` and `--clear-pin` reset a forgotten PIN.
- **Always-on Linux server:** `install.sh` sets up an Ubuntu/Debian VM with a systemd service, Tailscale, a firewall and nightly backups.
  `make_vm_bundle.command` packs this folder, data included, for the move.
- Port: `PORTFOLIO_PORT=8800 ./start.command`.
