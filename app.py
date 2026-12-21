#!/usr/bin/env python3
"""Personal portfolio dashboard - local server.

Reads Fidelity / E*TRADE positions CSVs from this folder (or ./data), pulls live
quotes (incl. pre-market / after-hours) from Yahoo Finance via yfinance, and
serves a dashboard at http://127.0.0.1:8765
"""
import csv, ipaddress, json, os, re, socket, subprocess, sys, threading, time, webbrowser, random
import hashlib, hmac, secrets
import gzip
from datetime import timedelta
import alerts as alerts_mod
import planner
import realized as realized_mod
import harvest as harvest_mod
import exposure as exposure_mod
import snaptrade as snaptrade_mod
import scorecard as scorecard_mod
import ai as ai_mod
from db import DB
import shutil
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SNAP_DIR = ROOT / "data" / "snaptrade"       # daily SnapTrade syncs land here like exports
DEMO_DIR = ROOT / "data" / "demo"
DATA_DIRS = [ROOT / "data", SNAP_DIR, DEMO_DIR, ROOT]
HISTORY_FILE = ROOT / "history.json"
PORT = int(os.environ.get("PORTFOLIO_PORT", "8765"))
MOCK = os.environ.get("PORTFOLIO_MOCK") == "1"
QUOTE_TTL = 30  # seconds
MARKET_SYMBOLS = [("ES=F", "S&P 500 fut"), ("NQ=F", "Nasdaq fut"), ("YM=F", "Dow fut"), ("^VIX", "VIX")]
INDEX_SYMBOLS = [("^GSPC", "S&P 500"), ("^IXIC", "Nasdaq"), ("^DJI", "Dow"), ("^VIX", "VIX")]   # shown while the market is open
RATE_SYMBOLS = [("^IRX", "3-month"), ("^FVX", "5-year"), ("^TNX", "10-year")]   # Treasury yields (%), for the ladder

# ----------------------------------------------------------------- parsing
def num(s):
    if s is None:
        return None
    s = str(s).strip()
    if s in ("", "--", "n/a", "N/A"):
        return None
    neg = s.startswith("(") and s.endswith(")")
    s = re.sub(r"[,$%+()\s]", "", s)
    try:
        v = float(s)
    except ValueError:
        return None
    return -v if neg else v

def mask(acct):
    acct = (acct or "").strip()
    digits = re.sub(r"\D", "", acct)
    return "…" + digits[-4:] if len(digits) >= 4 else acct

VERSION = 126
TICKER_RE = re.compile(r"^[A-Z]{1,5}([.-][A-Z]{1,2})?$")
BOND_WORDS = ("TREAS", " CD ", " NOTE", " BOND", "%", " BILL", "MUNI", "CORP ", "DEBENTURE")

def is_ticker(sym):
    """Exchange-listed tickers (stocks, ETFs, mutual funds). Anything else - CUSIPs for
    Treasuries/CDs, 401(k) trust funds, 529 portfolios - can't be priced by Yahoo, so the
    CSV value is used."""
    return bool(TICKER_RE.match(sym))

def is_bond(sym, desc):
    d = " " + (desc or "").upper() + " "
    return not is_ticker(sym) and any(w in d for w in BOND_WORDS)

# ----------------------------------------------------------------- stress test
# Approximate peak-to-trough moves (%): 2008 = Oct 2007 - Mar 2009, COVID = 19 Feb - 23 Mar 2020.
# Symbols not listed fall back to their asset class. Treat as rough estimates, not a replay.
STRESS = {
    "AAPL": (-60, -31), "AMD": (-85, -35), "NVDA": (-80, -35), "AVGO": (-65, -40), "TSLA": (-60, -50),
    "META": (-55, -30), "GOOG": (-60, -30), "GOOGL": (-60, -30), "MSFT": (-50, -28), "AMZN": (-55, -20),
    "VXUS": (-60, -34), "AVUV": (-60, -45), "QQQ": (-53, -28), "VOOG": (-50, -31),
    "BND": (2, -4), "MUB": (-5, -10), "SUB": (-2, -3), "VTIP": (-5, -3), "SGOV": (0, 0),
}
# "AI bust": AI/semis lead a tech-led bear market (roughly 2000-02 style for tech, milder elsewhere)
AI_BUST = {"NVDA": -65, "AMD": -65, "AVGO": -60, "TSM": -55, "SMCI": -75, "ARM": -65, "MU": -55, "AAPL": -40,
           "MSFT": -45, "GOOG": -45, "GOOGL": -45, "META": -50, "AMZN": -45, "TSLA": -60, "ORCL": -50, "PLTR": -70,
           "QQQ": -45, "VGT": -50, "XLK": -50, "VOOG": -42, "SCHG": -42, "FELG": -42, "VTI": -32, "ITOT": -32,
           "VOO": -33, "AVUV": -25, "DFSV": -25, "VXUS": -22, "IXUS": -22, "VEU": -22,
           "BND": 4, "AGG": 4, "MUB": 2, "SUB": 1, "VTIP": 1, "SGOV": 0}
AI_CLASS = {"US stocks": -32, "International stocks": -22, "Multi-asset funds": -22, "Bond funds": 3,
            "Real estate": -25, "Commodities & crypto": -40, "Cash": 0}
CLASS_STRESS = {"US stocks": (-55, -34), "International stocks": (-60, -34), "Multi-asset funds": (-45, -28),
                "Bond funds": (0, -4), "Real estate": (-65, -42), "Commodities & crypto": (-50, -15), "Cash": (0, 0)}

def stress(p, cls):
    s = p["symbol"]
    if p["cash"]:
        g, c, kind = 0, 0, "cash"
    elif s == "CD":
        g, c, kind = 0, 0, "bond"
    elif p.get("fixed"):
        g, c = (8, 3) if "TREAS" in (p.get("desc") or "").upper() else (0, 0)
        kind = "bond"
    else:
        g, c = STRESS.get(s) or CLASS_STRESS.get(cls, (-55, -34))
        kind = "bond" if cls in ("Bond funds",) or (g >= 0 and s in STRESS) else "stock"
    if p["cash"] or s == "CD":
        ai = 0
    elif p.get("fixed"):
        ai = 4 if "TREAS" in (p.get("desc") or "").upper() else 0
    else:
        ai = AI_BUST.get(s, AI_CLASS.get(cls, -32))
    group = "Bonds & CDs" if kind == "bond" else "Cash" if kind == "cash" else cls   # big single stocks get their own bar in the page
    return dict(gfc=g, covid=c, ai=ai, kind=kind, beta=round(g / -55, 2) if kind == "stock" else 0, group=group)

def asset_class(p, q):
    if p["cash"]:
        return "Cash"
    if p.get("fixed"):
        return "Bonds & CDs"
    text = " ".join(str(x or "") for x in (q.get("category"), q.get("name"), p.get("desc"))).upper()
    if any(k in text for k in ("TARGET", "FREEDOM", "PORTFOLIO 20", "PORT 20", "AGGRESSIVE GROWTH PORT", "BALANCED",
                               "LIFECYCLE", "RETIREMENT 20", "ALLOCATION")):
        return "Multi-asset funds"
    if any(k in text for k in ("STABLE VALUE", "MUNI", "BOND", " BND", " BD ", "FIXED INCOME", "TREAS", "GOVERNMENT", "INFLATION", "TIPS", "ULTRASHORT",
                               "INTERMEDIATE CORE", "SHORT-TERM", "SHORT TERM", "AGGREGATE", "FIXED INC")):
        return "Bond funds"
    if any(k in text for k in ("FOREIGN", "INTERNATIONAL", "INTL", "INT STK", "TOT INT", "INTL STK", "WORLD", "EMERGING", "EX-US", "EX US",
                               "EUROPE", "PACIFIC", "JAPAN", "CHINA", "INDIA")):
        return "International stocks"
    if any(k in text for k in ("REAL ESTATE", "REIT")):
        return "Real estate"
    if re.search(r"\b(GOLD|SILVER|COMMODIT\w*|BITCOIN|ETHER(EUM)?|CRYPTO)\b", text):
        return "Commodities & crypto"
    return "US stocks"

YAHOO_ALIASES = {"BRKB": "BRK-B", "BRKA": "BRK-A", "BFB": "BF-B", "BFA": "BF-A", "LGFA": "LGF-A", "LGFB": "LGF-B"}

def yahoo_symbol(sym):
    return YAHOO_ALIASES.get(sym) or sym.replace(".", "-").replace("/", "-")

def read_rows(path):
    with open(path, newline="", encoding="utf-8-sig", errors="replace") as f:
        return [[c.strip() for c in r] for r in csv.reader(f)]

def col(header, *names):
    low = [h.lower() for h in header]
    for n in names:
        for i, h in enumerate(low):
            if h == n.lower():
                return i
    for n in names:
        for i, h in enumerate(low):
            if h.startswith(n.lower()):
                return i
    return None

def parse_fidelity(rows, hi, source):
    h = rows[hi]
    c = {k: col(h, *v) for k, v in {
        "acct": ["Account Number"], "name": ["Account Name"], "sym": ["Symbol"],
        "desc": ["Description"], "qty": ["Quantity"], "price": ["Last Price"],
        "value": ["Current Value"], "cost": ["Cost Basis Total"], "type": ["Type"]}.items()}
    out = []
    for r in rows[hi + 1:]:
        g = lambda k: r[c[k]] if c[k] is not None and c[k] < len(r) else ""
        sym, acct = g("sym"), g("acct")
        if not acct or not sym:
            continue
        name = g("name") or "Fidelity"
        value = num(g("value"))
        d_up = g("desc").upper()
        is_cash = (sym.endswith("**") or sym.lower().startswith("pending")
                   or "MONEY MARKET" in d_up or "MMKT" in d_up)
        if is_cash:
            if value:
                out.append(dict(broker="Fidelity", account=f"Fidelity {name} {mask(acct)}", symbol="CASH",
                                desc=g("desc") or "Cash", qty=value, cost=value, csv_price=1.0,
                                csv_value=value, cash=True))
            continue
        qty = num(g("qty"))
        if qty is None:
            continue
        out.append(dict(broker="Fidelity", account=f"Fidelity {name} {mask(acct)}", symbol=sym.lstrip("-").strip(),
                        desc=g("desc"), qty=qty, cost=num(g("cost")), csv_price=num(g("price")),
                        csv_value=value, cash=False, option=sym.startswith("-"), fixed=is_bond(sym, g("desc")), unlisted=not is_ticker(sym.lstrip("-").strip())))
    return out

def parse_etrade(rows, source):
    out, account, header, in_summary = [], None, None, False
    for r in rows:
        if not any(r):
            continue
        first = r[0]
        low = first.lower()
        if low == "account":            # "Account Summary" header row
            in_summary = True
            continue
        if in_summary:                  # first row after it is the account name
            account, in_summary = first, False
            continue
        if low == "symbol":
            if any(x.lower().startswith(("qty", "quantity")) for x in r):
                header = r
            continue
        if header is None or first.upper() == "TOTAL" or low.startswith("generated"):
            continue
        c = lambda *n: col(header, *n)
        get = lambda idx: r[idx] if idx is not None and idx < len(r) else ""
        acct_label = re.sub(r"[\s-]*\d{3,}$", "", account).strip() if account else ""
        acct_name = f"E*TRADE {acct_label} {mask(account)}" if account else f"E*TRADE ({Path(source).stem})"
        if first.upper() == "CASH":
            v = num(get(c("Value $", "Value", "Market Value")))
            if v:
                out.append(dict(broker="E*TRADE", account=acct_name, symbol="CASH", desc="Cash", qty=v,
                                cost=v, csv_price=1.0, csv_value=v, cash=True))
            continue
        qty = num(get(c("Qty #", "Quantity", "Qty")))
        if qty is None:
            continue
        paid = num(get(c("Price Paid $", "Price Paid", "Cost/Share")))
        cost = num(get(c("Total Cost", "Cost Basis")))
        if cost is None and paid is not None:
            cost = paid * qty
        out.append(dict(broker="E*TRADE", account=acct_name, symbol=first.split()[0], desc=first,
                        qty=qty, cost=cost, csv_price=num(get(c("Last Price $", "Last Price", "Price"))),
                        csv_value=num(get(c("Value $", "Market Value", "Value"))), cash=False,
                        option=len(first.split()) > 2))
    return out

MONEY_MARKET = {"SPAXX", "FDRXX", "FZFXX", "FDLXX", "SPRXX", "FZDXX", "SWVXX", "SNVXX", "SNOXX", "SNSXX", "SWTXX",
                "VMFXX", "VMRXX", "VUSXX", "VMSXX", "TTTXX", "CORE", "USD"}

def looks_cash(sym, desc=""):
    d = (desc or "").upper()
    return sym.upper() in MONEY_MARKET or sym.upper() == "CASH" or "MONEY MARKET" in d or "CASH & CASH" in d or "SWEEP" in d

def acct_label(text):
    """'Individual ...123' / 'Roth IRA XXXX-5678' -> ('Individual', '…123')"""
    text = (text or "").strip()
    m = re.search(r"[\s_-]*(?:\.{2,}|…|x+|X+|\*+|-)?\s*(\d{3,})\s*$", text)
    if not m:
        return text, ""
    return text[:m.start()].strip(" -_"), "…" + m.group(1)[-4:]

def parse_schwab(rows, source):
    """Schwab Positions export: one account ('Positions for account Individual ...123 as of …') or
    All-Accounts (a section per account, each starting with a line like 'Individual ...123')."""
    out, account, header = [], None, None
    for r in rows:
        if not any(r):
            continue
        first = r[0]
        m = re.match(r"Positions for account (.+?) as of", first, re.I)
        if m:
            account = m.group(1); continue
        if first.lower().startswith("positions for"):
            continue
        if first.lower() == "symbol":
            header = r; continue
        if not any(x for x in r[1:]) and not first.lower().startswith(("account total", "cash &")):
            account, header = first, None; continue
        if header is None or first.lower().startswith("account total"):
            continue
        c = lambda *n: col(header, *n)
        get = lambda idx: r[idx] if idx is not None and idx < len(r) else ""
        label, last4 = acct_label(account or Path(source).stem)
        name = f"Schwab {label} {last4}".strip()
        desc, typ = get(c("Description")), get(c("Security Type"))
        value = num(get(c("Mkt Val (Market Value)", "Mkt Val", "Market Value")))
        if first.lower().startswith("cash &") or looks_cash(first, desc) or "money market" in typ.lower():
            if value:
                out.append(dict(broker="Schwab", account=name, symbol="CASH", desc=desc if desc != "--" else "Cash", qty=value,
                                cost=value, csv_price=1.0, csv_value=value, cash=True))
            continue
        qty = num(get(c("Qty (Quantity)", "Qty", "Quantity")))
        if qty is None:
            continue
        sym = first.strip()
        out.append(dict(broker="Schwab", account=name, symbol=sym.split()[0], desc=desc, qty=qty,
                        cost=num(get(c("Cost Basis"))), csv_price=num(get(c("Price"))), csv_value=value, cash=False,
                        option=len(sym.split()) > 2 or "option" in typ.lower(), fixed=is_bond(sym, desc) or "fixed income" in typ.lower(),
                        unlisted=not is_ticker(sym.split()[0])))
    return out

def parse_vanguard(rows, hi, source):
    """Vanguard 'Download' (OfxDownload.csv): holdings block first, transactions after a blank line (ignored).
    No cost basis in this file - add it by hand if you want gain/loss."""
    h = rows[hi]
    ia, iname, isym, iq, ipx, iv = (col(h, "Account Number"), col(h, "Investment Name"), col(h, "Symbol"),
                                    col(h, "Shares"), col(h, "Share Price"), col(h, "Total Value"))
    out = []
    for r in rows[hi + 1:]:
        if not any(r) or (r and r[0].lower() == "account number"):
            break
        g = lambda i: r[i] if i is not None and i < len(r) else ""
        sym, desc, acct = g(isym).upper(), g(iname), g(ia)
        value = num(g(iv))
        name = f"Vanguard {mask(acct)}"
        if looks_cash(sym, desc):
            if value:
                out.append(dict(broker="Vanguard", account=name, symbol="CASH", desc=desc or "Cash", qty=value, cost=value,
                                csv_price=1.0, csv_value=value, cash=True))
            continue
        qty = num(g(iq))
        if qty is None or not (sym or desc):
            continue
        sym = sym or re.sub(r"\W+", "", desc.upper())[:12]
        out.append(dict(broker="Vanguard", account=name, symbol=sym, desc=desc, qty=qty, cost=None,
                        csv_price=num(g(ipx)), csv_value=value, cash=False, fixed=is_bond(sym, desc), unlisted=not is_ticker(sym)))
    return out

def parse_generic(rows, hi, source):
    """Any CSV with a symbol and a quantity column. Optional: account, description, price, value, cost basis.
    Template:  account,symbol,quantity,cost_basis"""
    h = rows[hi]
    ia, isym, iq, ic = (col(h, "account", "account name"), col(h, "symbol", "ticker"),
                        col(h, "quantity", "shares", "qty", "units"), col(h, "cost_basis", "cost basis", "total cost", "cost"))
    idesc, ipx, iv = col(h, "description", "name", "security"), col(h, "price", "last price"), col(h, "market value", "value", "current value")
    out = []
    for r in rows[hi + 1:]:
        g = lambda i: r[i] if i is not None and i < len(r) else ""
        if not g(isym):
            continue
        sym, qty, desc = g(isym).upper().strip(), num(g(iq)), g(idesc)
        if qty is None:
            continue
        acct = g(ia) or Path(source).stem
        if looks_cash(sym, desc):
            v = num(g(iv)) or qty
            out.append(dict(broker=acct.split()[0], account=acct, symbol="CASH", desc=desc or "Cash", qty=v, cost=v,
                            csv_price=1.0, csv_value=v, cash=True))
            continue
        out.append(dict(broker=acct.split()[0], account=acct, symbol=sym, desc=desc or sym, qty=qty, cost=num(g(ic)),
                        csv_price=num(g(ipx)), csv_value=num(g(iv)), cash=False, fixed=is_bond(sym, desc), unlisted=not is_ticker(sym)))
    return out

MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}

