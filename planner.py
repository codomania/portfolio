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


def income(rows, cfg, excluded=()):
    P = [r for r in rows if r["account"] not in set(excluded)]
    items, unknown = [], []
    cash_yield = cfg.get("cash_yield", 3.5)
    for r in P:
        inc, how = None, ""
        if r["cash"]:
            inc, how = r["value"] * cash_yield / 100, f"cash at ~{cash_yield:g}%"
        elif r["symbol"] == "CD" and r.get("apy") is not None:
            inc, how = r["value"] * r["apy"] / 100, f"{r['apy']:g}% APY"
        elif r.get("fixed"):
            m = COUPON.search(r.get("desc") or "")
            if m:
                inc, how = r["qty"] * float(m.group(1)) / 100, f"{float(m.group(1)):g}% coupon"
        elif r.get("div_rate") is not None and r.get("live"):
            inc, how = r["qty"] * r["div_rate"], f"${r['div_rate']:.2f}/sh" if r["div_rate"] else "no dividend"
        elif r.get("yield"):
            inc, how = r["value"] * r["yield"], f"{r['yield'] * 100:.2f}% yield"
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
