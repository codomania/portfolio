"""Rebalancing planner and income estimate. Pure functions over the dashboard rows."""
import re
from alerts import is_taxable, money

NOT_TRADABLE = re.compile(r"\b(401\(?K\)?|403\(?B\)?|457|529)\b", re.I)
MIN_TRADE = 500


def _round(v):
    return round(v / 100) * 100


def bucket_split(r):
    """How a row's value splits across US / International / Bonds / Cash."""
    if r["cash"]:
        return {"Cash": 1.0}
    kind = r.get("stress", {}).get("kind")
    if kind == "bond":
        return {"Bonds": 1.0}
    if r["sector"] == "International stocks":
        return {"International": 1.0}
    if r["sector"] == "Multi-asset funds":      # 529 / target-date: roughly 60% US, 25% intl, 15% bonds
        return {"US stocks": 0.6, "International": 0.25, "Bonds": 0.15}
    return {"US stocks": 1.0}


def rebalance(rows, cfg, excluded=(), harvest_symbols=()):
    P = [r for r in rows if r["account"] not in set(excluded)]
    T = sum(r["value"] for r in P)
    if not T:
        return None
    accounts = sorted({r["account"] for r in P})
    taxable = {a: is_taxable(a, P) for a in accounts}
    sheltered = [a for a in accounts if not taxable[a] and not NOT_TRADABLE.search(a)
                 and not all(r.get("stress", {}).get("kind") == "stock" and not r["live"] for r in P if r["account"] == a)]
    acct_value = {a: sum(r["value"] for r in P if r["account"] == a) for a in accounts}
    sheltered.sort(key=lambda a: -acct_value[a])      # do the work in the biggest IRA first

    cur = {"US stocks": 0.0, "International": 0.0, "Bonds": 0.0, "Cash": 0.0}
    for r in P:
        for b, w in bucket_split(r).items():
            cur[b] += r["value"] * w

    cash_keep = sum(r["value"] for r in P if r["cash"] and taxable[r["account"]])   # taxable cash = your reserve
    stock_t = T * cfg["stock_pct"] / 100
    tgt = {"International": stock_t * cfg["intl_pct"] / 100}
    tgt["US stocks"] = stock_t - tgt["International"]
    tgt["Cash"] = cash_keep
    tgt["Bonds"] = max(0.0, T - stock_t - cash_keep)
    gap = {b: tgt[b] - cur[b] for b in tgt}

    fund = {"US stocks": "ITOT" if "VTI" in harvest_symbols else "VTI",
            "International": "IXUS" if "VXUS" in harvest_symbols else "VXUS",
            "Bonds": "AGG" if "BND" in harvest_symbols else "BND"}
    trades, notes = [], []
    work = dict(gap)

    def buy_into(acct, amount, prefer):
        """Spend `amount` in a sheltered account on the most underweight buckets."""
        order = sorted([b for b in ("US stocks", "International", "Bonds") if work[b] > MIN_TRADE],
                       key=lambda b: (b not in prefer, -work[b]))
        for b in order:
            if amount < MIN_TRADE:
                break
            x = min(amount, work[b])
            if x >= MIN_TRADE:
                trades.append(dict(account=acct, action="Buy", symbol=fund[b], amount=_round(x), bucket=b,
                                   why=f"{b} is under target"))
                work[b] -= x
                amount -= x
        return amount

    def prefer_for(acct):
        # asset location: Roth/HSA (never taxed) get growth assets; traditional IRA gets bonds
        return ("International", "US stocks") if re.search(r"ROTH|HSA|HEALTH", acct, re.I) else ("Bonds", "International")

    # 1) put idle cash in IRAs/HSA to work
    for a in sheltered:
        c = sum(r["value"] for r in P if r["account"] == a and r["cash"])
        if c >= MIN_TRADE:
            left = buy_into(a, c - min(c, 500), prefer_for(a))   # leave ~$500 for fees
            if left > MIN_TRADE:
                notes.append(f"{money(left)} cash in {a} isn't needed to reach your targets.")

    # 2) inside sheltered accounts, sell overweight funds and buy underweight ones (no tax)
    for b in ("US stocks", "International", "Bonds"):
        if work[b] >= -MIN_TRADE:
            continue
        for a in sheltered:
            holds = sorted([r for r in P if r["account"] == a and r["live"] and bucket_split(r).get(b) == 1.0],
                           key=lambda r: -r["value"])
            for r in holds:
                excess = -work[b]
                if excess < MIN_TRADE:
                    break
                x = min(excess, r["value"])
                spent = x - buy_into(a, x, prefer_for(a))
                if spent >= MIN_TRADE:
                    trades.append(dict(account=a, action="Sell", symbol=r["symbol"], amount=_round(spent), bucket=b,
                                       why=f"{b} is over target – no tax inside {a.split(' …')[0].replace('Fidelity ', '')}"))
                    work[b] += spent

    # 3) single-stock concentration: trim the highest-basis lots in taxable accounts
    total_by_sym = {}
    for r in P:
        if r.get("qtype") == "EQUITY":
            total_by_sym[r["symbol"]] = total_by_sym.get(r["symbol"], 0) + r["value"]
    realized = 0.0
    for s, v in sorted(total_by_sym.items(), key=lambda x: -x[1]):
        excess = v - T * cfg["single_stock_max"] / 100
        if excess < MIN_TRADE:
            continue
        lots = sorted([r for r in P if r["symbol"] == s and r["value"] > 0],
                      key=lambda r: (taxable[r["account"]], -((r["cost"] or 0) / r["qty"] if r["qty"] else 0)))
        for r in lots:
            if excess < MIN_TRADE:
                break
            x = min(excess, r["value"])
            g = (r["value"] - r["cost"]) * x / r["value"] if r.get("cost") is not None else None
            if taxable[r["account"]] and g:
                realized += g
            basis = f"; basis ${r['cost'] / r['qty']:,.0f}/sh" if r.get("cost") and r["qty"] else ""
            trades.append(dict(account=r["account"], action="Sell", symbol=s, amount=_round(x), bucket="US stocks",
                               why=f"Trim {s} toward your {cfg['single_stock_max']:g}% limit{basis}"
                                   + (f"; realizes about {money(g)} gain" if g and taxable[r["account"]] else ""),
                               taxable=taxable[r["account"]], gain=g))
            work["US stocks"] += x          # selling the stock lowers US stocks...
            target_b = max(("International", "Bonds", "US stocks"), key=lambda b: work[b])
            buy = fund[target_b] if target_b != "Bonds" or not taxable[r["account"]] else "MUB"
            trades.append(dict(account=r["account"], action="Buy", symbol=buy, amount=_round(x), bucket=target_b,
                               why=f"Reinvest the {s} proceeds where you're most underweight"))
            work[target_b] -= x
            excess -= x

    # 4) anything still off target would need taxable sales – report, don't prescribe
    for b in ("US stocks", "International", "Bonds"):
        if abs(work[b]) >= 0.01 * T:
            notes.append(f"{b} would still be {'under' if work[b] > 0 else 'over'} target by {money(abs(work[b]))}. "
                         f"Closing that needs trades in taxable accounts – direct new savings there"
                         f"{' or sell positions with losses first' if work[b] < 0 else ''}.")

    after = {b: cur[b] + (gap[b] - work[b]) for b in cur if b != "Cash"}
    spent_cash = 0.0
    for a in sheltered:
        buys = sum(t["amount"] for t in trades if t["account"] == a and t["action"] == "Buy")
        sells = sum(t["amount"] for t in trades if t["account"] == a and t["action"] == "Sell")
        spent_cash += max(0.0, buys - sells)
    after["Cash"] = cur["Cash"] - spent_cash
    for orig, alt in (("VXUS", "IXUS"), ("VTI", "ITOT"), ("BND", "AGG")):
        if orig in harvest_symbols:
            notes.append(f"Using {alt} instead of {orig}: {orig} has a harvestable loss or an open wash-sale window, "
                         f"so buying it in any account could undo the loss.")
    merged = {}
    for t in trades:
        k = (t["account"], t["action"], t["symbol"])
        if k in merged:
            merged[k]["amount"] += t["amount"]
            merged[k]["why"] = re.sub(r"; basis \$[\d,]+/sh", "; highest-basis lots first", merged[k]["why"])
            if t.get("gain"):
                merged[k]["gain"] = (merged[k].get("gain") or 0) + t["gain"]
        else:
            merged[k] = dict(t)
    trades = sorted(merged.values(), key=lambda t: (t["account"], t["action"] != "Sell", -t["amount"]))
    for t in trades:
        if t["action"] == "Sell" and t.get("gain") and t.get("taxable"):
            t["why"] = re.sub(r"realizes about [^;]+", f"realizes about {money(t['gain'])} gain", t["why"])
    return dict(total=T, current=cur, target=tgt, after=after, trades=trades, notes=notes, realized_gain=realized,
                sheltered=sheltered)