def data_time(rows):
    """'... at 11:23 a.m ET' -> '11:23' (24h), used to pick the newer of two same-day exports."""
    for r in rows[-40:]:
        m = re.search(r"(?:Date downloaded|Generated at).*?(\d{1,2}):(\d{2})\s*([ap])\.?m", " ".join(r), re.I)
        if m:
            h = int(m.group(1)) % 12 + (12 if m.group(3).lower() == "p" else 0)
            return f"{h:02d}:{m.group(2)}"
    return ""

def data_date(rows, p):
    """Date the export was made: Fidelity 'Date downloaded Nov-22-2026', E*TRADE 'Generated at Nov 23 2026',
    else the file's modified date."""
    for r in rows[-40:] + rows[:5]:
        line = " ".join(r)
        m = re.search(r"(?:Date downloaded|Generated at)\s+([A-Za-z]{3})[\s-](\d{1,2})[\s-](\d{4})", line)
        if m and m.group(1).lower() in MONTHS:
            try:
                return date(int(m.group(3)), MONTHS[m.group(1).lower()], int(m.group(2))).isoformat()
            except ValueError:
                pass
    return datetime.fromtimestamp(p.stat().st_mtime).date().isoformat()

def parse_file(p):
    rows = read_rows(p)
    got = _parse_rows(rows, p)
    d, t = data_date(rows, p), data_time(rows)
    for x in got:
        x["data_date"], x["data_time"] = d, t
    return got

def parse_snaptrade(rows):
    """Files written by snaptrade.py: already mapped to the dashboard's account names."""
    out = []
    h = rows[1]
    c = {k: h.index(k) for k in h}
    for r in rows[2:]:
        if len(r) < len(h) or not r[0]:
            continue
        g = lambda k: r[c[k]]
        sym, kind = g("Symbol"), g("Kind")
        value, qty = num(g("Value")), num(g("Quantity"))
        if g("Cash") == "1":
            out.append(dict(broker=g("Broker"), account=g("Account"), symbol="CASH", desc=g("Description") or "Cash",
                            qty=value, cost=value, csv_price=1.0, csv_value=value, cash=True, synced=True, bank=kind == "deposit"))
            continue
        if qty is None:
            continue
        out.append(dict(broker=g("Broker"), account=g("Account"), symbol=sym, desc=g("Description"), qty=qty,
                        cost=num(g("Cost Basis")), csv_price=num(g("Price")), csv_value=value, cash=False,
                        option=kind == "option", fixed=kind == "bond" or is_bond(sym, g("Description")),
                        unlisted=not is_ticker(sym), synced=True))
    return out

def _parse_rows(rows, p):
    """Return the positions in one CSV, or raise ValueError if the format isn't recognised."""
    if rows and rows[0] and rows[0][0].startswith(snaptrade_mod.MARKER):
        return parse_snaptrade(rows)
    head = rows[:60]
    is_qty = lambda x: x.startswith("qty") or x.startswith("quantity") or x == "shares"
    # 0) Vanguard: Account Number + Investment Name + Shares;  Schwab: "Positions for …" or a "Mkt Val" column
    for i, r in enumerate(head):
        low = [x.lower() for x in r]
        if "account number" in low and "investment name" in low and "shares" in low:
            return parse_vanguard(rows, i, p)
    if any(r and r[0].lower().startswith("positions for") for r in head[:3]) or any(
            r and r[0].lower() == "symbol" and any(x.lower().startswith("mkt val") for x in r) for r in head):
        return parse_schwab(rows, p)
    # 1) Fidelity: header has Account Number + Symbol
    for i, r in enumerate(head):
        low = [x.lower() for x in r]
        if "account number" in low and "symbol" in low:
            return parse_fidelity(rows, i, p)
    # 2) E*TRADE: "Account Summary" block and/or a Symbol header that has a quantity column
    #    (skips the "Filters applied: Symbol,Security type(s),..." row)
    if any(r and r[0].lower().startswith("account summary") for r in head) or any(
            r and r[0].lower() == "symbol" and any(is_qty(x.lower()) for x in r) and any("$" in x for x in r) for r in head):
        return parse_etrade(rows, p)
    # 3) Simple manual format: account,symbol,quantity,cost_basis
    for i, r in enumerate(head):
        low = [x.lower() for x in r]
        if ("symbol" in low or "ticker" in low) and any(is_qty(x) for x in low):
            return parse_generic(rows, i, p)
    raise ValueError("couldn't recognise the format – expected a Fidelity, Schwab, Vanguard or E*TRADE positions export, "
                     "or a simple CSV with columns account,symbol,quantity,cost_basis")

def csv_files():
    seen, out = set(), []
    for d in DATA_DIRS:
        if d.is_dir():
            for p in d.glob("*.csv"):
                if p.resolve() not in seen:
                    seen.add(p.resolve())
                    out.append(p)
    return out

_last_parsed = []   # (path, positions) for every export, for the database

def fill_synced_cost(positions, parsed):
    """Some synced holdings come without a cost basis (e.g. 401(k) trust funds). Borrow it from your newest
    export of the same account – matched by symbol or fund name – scaled if the share count changed."""
    need = [x for x in positions if x.get("synced") and x.get("cost") is None and not x["cash"] and x.get("qty")]
    if not need:
        return
    ref = {}
    for stamp, p, got in sorted(parsed, key=lambda x: x[0]):          # oldest first, so newest wins
        for x in got:
            if not x.get("synced") and x.get("cost") is not None and x.get("qty"):
                for key in (x["symbol"], (x.get("desc") or "").strip().upper()):
                    if key:
                        ref[(x["account"], key)] = x
    for x in need:
        r = ref.get((x["account"], x["symbol"])) or ref.get((x["account"], (x.get("desc") or "").strip().upper()))
        if r:
            x["cost"] = r["cost"] * (x["qty"] / r["qty"])

def load_positions():
    """Each account comes from the NEWEST file that contains it, so re-importing a
    fresh export replaces the old numbers instead of double counting."""
    global _last_parsed
    parsed, files, errors = [], [], []
    for p in csv_files():
        try:
            got = parse_file(p)
            stamp = ((got[0].get("data_date", ""), got[0].get("data_time", "")) if got else ("", ""), p.stat().st_mtime)
            parsed.append((stamp, p, got))
        except Exception as e:
            errors.append(f"{p.name}: {e}")
    _last_parsed = [(p, got) for _, p, got in parsed]
    newest = {}
    for mtime, p, got in parsed:
        for pos in got:
            if mtime > newest.get(pos["account"], ((("", ""), 0), None))[0]:
                newest[pos["account"]] = (mtime, p)
    positions = []
    for mtime, p, got in sorted(parsed, key=lambda x: x[0], reverse=True):
        used = [x for x in got if newest[x["account"]][1] == p]
        positions += used
        files.append({"file": p.name, "positions": len(used), "imported": datetime.fromtimestamp(mtime[1]).isoformat(timespec="minutes"),
                      "accounts": sorted({x["account"] for x in got}), "superseded": len(used) == 0 and len(got) > 0})
    fill_synced_cost(positions, parsed)
    for m in load_manual():
        if m["symbol"] == "CD":
            val = cd_value(m)
            positions.append(dict(broker="Manual", account=m["account"], symbol="CD", desc=cd_label(m), qty=m["qty"],
                                  cost=m["qty"], csv_price=val / m["qty"], csv_value=val, cash=False, fixed=True,
                                  unlisted=True, manual_id=m["id"], matures=m.get("matures"), apy=m.get("apy")))
            continue
        cash = m["symbol"] == "CASH"
        positions.append(dict(broker="Manual", account=m["account"], symbol=m["symbol"], desc=m.get("note") or m["symbol"],
                              qty=m["qty"], cost=m.get("cost") if not cash else m["qty"], csv_price=1.0 if cash else None,
                              csv_value=m["qty"] if cash else None, cash=cash, manual_id=m["id"]))
    return positions, files, errors

# ----------------------------------------------------------------- settings
SETTINGS_FILE = ROOT / "settings.json"

def load_settings():
    try:
        s = json.loads(SETTINGS_FILE.read_text())
    except Exception:
        s = {}
    s.setdefault("excluded", [])
    s["alerts"] = {**alerts_mod.DEFAULTS, **(s.get("alerts") or {})}
    s.setdefault("harvests", [])
    s.setdefault("todos", [])
    s.setdefault("grants", [])
    s.setdefault("goal", dict(monthly_spend=15000, birth_year=1979, return_pct=7.0, inflation_pct=2.5, contrib_monthly=5000,
                              swr_pct=3.75, include_unvested=True))          # [{id, symbol, name, vests: [{date, units}]}] – unvested stock, not in net worth
    s["tax"] = {**dict(filing="mfj", other_income=None, deduction=None, state_rate=0, year=date.today().year),
                **(s.get("tax") or {})}
    s.setdefault("tlh_accounts", {})
    s["yearend"] = {**dict(prior_tax=None, paid=None, more_withholding=None, hsa_cover="family"), **(s.get("yearend") or {})}
    s.setdefault("setup_done", False)
    return s

YEAREND_NUM = ("prior_tax", "paid", "more_withholding", "k401", "employer", "aftertax", "hsa", "ira_you", "ira_spouse", "c529_1", "c529_2")

def set_yearend(body):
    s = load_settings()
    y = s["yearend"]
    for k in YEAREND_NUM:
        if k in body:
            v = num(body[k]) if body[k] not in ("", None) else None
            if v is not None and v < 0:
                raise ValueError(f"Invalid {k}")
            y[k] = v
    if body.get("hsa_cover") in ("family", "self", "none"):
        y["hsa_cover"] = body["hsa_cover"]
    y["year"] = date.today().year
    save_settings(s)
    return {"ok": True}

def save_settings(s):
    SETTINGS_FILE.write_text(json.dumps(s, indent=1))

# ----------------------------------------------------------------- first-run setup
DEMO = [  # account, symbol, description, quantity, cost_basis
    ("Demo Brokerage …1111", "VTI", "Vanguard Total Stock Market ETF", 120, 24000),
    ("Demo Brokerage …1111", "VXUS", "Vanguard Total International Stock ETF", 150, 8700),
    ("Demo Brokerage …1111", "AAPL", "Apple Inc", 40, 6200), ("Demo Brokerage …1111", "MSFT", "Microsoft Corp", 15, 4800),
    ("Demo Brokerage …1111", "CASH", "Cash", 6000, 6000),
    ("Demo Roth IRA …2222", "VTI", "Vanguard Total Stock Market ETF", 60, 13000),
    ("Demo Roth IRA …2222", "VXUS", "Vanguard Total International Stock ETF", 40, 2400),
    ("Demo Roth IRA …2222", "BND", "Vanguard Total Bond Market ETF", 80, 5900),
    ("Demo 401(k) …3333", "VOO", "Vanguard S&P 500 ETF", 50, 21000),
    ("Demo 401(k) …3333", "BND", "Vanguard Total Bond Market ETF", 100, 7400),
    ("Demo HSA …4444", "VTI", "Vanguard Total Stock Market ETF", 20, 5000), ("Demo HSA …4444", "CASH", "Cash", 1500, 1500)]

def demo_sales():
    """A few made-up sales this year (Fidelity gain/loss format) so the Tax year page has something to show."""
    today = date.today()
    d = lambda days: max(date(today.year, 1, 2), today - timedelta(days=days)).strftime("%m/%d/%Y")
    st = [("VXUS(922042775)", "VANGUARD TOTAL INTL STOCK ETF", 50, "02/03/" + str(today.year), d(40), 3400, 3650),
          ("MSFT(594918104)", "MICROSOFT CORP", 5, "01/10/" + str(today.year), d(120), 2150, 1730)]
    lt = [("AAPL(037833100)", "APPLE INC", 20, "03/15/2019", d(75), 4600, 1300),
          ("VTI(922908769)", "VANGUARD TOTAL STOCK MARKET ETF", 30, "06/01/2018", d(200), 9000, 4200)]
    def csv_text(term, lots):
        import io
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["Symbol(CUSIP)", "Security Description", "Quantity", "Date Acquired", "Date Sold", "Proceeds", "Cost Basis", f"{term} Term Gain/Loss"])
        for s, n, q, a, sd, p, c in lots:
            g = p - c
            w.writerow([s, n, q, a, sd, f"${p:,.2f}", f"${c:,.2f}", f"{'+' if g >= 0 else '-'}${abs(g):,.2f}"])
        return buf.getvalue()
    return {"Realized_Gain_Loss_Account_DEMO1111_shortTerm.csv": csv_text("Short", st),
            "Realized_Gain_Loss_Account_DEMO1111_longTerm.csv": csv_text("Long", lt)}

def set_demo(on):
    f = DEMO_DIR / "demo_positions.csv"
    if on:
        DEMO_DIR.mkdir(parents=True, exist_ok=True)
        f.write_text("account,symbol,description,quantity,cost_basis\n" + "".join(f"{a},{s},{d},{q},{c}\n" for a, s, d, q, c in DEMO))
        REALIZED_DIR.mkdir(parents=True, exist_ok=True)
        for name, text in demo_sales().items():
            (REALIZED_DIR / name).write_text(text)
    else:
        for x in REALIZED_DIR.glob("*DEMO1111*") if REALIZED_DIR.is_dir() else []:
            x.unlink()
        files = list(DEMO_DIR.glob("*.csv")) if DEMO_DIR.is_dir() else []
        for x in files:
            x.unlink()
        db.forget_accounts({a for a, *_ in DEMO}, [x.name for x in files])   # no demo history left behind
    return {"ok": True, "demo": on}

def demo_on():
    return DEMO_DIR.is_dir() and any(DEMO_DIR.glob("*.csv"))

def set_setup(body):
    s = load_settings()
    a = s["alerts"]
    for k in ("stock_pct", "intl_pct", "single_stock_max"):
        if body.get(k) not in (None, ""):
            v = float(body[k])
            if not 0 <= v <= 100:
                raise ValueError("Percentages must be between 0 and 100.")
            a[k] = v
    if body.get("filing") in ("mfj", "single"):
        s["tax"]["filing"] = body["filing"]
    if body.get("other_income") not in (None, ""):
        s["tax"]["other_income"] = max(0.0, num(body["other_income"]) or 0.0)
    if "done" in body:
        s["setup_done"] = bool(body["done"])
    save_settings(s)
    return {"ok": True}

def snaptrade_keys(body):
    cid, key = (body.get("client_id") or "").strip(), (body.get("consumer_key") or "").strip()
    if not cid or not key:
        raise ValueError("Paste both the Client ID and the Consumer key.")
    SYNC.save_keys(cid, key)
    res = snaptrade_sync(force=True)
    if not res.get("ok"):
        SYNC.remove()           # wrong keys: don't keep them
        raise ValueError("SnapTrade said: " + str(res.get("error") or "couldn't connect") + " – check the two values and try again.")
    return {"ok": True, "accounts": [dict(name=a["name"], value=a["value"], positions=a["positions"]) for a in res.get("accounts", [])]}

def set_tax(body):
    s = load_settings()
    t = s["tax"]
    if body.get("filing") in ("mfj", "single"):
        t["filing"] = body["filing"]
    for k in ("other_income", "deduction", "state_rate", "year"):
        if k in body:
            v = num(body[k]) if body[k] not in ("", None) else None
            if v is not None and v < 0:
                raise ValueError(f"Invalid {k}")
            t[k] = int(v) if k == "year" and v else v
    save_settings(s)
    return s

def realized_summary(settings, rows):
    t = settings["tax"]
    lots, files, errors, dupes, summaries = realized_mod.load(REALIZED_DIR, int(t.get("year") or date.today().year))
    lots = lots + realized_mod.reconcile(lots, summaries)
    yr = int(t.get("year") or date.today().year)
    for m in settings.get("manual_realized") or []:
        sold = realized_mod.pdate(m["sold"])
        if sold and sold.year == yr:
            lots.append(realized_mod.lot(m.get("source", "Manual"), m["account"], m["symbol"], m.get("desc", ""), m["qty"],
                                         m.get("acquired"), sold, m["proceeds"], m["cost"], m["proceeds"] - m["cost"], m["term"], note=m.get("note", "")))
    # show Fidelity/E*TRADE lots under the dashboard's account names (matched on the last 4 digits)
    names = {}
    for r in rows:
        m = re.search(r"…(\d{4})$", r["account"])
        if m:
            names.setdefault(m.group(1), r["account"])
    for l in lots:
        m = re.search(r"…(\d{4})$", l["account"])
        if m and m.group(1) in names:
            l["account"] = names[m.group(1)]
    for sm in summaries:
        m = re.search(r"…(\d{4})$", sm["account"])
        if m and m.group(1) in names:
            sm["account"] = names[m.group(1)]
    s = realized_mod.summarize(lots, dict(t, deduction=t.get("deduction")), summaries)
    s.update(files=files, errors=errors, dupes=dupes)
    # which taxable accounts have no realized file yet
    have = {l["account"] for l in lots}
    fid = {}
    for f in files:
        if f["key"][0] == "fid":
            m = re.search(r"…(\d{4})$", f["key"][1])
            acct = names.get(m.group(1), f["key"][1]) if m else f["key"][1]
            fid.setdefault(acct, set()).add(f["key"][2])
            have.add(acct)
    taxable = sorted({r["account"] for r in rows if alerts_mod.is_taxable(r["account"], rows) and r["broker"] != "Manual" and not r.get("bank")})
    summed = {sm["account"] for sm in summaries}
    have |= summed
    s["missing"] = [a for a in taxable if a not in have]
    s["missing_terms"] = [f"{a} – {'long' if 'Short' in t_ else 'short'}-term file" for a, t_ in fid.items() if len(t_) == 1 and "All" not in t_ and a not in summed]
    s["summaries"] = [dict(account=sm["account"], as_of=sm.get("as_of"), file=sm["file"]) for sm in summaries]
    try:
        s["since"] = sales_since(files, names, rows, int(t.get("year") or date.today().year), settings.get("manual_realized") or [], settings.get("harvests") or [])
    except Exception as e:
        s["since"] = []
        print("sales-since check failed:", str(e)[:150])
    # with trade history we know which accounts really had uncovered sales; only flag those
    # (no sales this year, or RSU sales already in a stock-plan file -> nothing missing)
    cov, uncovered = db.activity_coverage(), {g["account"] for g in s["since"]}
    synced = {r["account"] for r in rows if r.get("synced")}     # SnapTrade sends their full history: none = no sales
    s["missing"] = [a for a in s["missing"] if a in uncovered or (a not in cov and a not in synced)]
    return s

