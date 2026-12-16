"""Realized gains/losses from broker exports + a federal tax estimate.

Supported files (put in data/realized/, or use Import / add):
  * Fidelity   Realized_Gain_Loss_Account_<acct>_shortTerm.csv / _longTerm.csv
  * E*TRADE    GainsAndLosses*.csv  (brokerage "Gains & Losses" download)
  * Stock plan GL_Collapsed*.xlsx   (E*TRADE / Morgan Stanley at Work stock-plan G&L: RSU, ESPP)
  * Fidelity   Tax_Summary_<year>_Account_<acct>.csv  (year-to-date totals: net ST/LT, dividends, interest).
               Where lot files are missing or incomplete, its ST/LT totals win; its dividends/interest are added to the tax estimate.
Stock-plan lots are the detail behind the same sales in the brokerage G&L, so matching brokerage rows are dropped.
"""
import csv
import re
import zipfile
import xml.etree.ElementTree as ET
from datetime import date, datetime
from pathlib import Path

# ---------------------------------------------------------------- 2026 federal tables (update yearly)
BRACKETS = {   # ordinary income: (upper limit of bracket, rate)
    "mfj": [(24800, .10), (100800, .12), (211400, .22), (403550, .24), (512450, .32), (768700, .35), (float("inf"), .37)],
    "single": [(12400, .10), (50400, .12), (105700, .22), (201775, .24), (256225, .32), (640600, .35), (float("inf"), .37)],
}
LTCG = {"mfj": [(98900, 0), (613700, .15), (float("inf"), .20)],
        "single": [(49450, 0), (545500, .15), (float("inf"), .20)]}
NIIT_THRESHOLD = {"mfj": 250000, "single": 200000}
STD_DEDUCTION = {"mfj": 32200, "single": 16100}
TAX_YEAR_TABLES = 2026

def num(s):
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return float(s)
    s = str(s).strip()
    if s in ("", "--", "n/a"):
        return None
    neg = "-" in s or (s.startswith("(") and s.endswith(")"))
    s = re.sub(r"[^\d.]", "", s)
    if not s:
        return None
    return -float(s) if neg else float(s)

def mask(acct):
    d = re.sub(r"\D", "", acct or "")
    return "…" + d[-4:] if len(d) >= 4 else (acct or "")

def pdate(s):
    for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(str(s).strip(), fmt).date()
        except (ValueError, TypeError):
            pass
    return None

# ---------------------------------------------------------------- minimal .xlsx reader (no extra packages)
def read_xlsx(path):
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(path) as z:
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", ns):
                shared.append("".join(t.text or "" for t in si.iter("{%s}t" % ns["m"])))
        sheet = sorted(n for n in z.namelist() if n.startswith("xl/worksheets/sheet"))[0]
        rows = []
        for row in ET.fromstring(z.read(sheet)).iter("{%s}row" % ns["m"]):
            cells = {}
            for c in row.findall("m:c", ns):
                ref = re.match(r"([A-Z]+)", c.get("r")).group(1)
                col = 0
                for ch in ref:
                    col = col * 26 + ord(ch) - 64
                t, v = c.get("t"), c.find("m:v", ns)
                if t == "s" and v is not None:
                    val = shared[int(v.text)]
                elif t == "inlineStr":
                    val = "".join(x.text or "" for x in c.iter("{%s}t" % ns["m"]))
                else:
                    val = v.text if v is not None else None
                cells[col - 1] = val
            rows.append([cells.get(i) for i in range(max(cells) + 1)] if cells else [])
        return rows

# ---------------------------------------------------------------- parsers -> lots
def lot(source, account, symbol, desc, qty, acquired, sold, proceeds, cost, gain, term, wash=0.0, note=""):
    return dict(source=source, account=account, symbol=symbol, desc=desc, qty=qty, acquired=acquired, sold=sold,
                proceeds=proceeds, cost=cost, gain=gain, term=term, wash=wash, note=note)