COUPON = re.compile(r"(\d+\.\d+)\s*%")


def bond_face(r):
    """Face value of a bond/CD row. Exports give quantity in face dollars (value = qty × price/100); SnapTrade
    gives $100 units (value = qty × price). Whichever matches the value wins."""
    q, p, v = r.get("qty") or 0, r.get("price") or 0, r.get("value") or 0
    if q and p > 2 and v and abs(q * p - v) <= 0.05 * v:      # price per $100 and value = qty × price: $100 units
        return q * 100
    return q


def row_income(r, cash_yield):
    """Estimated yearly income of one holding: (dollars or None, how it was estimated)."""
    if r["cash"]:
        return r["value"] * cash_yield / 100, f"cash at ~{cash_yield:g}%"
    if r["symbol"] == "CD" and r.get("apy") is not None:
        return r["value"] * r["apy"] / 100, f"{r['apy']:g}% APY"
    if r.get("fixed"):
        m = COUPON.search(r.get("desc") or "")
        return (bond_face(r) * float(m.group(1)) / 100, f"{float(m.group(1)):g}% coupon") if m else (None, "")
    if r.get("div_rate") is not None and r.get("live"):
        return r["qty"] * r["div_rate"], f"${r['div_rate']:.2f}/sh" if r["div_rate"] else "no dividend"
    if r.get("yield"):
        return r["value"] * r["yield"], f"{r['yield'] * 100:.2f}% yield"
    return None, ""


def income(rows, cfg, excluded=()):
    P = [r for r in rows if r["account"] not in set(excluded)]
    items, unknown = [], []
    cash_yield = cfg.get("cash_yield", 3.5)
    for r in P:
        inc, how = row_income(r, cash_yield)
        if inc is None:
            if r["value"] > 1000:
                unknown.append(r)
            continue
        items.append(dict(account=r["account"], symbol=r["symbol"], value=r["value"], income=inc, how=how))
    total = sum(i["income"] for i in items)
    by_acct = {}
    for i in items:
        by_acct[i["account"]] = by_acct.get(i["account"], 0) + i["income"]
    taxable_inc = sum(v for a, v in by_acct.items() if is_taxable(a, P))
    by_sym = {}
    for i in items:
        by_sym.setdefault(i["symbol"], dict(symbol=i["symbol"], income=0, value=0, how=i["how"]))
        by_sym[i["symbol"]]["income"] += i["income"]
        by_sym[i["symbol"]]["value"] += i["value"]
    tv = sum(r["value"] for r in P)
    return dict(annual=total, monthly=total / 12, yield_pct=total / tv * 100 if tv else 0, taxable=taxable_inc,
                by_account=sorted(by_acct.items(), key=lambda x: -x[1]),
                top=sorted(by_sym.values(), key=lambda x: -x["income"])[:12],
                unknown=sorted({r["symbol"] for r in unknown}), unknown_value=sum(r["value"] for r in unknown),
                cash_yield=cash_yield)