def sales_since(files, names, rows, year, recorded=(), harvests=()):
    """Sales in taxable accounts (from the trade history) that came after the newest gain/loss file for that account,
    with a rough gain: proceeds minus the average cost we saw before the sale. No short/long split – an estimate."""
    cover, plan = {}, {}           # newest file date per account; stock-plan files (E*TRADE / Morgan Stanley) per symbol
    for f in files:
        k = f.get("key") or []
        p = REALIZED_DIR / f["file"]
        if k and k[0] == "sp" and p.exists():
            for sym in (k[1] if len(k) > 1 and isinstance(k[1], (list, tuple)) else []):
                plan[sym] = max(plan.get(sym, ""), date.fromtimestamp(p.stat().st_mtime).isoformat())
            continue
        lab = k[1] if len(k) > 1 and isinstance(k[1], str) else ""
        m = re.search(r"…(\d{4})$", lab)
        acct = names.get(m.group(1)) if m else None
        p = REALIZED_DIR / f["file"]
        if acct and p.exists():
            cover[acct] = max(cover.get(acct, ""), date.fromtimestamp(p.stat().st_mtime).isoformat())
    taxable = {r["account"] for r in rows if alerts_mod.is_taxable(r["account"], rows) and not r.get("bank")}
    # sales you recorded by hand (e.g. Schwab stock-plan sales): units per account/symbol/date already in the totals
    done = {}
    for m in recorded:
        d = realized_mod.pdate(m.get("sold"))
        if d:
            k = (m["account"], str(m["symbol"]).upper(), d.isoformat())
            done[k] = done.get(k, 0) + float(m.get("qty") or 0)
    out = {}
    with db.conn() as c:
        for x in db.activities(since=f"{year}-01-01", types=SELL_TYPES):
            a, sym = x["account"], (x["symbol"] or "").upper()
            if a not in taxable or not sym or CASHLIKE.match(sym):
                continue
            since = cover.get(a)
            if since and x["date"] < since:
                continue                                  # already in a downloaded file
            if abs(done.get((a, sym, x["date"]), 0) - abs(x["units"] or 0)) < 0.01:
                continue                                  # recorded by hand
            if not since and "TRADE" in a.upper() and sym in plan and x["date"] < plan[sym]:
                continue                                  # RSU/ESPP shares sold from the stock plan: in its G&L file
            units, amt = abs(x["units"] or 0), x["amount"] or 0
            est = None
            if units and TICKER_RE.match(sym):
                snap = c.execute("SELECT qty, cost FROM snapshots WHERE account=? AND symbol=? AND date<? AND cost IS NOT NULL "
                                 "ORDER BY date DESC LIMIT 1", (a, sym, x["date"])).fetchone()
                if snap and snap[0]:
                    est = amt - snap[1] / snap[0] * units
            g = out.setdefault(a, dict(account=a, file_date=since, sales=[]))
            g["sales"].append(dict(date=x["date"], symbol=sym, units=units, proceeds=amt, est_gain=est))
    # harvests you recorded show up right away, before the broker's trade history catches up (their loss is your estimate)
    for h in harvests:
        a, sym, d = h.get("account"), str(h.get("symbol") or "").upper(), h.get("date") or ""
        if a not in taxable or not d.startswith(str(year)) or (cover.get(a) and d <= cover[a]):
            continue
        g = out.setdefault(a, dict(account=a, file_date=cover.get(a), sales=[]))
        if any(z["symbol"] == sym and z["date"] == d for z in g["sales"]):
            continue
        g["sales"].append(dict(date=d, symbol=sym, units=None, proceeds=0, est_gain=h.get("loss"), harvest=True))
    res = []
    for g in out.values():
        g["sales"].sort(key=lambda z: z["date"])
        g["est_total"] = sum(z["est_gain"] for z in g["sales"] if z["est_gain"] is not None)
        g["unknown"] = sum(1 for z in g["sales"] if z["est_gain"] is None)
        g["proceeds"] = sum(z["proceeds"] for z in g["sales"])
        res.append(g)
    return sorted(res, key=lambda g: g["account"])

def gains_file_alerts(gains):
    out = []
    for g in (gains or {}).get("since") or []:
        n, last = len(g["sales"]), g["sales"][-1]["date"]
        when = f"your {date.fromisoformat(g['file_date']).strftime('%b %-d')} gain/loss file" if g["file_date"] else "any gain/loss file"
        est = (f"Rough estimate: {money_short(g['est_total'])} {'gain' if g['est_total'] >= 0 else 'loss'}"
               + (f" ({g['unknown']} sale{'s' if g['unknown'] > 1 else ''} without a cost estimate)" if g["unknown"] else "") + ". ") if n > g["unknown"] else ""
        out.append(dict(id=f"gainsfile:{g['account']}:{last}", level="medium" if g["file_date"] else "info", category="Tax",
                        title=f"{n} sale{'s' if n > 1 else ''} in {g['account']} since {when}",
                        detail=est + "Download the realized gain/loss (Fidelity: Accounts → Tax info → Realized Gain/Loss, or the Tax Summary) "
                                     "and import it so the tax estimate on Tax year is exact."))
    return out

def alert_action(body):
    """Mark an alert as done (hidden until undone) or bring it back. Old marks are pruned after 120 days."""
    s = load_settings()
    d = s.setdefault("dismissed", {})
    aid = str(body.get("id") or "")[:300]
    if not aid:
        raise ValueError("missing alert id")
    if body.get("action") == "done":
        d[aid] = {"at": date.today().isoformat(), "title": str(body.get("title") or "")[:200]}
    elif body.get("action") == "undo":
        d.pop(aid, None)
    else:
        raise ValueError("unknown action")
    cutoff = (date.today() - timedelta(days=120)).isoformat()
    s["dismissed"] = {k: v for k, v in d.items() if v.get("at", "") >= cutoff}
    save_settings(s)
    return {"ok": True}

def harvest_action(body):
    s = load_settings()
    act = body.get("action")
    if act == "done":
        d = body.get("date") or date.today().isoformat()
        datetime.strptime(d, "%Y-%m-%d")
        s["harvests"].append(dict(id=f"h{int(time.time() * 1000)}", account=body["account"], symbol=body["symbol"],
                                  replacement=body.get("replacement"), loss=num(body.get("loss")), date=d))
    elif act == "undo":
        s["harvests"] = [h for h in s["harvests"] if h["id"] != body.get("id")]
    elif act == "soldall":
        for h in s["harvests"]:
            if h["id"] == body.get("id"):
                h["sold_all"] = bool(body.get("value", True))
    elif act == "account":
        if body.get("mode") in ("include", "skip"):
            s["tlh_accounts"][body["account"]] = body["mode"]
        else:
            s["tlh_accounts"].pop(body["account"], None)
    else:
        raise ValueError("unknown action")
    save_settings(s)
    return s

def set_alert_settings(body):
    s = load_settings()
    for k, default in alerts_mod.DEFAULTS.items():
        if k in body:
            if isinstance(default, bool):
                s["alerts"][k] = bool(body[k])
            elif isinstance(default, str):
                v = str(body[k] or "").strip()
                if v and not re.match(r"^https?://[^\s/]+/[A-Za-z0-9_-]{6,}$", v):
                    raise ValueError("ntfy URL should look like https://ntfy.sh/your-secret-topic")
                s["alerts"][k] = v
            else:
                v = num(body[k])
                if v is None or v < 0:
                    raise ValueError(f"Invalid value for {k}")
                s["alerts"][k] = v
    SETTINGS_FILE.write_text(json.dumps(s, indent=1))
    return s

def set_excluded(account, excluded):
    s = load_settings()
    ex = set(s["excluded"])
    (ex.add if excluded else ex.discard)(account)
    s["excluded"] = sorted(ex)
    SETTINGS_FILE.write_text(json.dumps(s, indent=1))
    return s

# ----------------------------------------------------------------- manual holdings
MANUAL_FILE = ROOT / "manual_holdings.json"

_basis_overrides = {}
# ---- daily closes for every holding with a market price (for "return over a period" on Holdings)
PHIST_FILE = ROOT / "price_hist.json"
_phist = dict(at=0.0, data=None, running=False)

def _load_phist(syms):
    try:
        start = date(date.today().year - 1, 1, 1)
        h = scorecard_mod.price_history(syms, start, yahoo_symbol)
        data = {s: {d: v[0] for d, v in x.items()} for s, x in h.items()}
        PHIST_FILE.write_text(json.dumps(dict(at=time.time(), data=data)))
        _phist.update(at=time.time(), data=data)
    except Exception as e:
        print("price history (holdings) failed:", str(e)[:150])
        _phist["at"] = time.time() - 20 * 3600       # retry in ~4h
    finally:
        _phist["running"] = False

def price_hist(rows):
    """{symbol: {date: close}} for live holdings, refreshed once a day in the background."""
    if _phist["data"] is None:
        try:
            j = json.loads(PHIST_FILE.read_text()); _phist.update(at=j.get("at", 0), data=j.get("data") or {})
        except Exception:
            _phist["data"] = {}
    syms = sorted({r["symbol"] for r in rows if r.get("live") and not r["cash"]})
    missing = [s for s in syms if s not in _phist["data"]]
    if syms and (time.time() - _phist["at"] > 24 * 3600 or len(missing) > 3) and not _phist["running"] and not MOCK:
        _phist["running"] = True
        threading.Thread(target=_load_phist, args=(syms,), daemon=True).start()
    return _phist["data"]

def ref_prices(rows, ex, day):
    """{symbol: price at the close on/before `day`} – market history, else the dashboard's own daily snapshots."""
    H = price_hist(rows)
    out = {}
    for s in {r["symbol"] for r in rows if not r["cash"]}:
        h = H.get(s)
        if h:
            ks = [k for k in h if k <= day]
            if ks:
                out[s] = h[max(ks)]
    with db.conn() as c:
        for r in c.execute("SELECT s.symbol, SUM(s.value) v, SUM(s.qty) q FROM snapshots s JOIN (SELECT MAX(date) d FROM snapshots "
                           "WHERE date <= ?) m ON s.date = m.d GROUP BY s.symbol", (day,)).fetchall():
            if r["symbol"] not in out and r["q"] and r["v"]:
                out[r["symbol"]] = r["v"] / r["q"]
    return out

def period_refs(rows, ex):
    t = date.today()
    days = {"1W": t - timedelta(days=7), "1M": t - timedelta(days=30), "3M": t - timedelta(days=91),
            "YTD": date(t.year - 1, 12, 31), "1Y": t - timedelta(days=365)}
    return {k: ref_prices(rows, ex, d.isoformat()) for k, d in days.items()}
VEST_PX_FILE = ROOT / "vest_prices.json"
_vest_busy = set()

def _vest_closes(sym, since):
    """Daily closes for `sym` from `since` (cached in vest_prices.json; fetched in the background when missing)."""
    try:
        cache = json.loads(VEST_PX_FILE.read_text())
    except Exception:
        cache = {}
    have = cache.get(sym) or {}
    if (not have or min(have) > since or max(have) < (date.today() - timedelta(days=5)).isoformat()) and sym not in _vest_busy:
        _vest_busy.add(sym)
        def work():
            try:
                h = scorecard_mod.price_history([sym], date.fromisoformat(since) - timedelta(days=7), yahoo_symbol).get(sym) or {}
                try:
                    c = json.loads(VEST_PX_FILE.read_text())
                except Exception:
                    c = {}
                c.setdefault(sym, {}).update({d: v[0] for d, v in h.items()})
                VEST_PX_FILE.write_text(json.dumps(c))
            except Exception as e:
                print("vest prices failed:", str(e)[:150])
            finally:
                _vest_busy.discard(sym)
        threading.Thread(target=work, daemon=True).start()
    return have

def auto_vest_basis():
    """{account|symbol: per-share basis} for stock-plan shares built only from RSU vests (restricted stock deposits)."""
    out = {}
    acts = db.activities(types=("DEPOSIT", "SELL"))
    by = {}
    for x in acts:
        if x["symbol"] and x["units"]:
            by.setdefault((x["account"], x["symbol"]), []).append(x)
    for (acct, sym), xs in by.items():
        dep = [x for x in xs if x["type"] == "DEPOSIT" and (x["units"] or 0) > 0]
        if not dep or not any(re.search(r"RESTRICTED STOCK", x["description"] or "", re.I) for x in dep):
            continue
        lots, sold = [], 0.0
        for x in sorted(xs, key=lambda x: x["date"]):
            if x["type"] == "DEPOSIT" and (x["units"] or 0) > 0:
                lots.append([x["date"], float(x["units"]), bool(re.search(r"RESTRICTED STOCK", x["description"] or "", re.I))])
            elif x["type"] == "SELL":
                q = abs(float(x["units"]))
                while q > 1e-9 and lots:
                    take = min(q, lots[0][1]); lots[0][1] -= take; q -= take
                    if lots[0][1] <= 1e-9:
                        lots.pop(0)
        lots = [l for l in lots if l[1] > 1e-9]
        if not lots or not all(l[2] for l in lots):        # ESPP shares need their purchase details – leave to you
            continue
        closes = _vest_closes(sym, min(l[0] for l in lots))
        px = [closes.get(l[0]) for l in lots]
        if all(px):
            units = sum(l[1] for l in lots)
            out[f"{acct}|{sym}"] = dict(per_share=sum(l[1] * p for l, p in zip(lots, px)) / units, units=units, auto=True)
    return out

def load_manual():
    try:
        return json.loads(MANUAL_FILE.read_text())
    except Exception:
        return []

def save_manual(items):
    MANUAL_FILE.write_text(json.dumps(items, indent=1))

def _parse_date(s, field):
    try:
        return datetime.strptime(str(s).strip(), "%Y-%m-%d").date()
    except Exception:
        raise ValueError(f"Enter the {field} date.")

def cd_value(m):
    """Principal plus interest accrued so far (APY compounding), stopping at maturity."""
    start = _parse_date(m.get("opened") or m.get("as_of") or m.get("added"), "opened")
    end = min(date.today(), _parse_date(m["matures"], "maturity")) if m.get("matures") else date.today()
    years = max(0, (end - start).days) / 365
    return m["qty"] * (1 + m["apy"] / 100) ** years

def cd_label(m):
    s = f'CD {m["apy"]:g}% APY' + ("" if m.get("opened") else f' · balance as of {m.get("as_of") or m.get("added")}')
    return s + (f' · matures {m["matures"]}' if m.get("matures") else "")

def _manual_fields(body):
    """Validate a manual holding from the form; returns the fields to store."""
    account = (body.get("account") or "").strip() or "Manual"
    symbol = (body.get("symbol") or "").strip().upper()
    qty = num(body.get("qty"))
    cost = num(body.get("cost"))
    cps = num(body.get("cost_ps"))
    if cps is not None and qty:
        cost = round(cps * qty, 2)   # cost per share wins if both are filled in
    if not symbol or qty is None or qty <= 0:
        raise ValueError("Enter a ticker and a positive number of shares (or a cash amount).")
    extra = {}
    if symbol == "CD":
        apy = num(body.get("apy"))
        if apy is None or apy < 0:
            raise ValueError("Enter the CD's APY, e.g. 4.25.")
        # Opened date is optional: without it, the amount is treated as the balance on
        # `as_of` (today when added) and interest accrues from then.
        opened = _parse_date(body.get("opened"), "opened").isoformat() if body.get("opened") else None
        matures = _parse_date(body.get("matures"), "maturity").isoformat() if body.get("matures") else None
        extra = dict(apy=apy, opened=opened, matures=matures)
        if not opened:
            extra["as_of"] = body.get("as_of") or date.today().isoformat()
        cost = qty
    elif symbol in ("CASH", "USD", "$"):
        symbol, cost = "CASH", None
    else:
        q = _cache.get(symbol, (0, {}))[1]
        if not q.get("ok"):
            q = _fetch_quote(symbol)
        if not q.get("ok"):
            raise ValueError(f"Couldn't find a quote for {symbol} on Yahoo Finance. Check the ticker.")
        _cache[symbol] = (time.time(), q)
    return dict(account=account, symbol=symbol, qty=qty, cost=cost, **extra)

def add_manual(body):
    item = dict(id=f"m{int(time.time() * 1000)}", added=date.today().isoformat(), **_manual_fields(body))
    items = load_manual()
    items.append(item)
    save_manual(items)
    return item

def update_manual(body):
    items = load_manual()
    for i, m in enumerate(items):
        if m["id"] == body.get("id"):
            if m.get("as_of") and not body.get("opened") and num(body.get("qty")) == m.get("qty"):
                body = dict(body, as_of=m["as_of"])   # balance unchanged -> keep accruing from the original date
            items[i] = dict(id=m["id"], added=m.get("added"), **_manual_fields(body))
            save_manual(items)
            return items[i]
    raise ValueError("That holding no longer exists - refresh the page.")

def delete_manual(mid):
    save_manual([m for m in load_manual() if m["id"] != mid])

REALIZED_DIR = ROOT / "data" / "realized"

def save_unique(folder, name, body, mtime=None):
    """Write `body` into folder/name (adds ' (2)' etc. if taken). Returns None if an identical file is already there."""
    folder.mkdir(parents=True, exist_ok=True)
    p = Path(name)
    for f in folder.glob("*" + p.suffix):
        if f.stat().st_size == len(body) and f.read_bytes() == body:
            return None
    dest, i = folder / name, 2
    while dest.exists():
        dest = folder / f"{p.stem} ({i}){p.suffix}"
        i += 1
    dest.write_bytes(body)
    if mtime:
        os.utime(dest, (mtime, mtime))
    return dest

def archive_realized():
    """Move realized-gain files that newer exports replace into data/realized/archive (kept, just not read)."""
    try:
        names = realized_mod.superseded(REALIZED_DIR, date.today().year)
        if names:
            arch = REALIZED_DIR / "archive"
            arch.mkdir(exist_ok=True)
            for n in names:
                src, dst = REALIZED_DIR / n, arch / n
                k = 1
                while dst.exists():
                    dst = arch / f"{Path(n).stem}.{k}{Path(n).suffix}"; k += 1
                shutil.move(str(src), str(dst))
            print("archived superseded realized files:", ", ".join(names))
        return names
    except Exception as e:
        print("archive realized failed:", str(e)[:150])
        return []

