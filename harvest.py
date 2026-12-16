"""Tax-loss harvesting suggestions for taxable accounts.

Replacement pairs track a *different* index (or are a sector fund for a single stock), the common
practice for staying invested without buying something "substantially identical". The IRS has never
published a definitive list, so treat pairs as suggestions to confirm with a tax advisor.
"""
from datetime import date, timedelta
from alerts import is_taxable, money

# symbol -> (replacement, alternative, what it is)
PAIRS = {
    "VXUS": ("IXUS", "VEU", "international stocks"), "IXUS": ("VXUS", "VEU", "international stocks"),
    "VEU": ("IXUS", "VXUS", "international stocks"), "VEA": ("IEFA", "SCHF", "developed markets"),
    "IEFA": ("VEA", "SCHF", "developed markets"), "VWO": ("IEMG", "SCHE", "emerging markets"),
    "IEMG": ("VWO", "SCHE", "emerging markets"),
    "VTI": ("ITOT", "SCHB", "total US market"), "ITOT": ("VTI", "SCHB", "total US market"),
    "SCHB": ("VTI", "ITOT", "total US market"),
    "VOO": ("SCHX", "VV", "US large caps"), "IVV": ("SCHX", "VV", "US large caps"), "SPY": ("SCHX", "VV", "US large caps"),
    "SPLG": ("SCHX", "VV", "US large caps"),
    "QQQ": ("VGT", "XLK", "large-cap growth / tech"), "QQQM": ("VGT", "XLK", "large-cap growth / tech"),
    "VOOG": ("SCHG", "IWF", "US large-cap growth"), "VUG": ("SCHG", "IWF", "US large-cap growth"),
    "SCHG": ("VUG", "IWF", "US large-cap growth"), "FELG": ("SCHG", "VUG", "US large-cap growth"),
    "AVUV": ("DFSV", "VBR", "US small-cap value"), "DFSV": ("AVUV", "VBR", "US small-cap value"),
    "VBR": ("AVUV", "DFSV", "US small-cap value"), "IJR": ("VB", "SCHA", "US small caps"), "VB": ("IJR", "SCHA", "US small caps"),
    "BND": ("AGG", "SCHZ", "US bonds"), "AGG": ("BND", "SCHZ", "US bonds"), "SCHZ": ("BND", "AGG", "US bonds"),
    "MUB": ("VTEB", "TFI", "national munis"), "VTEB": ("MUB", "TFI", "national munis"),
    "SUB": ("SHM", "VTES", "short-term munis"), "VTIP": ("STIP", "SCHP", "short TIPS"), "STIP": ("VTIP", "SCHP", "short TIPS"),
    "FNCL": ("XLF", "VFH", "financials"), "XLF": ("VFH", "FNCL", "financials"), "VGT": ("XLK", "FTEC", "technology"),
    "XLK": ("VGT", "FTEC", "technology"),
}
SECTOR_ETF = {
    "Technology": "XLK", "Communication Services": "XLC", "Healthcare": "XLV", "Financial Services": "XLF",
    "Consumer Cyclical": "XLY", "Consumer Defensive": "XLP", "Industrials": "XLI", "Energy": "XLE",
    "Utilities": "XLU", "Real Estate": "XLRE", "Basic Materials": "XLB",
}
MANAGED_MIN_POSITIONS = 50     # accounts with this many holdings look like managed / direct-indexing


def window_end(sold):
    return sold + timedelta(days=31)       # first day you can buy back


