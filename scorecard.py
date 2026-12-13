"""Managed vs self-managed scorecard: each account's return after fees vs an index mix with the same risk.

How it works (approximate, but checked against your recorded daily values):
  * Start value: today's holdings walked back through the trade history (SnapTrade activities: buys, sells,
    reinvestments, splits, spin-offs, mergers, cash), priced with Yahoo's daily closes on the start date.
  * Return: Modified Dietz – (end − start − deposits) / (start + time-weighted deposits). Advisory fees, fund
    fees and withholding are costs inside the account, so the return is *after* fees.
  * Benchmark: VTI / VXUS / BND (total return) + cash, weighted like the account's own stock/bond/cash mix today.
Runs in the background about once a day (one Yahoo download), cached in scorecard_cache.json.
"""
import json
import re
import threading
import time
from datetime import date, timedelta
from pathlib import Path

PERIODS = (("3M", 91), ("6M", 182), ("YTD", None), ("1Y", 365))
MM = re.compile(r"^(SPAXX|FDRXX|FZFXX|FDLXX|SPRXX|FZDXX|FCASH|CORE|SWVXX|SNVXX|SNOXX|VMFXX|VMRXX|VUSXX|FDIC\w*|QPIQQ|\w*\*\*)$")
TRADES = ("BUY", "SELL", "REI", "ADJUSTMENT", "SPINOFF", "SPLIT", "TRANSFER", "OPTIONEXPIRATION", "OPTIONASSIGNMENT")
EXTERNAL = ("CONTRIBUTION", "WITHDRAWAL", "TRANSFER", "DEPOSIT")
FEE_TEXT = re.compile(r"ADVISORY FEE|MANAGEMENT FEE|WRAP FEE", re.I)
BENCH = {"US stocks": "VTI", "International": "VXUS", "Bonds": "BND"}
EVERY = 20 * 3600
TICKER = re.compile(r"^[A-Z][A-Z.\-]{0,6}$")


def period_start(code, days, today):
    return date(today.year, 1, 1) if days is None else today - timedelta(days=days)


class Scorecard:
    def __init__(self, path, mock=False):
        self.path, self.mock, self.busy = Path(path), mock, False

    def cached(self):
        try:
            return json.loads(self.path.read_text())
        except Exception:
            return None

    def get(self, compute_args):
        """Cached result now; refresh in the background when it's older than ~a day (or inputs changed a lot)."""
        c = self.cached()
        if (not c or time.time() - c.get("at", 0) > EVERY) and not self.busy:
            self.busy = True
            threading.Thread(target=self._run, args=(compute_args,), daemon=True).start()
        return c

    def refresh(self, compute_args):
        if not self.busy:
            self.busy = True
            threading.Thread(target=self._run, args=(compute_args,), daemon=True).start()

    def _run(self, args):
        try:
            args = args() if callable(args) else args
            res = mock_result(*args) if self.mock else compute(*args)
            res["at"] = time.time()
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(res))
            tmp.replace(self.path)
        except Exception as e:
            print("scorecard failed:", str(e)[:200])
            try:
                self.path.write_text(json.dumps(dict(at=time.time(), error=str(e)[:200], groups=[], accounts=[])))
            except Exception:
                pass
        finally:
            self.busy = False


def price_history(symbols, start, yahoo_symbol):
    """{symbol: {iso date: (close, adj_close)}} from one yfinance download."""
    import yfinance as yf
    out = {}
    syms = sorted(set(symbols))
    for i in range(0, len(syms), 80):
        chunk = syms[i:i + 80]
        ys = {yahoo_symbol(s): s for s in chunk}
        df = yf.download(list(ys), start=(start - timedelta(days=10)).isoformat(), interval="1d", auto_adjust=False,
                         progress=False, threads=True, group_by="column")
        if df is None or df.empty:
            continue
        for y, s in ys.items():
            try:
                pick = lambda f: (f[y] if y in f.columns else f.iloc[:, 0]) if hasattr(f, "columns") else f
                c, a = pick(df["Close"]), pick(df["Adj Close"])
            except Exception:
                continue
            d = {}
            for idx, cv in c.items():
                av = a.get(idx)
                if cv == cv and cv:          # skip NaN
                    d[idx.date().isoformat()] = (float(cv), float(av) if av == av and av else float(cv))
            if d:
                out[s] = d
    return out


def face(units, price, amount):
    """Bond/CD quantity in face dollars. Brokers mix conventions: $100 units priced per $100 (350 @ 97.30),
    face dollars priced per $1 (5,000 @ 1.00), or face dollars priced per $100 (20,000 @ 99.0)."""
    p, a = abs(price or 0), abs(amount or 0)
    if p > 2 and a and abs(abs(units) * p - a) <= 0.05 * a:
        return units * 100
    return units


def on_or_before(series, d):
    if not series:
        return None
    ks = [k for k in series if k <= d]
    return series[max(ks)] if ks else None