def data_health(rows, gains, ex, settings):
    """Per account: can you trust its holdings and its realized gains right now? ok / warn, with what to do."""
    st = snaptrade_status() or {}
    sync = {a.get("name"): a for a in st.get("accounts") or []}
    today = date.today()
    accts = {}
    for r in rows:
        if r["account"] in ex:
            continue
        a = accts.setdefault(r["account"], dict(value=0.0, day=0.0, synced=False, manual=r["broker"] == "Manual", bank=bool(r.get("bank")), date=None))
        a["value"] += r["value"]
        a["day"] += abs(r.get("day") or 0)
        a["synced"] = a["synced"] or bool(r.get("synced"))
        if r.get("data_date") and (not a["date"] or r["data_date"] < a["date"]):
            a["date"] = r["data_date"]
    still = db.unchanged_days([n for n, a in accts.items() if a["bank"] and a["synced"]])
    G = gains if isinstance(gains, dict) and not gains.get("error") else {}
    used = [f for f in G.get("files") or [] if f.get("used") and f["key"] and f["key"][0] in ("fid", "et")]
    since = {s["account"]: s for s in G.get("since") or []}
    balanced = {l["account"] for l in G.get("lots") or [] if str(l.get("symbol", "")).startswith("(other")}
    by_hand = {m["account"] for m in settings.get("manual_realized") or []}
    sold = {x["account"] for x in db.activities(since=f"{today.year}-01-01", types=SELL_TYPES)}
    out = []
    for name, a in sorted(accts.items(), key=lambda kv: -kv[1]["value"]):
        if abs(a["value"]) < 1:
            continue
        notes, issues, mute = [], [], None
        if a["manual"]:
            notes.append("entered by hand")
        elif a["synced"]:
            s = sync.get(name) or {}
            notes.append("synced " + (s.get("synced", "")[:10] and fmt_day(s["synced"][:10])))
            # compare like with like: SnapTrade's holdings (at its prices) vs SnapTrade's account total – live prices would
            # flag every big market move in a one-stock account
            rep, mine = s.get("reported"), s.get("value")
            # the broker's total is refreshed less often than holdings: allow for today's (and last session's) price moves
            if rep and mine is not None and abs(rep - mine) > max(1000, 0.03 * abs(rep)) + 2 * a["day"]:
                issues.append(f"holdings add up to {money_short(mine)} but the broker reports {money_short(rep)} – usually clears at the next sync")
            if a["bank"] and still.get(name, 0) >= 7:
                m = (settings.get("health_muted") or {}).get(name) or {}
                if m.get("bank_still") is not None and abs(m["bank_still"] - a["value"]) < 0.01:
                    notes.append("unchanged-balance check ignored until the balance changes")
                else:
                    issues.append(f"balance unchanged for {still[name]} days – fine if there was no activity; otherwise reconnect the bank in SnapTrade")
                    mute = dict(kind="bank_still", value=round(a["value"], 2))
        else:
            age = (today - date.fromisoformat(a["date"])).days if a["date"] else None
            notes.append(f"export from {fmt_day(a['date'])}" if a["date"] else "imported export")
            if age is not None and age > 7:
                issues.append(f"holdings are from an export {age} days old – download a fresh one")
        if alerts_mod.is_taxable(name, rows) and not a["bank"] and not a["manual"]:
            m = re.search(r"…(\d{4})$", name)
            f = next((f for f in used if m and str(f["key"][1]).endswith(m.group(1))), None)
            if f:
                notes.append(f"gain/loss file from {fmt_day(f['stamp'])}" if f.get("stamp") else "gain/loss file imported")
            elif name in by_hand:
                notes.append("sales recorded by hand")
            elif name in sold:
                issues.append("sold this year but no gain/loss file yet – download the realized gain/loss (all terms) and import it")
            else:
                notes.append("no sales this year")
            if name in since and since[name]["sales"]:
                n = len(since[name]["sales"])
                issues.append(f"{n} sale{'s' if n > 1 else ''} since that file – download a fresh gain/loss file")
            if name in balanced:
                issues.append("realized totals partly come from a Fidelity Tax Summary – import the all-terms file for detail")
        out.append(dict(account=name, ok=not issues, notes=notes, issues=issues, value=round(a["value"], 2), mute=mute))
    return out

def health_mute(b):
    """Ignore a data-health check for one account (the unchanged-bank-balance one, until the balance moves)."""
    s = load_settings()
    m = s.setdefault("health_muted", {})
    if b.get("undo"):
        m.pop(b["account"], None)
    elif b.get("kind") == "bank_still":
        m.setdefault(b["account"], {})["bank_still"] = float(b["value"])
    save_settings(s)
    return {"ok": True}

def fmt_day(d):
    try:
        return date.fromisoformat(str(d)[:10]).strftime("%b %-d")
    except Exception:
        return str(d)

def try_realized(name, body, mtime=None):
    """If this is a realized gain/loss export, store it in data/realized and return a summary."""
    import tempfile
    suffix = Path(name).suffix.lower()
    if suffix not in (".csv", ".xlsx"):
        return None
    with tempfile.TemporaryDirectory() as td:     # keep the real file name: it carries the account number and year
        tmp = Path(td) / Path(name).name
        tmp.write_bytes(body)
        try:
            d = realized_mod.detect(tmp)
        except Exception:
            d = None
    if not d:
        return None
    dest = save_unique(REALIZED_DIR, name, body, mtime)
    archive_realized()
    return dict(file=dest.name if dest else name, realized=True, lots=len(d[3]), duplicate=dest is None,
                accounts=sorted({l["account"] for l in d[3]} | ({d[4]["account"]} if d[4] else set())), positions=0, summary=bool(d[4]))

def import_csv(name, content):
    name = re.sub(r"[^A-Za-z0-9._ -]", "_", Path(name or "import.csv").name)
    r = try_realized(name, content)
    if r:
        return r
    if not name.lower().endswith(".csv"):
        raise ValueError("Please choose a .csv (or a stock-plan .xlsx gains file).")
    d = ROOT / "data"
    d.mkdir(exist_ok=True)
    tmp = d / (".incoming-" + name)
    tmp.write_bytes(content)
    try:
        got = parse_file(tmp)
    except Exception:
        tmp.unlink()
        raise
    if not got:
        tmp.unlink()
        raise ValueError("The file was recognised but contained no positions.")
    dest = d / name
    if dest.exists():
        stem, i = dest.stem, 2
        while (d / f"{stem} ({i}).csv").exists():
            i += 1
        dest = d / f"{stem} ({i}).csv"
    tmp.rename(dest)
    return {"file": dest.name, "positions": len(got), "accounts": sorted({x["account"] for x in got})}

def archive_file(name):
    for p in csv_files():
        if p.name == name:
            arch = ROOT / "data" / "archive"
            arch.mkdir(parents=True, exist_ok=True)
            p.rename(arch / f"{datetime.now():%Y%m%d-%H%M%S}-{p.name}")
            return
    raise ValueError("File not found")

# ----------------------------------------------------------------- quotes
_cache = {}
_lock = threading.Lock()
_notify_lock = threading.Lock()

def _mock_quote(sym):
    rnd = random.Random(sym)
    base = rnd.uniform(20, 600)
    prev = base * (1 + rnd.uniform(-0.03, 0.03))
    return dict(symbol=sym, name=sym, price=base, prev_close=prev, ext_price=base * (1 + rnd.uniform(-0.025, 0.025)),
                state="PRE", sector=rnd.choice(["Technology", "Healthcare", "Financial Services", "Consumer Cyclical", "Energy"]),
                qtype="ETF" if sym in MOCK_ETFS else "EQUITY", ok=True)

MOCK_ETFS = {"VTI", "VOO", "VXUS", "IXUS", "BND", "AGG", "MUB", "SUB", "VTIP", "SGOV", "AVUV", "VOOG", "FELG", "FNCL", "VXF", "DFSV", "ITOT"}

def _fetch_quote(sym):
    if MOCK:
        return _mock_quote(sym)
    try:
        import yfinance as yf
    except ImportError:
        return dict(symbol=sym, ok=False, error="yfinance not installed - launch with start.command")
    try:
        info = yf.Ticker(yahoo_symbol(sym)).info or {}
    except Exception as e:
        return dict(symbol=sym, ok=False, error=str(e)[:120])
    price = info.get("regularMarketPrice") or info.get("currentPrice") or info.get("navPrice") or info.get("previousClose")
    if price is None:
        return dict(symbol=sym, ok=False, error="no price")
    state = (info.get("marketState") or "").upper()
    ext = None
    if state in ("PRE", "PREPRE"):
        ext = info.get("preMarketPrice")
    elif state in ("POST", "POSTPOST", "CLOSED"):
        ext = info.get("postMarketPrice")
    qtype = info.get("quoteType", "")
    sector = info.get("sector") or {"ETF": "ETF", "MUTUALFUND": "Mutual fund", "MONEYMARKET": "Cash"}.get(qtype, "Other")
    return dict(symbol=sym, name=info.get("shortName") or sym, price=price, category=info.get("category"),
                earnings=info.get("earningsTimestampStart") or info.get("earningsTimestamp"),
                div_rate=info.get("trailingAnnualDividendRate") or info.get("dividendRate"),
                yld=info.get("yield") or info.get("trailingAnnualDividendYield"),
                prev_close=info.get("regularMarketPreviousClose") or info.get("previousClose"),
                ext_price=ext, state=state, sector=sector, qtype=qtype, ok=True)

_yfdata = None

def _batch_quotes(symbols):
    """One request per 50 symbols via Yahoo's quote endpoint (much faster than .info per ticker)."""
    global _yfdata
    if MOCK:
        return {s: _mock_quote(s) for s in symbols}
    from yfinance.data import YfData
    _yfdata = _yfdata or YfData()
    out = {}
    for i in range(0, len(symbols), 50):
        chunk = symbols[i:i + 50]
        ymap = {yahoo_symbol(s): s for s in chunk}
        res = _yfdata.get_raw_json("https://query1.finance.yahoo.com/v7/finance/quote",
                                   params={"symbols": ",".join(ymap), "formatted": "false"})
        for r in (res or {}).get("quoteResponse", {}).get("result", []) or []:
            sym = ymap.get(r.get("symbol"))
            price = r.get("regularMarketPrice")
            if not sym or price is None:
                continue
            state = (r.get("marketState") or "").upper()
            ext = r.get("preMarketPrice") if state in ("PRE", "PREPRE") else (
                  r.get("postMarketPrice") if state in ("POST", "POSTPOST", "CLOSED") else None)
            qtype = r.get("quoteType", "")
            chg = r.get("regularMarketChange")
            prev = price - chg if isinstance(chg, (int, float)) and price else r.get("regularMarketPreviousClose")
            out[sym] = dict(symbol=sym, name=r.get("shortName") or r.get("longName") or sym, price=price,
                            prev_close=prev, ext_price=ext, state=state, mtime=r.get("regularMarketTime"),
                            qtype=qtype, sector=None, category=r.get("longName"), ok=True,
                            earnings=r.get("earningsTimestampStart") or r.get("earningsTimestamp"),
                            div_rate=r.get("trailingAnnualDividendRate") or r.get("dividendRate"),
                            yld=r.get("trailingAnnualDividendYield"),
                            exdiv=r.get("exDividendDate"), paydate=r.get("dividendDate"))
    return out

INDEX_PROXY = {"^GSPC": "SPY", "^DJI": "DIA", "^IXIC": "QQQ"}

def fix_index_quotes(quotes):
    """Yahoo sometimes serves an index quote a whole session old (e.g. yesterday's close as 'today'). When the index's
    last trade is from an earlier day than its ETF twin's, carry it forward by the ETF's move instead."""
    out = dict(quotes)
    for idx, etf in INDEX_PROXY.items():
        q, e = out.get(idx), out.get(etf)
        if not (q and e and q.get("ok") and e.get("ok") and q.get("mtime") and e.get("mtime") and e.get("prev_close")):
            continue
        if date.fromtimestamp(q["mtime"]) < date.fromtimestamp(e["mtime"]):
            move = e["price"] / e["prev_close"]
            out[idx] = dict(q, prev_close=q["price"], price=q["price"] * move, mtime=e["mtime"], estimated=True)
    return out

def get_quotes(symbols):
    now = time.time()
    need = [s for s in symbols if s not in _cache or now - _cache[s][0] > QUOTE_TTL]
    if need:
        got = {}
        try:
            got = _batch_quotes(need)
        except Exception as e:
            print("batch quote failed, falling back to per-ticker:", str(e)[:150])
        missing = [s for s in need if s not in got]
        if missing:
            with ThreadPoolExecutor(max_workers=8) as ex:
                for q in ex.map(_fetch_quote, missing):
                    got[q["symbol"]] = q
        with _lock:
            for s, q in got.items():
                _cache[s] = (time.time(), q)
    return {s: _cache[s][1] for s in symbols if s in _cache}

# ----------------------------------------------------------------- price history (for drawdown / unusual moves)
_stats = {"data": {}, "at": 0, "running": False, "symbols": ()}
STATS_TTL = 6 * 3600

def _load_stats(symbols):
    try:
        if MOCK:
            rnd = random.Random(1)
            data = {s: dict(high=_mock_quote(s)["price"] * rnd.uniform(1.0, 1.4), low=_mock_quote(s)["price"] * rnd.uniform(0.6, 1.0), vol=rnd.uniform(0.8, 2.5)) for s in symbols}
        else:
            import yfinance as yf
            df = yf.download([yahoo_symbol(s) for s in symbols], period="1y", interval="1d", auto_adjust=False,
                             progress=False, threads=True, group_by="column")
            close = df["Close"] if "Close" in df else df
            ymap = {yahoo_symbol(s): s for s in symbols}
            data = {}
            for col in close.columns:
                ser = close[col].dropna()
                if len(ser) < 30:
                    continue
                rets = ser.pct_change().dropna().tail(60) * 100
                data[ymap.get(col, col)] = dict(high=float(ser.max()), low=float(ser.min()), vol=float(rets.std()))
        _stats.update(data=data, at=time.time(), symbols=tuple(symbols))
    except Exception as e:
        print("price history failed:", str(e)[:150])
        _stats["at"] = time.time() - STATS_TTL + 600   # retry in 10 minutes
    finally:
        _stats["running"] = False

_ai = dict(at=0.0, syms=(), hist={}, running=False)
AI_TTL = 6 * 3600

def _load_ai(syms):
    try:
        if MOCK:
            hist = ai_mod.mock_hist(syms)
        else:
            raw = scorecard_mod.price_history(syms, date.today() - timedelta(days=400), yahoo_symbol)
            hist = {s: {d: v[0] for d, v in h.items()} for s, h in raw.items()}
        _ai.update(hist=hist, at=time.time(), syms=tuple(syms))
    except Exception as e:
        print("AI price history failed:", str(e)[:150])
        _ai["at"] = time.time() - AI_TTL + 600
    finally:
        _ai["running"] = False

def ai_hist(syms):
    """Daily closes (~3 months) for the AI-linked holdings, refreshed every 6h in the background."""
    syms = tuple(syms)
    stale = time.time() - _ai["at"] > AI_TTL or not set(syms) <= set(_ai["syms"])
    if syms and stale and not _ai["running"]:
        _ai["running"] = True
        threading.Thread(target=_load_ai, args=(syms,), daemon=True).start()
    return _ai["hist"]

def price_stats(rows):
    """52-week high and normal daily swing for the 40 largest priced holdings (refreshed every 6h, in background)."""
    agg = {}
    for r in rows:
        if r["live"]:
            agg[r["symbol"]] = agg.get(r["symbol"], 0) + r["value"]
    top = tuple(sorted(sorted(agg, key=lambda s: -agg[s])[:40]))
    stale = time.time() - _stats["at"] > STATS_TTL or not set(top) <= set(_stats["symbols"])
    if top and stale and not _stats["running"]:
        _stats["running"] = True
        threading.Thread(target=_load_stats, args=(top,), daemon=True).start()
    return _stats["data"]

# ----------------------------------------------------------------- sectors (for single-stock harvest replacements)
SECTORS_FILE = ROOT / "sectors.json"
_sector_busy = set()

_sector_miss = set()

def get_sectors(symbols):
    try:
        cache = json.loads(SECTORS_FILE.read_text())
    except Exception:
        cache = {}
    missing = [s for s in symbols if s not in cache and s not in _sector_busy and s not in _sector_miss]
    if missing:
        _sector_busy.update(missing)
        def work():
            got = {}
            for s in missing[:30]:
                try:
                    if MOCK:
                        got[s] = random.Random(s).choice(["Technology", "Healthcare", "Financial Services", "Industrials"])
                    else:
                        import yfinance as yf
                        got[s] = (yf.Ticker(yahoo_symbol(s)).info or {}).get("sector")
                except Exception:
                    pass
            try:
                c = json.loads(SECTORS_FILE.read_text())
            except Exception:
                c = {}
            c.update({k: v for k, v in got.items() if v})
            SECTORS_FILE.write_text(json.dumps(c, indent=1))
            _sector_miss.update(s for s in missing[:30] if not got.get(s))
            _sector_busy.difference_update(missing)
        threading.Thread(target=work, daemon=True).start()
    return cache

INDUSTRY_FILE = ROOT / "industries.json"
_ind_busy = set()
MOCK_IND = {"NVDA": "Semiconductors", "AMD": "Semiconductors", "AVGO": "Semiconductors", "INTC": "Semiconductors",
            "AAPL": "Consumer Electronics", "MSFT": "Software - Infrastructure", "GOOGL": "Internet Content & Information"}

def get_industries(symbols):
    """Yahoo 'industry' (e.g. Semiconductors) per stock, cached; fetched in the background."""
    try:
        cache = json.loads(INDUSTRY_FILE.read_text())
    except Exception:
        cache = {}
    missing = [s for s in symbols if s and s not in cache and s not in _ind_busy]
    if missing:
        _ind_busy.update(missing)
        def work():
            got = {}
            for s in missing[:30]:
                try:
                    if MOCK:
                        got[s] = MOCK_IND.get(s, "Other")
                    else:
                        import yfinance as yf
                        got[s] = (yf.Ticker(yahoo_symbol(s)).info or {}).get("industry") or ""
                except Exception:
                    pass
            try:
                c = json.loads(INDUSTRY_FILE.read_text())
            except Exception:
                c = {}
            c.update(got)
            INDUSTRY_FILE.write_text(json.dumps(c, indent=1))
            _ind_busy.difference_update(missing)
        threading.Thread(target=work, daemon=True).start()
    return cache