def tax_buckets(rows, excluded=()):
    """Split today's value into pre-tax / Roth (tax-free) / taxable / education (529) for the projection."""
    P = [r for r in rows if r["account"] not in set(excluded)]
    out = {"pretax": 0.0, "roth": 0.0, "taxable": 0.0, "edu": 0.0}
    stocks = total = 0.0
    for a in {r["account"] for r in P}:
        rs = [r for r in P if r["account"] == a]
        v = sum(r["value"] for r in rs)
        held = [r for r in rs if not r["cash"]]
        if re.search(r"\b529\b", a) or (held and all(re.match(r"^NH[A-Z0-9]{5,}$", r["symbol"]) for r in held)):
            out["edu"] += v
            continue
        if re.search(r"ROTH|HSA|HEALTH SAVINGS", a, re.I):
            out["roth"] += v
        elif re.search(r"\b(IRA|401\(?K\)?|403\(?B\)?|457|SEP|PENSION)\b", a, re.I):
            out["pretax"] += v
        else:
            out["taxable"] += v
        for r in rs:
            total += r["value"]
            if r.get("stress", {}).get("kind") == "stock":
                stocks += r["value"]
    out["stock_pct"] = stocks / total * 100 if total else 70
    return out


# ----------------------------------------------------------------- account types & tax rates
LOCATION_FIT = {      # how well each asset suits each kind of account (1 = ideal); drives new-cash suggestions
    "taxable": {"US stocks": 1.0, "International": 1.0, "Bonds": 0.5},   # qualified dividends; foreign tax credit
    "deferred": {"US stocks": 0.8, "International": 0.9, "Bonds": 1.0},  # bond interest is shielded here
    "taxfree": {"US stocks": 1.0, "International": 1.0, "Bonds": 0.4},   # tax-free growth is best used on stocks
}
TYPE_LABEL = {"taxable": "Taxable", "deferred": "Tax-deferred (IRA / 401k)", "taxfree": "Tax-free (Roth / HSA)",
              "edu": "Education (529)", "bank": "Bank"}
BUCKETS = ("US stocks", "International", "Bonds", "Cash")
DEFAULT_FUND = {"US stocks": "VTI", "International": "VXUS", "Bonds": "BND"}
ALT_FUND = {"VTI": "ITOT", "VXUS": "IXUS", "BND": "AGG"}


def account_type(account, rows):
    rs = [r for r in rows if r["account"] == account]
    held = [r for r in rs if not r["cash"]]
    if re.search(r"\b529\b", account) or (held and all(re.match(r"^NH[A-Z0-9]{5,}$", r["symbol"]) for r in held)):
        return "edu"
    if rs and all(r.get("bank") for r in rs):
        return "bank"
    if re.search(r"ROTH|HSA|HEALTH SAVINGS", account, re.I):
        return "taxfree"
    if re.search(r"\b(IRA|401\(?K\)?|403\(?B\)?|457|SEP|PENSION|KEOGH)\b", account, re.I):
        return "deferred"
    return "taxable"


def marginal_rates(cfg):
    """(ordinary, qualified/LTCG) federal marginal rates incl. NIIT, from the tax settings. None if income unknown."""
    import realized
    status = cfg.get("filing", "mfj")
    inc = cfg.get("other_income")
    if not inc:
        return None
    ti = max(0.0, inc - (cfg.get("deduction") or realized.STD_DEDUCTION[status]))
    ordinary = next(r for top, r in realized.BRACKETS[status] if ti <= top)
    qual = next(r for top, r in realized.LTCG[status] if ti <= top)
    niit = 0.038 if inc > realized.NIIT_THRESHOLD[status] else 0.0
    state = (cfg.get("state_rate") or 0) / 100
    return ordinary + niit + state, qual + niit + state


def _buckets_of(rows):
    out = dict.fromkeys(BUCKETS, 0.0)
    for r in rows:
        for b, w in bucket_split(r).items():
            out[b] += r["value"] * w
    return out


