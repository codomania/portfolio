"""SQLite storage: portfolio.db in the app folder.

Tables
  account_daily     one value per account per day (drives the net-worth chart)
  snapshots         every holding per account per day: qty, price, value, cost
  exports           every broker export processed (file, export date/time)
  export_positions  the holdings inside each export (raw archive)
  changes           buys/sells detected by comparing consecutive exports per account
  activities        exact transactions from SnapTrade (buys, sells, dividends, reinvestments, fees …)
"""
import json
import sqlite3
import threading
from datetime import date
from pathlib import Path

_lock = threading.Lock()
SCHEMA = """
CREATE TABLE IF NOT EXISTS account_daily (
  date TEXT NOT NULL, account TEXT NOT NULL, value REAL NOT NULL, PRIMARY KEY (date, account));
CREATE TABLE IF NOT EXISTS snapshots (
  date TEXT NOT NULL, account TEXT NOT NULL, symbol TEXT NOT NULL, name TEXT, asset_class TEXT,
  qty REAL, price REAL, value REAL, cost REAL, source TEXT, PRIMARY KEY (date, account, symbol));
CREATE TABLE IF NOT EXISTS exports (
  file TEXT PRIMARY KEY, size INTEGER, mtime REAL, data_date TEXT, data_time TEXT, processed_at TEXT,
  accounts INTEGER, positions INTEGER);
CREATE TABLE IF NOT EXISTS export_positions (
  file TEXT NOT NULL, account TEXT NOT NULL, symbol TEXT NOT NULL, name TEXT, qty REAL, price REAL,
  value REAL, cost REAL, PRIMARY KEY (file, account, symbol));
CREATE TABLE IF NOT EXISTS changes (
  date TEXT NOT NULL, account TEXT NOT NULL, symbol TEXT NOT NULL, name TEXT, kind TEXT,
  qty_before REAL, qty_after REAL, qty_delta REAL, approx_value REAL, file TEXT,
  PRIMARY KEY (file, account, symbol));
CREATE TABLE IF NOT EXISTS bench (
  date TEXT NOT NULL, symbol TEXT NOT NULL, close REAL, PRIMARY KEY (date, symbol));
CREATE TABLE IF NOT EXISTS activities (
  id TEXT PRIMARY KEY, account TEXT NOT NULL, date TEXT NOT NULL, type TEXT, symbol TEXT, units REAL, price REAL,
  amount REAL, fee REAL, description TEXT, source TEXT DEFAULT 'snaptrade');
CREATE INDEX IF NOT EXISTS act_date ON activities(date);
CREATE INDEX IF NOT EXISTS act_symbol ON activities(symbol, date);
CREATE INDEX IF NOT EXISTS snap_symbol ON snapshots(symbol, date);
CREATE INDEX IF NOT EXISTS changes_date ON changes(date);
"""