def parse_fidelity(path, rows):
    h = rows[0]
    term = "Long" if any("long term" in x.lower() for x in h) else "Short"
    m = re.search(r"Account_([A-Z0-9]+)", path.name)
    account = f"Fidelity …{m.group(1)[-4:]}" if m else "Fidelity"
    gcol = next(i for i, x in enumerate(h) if "gain/loss" in x.lower())
    # "all terms" exports have both a Short Term and a Long Term Gain/Loss column; each row fills one of them
    scol = next((i for i, x in enumerate(h) if "short term" in x.lower() and "gain/loss" in x.lower()), None)
    lcol = next((i for i, x in enumerate(h) if "long term" in x.lower() and "gain/loss" in x.lower()), None)
    both = scol is not None and lcol is not None
    out = []
    for r in rows[1:]:
        if len(r) <= gcol:
            continue
        if both:
            lv = num(r[lcol]) if len(r) > lcol else None
            term, gcol = ("Long", lcol) if lv is not None and num(r[scol]) is None else ("Short", scol)
        if not r[0] and len(r) > 3 and r[3].strip().lower() == "wash sale":
            out.append(lot("Fidelity", account, "(wash sale adj.)", "Wash sale loss disallowed", 0, None, None,
                           0, 0, num(r[gcol]) or 0, term, wash=num(r[gcol]) or 0))
            continue
        if not r[0] or not r[4]:
            continue
        sym = r[0].split("(")[0] or r[0].strip("()")
        out.append(lot("Fidelity", account, sym, r[1], num(r[2]), r[3], pdate(r[4]), num(r[5]), num(r[6]),
                       num(r[gcol]) or 0, term))
    return out

def parse_etrade(path, rows):
    account, end, out, hdr = "E*TRADE", None, [], None
    for i, r in enumerate(rows):
        nxt = rows[i + 1] if i + 1 < len(rows) else []
        if r and r[0] == "Account" and nxt and re.search(r"-\s?\d{4}", nxt[0]) and account == "E*TRADE":
            account = f"E*TRADE …{re.sub(r'[^0-9]', '', nxt[0])[-4:]}"
        if r and r[0] == "Account" and any("End" in x for x in r) and nxt:
            end = pdate(nxt[2])
        if r and r[0] == "Symbol" and "Gain $" in r:
            hdr = r
            continue
        if hdr and r and r[0] and r[0] != "Total" and not r[0].startswith("Generated"):
            c = {k: j for j, k in enumerate(hdr)}
            dates = [j for j, k in enumerate(hdr) if k == "Date"]
            acq = r[dates[0]] if dates and r[dates[0]] != "--" else None
            sold = pdate(r[dates[1]]) if len(dates) > 1 and r[dates[1]] != "--" else None
            out.append(lot("E*TRADE", account, r[0], r[0], num(r[c["Quantity"]]), acq, sold or end,
                           num(r[c["Proceeds $"]]), num(r[c["Total Cost $"]]), num(r[c["Gain $"]]) or 0,
                           "Long" if r[c["Term"]].lower().startswith("long") else "Short",
                           wash=-(num(r[c.get("Deferred Loss $", -1)]) or 0) if "Deferred Loss $" in c else 0,
                           note="" if sold else "date not in file (collapsed view)"))
    return out