# ----------------------------------------------------------------- "where should new cash go?"
def new_cash(rows, cfg, account, amount, new_money=False, excluded=(), harvest_symbols=()):
    P = [r for r in rows if r["account"] not in set(excluded)]
    if amount is None or amount <= 0:
        raise ValueError("Enter an amount.")
    if account not in {r["account"] for r in P}:
        raise ValueError("Pick an account.")
    acct_cash = sum(r["value"] for r in P if r["account"] == account and r["cash"])
    if not new_money and amount > acct_cash + 1:
        raise ValueError(f"{account} has {money(acct_cash)} in cash. Lower the amount, or tick “new money” if you're adding it.")
    T = sum(r["value"] for r in P)
    cur = _buckets_of(P)
    T2 = T + amount if new_money else T
    if not new_money:
        cur["Cash"] -= amount
    stock_t = T2 * cfg["stock_pct"] / 100
    tgt = {"International": stock_t * cfg["intl_pct"] / 100}
    tgt["US stocks"] = stock_t - tgt["International"]
    tgt["Cash"] = cur["Cash"]                                  # keep the rest of your cash as it is
    tgt["Bonds"] = max(0.0, T2 - stock_t - tgt["Cash"])
    gap = {b: tgt[b] - cur[b] for b in ("US stocks", "International", "Bonds")}
    atype = account_type(account, P)
    fit = LOCATION_FIT.get(atype, LOCATION_FIT["taxable"])

    # fill the underweight buckets, leaning toward what suits this kind of account; spill over by target weight
    alloc, left = dict.fromkeys(gap, 0.0), amount
    for _ in range(5):
        need = {b: gap[b] - alloc[b] for b in gap if gap[b] - alloc[b] > 1}
        if left < 1 or not need:
            break
        score = {b: need[b] * fit[b] for b in need}
        tot = sum(score.values())
        step = left
        for b in need:
            x = min(need[b], step * score[b] / tot)
            alloc[b] += x
            left -= x
    if left >= 1:
        w = {b: max(tgt[b], 0) * fit[b] for b in gap}
        tw = sum(w.values()) or 1
        for b in gap:
            alloc[b] += left * w[b] / tw
        left = 0

    held = [r for r in P if r["account"] == account and r.get("live") and r.get("qtype") in ("ETF", "MUTUALFUND")]
    buys, notes = [], []
    for b in ("US stocks", "International", "Bonds"):
        x = round(alloc[b] / 100) * 100
        if x < 100:
            continue
        mine = sorted([r for r in held if bucket_split(r).get(b) == 1.0 and r["symbol"] not in harvest_symbols],
                      key=lambda r: -r["value"])
        if mine:
            sym, existing = mine[0]["symbol"], True
        else:
            sym, existing = DEFAULT_FUND[b], False
            if sym in harvest_symbols:
                notes.append(f"Using {ALT_FUND[sym]} instead of {sym}: {sym} has a harvestable loss or an open wash-sale "
                             f"window, so buying it could undo the loss.")
                sym = ALT_FUND[sym]
        buys.append(dict(bucket=b, symbol=sym, amount=x, existing=existing))
    spent = sum(x["amount"] for x in buys)

    after = dict(cur)
    for x in buys:
        after[x["bucket"]] += x["amount"]
    after["Cash"] += amount - spent
    pct = lambda d: {b: d[b] / T2 * 100 if T2 else 0 for b in BUCKETS}
    before = _buckets_of(P)
    if atype == "taxable" and any(x["bucket"] == "Bonds" for x in buys):
        notes.append("Bonds pay interest taxed at your full rate. If an IRA has room, holding bonds there and stocks here "
                     "is usually more tax-efficient – see Allocation.")
    if atype == "taxfree" and any(x["bucket"] == "Bonds" for x in buys):
        notes.append("Roth / HSA growth is never taxed, so it's usually best spent on stocks; bonds fit better in a "
                     "traditional IRA if you have one.")
    if atype == "taxable" and any(x["bucket"] == "International" for x in buys):
        notes.append("International funds in a taxable account let you claim the foreign tax credit – a good fit.")
    if atype in ("edu", "bank"):
        notes.append("This kind of account usually can't buy these funds – the split still shows what your overall "
                     "portfolio needs.")
    return dict(account=account, type=atype, type_label=TYPE_LABEL[atype], amount=amount, new_money=new_money,
                cash_in_account=acct_cash, buys=buys, leftover=amount - spent, before={b: before[b] / T * 100 for b in BUCKETS},
                after=pct(after), target=pct(tgt), notes=notes)


# ----------------------------------------------------------------- asset location
def location(rows, cfg, excluded=()):
    P = [r for r in rows if r["account"] not in set(excluded)]
    T = sum(r["value"] for r in P)
    if not T:
        return None
    accts = []
    for a in sorted({r["account"] for r in P}):
        rs = [r for r in P if r["account"] == a]
        v = sum(r["value"] for r in rs)
        if v < 1:
            continue
        accts.append(dict(account=a, type=account_type(a, P), value=v, buckets=_buckets_of(rs),
                          reit=sum(r["value"] for r in rs if r["sector"] == "Real estate")))
    by_type = {}
    for x in accts:
        t = by_type.setdefault(x["type"], dict(type=x["type"], label=TYPE_LABEL[x["type"]], value=0.0, buckets=dict.fromkeys(BUCKETS, 0.0)))
        t["value"] += x["value"]
        for b in BUCKETS:
            t["buckets"][b] += x["buckets"][b]
    rates = marginal_rates(cfg)
    t_ord, t_q = rates or (0.35, 0.188)
    bond_inc = [(row_income(r, 0)[0], r["value"]) for r in P if bucket_split(r).get("Bonds")]
    bond_inc = [(i, v) for i, v in bond_inc if i is not None]
    bond_yield = sum(i for i, _ in bond_inc) / (sum(v for _, v in bond_inc) or 1)
    bond_yield = bond_yield if 0.01 < bond_yield < 0.08 else 0.04
    stock_yield = 0.015

    def acct_bucket(types, bucket, only_tradable=False):
        return sum(x["buckets"][bucket] for x in accts if x["type"] in types
                   and not (only_tradable and NOT_TRADABLE.search(x["account"])))

    ops = []
    taxable_bonds = [r for r in P if account_type(r["account"], P) == "taxable" and bucket_split(r).get("Bonds")]
    munis = [r for r in taxable_bonds if is_muni(r)]           # tax-exempt interest: already in the right place
    muni_tx = sum(r["value"] for r in munis)
    bonds_tx = acct_bucket(("taxable",), "Bonds") - muni_tx
    ira_stocks = acct_bucket(("deferred",), "US stocks", True) + acct_bucket(("deferred",), "International", True)
    swap = min(bonds_tx, ira_stocks)
    if swap >= 5000:
        save = swap * (bond_yield * t_ord - stock_yield * t_q)
        funds_tx = sum(r["value"] for r in taxable_bonds if not r.get("fixed") and r["symbol"] != "CD" and not is_muni(r))
        held_to_maturity = bonds_tx - funds_tx
        ops.append(dict(kind="bonds_taxable", amount=swap, save=save,
                        title=f"{money(bonds_tx)} of bonds sit in taxable accounts while IRAs hold {money(ira_stocks)} of stocks",
                        detail=(f"Bond interest (about {bond_yield * 100:.1f}%) is taxed at your full rate (~{t_ord * 100:.0f}%), "
                                f"stock dividends at ~{t_q * 100:.0f}%. Swapping {money(swap)} – bonds into the IRA, stocks into "
                                f"taxable – keeps the same overall mix and saves roughly {money(save)} a year in tax"
                                + ("" if rates else " (rates assumed – set your income in Setup guide for a better estimate)") + ". "
                                + (f"Bond funds ({money(funds_tx)}) can be swapped any time (usually little gain to realize). " if funds_tx > 1000 else "")
                                + (f"Individual Treasuries/CDs ({money(held_to_maturity)}) are easiest to move as they mature – "
                                   f"see Bonds, CDs & Cash. " if held_to_maturity > 1000 else "")
                                + (f"Muni bond funds ({money(muni_tx)}) pay tax-free interest, so they already belong in taxable – not counted." if muni_tx > 1000 else ""))))
    bonds_tf = acct_bucket(("taxfree",), "Bonds")
    if bonds_tf >= 2000:
        ops.append(dict(kind="bonds_taxfree", amount=bonds_tf, save=None,
                        title=f"{money(bonds_tf)} of bonds in Roth / HSA",
                        detail="Roth and HSA growth is never taxed, so it's worth most on your highest-growth assets. "
                               "Swap: sell the bonds here for stocks, and buy the same amount of bonds in a traditional IRA "
                               "in place of stocks – no tax inside either account."))
    intl_sh = acct_bucket(("deferred", "taxfree"), "International")
    if intl_sh >= 10000:
        lost = intl_sh * 0.03 * 0.07
        ops.append(dict(kind="intl_sheltered", amount=intl_sh, save=lost, minor=True,
                        title=f"{money(intl_sh)} of international stocks in IRAs / Roth / HSA",
                        detail=f"Foreign taxes withheld on those dividends (~{money(lost)}/yr) can't be claimed as a credit "
                               f"inside these accounts. Minor – but when adding international, a taxable account is the better home."))
    reit_tx = sum(x["reit"] for x in accts if x["type"] == "taxable")
    if reit_tx >= 5000:
        ops.append(dict(kind="reit_taxable", amount=reit_tx, save=None,
                        title=f"{money(reit_tx)} of REITs in taxable accounts",
                        detail="REIT dividends are mostly taxed as ordinary income – they fit better in an IRA."))
    for x in accts:
        c = x["buckets"]["Cash"]
        if x["type"] in ("deferred", "taxfree") and c >= max(2000, 0.03 * x["value"]) and not NOT_TRADABLE.search(x["account"]):
            ops.append(dict(kind="idle_cash", amount=c, save=None, account=x["account"],
                            title=f"{money(c)} cash idle in {x['account']}",
                            detail="Cash inside an IRA/Roth/HSA earns money-market interest but gives up tax-sheltered growth. "
                                   "See Invest for what to buy."))
    return dict(total=T, accounts=sorted(accts, key=lambda x: (list(TYPE_LABEL).index(x["type"]), -x["value"])),
                by_type=[by_type[t] for t in TYPE_LABEL if t in by_type], opportunities=ops,
                rates=dict(ordinary=t_ord, qualified=t_q, assumed=rates is None), bond_yield=bond_yield)