# ----------------------------------------------------------------- SnapTrade brokerage sync
SYNC = snaptrade_mod.Sync(ROOT, SNAP_DIR, YAHOO_ALIASES.keys())
SYNC_EVERY = 3600              # hourly: banks refresh at SnapTrade during the day, so pick changes up within an hour
_sync_lock = threading.Lock()
_sync_last = {"at": 0.0}

def known_accounts():
    if not _last_parsed:
        load_positions()
    # names from your own exports and manual entries anchor the matching; names a sync invented don't,
    # so a better name from SnapTrade can replace them on the next sync
    return sorted({p["account"] for _, got in _last_parsed for p in got if not p.get("synced")} |
                  {m["account"] for m in load_manual()})

def snaptrade_sync(force=False):
    if MOCK or not SYNC.configured():
        return {"ok": False, "error": "not configured"}
    with _sync_lock:
        if not force and time.time() - _sync_last["at"] < 60:
            return {"ok": True, "skipped": "synced less than a minute ago"}
        _sync_last["at"] = time.time()
        res = SYNC.run(known_accounts())
        store_activities(res)
    if res.get("written"):
        print("SnapTrade sync wrote", ", ".join(res["written"]))
    return res

def store_activities(res):
    try:
        return db.save_activities(res.get("activities") or {})
    except Exception as e:
        print("couldn't store transactions:", str(e)[:200])
        return 0

# ----- transactions: exact wash-sale checks and actual income
CASHLIKE = re.compile(r"^(SPAXX|FDRXX|FZFXX|FDLXX|SPRXX|FZDXX|FCASH|CORE|SWVXX|SNVXX|SNOXX|VMFXX|VMRXX|VUSXX|FDIC\w*|QPIQQ|\w*\*\*)$")
BUY_TYPES, SELL_TYPES = ("BUY", "REI"), ("SELL",)
INCOME_TYPES = ("DIVIDEND", "INTEREST")

def trade_changes(export_changes):
    """Exact-dated buys/sells from SnapTrade for accounts that have trade history, plus the export-comparison
    changes for accounts that don't (E*TRADE until it connects, manual accounts …). Same shape as db.changes()."""
    cov = db.activity_coverage()
    acts = db.activities(since=(date.today() - timedelta(days=400)).isoformat(), types=BUY_TYPES + SELL_TYPES)
    out = []
    for x in acts:
        if not x["symbol"] or CASHLIKE.match(x["symbol"]) or not x["units"]:
            continue
        qty = abs(x["units"]) * (1 if x["type"] in BUY_TYPES else -1)
        out.append(dict(date=x["date"], account=x["account"], symbol=x["symbol"], name=x["description"],
                        kind="buy" if qty > 0 else "sell", qty_delta=qty, approx_value=abs(x["amount"] or 0),
                        since=None, exact=True, reinvest=x["type"] == "REI"))
    for c in export_changes:
        first = cov.get(c["account"], (None,))[0]
        if not first or c["date"] < first:          # account (or period) without trade history
            out.append(c)
    return out

def auto_harvests(taxable, recorded, days=400):
    """Loss sales found in the trade history (taxable accounts), so they're wash-checked even if you never
    clicked "Mark as harvested". The loss uses the cost basis the dashboard saw just before the sale, so only
    sales made after it started recording can be detected."""
    since = (date.today() - timedelta(days=days)).isoformat()
    sells = {}
    for x in db.activities(since=since, types=SELL_TYPES):
        if x["symbol"] and not CASHLIKE.match(x["symbol"]) and x["units"] and taxable(x["account"]):
            k = (x["account"], x["symbol"], x["date"])
            s = sells.setdefault(k, [0.0, 0.0])
            s[0] += abs(x["units"]); s[1] += abs(x["amount"] or 0)
    out = []
    with db.conn() as c:
        for (acct, sym, d), (units, proceeds) in sells.items():
            if any(r["symbol"] == sym and r["account"] == acct and abs((date.fromisoformat(r["date"]) - date.fromisoformat(d)).days) <= 3
                   for r in recorded):
                continue
            row = c.execute("""SELECT qty, cost FROM snapshots WHERE account=? AND symbol=? AND date<? AND cost IS NOT NULL AND qty>0
                               ORDER BY date DESC LIMIT 1""", (acct, sym, d)).fetchone()
            if not row:
                continue
            loss = proceeds - row["cost"] / row["qty"] * units
            if loss < -50:
                out.append(dict(id=f"auto:{acct}:{sym}:{d}", account=acct, symbol=sym, date=d, loss=round(loss, 2), auto=True,
                                replacement=None))
    return out

def drip_warnings(harvests):
    """For each open wash-sale window: is dividend reinvestment actually ON for that fund somewhere else?
    (seen as a reinvestment in the trade history within the last 13 months)"""
    out, today = [], date.today()
    rei = db.activities(since=(today - timedelta(days=400)).isoformat(), types=("REI",))
    for h in harvests:
        end = harvest_mod.window_end(date.fromisoformat(h["date"]))
        if end <= today:
            continue
        last = {}
        for x in rei:
            if x["symbol"] == h["symbol"] and x["account"] != h["account"]:
                last[x["account"]] = max(last.get(x["account"], ""), x["date"])
        for acct, d in last.items():
            out.append(dict(id=f"drip:{h['symbol']}:{acct}:{h['date']}", level="high" if is_ira(acct) else "medium", category="Tax",
                            title=f"Turn off dividend reinvestment for {h['symbol']} in {acct} before its next payout",
                            detail=f"It reinvested {h['symbol']} dividends there on {d}. A reinvestment before {end:%b %-d} would buy {h['symbol']} "
                                   f"inside the wash-sale window of your {h['date']} sale" + (" – in an IRA that part of the loss is lost for good." if is_ira(acct) else ".")
                                   + " In Fidelity, change that fund's dividend setting in that account from reinvest to cash."))
    return out

def held_qty(rows):
    q = {}
    for r in rows:
        q[(r["account"], r["symbol"])] = q.get((r["account"], r["symbol"]), 0) + (r["qty"] or 0)
    return lambda acct, sym: q.get((acct, sym), 0.0)

def cross_account_washes(is_ira, taxable, harvests=(), days=61):
    """Recent sells in a taxable account with a purchase of the same security in a DIFFERENT account within
    30 days either side. Only a problem if the sale was at a loss - the trade list doesn't show that."""
    since = (date.today() - timedelta(days=days)).isoformat()
    acts = [x for x in db.activities(since=(date.today() - timedelta(days=days + 31)).isoformat(), types=BUY_TYPES + SELL_TYPES)
            if x["symbol"] and not CASHLIKE.match(x["symbol"]) and x["units"]]
    recorded = {(h["symbol"], h["account"]) for h in harvests}       # already checked exactly above
    sells = [x for x in acts if x["type"] in SELL_TYPES and x["date"] >= since and taxable(x["account"])
             and (x["symbol"], x["account"]) not in recorded]
    buys = [x for x in acts if x["type"] in BUY_TYPES]
    hits = {}
    for s in sells:
        d = date.fromisoformat(s["date"])
        for b in buys:
            if b["symbol"] == s["symbol"] and b["account"] != s["account"] and abs((date.fromisoformat(b["date"]) - d).days) <= 30:
                k = (s["symbol"], s["account"], b["account"])
                h = hits.setdefault(k, dict(symbol=s["symbol"], sold_in=s["account"], bought_in=b["account"], sells=set(), buys=[], ira=is_ira(b["account"])))
                h["sells"].add(s["date"])
                if (b["date"], b["units"]) not in [(x[0], x[1]) for x in h["buys"]]:
                    h["buys"].append((b["date"], b["units"], b["type"] == "REI"))
    out = []
    for h in hits.values():
        reinv = all(x[2] for x in h["buys"])
        out.append(dict(id=f"xwash:{h['symbol']}:{h['sold_in']}:{h['bought_in']}:{max(h['sells'])}",
                        level="medium" if h["ira"] else "info", category="Tax",
                        title=f"Check: {h['symbol']} sold in {h['sold_in']} and bought in {h['bought_in']} within 30 days",
                        detail=f"Sold {', '.join(sorted(h['sells']))}; bought " + "; ".join(f"{u:,.3f} sh on {d}{' (dividend reinvestment)' if r else ''}" for d, u, r in sorted(h["buys"])[:4])
                               + (". If that sale was at a loss, it's a wash sale" + (" – and because the purchase was in an IRA, that part of the loss is lost for good." if h["ira"] else " (the loss moves into the new shares' cost).")
                               + (" Turning off dividend reinvestment for this fund in that account prevents it." if reinv else ""))))
    return out

def ledger(ex, days=800):
    """[[date, account, "inc"|"fee", amount, source]] - dividends/interest/fund distributions paid and advisory fees."""
    since = (date.today() - timedelta(days=days)).isoformat()
    is_dist = lambda x: x["type"] == "ADJUSTMENT" and re.search(r"CAP(ITAL)? GAIN", x["description"] or "", re.I) and (x["amount"] or 0) > 0
    out = []
    for x in db.activities(since=since):
        if x["account"] in ex:
            continue
        amt = x["amount"] or 0
        if x["type"] in INCOME_TYPES and amt > 0 or is_dist(x):
            s = x["symbol"] or ("Interest" if x["type"] == "INTEREST" else "Other")
            if CASHLIKE.match(s):
                s = "Cash / money market"
            out.append([x["date"], x["account"], "inc", round(amt, 2), s])
        elif amt < 0 and re.search(r"ADVISORY FEE|MANAGEMENT FEE", x["description"] or "", re.I):
            out.append([x["date"], x["account"], "fee", round(-amt, 2), ""])
        elif x["type"] in ("CONTRIBUTION", "WITHDRAWAL", "TRANSFER") and amt:
            out.append([x["date"], x["account"], "flow", round(amt, 2), x["type"].lower()])
    return out

def income_received(rows, ex):
    """Dividends, interest and fund distributions actually paid (from trade history), plus fees."""
    today = date.today()
    y0, m12 = f"{today.year}-01-01", (today - timedelta(days=365)).isoformat()
    acts = db.activities(since=min(y0, m12))
    if not acts:
        return None
    taxable_acct = {r["account"]: alerts_mod.is_taxable(r["account"], rows) for r in rows}
    is_dist = lambda x: x["type"] == "ADJUSTMENT" and re.search(r"CAP(ITAL)? GAIN", x["description"] or "", re.I) and (x["amount"] or 0) > 0
    out = dict(ytd=0.0, m12=0.0, taxable_ytd=0.0, by_month={}, by_account={}, by_symbol={}, fees_ytd=0.0, advisory_ytd=0.0,
               advisory_12m=0.0, fee_accounts={}, accounts=sorted({x["account"] for x in acts}))
    for x in acts:
        if x["account"] in ex:
            continue
        amt = x["amount"] or 0
        if x["type"] in INCOME_TYPES and amt > 0 or is_dist(x):
            if x["date"] >= m12:
                out["m12"] += amt
            if x["date"] >= y0:
                out["ytd"] += amt
                if taxable_acct.get(x["account"], True):
                    out["taxable_ytd"] += amt
                out["by_month"][x["date"][:7]] = out["by_month"].get(x["date"][:7], 0) + amt
                out["by_account"][x["account"]] = out["by_account"].get(x["account"], 0) + amt
                s = x["symbol"] or ("Interest" if x["type"] == "INTEREST" else "Other")
                if CASHLIKE.match(s):
                    s = "Cash / money market"
                out["by_symbol"][s] = out["by_symbol"].get(s, 0) + amt
        fee = -amt if amt < 0 else 0
        if re.search(r"ADVISORY FEE|MANAGEMENT FEE", x["description"] or "", re.I) and fee:
            if x["date"] >= m12:
                out["advisory_12m"] += fee
            if x["date"] >= y0:
                out["advisory_ytd"] += fee
                out["fee_accounts"][x["account"]] = out["fee_accounts"].get(x["account"], 0) + fee
        elif x["type"] == "FEE" and x["date"] >= y0:
            out["fees_ytd"] += fee + (x["fee"] or 0)
    out["by_account"] = sorted(out["by_account"].items(), key=lambda kv: -kv[1])
    out["by_symbol"] = sorted(out["by_symbol"].items(), key=lambda kv: -kv[1])[:12]
    out["by_month"] = sorted(out["by_month"].items())
    return out

def snaptrade_loop():
    time.sleep(20)
    while True:
        try:
            if SYNC.configured():
                snaptrade_sync(force=True)
        except Exception as e:
            print("SnapTrade sync failed:", str(e)[:200])
        time.sleep(SYNC_EVERY)