def plan(rows, cfg, *, excluded=(), harvests=(), account_modes=None, sectors=None, today=None):
    today = today or date.today()
    account_modes = account_modes or {}
    sectors = sectors or {}
    P = [r for r in rows if r["account"] not in set(excluded)]
    accounts = sorted({r["account"] for r in P})
    taxable = {a: is_taxable(a, P) for a in accounts}
    npos = {a: sum(1 for r in P if r["account"] == a and not r["cash"]) for a in accounts}
    rate = cfg.get("tax_rate", 18.8) / 100

    def mode(a):
        m = account_modes.get(a)
        if m in ("include", "skip"):
            return m, False
        return ("skip", True) if npos[a] >= MANAGED_MIN_POSITIONS else ("include", False)

    active = {(h["account"], h["symbol"]) for h in harvests if window_end(date.fromisoformat(h["date"])) > today}
    cands, skipped = [], []
    for a in accounts:
        if not taxable[a]:
            continue
        m, auto = mode(a)
        losers = [r for r in P if r["account"] == a and not r["cash"] and r.get("gain") is not None
                  and r["gain"] <= -cfg["tlh_min"] and r["cost"] and -r["gain"] / r["cost"] * 100 >= cfg.get("tlh_min_pct", 3)
                  and (a, r["symbol"]) not in active]
        if m == "skip":
            if losers or auto:
                skipped.append(dict(account=a, auto=auto, positions=npos[a], loss=sum(r["gain"] for r in losers),
                                    count=len(losers)))
            continue
        for r in losers:
            s = r["symbol"]
            if s in PAIRS:
                rep, alt, what = PAIRS[s]
                why = f"Similar {what} exposure, different index"
            elif r.get("qtype") == "EQUITY" or (r["live"] and s not in PAIRS):
                sec = sectors.get(s)
                rep = SECTOR_ETF.get(sec, "VTI")
                alt = "VTI" if rep != "VTI" else "ITOT"
                why = f"Keeps {sec.lower()} exposure without owning {s}" if sec in SECTOR_ETF else "Broad US market while you wait"
            else:
                rep, alt, why = "SGOV", None, "No standard pair – park in T-bills"
            others = sorted({x["account"] for x in P if x["symbol"] == s and x["account"] != a})
            conflicts = [f"{s} is also held in {o}: turn off dividend reinvestment there and make no "
                         f"purchases before {window_end(today):%b %-d}" for o in others]
            # make sure the replacement isn't itself something being harvested at a loss
            if any(x["symbol"] == rep and taxable.get(x["account"]) and (x.get("gain") or 0) <= -cfg["tlh_min"] for x in P):
                conflicts.append(f"You also hold {rep} at a loss in a taxable account – use {alt or 'SGOV'} instead.")
                rep, alt = alt or "SGOV", None
            cands.append(dict(account=a, symbol=s, name=r["name"], value=r["value"], cost=r["cost"], loss=r["gain"],
                              loss_pct=r["gain"] / r["cost"] * 100, replacement=rep, alternative=alt, why=why,
                              conflicts=conflicts, save=-r["gain"] * rate, rebuy=window_end(today).isoformat()))
    # once a fund qualifies in one taxable account, also suggest it wherever else it sits at a loss in a taxable
    # account you manage yourself – even below the minimums – so you sell it everywhere at once
    for c in list(cands):
        for r in P:
            a = r["account"]
            if (r["symbol"] != c["symbol"] or a == c["account"] or not taxable.get(a) or mode(a)[0] == "skip" or r["cash"]
                    or r.get("gain") is None or r["gain"] >= 0 or not r["cost"] or (a, r["symbol"]) in active
                    or any(x["account"] == a and x["symbol"] == r["symbol"] for x in cands)):
                continue
            cands.append(dict(c, account=a, value=r["value"], cost=r["cost"], loss=r["gain"], loss_pct=r["gain"] / r["cost"] * 100,
                              save=-r["gain"] * rate, companion=True,
                              why=f"Same fund as your {c['account']} harvest – sell it here too while you're at it"))
    cands.sort(key=lambda c: c["loss"])

    act = []
    for h in harvests:
        end = window_end(date.fromisoformat(h["date"]))
        days = (end - today).days
        if days > -14:
            act.append(dict(h, rebuy=end.isoformat(), days_left=max(0, days), open=days > 0))
    return dict(candidates=cands, total_loss=sum(c["loss"] for c in cands), total_save=sum(c["save"] for c in cands),
                tax_rate=rate * 100, skipped=skipped, active=sorted(act, key=lambda x: x["rebuy"]),
                taxable_accounts=sorted([a for a in accounts if taxable[a]],
                                        key=lambda a: -sum(r["value"] for r in P if r["account"] == a)))


def window_alerts(harvests, rows, today=None):
    """Alerts while a harvest's wash-sale window is open, and when it closes."""
    today = today or date.today()
    out = []
    for h in harvests:
        end = window_end(date.fromisoformat(h["date"]))
        days = (end - today).days
        others = sorted({r["account"] for r in rows if r["symbol"] == h["symbol"] and r["account"] != h["account"]})
        if days > 0:
            out.append(dict(id=f"wash-window:{h['id']}", level="medium", category="Tax",
                            title=f"Wash-sale window: no {h['symbol']} purchases in any account before {end:%b %-d} ({days} days left)",
                            detail=(f"You harvested {h['symbol']} in {h['account']} on {h['date']}. "
                                    + (f"Dividend reinvestment must be off in {', '.join(others)}. " if others else "")
                                    + f"Holding {h.get('replacement') or 'the replacement'} meanwhile.")))
        elif days > -14:
            out.append(dict(id=f"wash-done:{h['id']}", level="info", category="Tax",
                            title=f"{h['symbol']} wash-sale window ended {end:%b %-d}",
                            detail=f"You can switch {h.get('replacement') or 'the replacement'} back to {h['symbol']} "
                                   f"(or keep it). Turn dividend reinvestment back on if you paused it."))
    return out