class DB:
    def __init__(self, path):
        self.path = Path(path)
        with self.conn() as c:
            c.executescript(SCHEMA)
            cols = {r["name"] for r in c.execute("PRAGMA table_info(changes)")}
            if "since" not in cols:
                c.execute("ALTER TABLE changes ADD COLUMN since TEXT")
            # back-fill 'since' for older rows: date of the previous export containing that account
            for r in c.execute("SELECT rowid, account, date, file FROM changes WHERE since IS NULL").fetchall():
                prev = c.execute("""SELECT MAX(e.data_date) FROM exports e JOIN export_positions p ON p.file = e.file
                                    WHERE p.account = ? AND e.data_date < ? AND e.file != ?""",
                                 (r["account"], r["date"], r["file"])).fetchone()[0]
                c.execute("UPDATE changes SET since=? WHERE rowid=?", (prev, r["rowid"]))

    def conn(self):
        c = sqlite3.connect(self.path, timeout=10)
        c.row_factory = sqlite3.Row
        return c

    def forget_accounts(self, accounts, files=()):
        """Remove every trace of some accounts and export files (used when demo data is removed)."""
        with _lock, self.conn() as c:
            for a in accounts:
                for t in ("account_daily", "snapshots", "export_positions", "changes", "activities"):
                    c.execute(f"DELETE FROM {t} WHERE account = ?", (a,))
            for f in files:
                c.execute("DELETE FROM exports WHERE file = ?", (f,))

    # ------------------------------------------------------------ migration
    def migrate_history_json(self, path):
        """One-time import of the old history.json (kept as is, as a backup)."""
        p = Path(path)
        if not p.exists():
            return 0
        with _lock, self.conn() as c:
            if c.execute("SELECT 1 FROM account_daily LIMIT 1").fetchone():
                return 0
            h = json.loads(p.read_text())
            n = 0
            for d, v in h.items():
                items = v.items() if isinstance(v, dict) else [("__total__", v)]
                for acct, val in items:
                    c.execute("INSERT OR REPLACE INTO account_daily VALUES (?,?,?)", (d, acct, val))
                    n += 1
            return n

    # ------------------------------------------------------------ daily snapshot
    def save_day(self, rows, day=None):
        day = day or date.today().isoformat()
        per_acct, per_hold = {}, {}
        for r in rows:
            per_acct[r["account"]] = per_acct.get(r["account"], 0) + r["value"]
            k = (r["account"], r["symbol"])
            h = per_hold.setdefault(k, dict(name=r.get("name"), cls=r.get("sector"), qty=0.0, value=0.0, cost=0.0,
                                            cost_known=True, price=r.get("price")))
            h["qty"] += r["qty"] or 0
            h["value"] += r["value"]
            if r.get("cost") is None:
                h["cost_known"] = False
            else:
                h["cost"] += r["cost"]
        with _lock, self.conn() as c:
            c.execute("DELETE FROM account_daily WHERE date=? AND account='__total__'", (day,))
            c.executemany("INSERT OR REPLACE INTO account_daily VALUES (?,?,?)",
                          [(day, a, round(v, 2)) for a, v in per_acct.items()])
            c.execute("DELETE FROM snapshots WHERE date=? AND source='live'", (day,))
            c.executemany("INSERT OR REPLACE INTO snapshots VALUES (?,?,?,?,?,?,?,?,?,?)",
                          [(day, a, s, h["name"], h["cls"], h["qty"], h["price"], round(h["value"], 2),
                            round(h["cost"], 2) if h["cost_known"] else None, "live")
                           for (a, s), h in per_hold.items()])

    def history(self):
        """[{date, accounts:{...}}] or legacy [{date, value}] - same shape the page already uses."""
        with self.conn() as c:
            rows = c.execute("SELECT date, account, value FROM account_daily ORDER BY date").fetchall()
        out = {}
        for r in rows:
            out.setdefault(r["date"], {})[r["account"]] = r["value"]
        res = []
        for d, accts in sorted(out.items()):
            if set(accts) == {"__total__"}:
                res.append({"date": d, "value": accts["__total__"]})
            else:
                accts.pop("__total__", None)
                res.append({"date": d, "accounts": accts})
        return res

    def unchanged_days(self, accounts):
        """{account: days its recorded balance has stayed exactly the same, up to the latest day}."""
        out = {}
        with self.conn() as c:
            for a in accounts:
                rows = c.execute("SELECT date, value FROM account_daily WHERE account=? ORDER BY date DESC LIMIT 60", (a,)).fetchall()
                if len(rows) < 2:
                    continue
                last, since = rows[0]["value"], rows[0]["date"]
                for r in rows[1:]:
                    if abs((r["value"] or 0) - (last or 0)) > 0.005:
                        break
                    since = r["date"]
                out[a] = (date.fromisoformat(rows[0]["date"]) - date.fromisoformat(since)).days
        return out

    def cash_streaks(self, minimum=5000):
        """{account: days in a row (up to the latest snapshot) that the account held at least `minimum` in cash}."""
        with self.conn() as c:
            rows = c.execute("SELECT date, account, SUM(value) v FROM snapshots WHERE symbol='CASH' GROUP BY date, account").fetchall()
        dates = sorted({r["date"] for r in rows})
        if not dates:
            return {}
        by = {}
        for r in rows:
            by.setdefault(r["account"], {})[r["date"]] = r["v"] or 0
        out = {}
        for a, m in by.items():
            start = None
            for d in reversed(dates):
                if (m.get(d) or 0) >= minimum:
                    start = d
                else:
                    break
            if start:
                out[a] = (date.fromisoformat(dates[-1]) - date.fromisoformat(start)).days
        return out

    def market_gains(self, excluded=(), days=400):
        """Day-by-day gain from price moves only: yesterday's shares x today's price change, for holdings present on
        both days. New accounts, deposits, vests and sales change share counts, not prices, so they don't count.
        [{date, gain, base}] - base is the value those holdings had the day before (for a chained return)."""
        ex = set(excluded)
        with self.conn() as c:
            rows = c.execute("SELECT date, account, symbol, qty, value FROM snapshots WHERE date >= date('now', ?) "
                             "ORDER BY date", (f"-{int(days)} days",)).fetchall()
        by = {}
        for r in rows:
            q, v = r["qty"], r["value"]
            if r["account"] in ex or not q or v is None:
                continue
            by.setdefault(r["date"], {})[(r["account"], r["symbol"])] = (q, v / q)
        dates, out = sorted(by), []
        for a, b in zip(dates, dates[1:]):
            g = base = 0.0
            acc = {}
            for k, (q0, p0) in by[a].items():
                if k in by[b] and p0 > 0:
                    p1 = by[b][k][1]
                    if 0.7 < p1 / p0 < 1.3:          # skip unit/convention changes between data sources
                        g += q0 * (p1 - p0)
                        base += q0 * p0
                        e = acc.setdefault(k[0], [0.0, 0.0, 0.0])
                        e[0] += q0 * (p1 - p0)
                        e[1] += q0 * p0
            out.append(dict(date=b, gain=round(g, 2), base=round(base, 2), income=0.0, by=acc))
        # Dividends and interest are part of the return (a broker counts them): the payment shows up as new cash, which the
        # price-only gain above treats as money in. Add them on the first recorded day on/after they were paid.
        if out:
            with self.conn() as c:
                acts = c.execute("SELECT date, account, amount FROM activities WHERE type IN ('DIVIDEND', 'INTEREST') "
                                 "AND date > ? AND amount IS NOT NULL", (dates[0],)).fetchall()
            for r in acts:
                if r["account"] in ex:
                    continue
                row = next((o for o in out if o["date"] >= r["date"]), None)
                if row:
                    row["income"] += r["amount"]
                    e = row["by"].setdefault(r["account"], [0.0, 0.0, 0.0])
                    e[0] += r["amount"]
                    e[2] += r["amount"]
            for o in out:
                o["income"] = round(o["income"], 2)
                o["gain"] = round(o["gain"] + o["income"], 2)
        for o in out:
            o["by"] = {k: [round(v[0], 2), round(v[1], 2), round(v[2], 2)] for k, v in o["by"].items()}
        return out

    # ------------------------------------------------------------ exports + change log
    def ingest_exports(self, parsed):
        """parsed: list of (path, positions) for every CSV in data/. Processes new files oldest-first,
        archives their holdings, back-fills snapshots for that date, and logs buys/sells vs the previous export."""
        with _lock, self.conn() as c:
            known = {r["file"]: (r["size"], r["mtime"]) for r in c.execute("SELECT file, size, mtime FROM exports")}
            todo = []
            for path, got in parsed:
                st = path.stat()
                if known.get(path.name) == (st.st_size, st.st_mtime) or not got:
                    continue
                todo.append((got[0].get("data_date") or "", got[0].get("data_time") or "", st.st_mtime, path, got))
            todo.sort(key=lambda x: x[:3])
            added = []
            for d, t, mtime, path, got in todo:
                c.execute("DELETE FROM export_positions WHERE file=?", (path.name,))
                c.execute("DELETE FROM changes WHERE file=?", (path.name,))
                agg = {}
                for p in got:
                    k = (p["account"], p["symbol"])
                    a = agg.setdefault(k, dict(name=p.get("desc"), qty=0.0, value=0.0, cost=0.0, cost_known=True,
                                               price=p.get("csv_price"), cash=p["cash"]))
                    a["qty"] += p["qty"] or 0
                    a["value"] += p.get("csv_value") or 0
                    if p.get("cost") is None:
                        a["cost_known"] = False
                    else:
                        a["cost"] += p["cost"]
                for (acct, sym), a in agg.items():
                    c.execute("INSERT OR REPLACE INTO export_positions VALUES (?,?,?,?,?,?,?,?)",
                              (path.name, acct, sym, a["name"], a["qty"], a["price"], a["value"],
                               a["cost"] if a["cost_known"] else None))
                # compare with the previous export that contained each account
                for acct in sorted({k[0] for k in agg}):
                    prev = c.execute("""SELECT e.file FROM exports e JOIN export_positions p ON p.file = e.file
                                        WHERE p.account = ? AND e.file != ? AND (e.data_date || e.data_time) <= ?
                                        GROUP BY e.file ORDER BY e.data_date DESC, e.data_time DESC, e.mtime DESC LIMIT 1""",
                                     (acct, path.name, d + t)).fetchone()
                    if not prev:
                        continue          # first time we see this account: baseline, no changes
                    since = c.execute("SELECT data_date FROM exports WHERE file=?", (prev["file"],)).fetchone()[0]
                    before = {r["symbol"]: r for r in c.execute(
                        "SELECT * FROM export_positions WHERE file=? AND account=?", (prev["file"], acct))}
                    after = {s: a for (ac, s), a in agg.items() if ac == acct}
                    for s in sorted(set(before) | set(after)):
                        if s == "CASH":
                            continue
                        qb = before[s]["qty"] if s in before else 0.0
                        qa = after[s]["qty"] if s in after else 0.0
                        if abs(qa - qb) < 1e-6:
                            continue
                        price = (after.get(s) or {}).get("price") or (before[s]["price"] if s in before else None) or 0
                        kind = "new" if s not in before else "closed" if s not in after else "buy" if qa > qb else "sell"
                        name = (after.get(s) or {}).get("name") or (before[s]["name"] if s in before else s)
                        c.execute("""INSERT OR REPLACE INTO changes (date, account, symbol, name, kind, qty_before, qty_after,
                                     qty_delta, approx_value, file, since) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                                  (d, acct, s, name, kind, qb, qa, qa - qb, round((qa - qb) * price, 2), path.name, since))
                c.execute("INSERT OR REPLACE INTO exports VALUES (?,?,?,?,?,datetime('now','localtime'),?,?)",
                          (path.name, path.stat().st_size, mtime, d, t, len({k[0] for k in agg}), len(got)))
                # back-fill that day's holdings from the exports: every account's latest export as of that day
                # (a live snapshot taken that day is more complete and wins)
                if d and not c.execute("SELECT 1 FROM snapshots WHERE date=? AND source='live' LIMIT 1", (d,)).fetchone():
                    c.execute("DELETE FROM snapshots WHERE date=? AND source='export'", (d,))
                    latest = c.execute("""SELECT p.account, p.file FROM export_positions p JOIN exports e ON e.file = p.file
                                          WHERE (e.data_date || e.data_time) <= ? GROUP BY p.account, p.file
                                          ORDER BY e.data_date, e.data_time, e.mtime""", (d + t,)).fetchall()
                    pick = {}
                    for r in latest:
                        pick[r["account"]] = r["file"]        # ordered ascending, so the last one wins
                    for acct, f in pick.items():
                        for r in c.execute("SELECT * FROM export_positions WHERE file=? AND account=?", (f, acct)).fetchall():
                            c.execute("INSERT OR REPLACE INTO snapshots VALUES (?,?,?,?,?,?,?,?,?,?)",
                                      (d, acct, r["symbol"], r["name"], None, r["qty"], r["price"], r["value"], r["cost"], "export"))
                    prevd = c.execute("SELECT max(date) d FROM snapshots WHERE date < ?", (d,)).fetchone()["d"]
                    if prevd:
                        for r in c.execute("SELECT * FROM snapshots WHERE date=?", (prevd,)).fetchall():
                            if r["account"] not in pick:
                                c.execute("INSERT OR IGNORE INTO snapshots VALUES (?,?,?,?,?,?,?,?,?,?)",
                                          (d, r["account"], r["symbol"], r["name"], r["asset_class"], r["qty"], r["price"], r["value"], r["cost"], "export"))
                added.append(path.name)
            return added

    # ------------------------------------------------------------ queries for the page
    def changes(self, limit=200, excluded=()):
        with self.conn() as c:
            rows = [dict(r) for r in c.execute(
                "SELECT * FROM changes ORDER BY date DESC, account, ABS(approx_value) DESC LIMIT ?", (limit,))]
        return [r for r in rows if r["account"] not in set(excluded)]

    def moves(self, days=7, excluded=(), managed=()):
        """Holdings that changed over the last `days` (by share count, any source: exports, SnapTrade, manual entries).
        Advisor-run accounts are summarised instead of listed trade by trade."""
        from datetime import date as _d, timedelta as _td
        ex, mg = set(excluded), set(managed)
        with self.conn() as c:
            dates = [r[0] for r in c.execute("SELECT DISTINCT date FROM snapshots ORDER BY date")]
            if len(dates) < 2:
                return dict(since=None, until=None, moves=[], managed=[])
            last = dates[-1]
            cut = (_d.fromisoformat(last) - _td(days=days)).isoformat()
            start = max([d for d in dates if d <= cut] or [dates[0]])
            snap = {}
            for d in (start, last):
                snap[d] = {(r["account"], r["symbol"]): (r["qty"] or 0.0, r["value"] or 0.0, r["name"])
                           for r in c.execute("SELECT account, symbol, qty, value, name, asset_class FROM snapshots WHERE date=?", (d,))
                           if r["account"] not in ex and r["symbol"] != "CASH" and (r["asset_class"] or "") != "Cash"}
        a, b = snap[start], snap[last]
        out, mgd = [], {}
        for k in set(a) | set(b):
            q0, v0, n0 = a.get(k, (0.0, 0.0, None))
            q1, v1, n1 = b.get(k, (0.0, 0.0, None))
            if abs(q1 - q0) < 1e-6 or abs(q1 - q0) < 0.001 * max(abs(q0), abs(q1)):
                continue
            px = (v1 / q1) if q1 else (v0 / q0 if q0 else 0)
            val = (q1 - q0) * px
            acct, sym = k
            if acct in mg:
                m = mgd.setdefault(acct, dict(account=acct, trades=0, bought=0.0, sold=0.0))
                m["trades"] += 1
                m["bought" if val > 0 else "sold"] += abs(val)
                continue
            if abs(val) < 1000:
                continue
            kind = "new" if q0 <= 1e-9 else "exited" if q1 <= 1e-9 else "added" if q1 > q0 else "trimmed"
            out.append(dict(account=acct, symbol=sym, name=n1 or n0, kind=kind, qty=q1 - q0, value=round(val, 2),
                            pct=((q1 - q0) / q0 * 100) if q0 else None))
        out.sort(key=lambda m: -abs(m["value"]))
        return dict(since=start, until=last, moves=out[:12],
                    managed=[dict(m, bought=round(m["bought"]), sold=round(m["sold"])) for m in mgd.values()])

    def symbol_history(self, symbol, excluded=()):
        with self.conn() as c:
            rows = c.execute("SELECT date, account, qty, price, value FROM snapshots WHERE symbol=? ORDER BY date",
                             (symbol,)).fetchall()
        out = {}
        for r in rows:
            if r["account"] in set(excluded):
                continue
            d = out.setdefault(r["date"], dict(date=r["date"], qty=0.0, value=0.0, price=r["price"]))
            d["qty"] += r["qty"] or 0
            d["value"] += r["value"] or 0
        return list(out.values())

    # ------------------------------------------------------------ performance (time-weighted)
    def daily_returns(self, excluded=()):
        """Return of the holdings you held on the previous recorded day, valued at today's prices.
        Buys, sells, deposits and RSU vests change *what* you hold, not this return – so new money isn't counted as gain."""
        ex = set(excluded)
        with self.conn() as c:
            rows = c.execute("SELECT date, account, symbol, qty, price, value FROM snapshots ORDER BY date").fetchall()
        days = {}
        for r in rows:
            if r["account"] in ex:
                continue
            days.setdefault(r["date"], {})[(r["account"], r["symbol"])] = (r["qty"] or 0, r["price"], r["value"] or 0)
        dates = sorted(days)
        out = []
        for prev, cur in zip(dates, dates[1:]):
            a, b = days[prev], days[cur]
            v0 = v1 = 0.0
            for k, (q, p0, val0) in a.items():
                if k not in b or not q:
                    continue
                q1, p1, val1 = b[k]
                if k[1] == "CASH" or not p0 or not p1:
                    # cash / items without a price: value per unit from each day's value
                    u0 = val0 / q if q else 0
                    u1 = val1 / q1 if q1 else 0
                    if not u0 or not u1:
                        continue
                    v0 += q * u0; v1 += q * u1
                else:
                    # weight by the position's actual value, not qty x price: bonds/CDs are quoted per $100 of
                    # face value, so qty x price would overweight a $70K Treasury about 100x and drown out stocks
                    base = val0 if val0 else q * p0
                    v0 += base; v1 += base * p1 / p0
            if v0 > 0:
                out.append((cur, v1 / v0 - 1, prev))
        return dates[0] if dates else None, out

    def bench_closes(self, symbols):
        with self.conn() as c:
            rows = c.execute(f"SELECT date, symbol, close FROM bench WHERE symbol IN ({','.join('?' * len(symbols))})",
                             list(symbols)).fetchall()
        out = {}
        for r in rows:
            out.setdefault(r["symbol"], {})[r["date"]] = r["close"]
        return out

    def save_bench(self, rows):
        with _lock, self.conn() as c:
            c.executemany("INSERT OR REPLACE INTO bench VALUES (?,?,?)", rows)

    def stats(self):
        with self.conn() as c:
            q = lambda sql: c.execute(sql).fetchone()[0]
            return dict(days=q("SELECT COUNT(DISTINCT date) FROM account_daily"),
                        first=q("SELECT MIN(date) FROM account_daily"),
                        snapshots=q("SELECT COUNT(*) FROM snapshots"),
                        exports=q("SELECT COUNT(*) FROM exports"),
                        changes=q("SELECT COUNT(*) FROM changes"),
                        size_kb=round(self.path.stat().st_size / 1024))

    # ------------------------------------------------------------ transactions (SnapTrade)
    def save_activities(self, by_account):
        """by_account: {dashboard account name: [normalised activity dicts]}. Upserts on the SnapTrade id."""
        rows = [(a["id"] or f"{a['account']}|{a['date']}|{a['type']}|{a['symbol']}|{a['units']}|{a['amount']}",
                 a["account"], a["date"], a["type"], a["symbol"], a["units"], a["price"], a["amount"], a["fee"], a["description"])
                for items in by_account.values() for a in items if a.get("date")]
        if not rows:
            return 0
        with _lock, self.conn() as c:
            c.executemany("""INSERT INTO activities (id, account, date, type, symbol, units, price, amount, fee, description)
                             VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET account=excluded.account, date=excluded.date,
                             type=excluded.type, symbol=excluded.symbol, units=excluded.units, price=excluded.price,
                             amount=excluded.amount, fee=excluded.fee, description=excluded.description""", rows)
        return len(rows)

    def activities(self, since=None, types=None, accounts=None):
        q, args = "SELECT * FROM activities WHERE 1=1", []
        if since:
            q += " AND date >= ?"; args.append(since)
        if types:
            q += f" AND type IN ({','.join('?' * len(types))})"; args += list(types)
        if accounts:
            q += f" AND account IN ({','.join('?' * len(accounts))})"; args += list(accounts)
        with self.conn() as c:
            return [dict(r) for r in c.execute(q + " ORDER BY date, id", args)]

    def activity_coverage(self):
        """{account: (first date, last date)} for accounts with transaction history."""
        with self.conn() as c:
            return {r[0]: (r[1], r[2]) for r in c.execute("SELECT account, MIN(date), MAX(date) FROM activities GROUP BY account")}