def parse_stockplan(path, rows):
    h = [str(x or "") for x in rows[0]]
    c = {k: j for j, k in enumerate(h)}
    out = []
    for r in rows[1:]:
        if not r or r[0] != "Sell":
            continue
        g = lambda k: r[c[k]] if c.get(k) is not None and c[k] < len(r) else None
        sym = g("Symbol")
        gain = num(g("Total Wash Sale Adjusted Gain/Loss"))
        if gain is None:
            gain = num(g("Adjusted Gain/Loss")) or 0
        status = (g("Wash Sale Adjusted Capital Gains Status") or g("Capital Gains Status") or "")
        oi = num(g("Ordinary Income Recognized")) or 0
        plan = g("Plan Type") or ""
        out.append(lot("Stock plan", f"{sym} stock plan", sym, f"{sym} {plan}", num(g("Quantity")), g("Date Acquired"),
                       pdate(g("Date Sold")), num(g("Total Proceeds")),
                       num(g("Total Wash Sale Adjusted Cost Basis")) or num(g("Adjusted Cost Basis")), gain,
                       "Long" if status.lower().startswith("long") else "Short",
                       wash=num(g("Total Wash Sale Adjustment Amount")) or 0,
                       note=f"{plan}: ${oi:,.0f} already taxed as wages (W-2) – excluded here" if plan == "ESPP" and oi else plan))
    return out

SUMMARY_FIELDS = {   # Fidelity Tax Summary row label -> our key
    "net short-term": "st", "net long-term": "lt", "total realized gain/loss": "total",
    "ordinary dividends": "ord_div", "qualified dividends": "qual_div", "non-qualified dividends": "nonqual_div",
    "capital gain distributions": "cg_dist", "interest income": "interest", "tax-exempt income": "tax_exempt",
    "interest on u.s. treasury bonds & notes": "treasury_int", "realized accrued market discount income": "market_discount",
    "foreign tax paid": "foreign_tax", "federal income tax withheld": "withheld", "nondividend distributions": "return_of_capital",
}

def parse_tax_summary(path, rows):
    m = re.search(r"Account_([A-Z0-9]+)", path.name)
    y = re.search(r"Tax_Summary_(\d{4})", path.name, re.I)
    out = dict(account=f"Fidelity …{m.group(1)[-4:]}" if m else "Fidelity", year=int(y.group(1)) if y else None, file=path.name)
    for r in rows:
        if len(r) < 2 or not r[0]:
            continue
        label = r[0].lstrip(">").strip().lower()
        k = SUMMARY_FIELDS.get(label)
        if k and k not in out:          # first occurrence (withholding / foreign tax repeat per section)
            v = num(r[1])
            if v is not None:
                out[k] = v
    out.setdefault("st", 0.0); out.setdefault("lt", 0.0)
    return out

def detect(path):
    """Return (kind, key, export_stamp, lots, summary) or None if the file isn't a realized-gains export."""
    p = Path(path)
    if p.suffix.lower() == ".xlsx":
        rows = read_xlsx(p)
        if rows and rows[0] and "Record Type" in [str(x) for x in rows[0]] and "Date Sold" in [str(x) for x in rows[0]]:
            lots = parse_stockplan(p, rows)
            return "stockplan", ("sp", tuple(sorted({l["symbol"] for l in lots}))), "", lots, None
        return None
    with open(p, newline="", encoding="utf-8-sig", errors="replace") as f:
        rows = [[c.strip() for c in r] for r in csv.reader(f)]
    stamp = ""
    for r in rows[-15:]:
        m = re.search(r"Date downloaded ([A-Za-z]{3})-(\d{1,2})-(\d{4})", " ".join(r))
        if m:
            stamp = datetime.strptime(" ".join(m.groups()), "%b %d %Y").date().isoformat()
    if rows and rows[0] and rows[0][0].startswith("Symbol(CUSIP)") and "Date Sold" in rows[0]:
        lots = parse_fidelity(p, rows)
        terms = {l["term"] for l in lots}
        term = "All" if len(terms) > 1 or "allterm" in p.name.lower() else (terms.pop() if terms else "")
        return "fidelity", ("fid", lots[0]["account"] if lots else p.stem, term), stamp, lots, None
    if rows and rows[0][:2] == ["Description", "Amount"] and any(r and "Total Realized Gain/Loss" in r[0] for r in rows):
        sm = parse_tax_summary(p, rows)
        sm["as_of"] = stamp
        return "taxsummary", ("tsum", sm["account"], sm["year"]), stamp, [], sm
    if any(r and r[0] == "TAXABLE G&L DETAILS" for r in rows):
        lots = parse_etrade(p, rows)
        return "etrade", ("et", lots[0]["account"] if lots else p.stem), "", lots, None
    return None