def reconstruct(account, rows, acts, start, px):
    """Holdings and cash of `account` at the close of `start`, plus external flows after it.
    Returns (value, covered_value, flows[(iso, amount)], fees, notes)."""
    hold, unit_px, F = {}, {}, {}
    cash = 0.0
    for r in rows:
        if r["account"] != account:
            continue
        if r["cash"] or MM.match(r["symbol"]):
            cash += r["value"]
        elif r.get("qty"):
            q = r["qty"]
            if not TICKER.match(r["symbol"]):             # bond / CD: track face dollars
                q = face(q, r.get("price"), r["value"])
            hold[r["symbol"]] = hold.get(r["symbol"], 0.0) + q
            unit_px[r["symbol"]] = r["value"] / q
    flows, fees, trade_px = [], 0.0, {}
    s_iso = start.isoformat()
    for a in sorted((x for x in acts if x["date"] > s_iso), key=lambda x: x["date"], reverse=True):
        t, sym, u, amt = a["type"], (a["symbol"] or "").upper(), a["units"] or 0.0, a["amount"] or 0.0
        desc = a.get("description") or ""
        if sym and a.get("price") and TICKER.match(sym):
            trade_px.setdefault(sym, []).append((a["date"], a["price"]))
        mm = bool(sym) and bool(MM.match(sym))
        if mm and t in ("BUY", "SELL", "REI", "TRANSFER"):
            continue                                      # money market <-> cash: no change in cash
        if FEE_TEXT.search(desc) or t == "FEE":
            fees += -amt if amt < 0 else (a.get("fee") or 0)
        elif t in EXTERNAL:
            if sym and not mm and u:                      # securities transferred in/out
                p = on_or_before(px.get(sym), a["date"])
                v = u * (p[0] * F.get(sym, 1.0) if p else (unit_px.get(sym) or a.get("price") or 0))
                flows.append((a["date"], v))
            elif amt:
                flows.append((a["date"], amt))
        if sym and not mm and t in TRADES and u and not TICKER.match(sym):
            u = face(u, a.get("price"), amt)
        if sym and not mm and t in TRADES and u:
            q_after = hold.get(sym, 0.0)
            q_before = q_after - u
            if t == "SPLIT" and q_before > 0 and q_after > 0:
                F[sym] = F.get(sym, 1.0) * q_after / q_before
            hold[sym] = q_before
        if t in ("SPLIT", "SPINOFF") or (t == "ADJUSTMENT" and u > 0):
            continue                                      # shares received: the amount is their value, not cash
        cash -= amt
    value = covered = cash
    missing = []
    for sym, q in hold.items():
        if abs(q) < 1e-6:
            continue
        p = on_or_before(px.get(sym), s_iso)
        if p:
            v = q * p[0] * F.get(sym, 1.0)
        elif not TICKER.match(sym):
            v = q * unit_px.get(sym, 1.0)                 # Treasuries / CDs (face dollars): today's price, or par if gone
        else:
            near = sorted(trade_px.get(sym, []), key=lambda x: abs(date.fromisoformat(x[0]).toordinal() - start.toordinal()))
            if near:
                v = q * near[0][1]
            else:
                missing.append(sym)
                continue
        value += v
        covered += v
    return value, covered, flows, fees, missing


def modified_dietz(v0, v1, flows, start, end):
    T = max(1, (end - start).days)
    net = sum(f for _, f in flows)
    w = sum(f * (end - date.fromisoformat(d)).days / T for d, f in flows)
    base = v0 + w
    return (v1 - v0 - net) / base if base > 0 else None