MUNI_SYMS = {"MUB", "SUB", "VTEB", "TFI", "SHM", "HYD", "FMB", "SMB", "VWIUX", "VWITX", "FTABX", "PZA"}
MUNI = re.compile(r"\bMUNI|TAX[- ]?EXEMPT|MUNICIPAL|TAX[- ]?FREE", re.I)


def is_muni(r):
    return r["symbol"] in MUNI_SYMS or bool(MUNI.search(f"{r.get('name') or ''} {r.get('desc') or ''}"))


# ----------------------------------------------------------------- safe money: bonds, CDs & cash
BANKISH = re.compile(r"\b(BANK|CHECKING|SAVINGS|MARCUS|ALLY|CHASE|CREDIT UNION|SYNCHRONY|DISCOVER|CAPITAL ONE|AMEX|SOFI)\b", re.I)
SAFE_CATS = [("treasury", "Treasuries", "held to maturity"), ("cd", "CDs", "held to maturity"),
             ("bond", "Other bonds", "held to maturity"), ("bondfund", "Bond funds", "no maturity date"),
             ("cash_taxable", "Cash in brokerage", "ready to invest – or spend"),
             ("cash_sheltered", "Cash inside IRA / Roth / HSA", "can only be invested – idle until you do"),
             ("cash_bank", "Bank cash", "spending & emergency money")]


def safe_money(rows, excluded=()):
    P = [r for r in rows if r["account"] not in set(excluded)]
    cats = {k: dict(key=k, label=l, note=n, value=0.0, accounts={}) for k, l, n in SAFE_CATS}
    for r in P:
        t = account_type(r["account"], P)
        if r["cash"]:
            if t == "bank" or r.get("bank") or (t == "taxable" and BANKISH.search(r["account"])):
                k = "cash_bank"
            elif t in ("deferred", "taxfree", "edu"):
                k = "cash_sheltered"
            else:
                k = "cash_taxable"
        elif r.get("fixed") or r["symbol"] == "CD":
            desc = r.get("desc") or ""
            k = "cd" if r["symbol"] == "CD" or re.search(r"\bCD\b", desc) else "treasury" if TREAS.search(desc) else "bond"
        elif bucket_split(r).get("Bonds") == 1.0:
            k = "bondfund"
        else:
            continue
        c = cats[k]
        c["value"] += r["value"]
        c["accounts"][r["account"]] = c["accounts"].get(r["account"], 0.0) + r["value"]
    out = [dict(c, accounts=sorted(c["accounts"].items(), key=lambda x: -x[1])) for c in cats.values() if c["value"] >= 1]
    total = sum(c["value"] for c in out)
    port = sum(r["value"] for r in P)
    return dict(cats=out, total=total, pct_of_portfolio=total / port if port else 0,
                cash=sum(c["value"] for c in out if c["key"].startswith("cash")),
                investable_cash=sum(c["value"] for c in out if c["key"] in ("cash_taxable", "cash_sheltered")))


# ----------------------------------------------------------------- bond & CD ladder
TREAS = re.compile(r"UNITED STATES TREAS|US TREAS|TREASURY", re.I)