def load(folder, year):
    """All realized lots for `year`, newest file per source/account, stock-plan duplicates removed."""
    files, chosen, errors = [], {}, []
    for p in sorted(Path(folder).glob("*")) if Path(folder).is_dir() else []:
        if p.suffix.lower() not in (".csv", ".xlsx"):
            continue
        try:
            d = detect(p)
        except Exception as e:
            errors.append(f"{p.name}: {e}")
            continue
        if not d:
            continue
        kind, key, stamp, lots, sm = d
        rank = (stamp, p.stat().st_mtime)
        files.append(dict(file=p.name, kind=kind, lots=len(lots), key=list(key), stamp=stamp or None))
        if key not in chosen or rank > chosen[key][0]:
            chosen[key] = (rank, p.name, lots, sm)
    # a Fidelity "all terms" file already holds the short- and long-term sales: an older single-term file for the
    # same account would count them twice. A newer single-term file replaces just that term.
    for key in [k for k in chosen if k[0] == "fid" and k[2] == "All"]:
        rank, name, ls, sm = chosen[key]
        for t in ("Short", "Long"):
            k = ("fid", key[1], t)
            if k in chosen:
                if chosen[k][0] > rank:
                    ls = [l for l in ls if l["term"] != t]
                else:
                    del chosen[k]
        chosen[key] = (rank, name, ls, sm)
    summaries = [sm for _, _, _, sm in chosen.values() if sm and (sm.get("year") in (None, year))]
    lots = [l for _, name, ls, _ in chosen.values() for l in ls]
    lots = [l for l in lots if l["sold"] is None or l["sold"].year == year]
    # drop brokerage rows that are the same sale as stock-plan lots (same symbol, same total shares & proceeds)
    sp = {}
    for l in lots:
        if l["source"] == "Stock plan":
            s = sp.setdefault(l["symbol"], [0.0, 0.0])
            s[0] += l["qty"] or 0
            s[1] += l["proceeds"] or 0
    dupes = []
    for l in lots:
        if l["source"] == "E*TRADE" and l["symbol"] in sp:
            q, pr = sp[l["symbol"]]
            if abs((l["qty"] or 0) - q) < 0.01 and abs((l["proceeds"] or 0) - pr) <= max(5, 0.01 * pr):
                dupes.append(l)
    lots = [l for l in lots if l not in dupes]
    used = {name for _, name, _, _ in chosen.values()}
    for f in files:
        f["used"] = f["file"] in used
    return lots, files, errors, [f"{d['symbol']} in {d['account']} (same sale as stock-plan lots)" for d in dupes], summaries

def superseded(folder, year):
    """Files a newer export fully replaces: older copies of the same export, single-term files an all-terms file covers,
    and tax summaries older than the account's lot detail. Moving these aside can't change any total."""
    lots, files, _, _, summaries = load(folder, year)
    out = [f["file"] for f in files if not f["used"] and f["kind"] != "taxsummary"]
    newest = {}
    for l in lots:
        if l["source"] == "Fidelity" and l["sold"]:
            d4 = re.sub(r"\D", "", l["account"])[-4:]
            newest[d4] = max(newest.get(d4, l["sold"]), l["sold"])
    for f in files:
        if f["kind"] != "taxsummary":
            continue
        sm = next((s for s in summaries if s.get("file") == f["file"]), None)
        d4 = re.sub(r"\D", "", str(f["key"][1]))[-4:]
        if not f["used"] or (sm and sm.get("as_of") and d4 in newest and newest[d4].isoformat() > sm["as_of"]):
            out.append(f["file"])
    return sorted(set(out))