def compute(rows, accounts, managed, acts_by_account, mix_by_account, recorded, cash_yield, yahoo_symbol, today=None):
    """accounts: names to score; managed: subset run by an advisor; acts_by_account: {account: [activities]};
    mix_by_account: {account: {bucket: weight}}; recorded: {account: {iso date: value}} (our own daily snapshots)."""
    today = today or date.today()
    earliest = min(period_start(c, d, today) for c, d in PERIODS)
    syms = set(BENCH.values())
    for a in accounts:
        syms |= {r["symbol"] for r in rows if r["account"] == a and not r["cash"] and r.get("qty")}
        syms |= {(x["symbol"] or "").upper() for x in acts_by_account.get(a, []) if x["symbol"] and x["date"] >= earliest.isoformat()}
    syms = {s for s in syms if s and re.match(r"^[A-Z][A-Z.\-]{0,6}$", s) and not MM.match(s)}
    px = price_history(syms, earliest, yahoo_symbol)
    now_val = {a: sum(r["value"] for r in rows if r["account"] == a) for a in accounts}

    def growth(mix, d):
        """What $1 put into the index mix on date d is worth today."""
        g = 0.0
        for b, w in mix.items():
            if b == "Cash":
                g += w * (1 + cash_yield / 100 * (today - d).days / 365)
                continue
            sym = BENCH.get(b)
            p0, p1 = on_or_before(px.get(sym), d.isoformat()), on_or_before(px.get(sym), today.isoformat())
            g += w * (p1[1] / p0[1] if p0 and p1 else 1.0)
        return g

    def bench_end(mix, v0, flows, s):
        """End value if the start value and every deposit/withdrawal had gone into the index mix instead."""
        return v0 * growth(mix, s) + sum(f * growth(mix, date.fromisoformat(d)) for d, f in flows)

    out_accts, groups = [], {"Managed": {}, "Self-managed": {}}
    for a in accounts:
        acts = acts_by_account.get(a, [])
        first_act = min((x["date"] for x in acts), default=None)
        res = dict(account=a, managed=a in managed, value=now_val[a], periods={}, check=None)
        for code, days in PERIODS:
            s = period_start(code, days, today)
            if s >= today:
                continue
            v0, covered, flows, fee, missing = reconstruct(a, rows, acts, s, px)
            if first_act and first_act > s.isoformat() and v0 > 1000 and not flows:
                pass   # holdings unchanged since before the first recorded trade – still valid
            r = modified_dietz(v0, now_val[a], flows, s, today)
            coverage = covered / v0 if v0 > 0 else 1.0
            avg = (v0 + now_val[a]) / 2 or 1
            bv1 = bench_end(mix_by_account.get(a, {}), v0, flows, s)
            b = modified_dietz(v0, bv1, flows, s, today) or 0.0
            res["periods"][code] = dict(start=s.isoformat(), v0=v0, flows=sum(f for _, f in flows), ret=r, bench=b,
                                        diff=None if r is None else r - b, fees=fee, fee_pct=fee / avg,
                                        coverage=coverage, missing=missing[:8])
            g = groups["Managed" if a in managed else "Self-managed"].setdefault(code, dict(v0=0.0, v1=0.0, flows=[], fees=0.0, bv1=0.0))
            g["v0"] += v0; g["v1"] += now_val[a]; g["flows"] += flows; g["fees"] += fee; g["bv1"] += bv1
        # self-check: reconstruct the oldest recorded day and compare with what we saved that day
        rec = recorded.get(a) or {}
        if rec:
            d0 = min(rec)
            if d0 < today.isoformat():
                v, _, _, _, _ = reconstruct(a, rows, acts, date.fromisoformat(d0), px)
                if rec[d0] > 1000:
                    res["check"] = dict(date=d0, recorded=rec[d0], rebuilt=v, err=v / rec[d0] - 1)
        out_accts.append(res)
    out_groups = []
    for name, per in groups.items():
        if not per:
            continue
        gp = {}
        for code, g in per.items():
            s = date.fromisoformat(next(p["start"] for x in out_accts for c, p in x["periods"].items() if c == code))
            r = modified_dietz(g["v0"], g["v1"], g["flows"], s, today)
            b = modified_dietz(g["v0"], g["bv1"], g["flows"], s, today) or 0.0
            gp[code] = dict(ret=r, bench=b, diff=None if r is None else r - b, fees=g["fees"], fee_pct=g["fees"] / (((g["v0"] + g["v1"]) / 2) or 1))
        out_groups.append(dict(name=name, value=sum(x["value"] for x in out_accts if x["managed"] == (name == "Managed")),
                               accounts=[x["account"] for x in out_accts if x["managed"] == (name == "Managed")], periods=gp))
    return dict(groups=out_groups, accounts=out_accts, periods=[c for c, _ in PERIODS], bench=BENCH, as_of=today.isoformat())


def mock_result(rows, accounts, managed, *_a, **_k):
    import random
    rnd = random.Random(7)
    accts = []
    for a in accounts:
        per = {}
        for code, days in PERIODS:
            b = rnd.uniform(0.01, 0.12)
            r = b + rnd.uniform(-0.03, 0.02)
            per[code] = dict(start="", v0=0, flows=0, ret=r, bench=b, diff=r - b, fees=rnd.uniform(0, 900) if a in managed else 0,
                             fee_pct=0.002 if a in managed else 0, coverage=1.0, missing=[])
        accts.append(dict(account=a, managed=a in managed, value=sum(r["value"] for r in rows if r["account"] == a),
                          periods=per, check=None))
    groups = []
    for name, m in (("Managed", True), ("Self-managed", False)):
        xs = [x for x in accts if x["managed"] == m]
        if xs:
            groups.append(dict(name=name, value=sum(x["value"] for x in xs), accounts=[x["account"] for x in xs],
                               periods={c: xs[0]["periods"][c] for c, _ in PERIODS}))
    return dict(groups=groups, accounts=accts, periods=[c for c, _ in PERIODS], bench=BENCH, as_of=date.today().isoformat(), mock=True)
