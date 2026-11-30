"""Look-through exposure: what you really own once funds are opened up.

Each fund's top holdings and sector mix come from Yahoo (cached in fund_data.json, refreshed weekly).
Funds without a ticker (529 portfolios, 401(k) trusts) are mapped to the index funds that track them.
Only each fund's top ~10 holdings are known, so company exposure through funds is a floor, not exact;
sector exposure covers the whole fund.
"""
import json
import re
import random
import threading
import time
from pathlib import Path

REFRESH = 7 * 86400
SECTOR_NAMES = {
    "technology": "Technology", "financial_services": "Financials", "healthcare": "Health care",
    "consumer_cyclical": "Consumer discretionary", "communication_services": "Communication",
    "industrials": "Industrials", "consumer_defensive": "Consumer staples", "energy": "Energy",
    "utilities": "Utilities", "realestate": "Real estate", "basic_materials": "Materials",
}
# Yahoo stock "sector" labels -> the fund sector keys above
STOCK_SECTOR = {"technology": "technology", "financial services": "financial_services", "healthcare": "healthcare",
                "consumer cyclical": "consumer_cyclical", "communication services": "communication_services",
                "industrials": "industrials", "consumer defensive": "consumer_defensive", "energy": "energy",
                "utilities": "utilities", "real estate": "realestate", "basic materials": "basic_materials"}
SAME = {"GOOG": "GOOGL", "BRK-B": "BRKB", "BRK.B": "BRKB", "BRK-A": "BRKB", "FB": "META"}   # one line per company
NAMES = {"GOOGL": "Alphabet", "BRKB": "Berkshire Hathaway"}
FUND_TYPES = ("ETF", "MUTUALFUND")


class Funds:
    def __init__(self, path, mock=False):
        self.path, self.mock, self.busy, self.lock = Path(path), mock, False, threading.Lock()

    def load(self):
        try:
            return json.loads(self.path.read_text())
        except Exception:
            return {}

    def ensure(self, symbols, yahoo_symbol=lambda s: s):
        """Return cached data now; fetch missing/old funds in the background."""
        data, now = self.load(), time.time()
        todo = [s for s in symbols if now - data.get(s, {}).get("at", 0) > REFRESH
                or ("er" not in data.get(s, {}) and not data.get(s, {}).get("error"))]   # older cache: no expense ratio yet
        if todo and not self.busy:
            self.busy = True
            threading.Thread(target=self._fetch, args=(todo, yahoo_symbol), daemon=True).start()
        return data

    def _fetch(self, symbols, yahoo_symbol):
        got = {}
        try:
            for s in symbols[:40]:
                try:
                    got[s] = self._mock(s) if self.mock else self._one(yahoo_symbol(s))
                except Exception as e:
                    got[s] = dict(at=time.time(), error=str(e)[:120], top=[], sectors={})
        finally:
            with self.lock:
                d = self.load()
                d.update(got)
                self.path.write_text(json.dumps(d, indent=1))
            self.busy = False

    @staticmethod
    def _one(sym):
        import yfinance as yf
        fd = yf.Ticker(sym).funds_data
        th = fd.top_holdings
        top = [[str(i).upper(), str(r.get("Name") or i), float(r.get("Holding Percent") or 0)] for i, r in th.iterrows()]
        ac = fd.asset_classes or {}
        er = None
        try:      # expense ratio, e.g. 0.0003 for 0.03%
            fo = fd.fund_operations
            v = fo.loc["Annual Report Expense Ratio"].iloc[0] if "Annual Report Expense Ratio" in fo.index else None
            er = float(v) if v is not None and v == v else None
        except Exception:
            pass
        return dict(at=time.time(), top=top, er=er, sectors={k: float(v) for k, v in (fd.sector_weightings or {}).items() if v},
                    stock=float(ac.get("stockPosition") or 0), bond=float(ac.get("bondPosition") or 0),
                    cash=float(ac.get("cashPosition") or 0))

    @staticmethod
    def _mock(sym):
        rnd = random.Random(sym)
        names = [("AAPL", "Apple"), ("NVDA", "NVIDIA"), ("MSFT", "Microsoft"), ("AMZN", "Amazon"), ("META", "Meta"),
                 ("GOOGL", "Alphabet A"), ("GOOG", "Alphabet C"), ("AVGO", "Broadcom"), ("TSLA", "Tesla"), ("BRK-B", "Berkshire")]
        bond = sym in ("BND", "AGG", "MUB", "SUB", "VTIP", "SGOV")
        intl = sym in ("VXUS", "IXUS")
        if intl:
            names = [("TSM", "Taiwan Semi"), ("ASML", "ASML"), ("NESN", "Nestle"), ("SAP", "SAP"), ("NOVO-B", "Novo Nordisk")]
        top = [] if bond else [[s, n, round(rnd.uniform(0.01, 0.065), 4)] for s, n in names]
        keys = list(SECTOR_NAMES)
        w = [rnd.random() * (4 if k == "technology" else 1) for k in keys]
        sectors = {} if bond else {k: x / sum(w) for k, x in zip(keys, w)}
        er = {"VTI": 0.0003, "VOO": 0.0003, "VXUS": 0.0005, "BND": 0.0003, "QQQ": 0.002, "AVUV": 0.0025}.get(sym, 0.0065)
        return dict(at=time.time(), top=top, sectors=sectors, stock=0 if bond else 0.99, bond=0.99 if bond else 0, cash=0.01, er=er)