def reconcile(lots, summaries):
    """Where a Fidelity tax summary's ST/LT totals differ from the lots we have for that account (e.g. the long-term
    file was never downloaded), add a balancing line so the account matches Fidelity's own total."""
    out = []
    for sm in summaries:
        d4 = re.sub(r"\D", "", sm["account"])[-4:]
        mine = [l for l in lots if re.sub(r"\D", "", l["account"])[-4:] == d4 and l["source"] == "Fidelity"]
        acct = mine[0]["account"] if mine else sm["account"]
        for term, k in (("Short", "st"), ("Long", "lt")):
            # an older summary can't overrule lot files that already include later sales
            newest = max((l["sold"] for l in mine if l["term"] == term and l["sold"]), default=None)
            if sm.get("as_of") and newest and newest.isoformat() > sm["as_of"]:
                continue
            have = sum(l["gain"] for l in mine if l["term"] == term)
            diff = round(sm.get(k, 0.0) - have, 2)
            if abs(diff) >= 1:
                out.append(lot("Fidelity", acct, f"(other {term.lower()}-term sales)", "From Fidelity tax summary", 0, None, None,
                               0, 0, diff, term, note=f"no lot detail imported – total from {sm['file']}" + (f" ({sm['as_of']})" if sm.get("as_of") else "")))
    return out

# ---------------------------------------------------------------- tax estimate
def _ordinary_tax(ti, status):
    tax, lo = 0.0, 0.0
    for hi, rate in BRACKETS[status]:
        if ti > lo:
            tax += (min(ti, hi) - lo) * rate
        lo = hi
    return tax

def _pref_tax(ordinary_ti, pref, status):
    """Tax on long-term gains / qualified dividends stacked on top of ordinary taxable income."""
    tax, lo = 0.0, 0.0
    start, end = ordinary_ti, ordinary_ti + pref
    for hi, rate in LTCG[status]:
        seg = max(0.0, min(end, hi) - max(start, lo))
        tax += seg * rate
        lo = hi
    return tax

def federal_tax(income, deduction, st, lt, status="mfj", ord_inv=0.0, qdiv=0.0):
    """Total federal income tax + NIIT for given other income and net ST/LT (after netting).
    ord_inv = interest + non-qualified dividends (ordinary rates); qdiv = qualified dividends (LT rates). Both count for NIIT."""
    loss_ded = 0.0
    if st + lt < 0:
        loss_ded = min(3000.0, -(st + lt))
        st_t, lt_t = 0.0, 0.0
    else:
        # cross-netting: a net loss in one bucket reduces the other
        if st < 0:
            st_t, lt_t = 0.0, lt + st
        elif lt < 0:
            st_t, lt_t = st + lt, 0.0
        else:
            st_t, lt_t = st, lt
    ordinary_ti = max(0.0, income + ord_inv - deduction + st_t - loss_ded)
    tax = _ordinary_tax(ordinary_ti, status) + _pref_tax(ordinary_ti, lt_t + qdiv, status)
    nii = max(0.0, st_t + lt_t) + ord_inv + qdiv
    magi = income + ord_inv + qdiv + st_t + lt_t - loss_ded
    niit = 0.038 * max(0.0, min(nii, magi - NIIT_THRESHOLD[status]))
    return dict(income_tax=tax, niit=niit, st_taxable=st_t, lt_taxable=lt_t, loss_deduction=loss_ded,
                carryforward=max(0.0, -(st + lt) - 3000.0), ordinary_ti=ordinary_ti)