def ladder(rows, excluded=(), today=None, rates=None):
    from datetime import date
    from alerts import maturity
    today = today or date.today()
    P = [r for r in rows if r["account"] not in set(excluded)]
    items, undated = [], []
    for r in P:
        if not (r.get("fixed") or r["symbol"] == "CD"):
            continue
        m = maturity(r)
        desc = r.get("desc") or r["symbol"]
        rate = r.get("apy")
        if rate is None:
            c = COUPON.search(desc)
            rate = float(c.group(1)) if c else None
        kind = "CD" if r["symbol"] == "CD" or re.search(r"\bCD\b", desc) else "Treasury" if TREAS.search(desc) else "Bond"
        issuer = ("" if kind == "Treasury" else r["account"].split(" …")[0][:28] if r["symbol"] == "CD"
                  else re.sub(r"\s+(CD|NATL ASSN|BK|BANK).*$", "", desc.split(" CD")[0]).title()[:28])
        it = dict(account=r["account"], symbol=r["symbol"], kind=kind, issuer=issuer, value=r["value"], rate=rate,
                  matures=m.isoformat() if m else None, days=(m - today).days if m else None)
        (items if m else undated).append(it)
    items.sort(key=lambda x: x["matures"])
    years = {}
    for it in items:
        y = years.setdefault(it["matures"][:4], dict(year=it["matures"][:4], value=0.0, n=0))
        y["value"] += it["value"]
        y["n"] += 1
    tv = sum(i["value"] for i in items)
    wrate = sum(i["value"] * i["rate"] for i in items if i["rate"] is not None) / (sum(i["value"] for i in items if i["rate"] is not None) or 1)
    wdays = sum(i["value"] * i["days"] for i in items) / tv if tv else 0
    funds = sum(r["value"] for r in P if bucket_split(r).get("Bonds") and not r.get("fixed") and r["symbol"] != "CD")
    return dict(safe=safe_money(rows, excluded), items=items, undated=undated, years=sorted(years.values(), key=lambda y: y["year"]), total=tv,
                avg_rate=wrate, avg_years=wdays / 365, next90=sum(i["value"] for i in items if i["days"] <= 90),
                next365=sum(i["value"] for i in items if i["days"] <= 365), bond_funds=funds, rates=rates or {})


# ----------------------------------------------------------------- fees
CHEAP = {"US stocks": ("VTI", 0.0003), "International": ("VXUS", 0.0005), "Bonds": ("BND", 0.0003)}


def fees(rows, fund_data, received=None, excluded=()):
    P = [r for r in rows if r["account"] not in set(excluded)]
    by_fund, unknown = {}, {}
    for r in P:
        if r["cash"] or r.get("fixed") or r["symbol"] == "CD":
            continue
        is_fund = r.get("qtype") in ("ETF", "MUTUALFUND") or (not r.get("live") and r.get("qtype") != "EQUITY")
        if not is_fund:
            continue
        er = (fund_data.get(r["symbol"]) or {}).get("er")
        if er is None:
            u = unknown.setdefault(r["symbol"], dict(symbol=r["symbol"], name=r.get("name") or r["symbol"], value=0.0))
            u["value"] += r["value"]
            continue
        f = by_fund.setdefault(r["symbol"], dict(symbol=r["symbol"], name=r.get("name") or r["symbol"], er=er, value=0.0,
                                                 cost=0.0, accounts=set(), bucket=max(bucket_split(r), key=bucket_split(r).get)))
        f["value"] += r["value"]
        f["cost"] += r["value"] * er
        f["accounts"].add(r["account"])
    funds = sorted(by_fund.values(), key=lambda f: -f["cost"])
    for f in funds:
        f["accounts"] = sorted(f["accounts"])
        alt = CHEAP.get(f["bucket"])
        if alt and f["er"] > 0.002 and f["symbol"] != alt[0]:
            f["alt"], f["alt_er"], f["alt_save"] = alt[0], alt[1], f["value"] * (f["er"] - alt[1])
    fund_cost = sum(f["cost"] for f in funds)
    fund_value = sum(f["value"] for f in funds)
    adv = (received or {}).get("advisory_12m") or 0.0
    adv_by = (received or {}).get("fee_accounts") or {}
    invested = sum(r["value"] for r in P if not r["cash"])
    return dict(funds=funds, unknown=sorted(unknown.values(), key=lambda u: -u["value"]), fund_cost=fund_cost,
                fund_value=fund_value, weighted_er=fund_cost / fund_value if fund_value else 0, advisory_12m=adv,
                advisory_ytd_by_account=adv_by, total=fund_cost + adv, pct_invested=(fund_cost + adv) / invested if invested else 0)


# ----------------------------------------------------------------- "reduce concentration" plan
def gain_tiers(income, gains_before, cfg):
    """[(rate, dollars)] for each extra dollar of long-term gain on top of `income` (wages etc.) and gains
    already taken this year: LTCG bracket + 3.8% NIIT (+ state). Last tier is open-ended."""
    import realized
    status = cfg.get("filing", "mfj")
    ded = cfg.get("deduction") or realized.STD_DEDUCTION[status]
    o, g0 = max(0.0, income - ded), max(0.0, gains_before)
    thr = realized.NIIT_THRESHOLD[status]
    state = (cfg.get("state_rate") or 0) / 100
    cuts = sorted({c for c in [top - o - g0 for top, _ in realized.LTCG[status] if top != float("inf")] + [thr - income - g0] if c > 0})
    def rate_at(x):
        stack = o + g0 + x
        r = next(rt for top, rt in realized.LTCG[status] if stack < top)
        return r + (0.038 if income + g0 + x >= thr else 0.0) + state
    tiers, start = [], 0.0
    for c in cuts + [float("inf")]:
        r = rate_at(start + 0.5)
        if tiers and abs(tiers[-1][0] - r) < 1e-9:
            tiers[-1] = (r, tiers[-1][1] + (c - start))
        else:
            tiers.append((r, c - start))
        start = c
    return tiers


def tax_on(tiers, used, amount):
    """Tax on `amount` of gain when `used` of the tiers is already taken."""
    tax, pos = 0.0, 0.0
    for r, size in tiers:
        lo, hi = pos, pos + size
        a, b = max(lo, used), min(hi, used + amount)
        if b > a:
            tax += (b - a) * r
        pos = hi
        if pos >= used + amount:
            break
    return tax