def compute(rows, ex, fund_data, stock_sectors, mix_for):
    """rows: dashboard rows. mix_for(row) -> {"VTI": w, ...} for funds without a ticker (or None)."""
    P = [r for r in rows if r["account"] not in ex]
    total = sum(r["value"] for r in P) or 1.0
    companies, sectors = {}, {}
    buckets = dict(stocks=0.0, bonds=0.0, cash=0.0, other=0.0, intl=0.0)
    covered = uncovered = 0.0
    missing = set()

    def add_co(sym, name, amt, via=None):
        sym = SAME.get(sym, sym)
        c = companies.setdefault(sym, dict(symbol=sym, name=NAMES.get(sym, name), direct=0.0, funds=0.0, via={}))
        if via:
            c["funds"] += amt
            c["via"][via] = c["via"].get(via, 0.0) + amt
        else:
            c["direct"] += amt
            if name and (not c["name"] or c["name"] == sym):
                c["name"] = name

    def add_sector(key, amt):
        if key:
            sectors[key] = sectors.get(key, 0.0) + amt
        else:
            sectors["unknown"] = sectors.get("unknown", 0.0) + amt

    def through_fund(fsym, amt, label, intl=False):
        nonlocal covered, uncovered
        f = fund_data.get(fsym)
        if not f or f.get("error") or (not f.get("top") and not f.get("sectors") and not f.get("bond")):
            uncovered += amt
            missing.add(fsym)
            return False
        covered += amt
        stock, bond = f.get("stock") or 0.0, f.get("bond") or 0.0
        cash = max(0.0, 1.0 - stock - bond)
        buckets["stocks"] += amt * stock
        if intl or fsym in ("VXUS", "IXUS", "VEA", "VWO", "IEFA", "IEMG", "EFA"):
            buckets["intl"] += amt * stock
        buckets["bonds"] += amt * bond
        buckets["cash"] += amt * cash
        sw = sum(f.get("sectors", {}).values()) or 1.0
        for k, w in f.get("sectors", {}).items():
            add_sector(k, amt * stock * w / sw)
        for s, n, pct in f.get("top", []):
            add_co(s, n, amt * pct, via=label)
        return True

    for r in P:
        v = r["value"]
        if r["cash"]:
            buckets["cash"] += v
            continue
        if r["sector"] in ("Bonds & CDs",):
            buckets["bonds"] += v
            continue
        qt = r.get("qtype")
        if r.get("live") and qt in FUND_TYPES:
            if not through_fund(r["symbol"], v, r["symbol"], intl=r["sector"] == "International stocks"):
                # fall back on the dashboard's own classification
                k = "bonds" if "Bond" in r["sector"] else "cash" if r["sector"] == "Cash" else "stocks"
                buckets[k] += v
                if k == "stocks":
                    add_sector(None, v)
                    if r["sector"] == "International stocks":
                        buckets["intl"] += v
            continue
        if r.get("live") and qt == "EQUITY":
            buckets["stocks"] += v
            add_co(r["symbol"], r.get("name") or r["symbol"], v)
            add_sector(STOCK_SECTOR.get((r.get("stock_sector") or stock_sectors.get(r["symbol"]) or "").lower()), v)
            continue
        mix = mix_for(r)
        if mix:   # 529 portfolio / 401(k) trust: open it up through the index funds that track it
            label = re.sub(r"\s*\(.*", "", r.get("name") or r["symbol"]).title().replace("Nh ", "NH ")[:26]
            for fsym, w in mix.items():
                if not through_fund(fsym, v * w, label):
                    k = "bonds" if fsym in ("BND", "AGG") else "stocks"
                    buckets[k] += v * w
                    if fsym == "VXUS":
                        buckets["intl"] += v * w
            continue
        k = "bonds" if "Bond" in r["sector"] else "cash" if r["sector"] == "Cash" else "stocks" if "stock" in r["sector"].lower() else "other"
        buckets[k] += v
        if k == "stocks":
            add_sector(None, v)
            if r["sector"] == "International stocks":
                buckets["intl"] += v

    stocks = buckets["stocks"] or 1.0
    cos = sorted(companies.values(), key=lambda c: -(c["direct"] + c["funds"]))
    for c in cos:
        c["total"] = c["direct"] + c["funds"]
        c["pct"] = c["total"] / total * 100
        c["pct_stocks"] = c["total"] / stocks * 100
        c["via"] = sorted(([k, v] for k, v in c["via"].items()), key=lambda x: -x[1])
        c["sector"] = STOCK_SECTOR.get((stock_sectors.get(c["symbol"]) or "").lower())
    known = sum(v for k, v in sectors.items() if k != "unknown") or 1.0
    sec = [dict(key=k, name=SECTOR_NAMES.get(k, "Not classified"), value=v,
                pct_stocks=v / stocks * 100, pct_known=(v / known * 100) if k != "unknown" else None)
           for k, v in sorted(sectors.items(), key=lambda x: (x[0] == "unknown", -x[1]))]
    market = fund_data.get("VTI", {}).get("sectors") or {}
    msum = sum(market.values()) or 1.0
    for s in sec:
        s["market_pct"] = market.get(s["key"], 0.0) / msum * 100 if market else None
    return dict(total=total, buckets=buckets, companies=cos[:40], sectors=sec,
                coverage=covered / (covered + uncovered) * 100 if covered + uncovered else 100.0,
                missing=sorted(missing), have_market=bool(market))