def summarize(lots, cfg, summaries=()):
    status = cfg.get("filing", "mfj")
    income = cfg.get("other_income") or 0
    deduction = cfg.get("deduction") or STD_DEDUCTION[status]
    st = sum(l["gain"] for l in lots if l["term"] == "Short")
    lt = sum(l["gain"] for l in lots if l["term"] == "Long")
    # dividends & interest from tax summaries (accounts without a summary aren't counted)
    inv = dict(qual_div=0.0, nonqual_div=0.0, interest=0.0, market_discount=0.0, cg_dist=0.0, tax_exempt=0.0, accounts=[])
    for sm in summaries:
        for k in ("qual_div", "nonqual_div", "interest", "market_discount", "cg_dist", "tax_exempt"):
            inv[k] += sm.get(k) or 0.0
        if not sm.get("nonqual_div") and sm.get("ord_div"):
            inv["nonqual_div"] += sm["ord_div"] - (sm.get("qual_div") or 0.0)
        inv["accounts"].append(sm["account"])
    ord_inv = inv["nonqual_div"] + inv["interest"] + inv["market_discount"]
    qdiv = inv["qual_div"]
    lt += inv["cg_dist"]          # capital gain distributions are long-term gains
    base = federal_tax(income, deduction, 0, 0, status)
    inv_only = federal_tax(income, deduction, 0, 0, status, ord_inv, qdiv)
    with_g = federal_tax(income, deduction, st, lt, status, ord_inv, qdiv)
    inv["taxable"] = ord_inv + qdiv
    inv["tax"] = (inv_only["income_tax"] + inv_only["niit"]) - (base["income_tax"] + base["niit"])
    fed = with_g["income_tax"] - inv_only["income_tax"]
    niit = with_g["niit"] - inv_only["niit"]
    state_rate = cfg.get("state_rate", 0) / 100
    state = max(0.0, st + lt) * state_rate
    # marginal value of $1,000 more loss / gain
    more_lt = federal_tax(income, deduction, st, lt + 1000, status, ord_inv, qdiv)
    marg_lt = (more_lt["income_tax"] + more_lt["niit"]) - (with_g["income_tax"] + with_g["niit"]) + 1000 * state_rate
    by_sym = {}
    for l in lots:
        k = (l["symbol"], l["term"])
        b = by_sym.setdefault(k, dict(symbol=l["symbol"], term=l["term"], qty=0.0, proceeds=0.0, cost=0.0, gain=0.0,
                                      accounts=set(), lots=0, wash=0.0))
        b["qty"] += l["qty"] or 0
        b["proceeds"] += l["proceeds"] or 0
        b["cost"] += l["cost"] or 0
        b["gain"] += l["gain"]
        b["wash"] += l["wash"] or 0
        b["accounts"].add(l["account"])
        b["lots"] += 1
    syms = sorted(by_sym.values(), key=lambda b: -abs(b["gain"]))
    for b in syms:
        b["accounts"] = sorted(b["accounts"])
    by_acct = {}
    for l in lots:
        a = by_acct.setdefault(l["account"], dict(account=l["account"], st=0.0, lt=0.0))
        a["st" if l["term"] == "Short" else "lt"] += l["gain"]
    return dict(year=cfg.get("year"), st=st, lt=lt, net=st + lt, proceeds=sum(l["proceeds"] or 0 for l in lots),
                federal=fed, niit=niit, state=state, total_tax=fed + niit + state, investment_income=inv,
                base_tax=base["income_tax"] + base["niit"],
                st_taxable=with_g["st_taxable"], lt_taxable=with_g["lt_taxable"], carryforward=with_g["carryforward"],
                loss_deduction=with_g["loss_deduction"], marginal_lt=marg_lt / 1000,
                wash=sum(l["wash"] or 0 for l in lots), by_symbol=syms, by_account=sorted(by_acct.values(), key=lambda a: -(a["st"] + a["lt"])),
                inputs=dict(filing=status, other_income=income, deduction=deduction, state_rate=state_rate * 100),
                tables_year=TAX_YEAR_TABLES,
                lots=[dict(l, sold=l["sold"].isoformat() if l["sold"] else None) for l in sorted(lots, key=lambda l: (l["sold"] or date.min), reverse=True)])