def concentration(rows, expo, cfg, conc, industries, single_max, managed=(), excluded=(), realized_net=0.0, today=None, market_top=()):
    """Typical concentration guidance, applied to whatever is in the portfolio:
    - a company above `single_max`% of the portfolio is trimmed to it within about a year;
    - a company above `ease_to`% (default 5) is eased down to it over the next ~3 years ("a third a year");
    - an industry (2+ companies) above `industry_mult` x its weight in the market (at least 10% of your stocks)
      is eased down over ~3 years.
    Lots: tax-free accounts first, then losses, then highest cost. Taxes only shift timing: sales use the cheapest
    tax year within the window, but the window isn't stretched to save tax.
    market_top: [(symbol, weight)] of a total-market fund, for industry weights."""
    from datetime import date
    today = today or date.today()
    ex, managed = set(excluded), set(managed)
    T = expo.get("total") or 0
    S = (expo.get("buckets") or {}).get("stocks") or 0
    if not T:
        return None
    ease_to = conc.get("ease_to") if conc.get("ease_to") is not None else 5.0
    ease_to = min(ease_to, single_max)
    mult = conc.get("industry_mult") if conc.get("industry_mult") is not None else 2.0
    cos = {c["symbol"]: c for c in expo.get("companies", [])}
    types = {a: account_type(a, rows) for a in {r["account"] for r in rows}}
    gain_ratio = lambda l: ((l["value"] - l["cost"]) / l["value"]) if l["cost"] is not None else 9

    def lots_of(sym):
        out, skipped = [], 0.0
        for r in rows:
            if r["symbol"] != sym or r["cash"] or r["account"] in ex or not r.get("value") or not r.get("qty"):
                continue
            t = types.get(r["account"])
            if r["account"] in managed or t in ("edu", "bank") or NOT_TRADABLE.search(r["account"]):
                skipped += r["value"]
                continue
            cost = r.get("cost")
            out.append(dict(symbol=sym, account=r["account"], qty=r["qty"], price=r["value"] / r["qty"], value=r["value"],
                            cost=cost, per=(cost / r["qty"]) if cost is not None else None, manual=bool(r.get("manual_id")),
                            sheltered=t in ("deferred", "taxfree")))
        return out, skipped

    LOTS = {sym: lots_of(sym) for sym, c in cos.items() if c["direct"]}
    order_key = lambda l: (not l["sheltered"], l["cost"] is None, gain_ratio(l))

    def pick(lots, need, phase):
        sells = []
        for l in sorted(lots, key=order_key):
            if need <= 1:
                break
            avail = l.get("left", l["qty"])
            if avail <= 0:
                continue
            sh = min(avail, -(-need // l["price"])) if l["qty"] >= 1 else avail
            l["left"] = avail - sh
            sells.append(dict(l, shares=sh, phase=phase))
            need -= sh * l["price"]
        return sells, need

    targets, sells, sold = [], [], {}
    # A) companies over the hard limit -> trim within about a year
    for sym, c in cos.items():
        if c["pct"] > single_max + 0.05 and sym in LOTS:
            s, left = pick(LOTS[sym][0], c["total"] - single_max / 100 * T, "trim")
            sold[sym] = sum(x["shares"] * x["price"] for x in s)
            sells += s
    # B) companies above the comfort level -> ease down over ~3 years
    for sym, c in cos.items():
        if c["pct"] > ease_to + 0.05 and sym in LOTS:
            s, left = pick(LOTS[sym][0], c["total"] - sold.get(sym, 0) - ease_to / 100 * T, "ease")
            sold[sym] = sold.get(sym, 0) + sum(x["shares"] * x["price"] for x in s)
            sells += s
    for sym, c in cos.items():
        if c["pct"] > ease_to + 0.05 and (sym in LOTS or c["pct"] > single_max):
            out = sold.get(sym, 0)
            trim = sum(x["shares"] * x["price"] for x in sells if x["symbol"] == sym and x["phase"] == "trim")
            targets.append(dict(kind="company", key=sym, name=c["name"], now=c["pct"], limit=single_max, ease_to=ease_to,
                                mid=(c["total"] - trim) / T * 100, after=(c["total"] - out) / T * 100,
                                short=max(0.0, c["total"] - out - ease_to / 100 * T), skipped=LOTS.get(sym, ([], 0))[1]))
    # C) industries well above their market weight
    mkt = {}
    for sym, w in market_top:
        ind = industries.get(sym)
        if ind:
            mkt[ind] = mkt.get(ind, 0) + w * 100
    groups = {}
    for sym in cos:
        if industries.get(sym):
            groups.setdefault(industries[sym], []).append(sym)
    inds = []
    for ind, members in groups.items():
        before = sum(cos[s]["total"] for s in members)
        pct = before / S * 100 if S else 0
        lim = max(mult * mkt.get(ind, 0), 10.0)
        inds.append(dict(name=ind, members=sorted(members, key=lambda s: -cos[s]["total"]), pct=pct, market=mkt.get(ind), limit=lim))
        if len(members) < 2 or pct <= lim + 0.05:
            continue
        tot = before - sum(sold.get(s, 0) for s in members)
        s, left = pick([l for m in members if m in LOTS for l in LOTS[m][0]], tot - lim / 100 * S, "industry")
        got = sum(x["shares"] * x["price"] for x in s)
        for x in s:
            sold[x["symbol"]] = sold.get(x["symbol"], 0) + x["shares"] * x["price"]
        sells += s
        targets.append(dict(kind="industry", key=ind, name=ind, members=inds[-1]["members"], now=pct, limit=lim, market=mkt.get(ind),
                            after=(tot - got) / S * 100, short=max(0.0, left)))
    inds.sort(key=lambda g: -g["pct"])

    # one row per lot and phase
    merged = {}
    for x in sells:
        k = (x["symbol"], x["account"], x["per"], x["phase"])
        if k in merged:
            merged[k]["shares"] += x["shares"]
        else:
            merged[k] = dict(x)
    sells = list(merged.values())
    for x in sells:
        x.pop("left", None)
        x["proceeds"] = x["shares"] * x["price"]
        x["gain"] = x["shares"] * (x["price"] - x["per"]) if x["per"] is not None else None

    # schedule: trims within a year (this year if it's as cheap as next), easing over 3 years, cheapest tax year first
    y0 = today.year
    inc0 = cfg.get("other_income") or conc.get("next_income") or 0
    inc1 = conc.get("next_income") or inc0
    known = bool(inc0 or inc1)
    t0, t1 = gain_tiers(inc0, realized_net, cfg), gain_tiers(inc1, 0, cfg)
    base = t1[0][0]
    room0 = 0.0
    for r, size in t0:
        if r > base + 1e-9:
            break
        room0 += size
    room1 = t1[0][1]
    if not known:                       # no income: no tax-aware timing, trims now
        room0 = float("inf")
    Y = [dict(year=y0 + i, tiers=t0 if i == 0 else t1, room=room0 if i == 0 else room1, used=0.0, sales=[]) for i in range(4)]

    def put(y, x, sh):
        g = sh * (x["gain"] / x["shares"]) if x["gain"] is not None else None
        tax = tax_on(y["tiers"], y["used"], g) if (known and g and g > 0) else (0.0 if known else None)
        y["sales"].append(dict(x, shares=sh, proceeds=sh * x["price"], gain=g, tax=tax, rate=(tax / g) if (tax is not None and g) else None))
        if g and g > 0:
            y["used"] += g

    def place(x, years, caps):
        """Fill years in order up to each cap (in dollars of gain); whatever is left goes to the last year."""
        left = x["shares"]
        per_g = x["gain"] / x["shares"]
        for y, cap in zip(years, caps):
            if left <= 1e-9:
                return
            space = cap(y)
            if space <= 1:
                continue
            sh = min(left, space / per_g)
            if x["qty"] >= 1 and sh < left:
                sh = float(int(sh))
                if sh <= 0:
                    continue
            put(y, x, sh)
            left -= sh
        if left > 1e-9:
            put(years[-1], x, left)

    by = lambda ph: sorted([x for x in sells if x["phase"] == ph], key=lambda x: (not x["sheltered"], (x["gain"] or 0) > 0,
                                                                                  (x["gain"] / x["proceeds"]) if x["gain"] and x["proceeds"] else 0))
    cheap = lambda y: y["room"] - y["used"]
    for ph in ("trim", "ease", "industry"):
        xs = by(ph)
        free = [x for x in xs if x["sheltered"] or x["gain"] is None or x["gain"] <= 0]
        for x in free:
            put(Y[0], x, x["shares"])
        xs = [x for x in xs if x not in free]
        if ph == "trim":
            for x in xs:              # this year's cheap room, then next year – all of it
                place(x, [Y[0], Y[1]], [cheap, lambda y: float("inf")])
        else:
            third = sum(x["gain"] or x["proceeds"] for x in xs) / 3
            share = lambda y: third - sum((s["gain"] or s["proceeds"]) for s in y["sales"] if s["phase"] == ph)
            for x in xs:              # a third a year (more if it still fits the cheap tier), done in 3 years
                if known:
                    place(x, [Y[0], Y[1], Y[2], Y[3]], [cheap] + [lambda y: max(cheap(y), share(y))] * 3)
                else:
                    place(x, [Y[0], Y[1], Y[2]], [share] * 3)
    for y in Y:
        y.pop("tiers")
        m = {}
        for s in y["sales"]:
            k = (s["symbol"], s["account"], s["per"], s["phase"])
            if k in m:
                for f in ("shares", "proceeds", "gain", "tax"):
                    if m[k][f] is not None and s[f] is not None:
                        m[k][f] += s[f]
                m[k]["rate"] = (m[k]["tax"] / m[k]["gain"]) if m[k]["tax"] is not None and m[k]["gain"] else m[k]["rate"]
            else:
                m[k] = dict(s)
        y["sales"] = list(m.values())
        y["room"] = None if y["room"] == float("inf") else y["room"]
        y["proceeds"] = sum(s["proceeds"] for s in y["sales"])
        y["gain"] = sum(s["gain"] or 0 for s in y["sales"])
        y["tax"] = sum(s["tax"] for s in y["sales"]) if known else None

    notes = []
    over = {t["key"] for t in targets if t["kind"] == "company"} | {m for t in targets if t["kind"] == "industry" for m in t["members"]}
    if over:
        notes.append("Stop adding to " + ", ".join(sorted(over)) + ": no new buys, turn off dividend reinvestment for them, and send new money to broad index funds.")
    held_mg = sorted({r["account"] for r in rows if r["account"] in managed and r["symbol"] in over})
    if held_mg:
        notes.append("Managed account" + ("s " if len(held_mg) > 1 else " ") + ", ".join(held_mg) + " also hold" + ("" if len(held_mg) > 1 else "s") +
                     " some of these – ask the manager to restrict them so it stops buying more.")
    if sells:
        notes.append("Sell the lots shown (Specific ID at the broker), not first-in-first-out. Any lot bought less than a year ago: wait until it turns "
                     "long-term – short-term gains are taxed like salary.")
        notes.append("Harvest losses elsewhere in the same year (Tax harvest page) to cancel out part of these gains.")
    big = sorted({s["symbol"] for y in Y for s in y["sales"] if s["gain"] and s["proceeds"] and s["gain"] / s["proceeds"] > 0.8})
    if big:
        notes.append("Lots that are almost all gain (" + ", ".join(big) + ") are the best ones to give if you donate – giving shares "
                     "(directly or through a donor-advised fund) avoids the gain entirely.")
    if sum(t.get("now", 0) / 100 * T for t in targets if t["kind"] == "company") > 1e6:
        notes.append("For a position this large, advisors also use exchange funds, option collars or direct indexing – worth asking a fee-only advisor.")
    return dict(total=T, stocks=S, targets=targets, industries=inds[:5], years=[y for y in Y if y["sales"]], known=known,
                base_rate=base, room=None if room1 == float("inf") else room1, rate0=t0[0][0], income0=inc0, income1=inc1,
                single_max=single_max, ease_to=ease_to, industry_mult=mult, notes=notes)