def snaptrade_status():
    st = SYNC.state()
    return dict(configured=SYNC.configured(), last_run=st.get("last_run"), last_ok=st.get("last_ok"), ok=st.get("ok"),
                error=st.get("error"), accounts=st.get("accounts", []), connections=st.get("connections", []),
                notes=st.get("notes", []), every_hours=SYNC_EVERY // 3600)

def snaptrade_alerts():
    s = snaptrade_status()
    if not s["configured"]:
        return []
    out = []
    for c in s["connections"]:
        if c.get("disabled"):
            out.append(dict(id=f"snap:disabled:{c.get('id')}", level="medium", category="Data",
                            title=f"{c.get('name')} connection in SnapTrade needs reconnecting",
                            detail="Sign in to SnapTrade and reconnect it (brokerages expire these links now and then). "
                                   "Until then those accounts use your last sync or CSV import."))
    last = s.get("last_ok")
    age_h = (datetime.now().astimezone() - datetime.fromisoformat(last)).total_seconds() / 3600 if last else None
    if s.get("error") and (age_h is None or age_h > 24):
        out.append(dict(id=f"snap:error:{(last or 'never')[:10]}", level="medium", category="Data",
                        title="SnapTrade sync isn't working", detail=s["error"]))
    return out

# ----------------------------------------------------------------- look-through exposure
FUNDS = exposure_mod.Funds(ROOT / "fund_data.json", mock=MOCK)
_last = {}      # rows etc. from the latest build, for on-demand calculations (New cash)

def lookthrough(rows, ex):
    funds = sorted({r["symbol"] for r in rows if r.get("live") and r.get("qtype") in exposure_mod.FUND_TYPES} | set(PROXIES))
    data = FUNDS.ensure(funds, yahoo_symbol)
    def mix_for(r):
        if r.get("live") or r["cash"] or r["sector"] == "Bonds & CDs":
            return None
        return (r.get("est") or {}).get("mix") or proxy_mix(r.get("name"))
    first = exposure_mod.compute(rows, ex, data, {}, mix_for)
    secs = get_sectors([c["symbol"] for c in first["companies"][:30]] + [r["symbol"] for r in rows if r.get("live") and r.get("qtype") == "EQUITY"])
    res = exposure_mod.compute(rows, ex, data, secs, mix_for)
    by = {}
    names = {r["account"] for r in rows}
    for a in sorted(names - set(ex)):
        x = exposure_mod.compute(rows, set(ex) | (names - {a}), data, secs, mix_for)
        by[a] = dict(total=x["total"], buckets=x["buckets"],
                     sectors=[{k: s.get(k) for k in ("key", "name", "value", "pct_stocks", "pct_known", "market_pct")} for s in x["sectors"]])
    res["by_account"] = by
    return res

# ----------------------------------------------------------------- estimates for funds without a ticker
PROXIES = ("VTI", "VXUS", "BND", "VOO", "VXF")

def proxy_mix(desc, today=None):
    """Index-fund mix that tracks a 529 portfolio / 401(k) trust fund closely enough to estimate its daily move."""
    d = (desc or "").upper()
    if "STABLE VALUE" in d or "MONEY MARKET" in d:
        return None                                         # barely moves – keep the export price
    if re.search(r"\b500\b", d):
        return {"VOO": 1.0}
    if "EXT MKT" in d or "EXTENDED" in d or "COMPLETION" in d:
        return {"VXF": 1.0}
    if re.search(r"INT[’']?L|INT STK|TOT INT|INTERNATIONAL|FOREIGN|EX[- ]US", d):
        return {"VXUS": 1.0}
    if re.search(r"BOND|INCOME|TREAS", d) and not re.search(r"PORTFOLIO|PORT\b", d):
        return {"BND": 1.0}
    m = re.search(r"\b(20[3-7]\d)\b", d)
    if m:                                                   # target-date / college-year portfolio: glide path
        years = max(0, int(m.group(1)) - (today or date.today()).year)
        eq = max(0.3, min(0.95, 0.45 + 0.03 * years))        # ~75% stocks 10 yrs out, ~93% at 16 yrs
        return {"VTI": round(eq * 0.7, 3), "VXUS": round(eq * 0.3, 3), "BND": round(1 - eq, 3)}
    if "AGGRESSIVE" in d or "GROWTH" in d or "EQUITY" in d or "STOCK" in d or "TOTAL MKT" in d:
        return {"VTI": 0.7, "VXUS": 0.3}
    if "CONSERVATIVE" in d or "INCOME" in d:
        return {"VTI": 0.14, "VXUS": 0.06, "BND": 0.8}
    if "MODERATE" in d or "BALANCED" in d:
        return {"VTI": 0.42, "VXUS": 0.18, "BND": 0.4}
    return None

def estimate_factor(mix, since, quotes, since_time=""):
    """(price factor since `since`, today's move) from the proxy funds; None if data is missing.
    An export taken before the 4 pm ET close carries the previous day's fund price, so compare from the prior close."""
    B = db.bench_closes(PROXIES)
    before_close = bool(since_time) and since_time < "16:00"
    f = day = 0.0
    for s, w in mix.items():
        closes = B.get(s, {})
        then_keys = [k for k in closes if (k < since if before_close else k <= since)]
        if not then_keys:
            return None
        then = closes[max(then_keys)]
        q = quotes.get(s, {})
        now = q.get("price") if q.get("ok") else (closes[max(closes)] if closes else None)
        if not now or not then:
            return None
        f += w * now / then
        if q.get("ok") and q.get("prev_close"):
            day += w * (now / q["prev_close"] - 1)
    return f, day

# ----------------------------------------------------------------- benchmarks (SPY, AGG daily closes)
BENCH = ("SPY", "AGG")
_bench = {"at": 0, "running": False}

def refresh_bench(start):
    """Fetch daily closes for the benchmarks and estimate proxies since `start` (background, at most every 6 hours)."""
    start = min(start, _bench.get("need_from") or start)
    if _bench["running"] or (time.time() - _bench["at"] < 6 * 3600 and start >= _bench.get("have_from", "9999")):
        return
    _bench["have_from"] = start
    _bench["running"] = True
    def work():
        try:
            if MOCK:
                rnd = random.Random(3)
                d0 = date.fromisoformat(start) - timedelta(days=10)
                px = {"SPY": 600.0, "AGG": 98.0}
                rows = []
                for i in range((date.today() - d0).days + 1):
                    d = d0 + timedelta(days=i)
                    if d.weekday() < 5:
                        for s in BENCH + PROXIES:
                            px.setdefault(s, 100.0)
                            px[s] *= 1 + rnd.gauss(0.0005, 0.01 if s not in ("AGG", "BND") else 0.003)
                            rows.append((d.isoformat(), s, px[s]))
            else:
                import yfinance as yf
                df = yf.download(list(BENCH + PROXIES), start=(date.fromisoformat(start) - timedelta(days=10)).isoformat(),
                                 interval="1d", auto_adjust=True, progress=False, threads=True)
                close = df["Close"]
                rows = [(idx.date().isoformat(), s, float(close[s][idx])) for s in BENCH + PROXIES for idx in close.index
                        if close[s][idx] == close[s][idx]]
            db.save_bench(rows)
            _bench["at"] = time.time()
        except Exception as e:
            print("benchmark fetch failed:", str(e)[:150])
            _bench["at"] = time.time() - 6 * 3600 + 900       # retry in 15 min
        finally:
            _bench["running"] = False
    threading.Thread(target=work, daemon=True).start()

def performance(excluded):
    """Time-weighted index of your portfolio vs SPY and an 80/20 SPY/AGG mix, on the days you have snapshots."""
    first, rets = db.daily_returns(excluded)
    if not first:
        return dict(points=[])
    refresh_bench(first)
    B = db.bench_closes(BENCH)
    def close_on(sym, d):            # last close on or before d
        s = B.get(sym, {})
        ks = [k for k in s if k <= d]
        return s[max(ks)] if ks else None
    pts = [dict(date=first, port=100.0, spy=100.0, mix=100.0)]
    p = s = m = 100.0
    for cur, r, prev in rets:
        p *= 1 + r
        s0, s1, a0, a1 = close_on("SPY", prev), close_on("SPY", cur), close_on("AGG", prev), close_on("AGG", cur)
        rs = (s1 / s0 - 1) if s0 and s1 else 0.0
        ra = (a1 / a0 - 1) if a0 and a1 else 0.0
        s *= 1 + rs
        m *= 1 + 0.8 * rs + 0.2 * ra
        pts.append(dict(date=cur, port=p, spy=s, mix=m))
    return dict(points=pts, have_bench=bool(B.get("SPY")))

# ----------------------------------------------------------------- notifications
NOTIFIED_FILE = ROOT / "notified.json"

def payout_alerts(ex, days=10):
    """Matured bonds/CDs paid out in the last few days (from the trade history): the cash is waiting to be used."""
    since = (date.today() - timedelta(days=days)).isoformat()
    out = []
    for x in db.activities(since=since):
        if x["account"] in ex or (x["amount"] or 0) < 1000 or not re.search(r"REDEMPTION PAYOUT|MATURITY|MATURED", x["description"] or "", re.I):
            continue
        d = x["description"] or ""
        what = "CD" if re.search(r"\bCD\b", d) else "Treasury" if re.search(r"TREAS", d, re.I) else "bond"
        out.append(dict(id=f"payout:{x['account']}:{x['symbol']}:{x['date']}", level="medium", category="Calendar",
                        title=f"{money_short(x['amount'])} from a matured {what} is sitting in cash",
                        detail=f"Paid into {x['account']} on {x['date']}. Roll it into a new bond/CD (Bonds, CDs & Cash shows "
                               f"today's Treasury yields) or put it to work toward your targets (Invest)."))
    return out

def is_ira(account):
    return not alerts_mod.is_taxable(account, [])

def calendar_events(rows, settings, ex, days=30):
    """Next `days` days: earnings, ex-dividend dates, maturities, wash-sale windows, tax deadlines."""
    today = date.today()
    end = today.toordinal() + days
    ev = []
    P = [r for r in rows if r["account"] not in ex]
    by = {}
    for r in P:
        if not r["cash"]:
            b = by.setdefault(r["symbol"], dict(value=0.0, r=r))
            b["value"] += r["value"]
    for s, b in by.items():
        r = b["r"]
        if r.get("earnings") and r.get("qtype") == "EQUITY" and b["value"] >= 10000:
            d = datetime.fromtimestamp(r["earnings"]).date()
            if today <= d and d.toordinal() <= end:
                ev.append(dict(date=d.isoformat(), kind="earnings", title=f"{s} earnings", detail=f"you hold {money_short(b['value'])}"))
        if r.get("exdiv") and b["value"] >= 5000:
            d = datetime.fromtimestamp(r["exdiv"]).date()
            if today <= d and d.toordinal() <= end:
                ev.append(dict(date=d.isoformat(), kind="dividend", title=f"{s} ex-dividend", detail=f"{money_short(b['value'])} held"))
    for r in P:
        m = alerts_mod.maturity(r)
        if m and today <= m and m.toordinal() <= end:
            ev.append(dict(date=m.isoformat(), kind="maturity", title=f"{'CD' if r['symbol'] == 'CD' else r['symbol']} matures",
                           detail=f"{money_short(r['value'])} in {r['account']}"))
    for h in settings.get("harvests", []):
        d = harvest_mod.window_end(date.fromisoformat(h["date"]))
        if today <= d and d.toordinal() <= end:
            ev.append(dict(date=d.isoformat(), kind="tax", title=f"{h['symbol']} wash window ends", detail="OK to buy back"))
    y = today.year
    for d, t, det in ((date(y, 1, 15), "Q4 estimated tax due", "for last year"), (date(y, 4, 15), "Tax filing + Q1 estimate", ""),
                      (date(y, 6, 15), "Q2 estimated tax due", ""), (date(y, 9, 15), "Q3 estimated tax due", ""),
                      (date(y + 1, 1, 15), "Q4 estimated tax due", f"for {y}"), (date(y, 12, 31), "Last day for tax-loss harvesting", f"{y} sales")):
        if today <= d and d.toordinal() <= end:
            ev.append(dict(date=d.isoformat(), kind="tax", title=t, detail=det))
    px = {}
    for r in P:
        if r.get("price"):
            px.setdefault(r["symbol"], r["price"])
    for g in settings.get("grants") or []:
        for v in g.get("vests") or []:
            d = date.fromisoformat(v["date"])
            if today <= d and d.toordinal() <= end:
                p = px.get(g["symbol"])
                ev.append(dict(date=v["date"], kind="vest", title=f"{g['symbol']} vest: {v['units']:,.0f} units" + (f" ({g['label']})" if g.get("label") else ""),
                               detail=(f"≈ {money_short(v['units'] * p)} before tax at today's price" if p else "") + " – sell-to-cover withholds tax"))
    for t in settings.get("todos") or []:
        if not t.get("done") and t.get("date") and date.fromisoformat(t["date"]).toordinal() <= end:
            ev.append(dict(date=max(t["date"], today.isoformat()), kind="todo", title=t["title"], detail=t.get("detail", "")))
    return sorted(ev, key=lambda e: e["date"])

def rsu_tax_rate(cfg):
    """Federal bracket at your expected income (Tax settings) + 2.35% Medicare + state: tax on each extra $ of vest income."""
    st, inc = cfg.get("filing", "mfj"), cfg.get("other_income")
    if not inc:
        return None
    ti = max(0.0, inc - (cfg.get("deduction") or realized_mod.STD_DEDUCTION[st]))
    r = next(rt for top, rt in realized_mod.BRACKETS[st] if ti <= top)
    return r + 0.0235 + (cfg.get("state_rate") or 0) / 100

def grant_action(b):
    """Add or replace an award ({id, symbol, vests:[{date, units}]}) or remove one."""
    s = load_settings()
    G = s["grants"]
    if b.get("action") == "delete":
        s["grants"] = [g for g in G if g["id"] != str(b.get("id"))]
    elif b.get("action") == "rename":
        lbl = re.sub(r"\s+", " ", str(b.get("label") or "")).strip()[:60]
        ad = str(b.get("award_date") or "").strip()
        if ad:
            date.fromisoformat(ad)
        for g in G:
            if g["id"] == str(b.get("id")):
                if "award_date" in b:
                    if ad:
                        g["award_date"] = ad
                    else:
                        g.pop("award_date", None)
                if lbl:
                    g["label"] = lbl
                else:
                    g.pop("label", None)
    else:
        g = b.get("grant") or {}
        gid, sym = str(g.get("id") or "").strip(), str(g.get("symbol") or "").strip().upper()
        if not gid or not re.fullmatch(r"[A-Z.\-]{1,8}", sym):
            raise ValueError("Give the award an ID and a stock symbol.")
        vests = []
        for v in g.get("vests") or []:
            d, u = str(v.get("date")), float(v.get("units") or 0)
            date.fromisoformat(d)
            if u <= 0:
                raise ValueError(f"Units for {d} must be more than 0.")
            vests.append(dict(date=d, units=u))
        if not vests:
            raise ValueError("No vest dates found – paste lines like 03/17/2027 224.")
        vests.sort(key=lambda v: v["date"])
        new = dict(id=gid, symbol=sym, name=g.get("name") or f"{sym} award {gid}", vests=vests)
        old = next((x for x in G if x["id"] == gid), None)
        for k in ("label", "award_date"):
            if old and old.get(k):
                new[k] = old[k]  # a re-paste keeps the name and date you gave it
        s["grants"] = [x for x in G if x["id"] != gid] + [new]
    save_settings(s)
    return s["grants"]

def save_goal(b):
    s = load_settings()
    g = s["goal"]
    lim = dict(monthly_spend=(0, 1e6), birth_year=(1930, 2010), return_pct=(-5, 20), return_ret_pct=(-5, 20), inflation_pct=(0, 15), contrib_monthly=(0, 1e6), swr_pct=(1, 10), retire_age=(30, 90), ss_monthly=(0, 50000), ss_age=(62, 70))
    for k, (lo, hi) in lim.items():
        if b.get(k) not in (None, ""):
            v = num(b[k])
            if v is None or not lo <= v <= hi:
                raise ValueError(f"{k.replace('_', ' ')} must be between {lo:g} and {hi:g}")
            g[k] = int(v) if k in ("birth_year", "retire_age", "ss_age") else v
    if "include_unvested" in b:
        g["include_unvested"] = bool(b["include_unvested"])
    if isinstance(b.get("skip"), list):
        g["skip"] = [str(a)[:200] for a in b["skip"][:200] if isinstance(a, str)]
    g.pop("count", None)
    save_settings(s)
    return g

def todo_action(b):
    s = load_settings()
    for t in s["todos"]:
        if t["id"] == b.get("id"):
            t["done"] = date.today().isoformat() if b.get("action") == "done" else None
    save_settings(s)
    return s["todos"]

def money_short(v):
    return alerts_mod.money(v)

def ntfy_send(title, body, priority=3, tags="chart_with_upwards_trend"):
    """Push to your phone via ntfy (https://ntfy.sh or a self-hosted server). URL = server + secret topic."""
    url = (load_settings()["alerts"].get("ntfy_url") or "").strip()
    if not url or MOCK:
        return False
    import urllib.request, urllib.parse
    q = urllib.parse.urlencode(dict(title=title, priority=priority, tags=tags))   # query params keep unicode intact
    req = urllib.request.Request(f"{url}?{q}", data=body.encode("utf-8"), method="POST")
    try:
        urllib.request.urlopen(req, timeout=10).read()
        return True
    except Exception as e:
        print("ntfy failed:", str(e)[:120])
        return False

def notify_new(alerts, enabled):
    """Mac notification for each new high/medium alert; an alert notifies again only after it has cleared."""
    try:
        seen = json.loads(NOTIFIED_FILE.read_text())
    except Exception:
        seen = {}
    current = {a["id"] for a in alerts}
    seen = {k: v for k, v in seen.items() if k in current}
    fresh = [a for a in alerts if a["level"] in ("high", "medium") and a["id"] not in seen]
    for a in fresh:
        seen[a["id"]] = date.today().isoformat()
    if enabled and fresh and not MOCK and load_settings()["alerts"].get("ntfy_url"):
        for a in fresh[:4]:
            ntfy_send(f"{a['category']}: {a['title']}", a["detail"][:300], 4 if a["level"] == "high" else 3,
                      "warning" if a["level"] == "high" else "bell")
        if len(fresh) > 4:
            ntfy_send("Portfolio", f"{len(fresh) - 4} more alerts – open the dashboard")
    if enabled and sys.platform == "darwin" and not MOCK:
        for a in fresh[:4]:
            title = json.dumps("Portfolio – " + a["category"])
            subtitle, body = json.dumps(a["title"]), json.dumps(a["detail"][:180])
            subprocess.run(["osascript", "-e", f"display notification {body} with title {title} subtitle {subtitle}"],
                           capture_output=True, timeout=10)
        if len(fresh) > 4:
            subprocess.run(["osascript", "-e", f'display notification "{len(fresh) - 4} more alerts – open the dashboard" '
                            f'with title "Portfolio"'], capture_output=True, timeout=10)
    if not MOCK:
        NOTIFIED_FILE.write_text(json.dumps(seen, indent=1))
    return fresh

# ----------------------------------------------------------------- build
def build():
    _basis_overrides.clear()
    try:
        _basis_overrides.update(auto_vest_basis())
    except Exception as e:
        print("auto vest basis failed:", str(e)[:150])
    _basis_overrides.update(load_settings().get("cost_basis") or {})     # what you entered wins
    positions, files, errors = load_positions()
    tickers = sorted({p["symbol"] for p in positions if not p["cash"] and not p.get("option") and not p.get("fixed") and not p.get("unlisted")})
    est_on = load_settings()["alerts"].get("estimate_unlisted", True)
    est_mix = {}
    if est_on:
        for p in positions:
            # synced 529 / 401(k) funds get Fidelity's real price every day, so no estimate is needed
            if p.get("unlisted") and not p.get("fixed") and not p["cash"] and p.get("csv_price") and p.get("data_date") and not p.get("synced"):
                mix = proxy_mix(p.get("desc"))
                if mix:
                    est_mix[id(p)] = mix
        if est_mix:
            oldest = min(p["data_date"] for p in positions if id(p) in est_mix)
            _bench["need_from"] = min(oldest, _bench.get("need_from") or oldest)
            refresh_bench(oldest)
    quotes = get_quotes(tickers + sorted({m[0] for m in MARKET_SYMBOLS + INDEX_SYMBOLS + RATE_SYMBOLS} | {"VOO"} | set(INDEX_PROXY.values())) + (list(PROXIES) if est_mix else []))
    quotes = fix_index_quotes(quotes)
    states = [quotes[t]["state"] for t in tickers if t in quotes and quotes[t].get("ok")]
    state = max(set(states), key=states.count) if states else "UNKNOWN"

    rows = []
    for p in positions:
        q = quotes.get(p["symbol"], {})
        live = bool(q.get("ok")) and not p["cash"] and not p.get("fixed") and not p.get("option") and not p.get("unlisted")
        price = q["price"] if live else (p["csv_price"] or ((p["csv_value"] or 0) / p["qty"] if p["qty"] else 0))
        value = p["qty"] * price if (live or p["csv_value"] is None) else p["csv_value"]
        if p["cash"]:
            value = p["csv_value"] or p["qty"]
        prev = q.get("prev_close") if live else None
        day = p["qty"] * (price - prev) if prev else 0.0
        ext = q.get("ext_price") if live else None
        ext_move = p["qty"] * (ext - price) if ext else 0.0
        est = None
        if id(p) in est_mix:
            ef = estimate_factor(est_mix[id(p)], p["data_date"], quotes, p.get("data_time", ""))
            if ef:
                factor, dmove = ef
                price = p["csv_price"] * factor
                value = p["qty"] * price
                day = value - value / (1 + dmove) if dmove else 0.0
                est = dict(since=p["data_date"], factor=factor, mix=est_mix[id(p)], export_price=p["csv_price"])
        cost = p["cost"]
        if cost is None and not p["cash"]:
            cps = (_basis_overrides.get(f'{p["account"]}|{p["symbol"]}') or {}).get("per_share")
            if cps:
                cost = p["qty"] * cps
        unpriced = not live and not p["cash"] and not p["csv_value"] and not p["csv_price"]
        if unpriced:
            cost = None      # no price at all (e.g. Yahoo unreachable for a manual holding): don't invent a loss
        rows.append(dict(
            broker=p["broker"], account=p["account"], symbol=p["symbol"],
            name=(q.get("name") if live else None) or p["desc"] or p["symbol"],
            qty=p["qty"], price=price, prev_close=prev, ext_price=ext,
            value=value, cost=cost, gain=(value - cost) if cost is not None and not p["cash"] else None,
            day=day, ext_move=ext_move, cash=p["cash"], live=live,
            sector=asset_class(p, q if live else {}), stock_sector=q.get("sector") if live else None,
            manual_id=p.get("manual_id"), data_date=p.get("data_date"), unpriced=unpriced, est=est, synced=bool(p.get("synced")), bank=bool(p.get("bank"))))
        rows[-1]["stress"] = stress(p, rows[-1]["sector"])
        rows[-1].update(desc=p.get("desc"), fixed=bool(p.get("fixed")), matures=p.get("matures"),
                        qtype=q.get("qtype") if live else None, earnings=q.get("earnings") if live else None,
                        div_rate=q.get("div_rate") if live else None, **{"yield": q.get("yld") if live else None},
                        apy=p.get("apy"), exdiv=q.get("exdiv") if live else None)

    def move(sym):
        q = quotes.get(sym)
        if not (q and q.get("ok")):
            return None
        last = q["ext_price"] if q.get("ext_price") and sym == "^VIX" else q["price"]
        ref = q["prev_close"] or last
        return last, (last / ref - 1) * 100 if ref else 0
    market = []
    futs = {i: f for (i, _), (f, _) in zip(INDEX_SYMBOLS, MARKET_SYMBOLS) if i != "^VIX"}   # ^GSPC -> ES=F …
    for sym, label in INDEX_SYMBOLS:
        m = move(sym)
        if not m:
            continue
        item = dict(symbol=sym, label=label, price=m[0], pct=m[1])
        if state != "REGULAR" and sym in futs:     # outside regular hours: the day's close move plus where futures are now
            f = move(futs[sym])
            if f:
                item.update(fut=f[1], fut_price=f[0], session="last close" if state in ("PRE", "PREPRE") else "today")
        market.append(item)

    # S&P (VOO) daily closes for the weekly comparison; the history is cached for hours, so pin today to the live quote
    spx = dict(_ai["hist"].get("VOO") or {})
    vq = quotes.get("VOO") or {}
    if spx and vq.get("ok") and vq.get("price"):
        spx[date.today().isoformat()] = vq["price"]

    total = sum(r["value"] for r in rows)
    failed = [t for t in tickers if not quotes.get(t, {}).get("ok")]
    quotes_ok = not any(r["unpriced"] for r in rows) and len(failed) <= 0.2 * max(1, len(tickers))
    if SAVE:
        try:
            db.ingest_exports(_last_parsed)
        except Exception as e:
            print("export ingest failed:", str(e)[:150])
    history = update_history(rows, save=quotes_ok)
    settings = load_settings()
    ex = set(settings["excluded"])
    hist_totals = [(h["date"], h["value"] if "value" in h else sum(v for k, v in h["accounts"].items() if k not in ex))
                   for h in history]
    alert_list = alerts_mod.compute(rows, settings["alerts"], excluded=ex, price_stats=price_stats(rows),
                                    history=hist_totals if quotes_ok else None, market_state=state, cash_days=db.cash_streaks())
    harvest_syms = {r["symbol"] for r in rows if r.get("gain") is not None and r["gain"] <= -settings["alerts"]["tlh_min"]
                    and alerts_mod.is_taxable(r["account"], rows)}
    # funds inside an open wash-sale window must not be bought anywhere either
    harvest_syms |= {h["symbol"] for h in settings.get("harvests", [])
                     if harvest_mod.window_end(date.fromisoformat(h["date"])) > date.today()}
    try:
        plan = planner.rebalance(rows, settings["alerts"], excluded=ex, harvest_symbols=harvest_syms)
    except Exception as e:
        plan = dict(error=str(e))
    try:
        buckets = planner.tax_buckets(rows, excluded=ex)
    except Exception as e:
        buckets = dict(error=str(e))
    try:                                            # dividends/interest/advisory fees actually paid (feeds fees, managed-account detection)
        inc = dict(received=income_received(rows, ex))
    except Exception as e:
        inc = dict(received=dict(error=str(e)[:200]))
    try:
        stock_losers = sorted({r["symbol"] for r in rows if r.get("qtype") == "EQUITY" and (r.get("gain") or 0) < 0})
        tlh = harvest_mod.plan(rows, settings["alerts"], excluded=ex, harvests=settings["harvests"],
                               account_modes=settings["tlh_accounts"], sectors=get_sectors(stock_losers))
        alert_list = [x for x in alert_list if not x["id"].startswith("tlh:")]
        if tlh["candidates"]:
            alert_list.append(dict(id="tlh:summary", level="info", category="Tax",
                                   title=f"Tax-loss harvest: {money_short(-tlh['total_loss'])} of losses available "
                                         f"({len(tlh['candidates'])} positions)",
                                   detail=f"Worth about {money_short(tlh['total_save'])} in tax at {tlh['tax_rate']:g}%. "
                                          "See Taxes."))
        alert_list += harvest_mod.window_alerts(settings["harvests"], rows)
        is_tax = lambda a: alerts_mod.is_taxable(a, rows)
        found = auto_harvests(is_tax, settings["harvests"])
        # loss sales found in the trade history open a wash-sale window too: don't suggest buying them anywhere
        recent = {f["symbol"] for f in found if harvest_mod.window_end(date.fromisoformat(f["date"])) > date.today()}
        # never suggest a replacement you sold at a loss within the last 30 days (any account, managed ones too):
        # buying it back would wash that loss
        no_buy = {}
        for h in settings["harvests"] + found:
            end = harvest_mod.window_end(date.fromisoformat(h["date"]))
            if end > date.today():
                no_buy[h["symbol"]] = max(no_buy.get(h["symbol"], end), end)
        for c in tlh.get("candidates", []):
            if c["replacement"] in no_buy:
                old = c["replacement"]
                c["replacement"], c["alternative"] = (c["alternative"], None) if c.get("alternative") and c["alternative"] not in no_buy else ("SGOV", None)
                c["conflicts"] = c.get("conflicts", []) + [f"{old} was sold at a loss recently – don't buy it before {no_buy[old]:%b %-d} "
                                                           f"or that loss is washed; {c['replacement']} instead."]
        if recent - harvest_syms:
            harvest_syms |= recent
            try:
                plan = planner.rebalance(rows, settings["alerts"], excluded=ex, harvest_symbols=harvest_syms)
            except Exception as e:
                plan = dict(error=str(e))
        wash = harvest_mod.wash_check(settings["harvests"] + found, trade_changes(db.changes(5000)), is_ira, held_qty(rows))
        npos = {}
        for r in rows:
            npos[r["account"]] = npos.get(r["account"], 0) + 1
        own = [f for f in found if npos.get(f["account"], 0) < 50]   # a managed account harvests on its own
        alert_list += harvest_mod.window_alerts(own, rows)
        alert_list += drip_warnings(settings["harvests"] + own)
        tlh["wash"] = wash
        tlh["exact_trades"] = bool(db.activity_coverage())
        alert_list += harvest_mod.wash_alerts(wash)
        try:
            alert_list += cross_account_washes(is_ira, is_tax, settings["harvests"] + found)
        except Exception as e:
            print("cross-account wash scan failed:", str(e)[:150])
        alert_list.sort(key=lambda x: (alerts_mod.LEVEL_ORDER[x["level"]], x["category"]))
    except Exception as e:
        tlh = dict(error=str(e))
    try:
        perf = performance(ex)
    except Exception as e:
        perf = dict(points=[], error=str(e))
    try:
        events = calendar_events(rows, settings, ex, 45)
    except Exception as e:
        events = []
        print("calendar failed:", e)
    try:
        expo = lookthrough(rows, ex)
    except Exception as e:
        expo = dict(error=str(e)[:200])
    try:
        gains = realized_summary(settings, rows)
        alert_list += gains_file_alerts(gains)
    except Exception as e:
        gains = dict(error=str(e))
    ai_hist([ai_mod.BENCH])                        # daily S&P 500 (VOO) closes for the weekly / per-account comparisons
    received = inc.get("received") if isinstance(inc, dict) else None
    try:
        loc = planner.location(rows, settings["tax"], excluded=ex)
    except Exception as e:
        loc = dict(error=str(e)[:200])
    try:
        rates = {lbl: quotes[s]["price"] for s, lbl in RATE_SYMBOLS if quotes.get(s, {}).get("ok")}
        lad = planner.ladder(rows, ex, rates=rates)
    except Exception as e:
        lad = dict(error=str(e)[:200])
    try:
        fee_info = planner.fees(rows, FUNDS.load(), received, ex)
    except Exception as e:
        fee_info = dict(error=str(e)[:200])
    try:
        cc = settings.get("conc") or {}
        chosen = settings.get("managed_accounts")
        mg = set(chosen) if chosen is not None else set((received or {}).get("fee_accounts") or {})
        top = [(t[0], t[2]) for t in (FUNDS.load().get("VTI") or {}).get("top") or []]
        syms = [c["symbol"] for c in (expo.get("companies") or [])[:40]] + [t[0] for t in top]
        rnet = (gains.get("net") or 0.0) if gains.get("year") == date.today().year else 0.0
        conc = planner.concentration(rows, expo, settings["tax"], cc, get_industries(syms), settings["alerts"]["single_stock_max"],
                                     managed=mg, excluded=ex, realized_net=rnet, market_top=top) if expo.get("total") else None
        if conc is not None:
            conc["inputs"] = dict(next_income=cc.get("next_income"), ease_to=cc.get("ease_to"), industry_mult=cc.get("industry_mult"))
    except Exception as e:
        conc = dict(error=str(e)[:200])
    _mc = settings.get("managed_accounts")
    mg_moves = set(_mc) if _mc is not None else set((received or {}).get("fee_accounts") or {})
    _last.update(rows=rows, ex=ex, harvest_syms=harvest_syms)
    account_types = {a: planner.account_type(a, rows) for a in {r["account"] for r in rows}}
    est_rows = [r for r in rows if r.get("est") and r["account"] not in ex]
    if est_rows:
        accts = sorted({r["account"] for r in est_rows})
        since = min(r["est"]["since"] for r in est_rows)
        age = (date.today() - date.fromisoformat(since)).days
        drift = sum(r["value"] for r in est_rows) - sum(r["qty"] * r["est"]["export_price"] for r in est_rows)
        if age >= 1:
            alert_list.append(dict(id=f"est:{since}", level="medium" if age > settings["alerts"]["stale_days"] else "info",
                                   category="Data",
                                   title=f"Estimated values in {len(accts)} account{'s' if len(accts) > 1 else ''} – sync with Fidelity",
                                   detail=f"{', '.join(a.replace('Fidelity ', '') for a in accts)}: 529 / 401(k) funds have no live price, "
                                          f"so they're estimated from similar index funds since your {since} export "
                                          f"({'+' if drift >= 0 else '−'}{alerts_mod.money(abs(drift))} so far). Import a fresh Fidelity "
                                          f"positions export to replace the estimate with Fidelity's real price."))
            alert_list.sort(key=lambda x: (alerts_mod.LEVEL_ORDER[x["level"]], x["category"]))
    snap_al = snaptrade_alerts()
    if snap_al:
        alert_list = snap_al + alert_list
    if not quotes_ok:
        alert_list.insert(0, dict(id="data:quotes", level="medium", category="Data",
                                  title=f"Live prices unavailable for {len(failed)} holdings",
                                  detail="Values for those use the last export price (manual holdings show $0). "
                                         "Check your internet connection; it retries every minute."))
    try:
        alert_list += payout_alerts(ex)
    except Exception as e:
        print("payout alerts failed:", str(e)[:150])
    # synced bank balances that haven't moved in a week usually mean the bank link is stuck, not a quiet account
    try:
        banks = sorted({r["account"] for r in rows if r.get("bank") and r.get("synced") and r["account"] not in ex})
        for a, n in db.unchanged_days(banks).items():
            if n >= 7:
                alert_list.append(dict(id=f"bankstale:{a}", level="info", category="Data",
                                       title=f"{a}: balance unchanged for {n} days",
                                       detail="SnapTrade keeps sending the same balance. If you've had transactions since, the bank link is stuck – "
                                              "reconnect that bank in SnapTrade (remove and add it again)."))
    except Exception as e:
        print("bank staleness check failed:", str(e)[:150])
    for t in settings.get("todos") or []:
        if not t.get("done") and t.get("date") and t["date"] <= date.today().isoformat():
            alert_list.append(dict(id=f"todo:{t['id']}", level="medium", category="Plan", title=f"Plan step due: {t['title']}",
                                   detail=t.get("detail", "") + " Tick it off on the Alerts page when done."))
    dismissed = settings.get("dismissed") or {}
    alerts_done = [dict(a, done_at=dismissed[a["id"]].get("at")) for a in alert_list if a["id"] in dismissed]
    alert_list = [a for a in alert_list if a["id"] not in dismissed]
    with _notify_lock:
        notify_new(alert_list, settings["alerts"].get("notify", True))
    return dict(version=VERSION, as_of=datetime.now().isoformat(timespec="seconds"), market_state=state, mock=MOCK,
                positions=rows, market=market, history=history, mgain=db.market_gains(ex), health=data_health(rows, gains, ex, settings), refpx=period_refs(rows, ex), rsu_rate=rsu_tax_rate(settings['tax']), stats={k: dict(high=v.get('high'), low=v.get('low')) for k, v in (_stats.get('data') or {}).items()}, ledger=ledger(ex), moves=db.moves(7, ex, mg_moves), files=files, errors=errors, manual=load_manual(), settings=settings, alerts=alert_list, alerts_done=alerts_done, plan=plan, buckets=buckets, harvest=tlh, gains=gains, events=events, perf=perf, changes=db.changes(150, ex), db=db.stats(), exposure=expo, snaptrade=snaptrade_status(), income=inc,
                location=loc, ladder=lad, fees=fee_info, conc=conc, spx=spx, account_types=account_types, today=date.today().isoformat(),
                failed=failed)

DB_FILE = ROOT / "portfolio.db"
SAVE = not MOCK or os.environ.get("PORTFOLIO_SAVE_IN_MOCK") == "1"
db = DB(DB_FILE)
db.migrate_history_json(HISTORY_FILE)     # one-time; history.json is left in place as a backup

def update_history(rows, save=True):
    """Save today's per-account values and per-holding snapshot to portfolio.db; return the chart history."""
    if save and SAVE and sum(r["value"] for r in rows) > 0:
        db.save_day(rows)
    return db.history()

# ----------------------------------------------------------------- server
TAILNET = [ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48")]

def client_allowed(addr):
    """Always this Mac; your Tailscale devices only when phone access is on. Everyone else is refused."""
    try:
        ip = ipaddress.ip_address(addr.split("%")[0])
    except ValueError:
        return False
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return True
    remote = os.environ.get("PORTFOLIO_REMOTE") == "1" or bool(load_settings()["alerts"].get("phone_access"))
    return remote and any(ip in n for n in TAILNET)

def tailscale_urls():
    """http://<tailscale-ip>:port and the MagicDNS-style name, if Tailscale is running on this Mac."""
    urls, out = [], ""
    for cmd in (["tailscale", "ip", "-4"], ["/Applications/Tailscale.app/Contents/MacOS/Tailscale", "ip", "-4"],
                ["ip", "-4", "-o", "addr"], ["ifconfig"]):
        try:
            out += subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout + "\n"
        except Exception:
            pass
    for ip in dict.fromkeys(re.findall(r"(?<![\d.])(100\.\d+\.\d+\.\d+)", out)):
        if ipaddress.ip_address(ip) in TAILNET[0]:
            urls.append(f"http://{ip}:{PORT}")
    if urls:
        urls.append(f"http://{socket.gethostname().split('.')[0].lower()}:{PORT}")
    return urls

# ----------------------------------------------------------------- app lock (PIN)
AUTH_FILE = ROOT / "auth.json"
SESSIONS, FAILS, AUTH_LOCK = {}, {}, threading.Lock()
SESSION_MAX = 12 * 3600          # sign in again at least every 12 hours
LOCK_CHOICES = (0, 1, 5, 15, 60)  # minutes of inactivity; 0 = whenever you leave the app

def load_auth():
    try:
        return json.loads(AUTH_FILE.read_text())
    except Exception:
        return {}

def save_auth(a):
    tmp = AUTH_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(a))
    os.chmod(tmp, 0o600)
    tmp.replace(AUTH_FILE)

def _hash_pin(pin, salt, n=300_000):
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), n).hex()