# ---------------------------------------------------------------- wash-sale check across ALL accounts
def wash_check(harvests, changes, is_ira, held=None):
    """Compare each recorded harvest with purchases of the same security in any account within 30 days
    before/after the sale. `changes` come from comparing exports, so a purchase is only known to have happened
    between two export dates: 'certain' if that whole span is inside the window, otherwise 'possible'."""
    out = []
    for h in harvests:
        sold = date.fromisoformat(h["date"])
        lo, hi = sold - timedelta(days=30), sold + timedelta(days=30)
        sale = [c for c in changes if c["account"] == h["account"] and c["symbol"] == h["symbol"] and c["qty_delta"] < 0
                and abs((date.fromisoformat(c["date"]) - sold).days) <= 10]
        sold_qty = -sum(c["qty_delta"] for c in sale) or None
        conflicts = []
        # Shares bought shortly BEFORE the sale in the same account aren't replacements if that sale emptied the
        # position (they were sold too). With exact trades we can tell: nothing left now except what was bought after.
        after_same = sum(c["qty_delta"] for c in changes if c["symbol"] == h["symbol"] and c["account"] == h["account"]
                         and c["qty_delta"] > 0 and c.get("exact") and date.fromisoformat(c["date"]) > sold)
        sold_all = bool(h.get("sold_all")) or (held is not None and held(h["account"], h["symbol"]) - after_same <= 0.01)
        for c in changes:
            if c["symbol"] != h["symbol"] or c["qty_delta"] <= 0:
                continue
            to = date.fromisoformat(c["date"])
            if (c.get("exact") or h.get("sold_all")) and sold_all and c["account"] == h["account"] and to <= sold:
                continue
            frm = date.fromisoformat(c["since"]) + timedelta(days=1) if c.get("since") else to
            if to < lo or frm > hi:
                continue
            certain = frm >= lo and to <= hi
            conflicts.append(dict(account=c["account"], qty=c["qty_delta"], value=c["approx_value"], from_=frm.isoformat(),
                                  to=to.isoformat(), certain=certain, ira=is_ira(c["account"]),
                                  same_account=c["account"] == h["account"], exact=bool(c.get("exact")),
                                  reinvest=bool(c.get("reinvest"))))
        loss = abs(h.get("loss") or 0)
        bought = sum(c["qty"] for c in conflicts)
        frac = min(1.0, bought / sold_qty) if sold_qty else (1.0 if conflicts else 0.0)
        out.append(dict(harvest=h, sold_qty=sold_qty, window=(lo.isoformat(), hi.isoformat()), conflicts=conflicts,
                        disallowed=round(loss * frac, 2) if loss else None,
                        permanent=any(c["ira"] for c in conflicts),
                        status="clean" if not conflicts else ("wash sale" if any(c["certain"] for c in conflicts) else "check")))
    return out


def wash_alerts(results):
    out = []
    for r in results:
        h = r["harvest"]
        for c in r["conflicts"]:
            where = f"in {c['account']}" + (" (IRA – that part of the loss is lost permanently)" if c["ira"] else "")
            when = f"between {c['from_']} and {c['to']}" if c["from_"] != c["to"] else f"on {c['to']}"
            if c.get("reinvest"):
                when += " (automatic dividend reinvestment – turn it off for this fund in that account)"
            out.append(dict(id=f"wash-hit:{h['id']}:{c['account']}:{c['to']}", level="high" if c["ira"] or c["certain"] else "medium",
                            category="Tax",
                            title=f"{'Wash sale' if c['certain'] else 'Possible wash sale'}: {h['symbol']} bought {where}",
                            detail=f"{c['qty']:,.3f} shares (≈ ${abs(c['value']):,.0f}) {'bought' if c.get('exact') else 'appeared'} {when}, within 30 days of your "
                                   f"{h['date']} loss sale in {h['account']}" + (" (exact trade date from your brokerage). " if c.get("exact") else ". ")
                                   + ("" if c["certain"] else "Check the trade date – if it was outside the window it's fine. ")
                                   + "Tell your CPA; it's in the wash-sale report (Taxes → Tax harvest)."))
    return out


def report_csv(results, year=None):
    import csv, io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Symbol sold", "Account", "Sale date", "Recorded loss ($)", "Shares sold", "Replacement bought",
                "Window start", "Window end", "Status", "Conflicting purchase account", "Conflict shares", "Conflict approx $",
                "Conflict between", "IRA (loss permanently disallowed)", "Est. disallowed loss ($)"])
    for r in results:
        h = r["harvest"]
        if year and not h["date"].startswith(str(year)):
            continue
        base = [h["symbol"], h["account"], h["date"], h.get("loss") or "", r["sold_qty"] or "", h.get("replacement") or "",
                r["window"][0], r["window"][1], r["status"]]
        if not r["conflicts"]:
            w.writerow(base + ["", "", "", "", "", 0])
        for c in r["conflicts"]:
            w.writerow(base + [c["account"], round(c["qty"], 4), round(abs(c["value"]), 2),
                               c["from_"] if c["from_"] == c["to"] else f"{c['from_']} to {c['to']}",
                               "yes" if c["ira"] else "no", r["disallowed"] if r["disallowed"] is not None else "unknown"])
    w.writerow([])
    w.writerow(["Built from your exports: purchases are detected between export dates, so confirm trade dates with your "
                "1099-B / account history. Covers exact-same-security purchases in every account the dashboard knows "
                "(not your spouse's accounts unless imported). Not tax advice."])
    return buf.getvalue()