def check_pin(pin):
    a = load_auth()
    return bool(a.get("hash")) and hmac.compare_digest(_hash_pin(str(pin), a["salt"], a.get("n", 300_000)), a["hash"])

def set_pin(new, lock_min=None):
    a = load_auth()
    if new is not None:
        new = str(new).strip()
        if len(new) < 6:
            raise ValueError("Use at least 6 digits or characters.")
        a["salt"] = secrets.token_hex(16); a["n"] = 300_000; a["hash"] = _hash_pin(new, a["salt"])
        with AUTH_LOCK:
            SESSIONS.clear()            # a new PIN signs every device out
    if lock_min is not None:
        a["lock_min"] = int(lock_min) if int(lock_min) in LOCK_CHOICES else 5
    if not a.get("hash"):
        raise ValueError("Set a PIN first.")
    save_auth(a)

def clear_pin():
    if AUTH_FILE.exists():
        AUTH_FILE.unlink()
    with AUTH_LOCK:
        SESSIONS.clear()

def lock_seconds():
    m = load_auth().get("lock_min", 5)
    return 20 if m == 0 else m * 60   # "when I leave the app" still allows a quick 20-second app switch

def client_ip(h):
    try:
        ip = ipaddress.ip_address(h.client_address[0].split("%")[0])
    except ValueError:
        return None
    return getattr(ip, "ipv4_mapped", None) or ip

def _forwarded(h):
    return any(h.headers.get(k) for k in ("X-Forwarded-For", "Tailscale-User-Login", "Forwarded"))

def is_local(h):
    """This machine itself (or an SSH tunnel into it) - not something forwarded by tailscale serve or a proxy."""
    ip = client_ip(h)
    return bool(ip) and ip.is_loopback and not _forwarded(h)

def is_trusted(h):
    """A Tailscale device you marked 'skip PIN'. Tailscale addresses can't be faked: each is tied to that device's key."""
    ip = client_ip(h)
    if not ip or _forwarded(h) or not any(ip in n for n in TAILNET):
        return False
    return str(ip) in {t["ip"] for t in load_auth().get("trusted", [])}

def set_trusted(h, add=None, remove=None, name=""):
    a = load_auth()
    if not a.get("hash"):
        raise ValueError("Set a PIN first.")
    t = [x for x in a.get("trusted", []) if x["ip"] != remove]
    if add:
        ip = client_ip(h)
        if not ip or _forwarded(h) or not any(ip in n for n in TAILNET):
            raise ValueError("Only a device connecting directly over Tailscale can be trusted.")
        t = [x for x in t if x["ip"] != str(ip)] + [dict(ip=str(ip), name=(name or "").strip()[:40] or str(ip), added=date.today().isoformat())]
    a["trusted"] = t
    save_auth(a)

def _cookie(h, name="pf_session"):
    for part in (h.headers.get("Cookie") or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == name:
            return v
    return ""

def authed(h):
    if not load_auth().get("hash") or is_local(h) or is_trusted(h):
        return True
    tok, now, limit = _cookie(h), time.time(), lock_seconds()
    try:   # the page reports how long it has been idle / in the background, so an app left open still locks
        idle = max(0.0, float(h.headers.get("X-Idle") or 0))
    except ValueError:
        idle = 0.0
    with AUTH_LOCK:
        ses = SESSIONS.get(tok)
        if not ses:
            return False
        if now - ses["created"] > SESSION_MAX or now - ses["last"] > limit or idle > limit:
            SESSIONS.pop(tok, None)
            return False
        ses["last"] = now - idle
        return True

def login_attempt(h, pin):
    who, now = h.client_address[0], time.time()
    with AUTH_LOCK:
        f = FAILS.get(who, {"n": 0, "until": 0})
        if now < f["until"]:
            raise ValueError(f"Too many tries - wait {int(f['until'] - now) + 1} seconds.")
    if not check_pin(pin):
        with AUTH_LOCK:
            f["n"] += 1
            if f["n"] >= 5:   # 5 misses -> 1 min, then 2, 4 ... up to an hour
                f["until"] = now + min(3600, 60 * 2 ** (f["n"] - 5))
            FAILS[who] = f
        time.sleep(1)
        raise ValueError("Wrong PIN.")
    tok = secrets.token_urlsafe(32)
    with AUTH_LOCK:
        FAILS.pop(who, None)
        SESSIONS[tok] = {"created": now, "last": now}
    return tok

LOGIN_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes"><meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<link rel="manifest" href="/manifest.json"><link rel="apple-touch-icon" href="/icon.png"><title>Portfolio</title>
<style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0d0d0d;color:#eee;font:16px -apple-system,system-ui,sans-serif}
form{width:min(320px,86vw);text-align:center}img{width:64px;height:64px;border-radius:14px}h1{font-size:20px;font-weight:600;margin:14px 0 22px}
input{width:100%;box-sizing:border-box;font-size:22px;letter-spacing:.3em;text-align:center;padding:12px;border-radius:12px;border:1px solid #333;background:#181818;color:#fff}
button{margin-top:14px;width:100%;padding:12px;font-size:16px;border:0;border-radius:12px;background:#2f6fde;color:#fff}
.u{position:absolute;left:-9999px;opacity:0}#m{min-height:20px;margin-top:12px;color:#ff6b6b;font-size:14px}</style></head><body>
<form id="f" autocomplete="on"><img src="/icon.png" alt=""><h1>Portfolio is locked</h1>
<input class="u" name="username" autocomplete="username" value="portfolio" tabindex="-1" aria-hidden="true">
<input id="p" name="password" type="password" inputmode="numeric" autocomplete="current-password" placeholder="PIN" autofocus required>
<button>Unlock</button><div id="m"></div></form>
<script>document.getElementById("f").onsubmit=async e=>{e.preventDefault();const m=document.getElementById("m");m.textContent="";
const r=await fetch("/api/login",{method:"POST",headers:{"X-Portfolio":"1","Content-Type":"application/json"},body:JSON.stringify({pin:document.getElementById("p").value})});
const j=await r.json();if(j.ok)location.replace("/");else{m.textContent=j.error||"Wrong PIN.";document.getElementById("p").value=""}}</script></body></html>"""

PUBLIC = ("/login", "/manifest.json", "/icon.png", "/icon-512.png")

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def gate(self):
        """True if the request may go on; otherwise sends the lock screen (or a 401 for API calls)."""
        path = self.path.split("?")[0]
        if path in PUBLIC or authed(self):
            return True
        if path.startswith("/api/"):
            self._send(json.dumps({"error": "locked", "locked": True}), "application/json", 401)
        else:
            self._send(LOGIN_HTML, "text/html; charset=utf-8")
        return False

    def parse_request(self):
        ok = super().parse_request()
        if ok and not client_allowed(self.client_address[0]):
            self.send_error(403, "Not allowed - turn on phone access in the dashboard and use Tailscale")
            return False
        return ok

    def _send(self, body, ctype, code=200):
        b = body.encode() if isinstance(body, str) else body
        gz = len(b) > 2048 and "gzip" in (self.headers.get("Accept-Encoding") or "")
        if gz:
            b = gzip.compress(b, 5)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if gz:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if not self.gate():
            return
        if self.path == "/login":
            self.send_response(302); self.send_header("Location", "/"); self.end_headers()
        elif self.path.startswith("/api/data"):
            try:
                d = build()
                a = load_auth()
                ip = client_ip(self)
                d["lock"] = dict(pin=bool(a.get("hash")), lock_min=a.get("lock_min", 5), local=is_local(self),
                                 trusted_here=is_trusted(self), trusted=a.get("trusted", []),
                                 can_trust=bool(ip) and not _forwarded(self) and any(ip in n for n in TAILNET), ip=str(ip or ""))
                d["setup"] = dict(done=d["settings"].get("setup_done", False), local=is_local(self), demo=demo_on())
                self._send(json.dumps(d), "application/json")
            except Exception as e:
                self._send(json.dumps({"error": str(e)}), "application/json", 500)
        elif self.path.startswith("/api/refprices"):
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query)
            rows = (_last or {}).get("rows") or []
            ex = load_settings()["excluded"]
            res = {k: ref_prices(rows, ex, q[k][0]) for k in ("from", "to") if q.get(k) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", q[k][0])}
            self._send(json.dumps(res), "application/json")
        elif self.path.startswith("/api/pricehist"):
            from urllib.parse import urlparse, parse_qs
            sym = parse_qs(urlparse(self.path).query).get("symbol", [""])[0].upper()
            self._send(json.dumps((_phist.get("data") or {}).get(sym) or {}), "application/json")
        elif self.path.startswith("/api/symbol"):
            from urllib.parse import urlparse, parse_qs
            sym = parse_qs(urlparse(self.path).query).get("symbol", [""])[0].upper()
            ex = load_settings()["excluded"]
            self._send(json.dumps(db.symbol_history(sym, ex)), "application/json")
        elif self.path.startswith("/api/wash_report"):
            from urllib.parse import urlparse, parse_qs
            year = parse_qs(urlparse(self.path).query).get("year", [""])[0]
            s = load_settings()
            res = harvest_mod.wash_check(s["harvests"], trade_changes(db.changes(5000)), is_ira)
            body = harvest_mod.report_csv(res, year or None).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/csv")
            self.send_header("Content-Disposition", f'attachment; filename="wash-sale-report-{year or "all"}.csv"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/icon.png" or self.path == "/icon-512.png":
            f = ROOT / self.path.lstrip("/")
            self._send(f.read_bytes() if f.exists() else b"", "image/png", 200 if f.exists() else 404)
        elif self.path == "/manifest.json":
            self._send(json.dumps(dict(name="Portfolio", short_name="Portfolio", start_url="/", display="standalone",
                                       background_color="#0d0d0d", theme_color="#0d0d0d",
                                       icons=[dict(src="/icon-512.png", sizes="512x512", type="image/png"),
                                              dict(src="/icon.png", sizes="180x180", type="image/png")])),
                       "application/manifest+json")
        elif self.path.startswith("/api/ping"):
            self._send('{"ok":true}', "application/json")
        elif self.path.startswith("/api/phone"):
            self._send(json.dumps(dict(enabled=os.environ.get("PORTFOLIO_REMOTE") == "1" or bool(load_settings()["alerts"].get("phone_access")),
                                       forced=os.environ.get("PORTFOLIO_REMOTE") == "1", urls=tailscale_urls())), "application/json")
        elif self.path in ("/", "/index.html"):
            # the page's version always matches the server's, so the "newer version" banner can't get stuck
            html = re.sub(r"const APP_VERSION = \d+;", f"const APP_VERSION = {VERSION};", (ROOT / "dashboard.html").read_text(), count=1)
            self._send(html, "text/html; charset=utf-8")
        else:
            self._send("not found", "text/plain", 404)

def _json_body(h):
    n = int(h.headers.get("Content-Length") or 0)
    return h.rfile.read(n) if n else b""

def _post(self):
    from urllib.parse import urlparse, parse_qs
    u = urlparse(self.path)
    if self.headers.get("X-Portfolio") != "1":  # blocks cross-site form posts from other web pages
        return self._send(json.dumps({"error": "forbidden"}), "application/json", 403)
    if u.path == "/api/login":
        try:
            tok = login_attempt(self, json.loads(_json_body(self) or b"{}").get("pin", ""))
        except ValueError as e:
            return self._send(json.dumps({"error": str(e)}), "application/json", 401)
        secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
        body = json.dumps({"ok": True}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Set-Cookie", f"pf_session={tok}; Path=/; HttpOnly; SameSite=Strict; Max-Age={SESSION_MAX}{secure}")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        return self.wfile.write(body)
    if not self.gate():
        return
    try:
        if u.path == "/api/lock":
            with AUTH_LOCK:
                SESSIONS.pop(_cookie(self), None)
            res = {"ok": True}
        elif u.path == "/api/trust":
            b = json.loads(_json_body(self) or b"{}")
            set_trusted(self, add=b.get("add"), remove=b.get("remove"), name=b.get("name", ""))
            res = {"ok": True}
        elif u.path == "/api/pin":
            b = json.loads(_json_body(self) or b"{}")
            if load_auth().get("hash") and not is_local(self) and not check_pin(b.get("current", "")):
                time.sleep(1)
                raise ValueError("Current PIN is wrong.")
            if b.get("remove"):
                clear_pin()
            else:
                set_pin(b.get("new") or None, b.get("lock_min"))
            if b.get("new") and not is_local(self):   # keep this device signed in after changing the PIN
                tok = secrets.token_urlsafe(32)
                with AUTH_LOCK:
                    SESSIONS[tok] = {"created": time.time(), "last": time.time()}
                body = json.dumps({"ok": True}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Set-Cookie", f"pf_session={tok}; Path=/; HttpOnly; SameSite=Strict; Max-Age={SESSION_MAX}")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                return self.wfile.write(body)
            res = {"ok": True}
        elif u.path == "/api/import":
            name = parse_qs(u.query).get("name", ["import.csv"])[0]
            res = import_csv(name, _json_body(self))
        elif u.path == "/api/manual":
            res = add_manual(json.loads(_json_body(self) or b"{}"))
        elif u.path == "/api/manual/update":
            res = update_manual(json.loads(_json_body(self) or b"{}"))
        elif u.path == "/api/manual/delete":
            delete_manual(json.loads(_json_body(self))["id"]); res = {"ok": True}
        elif u.path == "/api/ntfy_test":
            if not load_settings()["alerts"].get("ntfy_url"):
                raise ValueError("Enter your ntfy topic URL and save first.")
            ok = ntfy_send("Portfolio test", "Notifications from your dashboard are working.", 3, "white_check_mark")
            if not ok:
                raise ValueError("Couldn't reach ntfy – check the URL and that the server can reach the internet.")
            res = {"ok": True}
        elif u.path == "/api/snaptrade/sync":
            res = snaptrade_sync()
            if not res.get("ok") and res.get("error") != "not configured":
                raise ValueError(res.get("error"))
        elif u.path == "/api/newcash":
            b = json.loads(_json_body(self) or b"{}")
            if not _last:
                build()
            res = planner.new_cash(_last["rows"], load_settings()["alerts"], b.get("account"), num(b.get("amount")),
                                   bool(b.get("new_money")), excluded=_last["ex"], harvest_symbols=_last["harvest_syms"])
        elif u.path == "/api/conc":
            b = json.loads(_json_body(self) or b"{}")
            s = load_settings()
            c = s.get("conc") or {}
            c.pop("employer", None)
            ni = num(b.get("next_income")) if b.get("next_income") not in (None, "") else None
            if ni is not None and not 0 <= ni < 1e8:
                raise ValueError("Next year's income looks wrong.")
            c["next_income"] = ni
            c.pop("industry_max", None)
            for k, lo, hi, msg in (("ease_to", 0.5, 50, "Ease-to must be between 0.5 and 50%."),
                                   ("industry_mult", 1, 10, "Industry multiple must be between 1 and 10."),
                                   ("single_max", 1, 100, "Trim-above must be between 1 and 100%.")):
                if b.get(k) not in (None, ""):
                    v = float(b[k])
                    if not lo <= v <= hi:
                        raise ValueError(msg)
                    if k == "single_max":
                        s["alerts"]["single_stock_max"] = v
                    else:
                        c[k] = v
            s["conc"] = c
            save_settings(s)
            res = {"ok": True}
        elif u.path == "/api/managed":
            b = json.loads(_json_body(self) or b"{}")
            s = load_settings()
            s["managed_accounts"] = sorted({str(a) for a in b.get("accounts") or []})
            save_settings(s)
            res = {"ok": True}
        elif u.path == "/api/setup":
            res = set_setup(json.loads(_json_body(self) or b"{}"))
        elif u.path == "/api/demo":
            res = set_demo(bool(json.loads(_json_body(self) or b"{}").get("on")))
        elif u.path in ("/api/snaptrade/keys", "/api/snaptrade/remove"):
            if not is_local(self):     # keys are only ever typed on the computer that runs the app
                raise ValueError("For safety, SnapTrade keys can only be set on the computer running the dashboard.")
            if u.path.endswith("remove"):
                SYNC.remove(); res = {"ok": True}
            else:
                res = snaptrade_keys(json.loads(_json_body(self) or b"{}"))
        elif u.path == "/api/yearend":
            res = set_yearend(json.loads(_json_body(self) or b"{}"))
        elif u.path == "/api/tax":
            res = set_tax(json.loads(_json_body(self) or b"{}"))
        elif u.path == "/api/alert":
            res = alert_action(json.loads(_json_body(self) or b"{}"))
        elif u.path == "/api/health_mute":
            res = health_mute(json.loads(_json_body(self) or b"{}"))
        elif u.path == "/api/goal":
            res = save_goal(json.loads(_json_body(self) or b"{}"))
        elif u.path == "/api/grants":
            res = grant_action(json.loads(_json_body(self) or b"{}"))
        elif u.path == "/api/todo":
            res = todo_action(json.loads(_json_body(self) or b"{}"))
        elif u.path == "/api/harvest":
            res = harvest_action(json.loads(_json_body(self) or b"{}"))
        elif u.path == "/api/settings":
            res = set_alert_settings(json.loads(_json_body(self) or b"{}"))
        elif u.path == "/api/exclude":
            b = json.loads(_json_body(self)); res = set_excluded(b["account"], bool(b["excluded"]))
        elif u.path == "/api/archive":
            archive_file(json.loads(_json_body(self))["file"]); res = {"ok": True}
        else:
            return self._send("not found", "text/plain", 404)
        self._send(json.dumps(res), "application/json")
    except Exception as e:
        self._send(json.dumps({"error": str(e)}), "application/json", 400)

Handler.do_POST = _post

def snaptrade_cli():
    import getpass
    if "--snaptrade-remove" in sys.argv:
        SYNC.remove()
        print("SnapTrade keys removed. Synced files already imported stay in your history.")
        print("Also revoke access in SnapTrade (dashboard → API key) if you're done with it.")
        return
    if "--snaptrade-setup" in sys.argv:
        print("Paste the two values from https://dashboard.snaptrade.com/api-key (typing is hidden).")
        cid = getpass.getpass("Client ID: ").strip()
        key = getpass.getpass("Consumer key: ").strip()
        if not cid or not key:
            sys.exit("Both values are needed.")
        SYNC.save_keys(cid, key)
        print("Saved to snaptrade.json (readable only by you).")
    print("Syncing…")
    res = SYNC.run(known_accounts())
    if not res.get("ok"):
        sys.exit("Failed: " + res.get("error", "unknown error"))
    n = store_activities(res)
    if n:
        print(f"  stored {n} transactions (trade history)")
    st = SYNC.state()
    for c in st.get("connections", []):
        print(f"  connection: {c['name']} ({c.get('label') or ''}){'  ← DISABLED, reconnect in SnapTrade' if c['disabled'] else ''}")
    for a in res["accounts"]:
        print(f"  {a['name']:<45} {a['positions']:>4} holdings  ${a['value']:>13,.2f}  {'(matches your existing account)' if a['matched'] else '(NEW account name)'}")
    if st.get("cost_basis"):
        print("  cost basis from SnapTrade looked like:", ", ".join(st["cost_basis"]))
    for n in res.get("notes", []):
        print("  note:", n)
    print("Wrote:", ", ".join(res["written"]) or "nothing new since the last sync")
    print("Done. Restart the service so it syncs on its own every few hours:  sudo systemctl restart portfolio")

def main():
    archive_realized()
    if "--set-pin" in sys.argv or "--clear-pin" in sys.argv:   # run on the server if you forget the PIN
        import getpass
        if "--clear-pin" in sys.argv:
            clear_pin(); print("App lock removed. Restart the service: sudo systemctl restart portfolio")
            return
        p1 = getpass.getpass("New PIN (6+): "); p2 = getpass.getpass("Again: ")
        if p1 != p2:
            sys.exit("PINs don't match.")
        set_pin(p1); print("PIN set. Restart the service (sudo systemctl restart portfolio) to sign other devices out.")
        return
    if "--snaptrade-setup" in sys.argv or "--snaptrade-sync" in sys.argv or "--snaptrade-remove" in sys.argv:
        return snaptrade_cli()
    if "--check" in sys.argv:  # print parsed data and exit
        d = build()
        print(json.dumps({k: d[k] for k in ("files", "errors", "failed", "market_state")}, indent=1))
        for p in d["positions"]:
            print(f'{p["account"]:<32} {p["symbol"]:<8} qty={p["qty"]:<10g} value={p["value"]:>12,.2f} live={p["live"]}')
        return
    def background():
        """Keep checking (and notifying) every 5 minutes even when the page is closed."""
        while True:
            time.sleep(300)
            try:
                build()
            except Exception as e:
                print("background check failed:", str(e)[:150])
    threading.Thread(target=background, daemon=True).start()
    threading.Thread(target=snaptrade_loop, daemon=True).start()
    class DualStack(ThreadingHTTPServer):
        address_family = socket.AF_INET6
        def server_bind(self):
            try:
                self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            except Exception:
                pass
            super().server_bind()
    remote = os.environ.get("PORTFOLIO_REMOTE") == "1" or bool(load_settings()["alerts"].get("phone_access"))
    with socket.socket() as probe:                  # already running (e.g. start.command double-clicked twice)?
        if probe.connect_ex(("127.0.0.1", PORT)) == 0:
            print(f"The dashboard is already running at http://127.0.0.1:{PORT}")
            if "--no-browser" not in sys.argv:
                webbrowser.open(f"http://127.0.0.1:{PORT}")
            return
    if not remote:                                  # default: only this computer can connect at all
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    else:
        try:
            srv = DualStack(("::", PORT), Handler)  # all interfaces; access is limited in client_allowed()
        except OSError:
            srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    url = f"http://127.0.0.1:{PORT}"
    print(f"Portfolio dashboard running at {url}  (Ctrl+C to stop)")
    if "--no-browser" not in sys.argv:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass

if __name__ == "__main__":
    main()
