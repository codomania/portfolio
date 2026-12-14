"""Portfolio alerts: risk, calendar, tax and data warnings.

compute() is pure: it takes the dashboard rows plus some context and returns a list of
alerts, most important first. Each alert has a stable `id` so notifications fire once.
"""
import re
from datetime import date, datetime, timedelta

DEFAULTS = dict(
    stock_pct=80,          # target % of portfolio in stocks
    intl_pct=20,           # target % of stocks that are international
    drift_band=5,          # warn when more than this many points off target
    single_stock_max=10,   # warn when one company is more than this % of the portfolio
    drawdown_pct=15,       # warn when a big holding is this far below its 52-week high
    ai_drawdown=10,        # warn when your AI-linked holdings fall this far below their 3-month high
    unusual_mult=3,        # warn when a holding moves this many times its normal daily swing
    tlh_min=1000,          # tax-loss harvest candidates: loss of at least this many $
    idle_cash_pct=5,       # warn when an account has more than this % in cash
    stale_days=7,          # export older than this
    earnings_days=14,      # show earnings this many days ahead
    maturity_days=60,      # show Treasury/CD maturities this many days ahead
    notify=True,           # Mac notifications for new high/medium alerts
    cash_yield=3.5,
    tax_rate=18.8,         # your long-term capital-gains rate incl. 3.8% NIIT, for "tax saved" estimates
    tlh_min_pct=3,         # harvest only losses of at least this % of the position        # assumed money-market yield for the income estimate
    phone_access=False,    # allow your Tailscale devices (phone, Mac) to open the dashboard ("Remote access")
    estimate_unlisted=True,  # estimate 529 / 401(k) fund prices between exports from similar index funds
    ntfy_url="",           # push notifications: https://ntfy.sh/<your-secret-topic> (or self-hosted)
)

LEVEL_ORDER = {"high": 0, "medium": 1, "info": 2}
ADVANTAGED = re.compile(r"\b(IRA|ROTH|401\(?K\)?|403\(?B\)?|457|529|HSA|HEALTH SAVINGS|PENSION|KEOGH|SEP)\b", re.I)
DATE_IN_DESC = re.compile(r"(\d{2})/(\d{2})/(\d{4})")


def money(v):
    a = abs(v)
    s = f"${a / 1e6:.2f}M" if a >= 1e6 else f"${a / 1e3:.0f}K" if a >= 1e4 else f"${a:,.0f}"
    return ("−" if v < 0 else "") + s


def is_taxable(account, rows):
    """Heuristic: tax-advantaged if the name says so, or it only holds 529 portfolios."""
    if ADVANTAGED.search(account):
        return False
    held = [r for r in rows if r["account"] == account and not r["cash"]]
    if held and all(re.match(r"^NH[A-Z0-9]{5,}$", r["symbol"]) for r in held):
        return False   # Fidelity-run 529 plans (NH portfolios) e.g. a 529 named after a child
    return True


def maturity(r):
    if r.get("matures"):
        try:
            return date.fromisoformat(r["matures"])
        except ValueError:
            return None
    if r.get("fixed"):
        m = DATE_IN_DESC.search(r.get("desc") or "")
        if m:
            try:
                return date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
            except ValueError:
                return None
    return None


def compute(rows, cfg, *, excluded=(), price_stats=None, history=None, today=None, market_state="", cash_days=None):
    cfg = {**DEFAULTS, **(cfg or {})}
    today = today or date.today()
    price_stats = price_stats or {}
    P = [r for r in rows if r["account"] not in set(excluded)]
    total = sum(r["value"] for r in P) or 1
    out = []

    def add(id, level, cat, title, detail=""):
        out.append(dict(id=id, level=level, category=cat, title=title, detail=detail))

    # aggregate by symbol across accounts
    by = {}
    for r in P:
        if r["cash"]:
            continue
        b = by.setdefault(r["symbol"], dict(symbol=r["symbol"], name=r["name"], value=0.0, day=0.0, ext=0.0,
                                            qtype=r.get("qtype"), price=r["price"], prev=r.get("prev_close"),
                                            ext_price=r.get("ext_price"), accounts=set()))
        b["value"] += r["value"]; b["day"] += r["day"]; b["ext"] += r.get("ext_move") or 0
        b["accounts"].add(r["account"])

    # ---------------- risk
    for s, b in by.items():
        w = b["value"] / total * 100
        if b["qtype"] == "EQUITY" and w > cfg["single_stock_max"]:
            add(f"conc:{s}", "high", "Risk", f"{s} is {w:.1f}% of your portfolio",
                f"{money(b['value'])} in one company, above your {cfg['single_stock_max']:g}% limit.")

    stocks = sum(r["value"] for r in P if r.get("stress", {}).get("kind") == "stock")
    intl = sum(r["value"] for r in P if r["sector"] == "International stocks")
    sp = stocks / total * 100
    if total > 1 and abs(sp - cfg["stock_pct"]) > cfg["drift_band"]:
        add("drift:stocks", "medium", "Risk", f"Stocks are {sp:.0f}% vs your {cfg['stock_pct']:g}% target",
            f"{'Over' if sp > cfg['stock_pct'] else 'Under'} by {abs(sp - cfg['stock_pct']):.0f} points "
            f"(about {money(abs(sp - cfg['stock_pct']) / 100 * total)}) – time to rebalance?")
    if stocks:
        ip = intl / stocks * 100
        if abs(ip - cfg["intl_pct"]) > cfg["drift_band"]:
            add("drift:intl", "medium", "Risk", f"International is {ip:.0f}% of stocks vs your {cfg['intl_pct']:g}% target",
                f"{'Over' if ip > cfg['intl_pct'] else 'Under'} by about {money(abs(ip - cfg['intl_pct']) / 100 * stocks)}.")

    for s, b in by.items():
        st = price_stats.get(s)
        if not st or b["value"] / total < 0.02:
            continue
        dd = (b["price"] / st["high"] - 1) * 100 if st.get("high") else 0
        if dd <= -cfg["drawdown_pct"]:
            add(f"dd:{s}", "medium", "Risk", f"{s} is {abs(dd):.0f}% below its 52-week high",
                f"Your {money(b['value'])} position would be worth about {money(b['value'] / (1 + dd / 100))} at the high.")

    if history and len(history) >= 2:
        peak = max(h for _, h in history)
        cur = total
        dd = (cur / peak - 1) * 100 if peak else 0
        if dd <= -10:
            add("dd:networth", "high", "Risk", f"Net worth is {abs(dd):.0f}% below its recorded high",
                f"{money(cur)} now vs {money(peak)} peak.")

    for s, b in by.items():
        st = price_stats.get(s)
        if not st or not st.get("vol"):
            continue
        for kind, move, label in (("day", b["day"], "today"), ("ext", b["ext"],
                                  "pre-market" if market_state.startswith("PRE") else "after hours")):
            ref = b["prev"] if kind == "day" else b["price"]
            now = b["price"] if kind == "day" else b["ext_price"]
            if not ref or not now:
                continue
            pct = (now / ref - 1) * 100
            if abs(pct) >= cfg["unusual_mult"] * st["vol"] and abs(move) >= 1000:
                add(f"move:{kind}:{s}:{today.isoformat()}", "high" if abs(move) >= 0.01 * total else "medium", "Risk",
                    f"{s} {'+' if pct > 0 else '−'}{abs(pct):.1f}% {label} – unusual move",
                    f"{abs(pct) / st['vol']:.1f}× its normal daily swing of {st['vol']:.1f}%; "
                    f"{'+' if move > 0 else '−'}{money(abs(move))} on your position. Worth checking the news.")

    # ---------------- calendar
    for s, b in by.items():
        ts = None
        for r in P:
            if r["symbol"] == s and r.get("earnings"):
                ts = r["earnings"]; break
        if not ts or b["qtype"] != "EQUITY" or b["value"] < 10000:
            continue
        d = datetime.fromtimestamp(ts).date()
        days = (d - today).days
        if 0 <= days <= cfg["earnings_days"]:
            add(f"earn:{s}:{d.isoformat()}", "info", "Calendar",
                f"{s} reports earnings {'today' if days == 0 else 'tomorrow' if days == 1 else d.strftime('%a %b %-d')}",
                f"You hold {money(b['value'])} ({b['value'] / total * 100:.1f}%).")

    for r in P:
        m = maturity(r)
        if not m:
            continue
        days = (m - today).days
        what = "CD" if r["symbol"] == "CD" or " CD " in f" {r.get('desc', '')} " else "Treasury" if "TREAS" in (r.get("desc") or "").upper() else "Bond"
        base = f"mature:{r['account']}:{r['symbol']}:{m.isoformat()}"
        if 0 <= days <= cfg["maturity_days"]:
            # escalates as the date gets closer; each step is a new alert (and a new notification)
            stage, level = ("3d", "high") if days <= 3 else ("14d", "medium") if days <= 14 else ("far", "info")
            when = "today" if days == 0 else "tomorrow" if days == 1 else f"in {days} days ({m.strftime('%b %-d')})"
            add(f"{base}:{stage}", level, "Calendar", f"{what} matures {when} – {money(r['value'])}",
                f"In {r['account']}. The money lands as cash – decide now: roll it into a new bond/CD, or use it to "
                f"rebalance (Invest). See Bonds, CDs & Cash.")
        elif -14 <= days < 0 and r.get("manual_id"):
            add(f"{base}:update", "medium", "Calendar", f"{what} matured {m.strftime('%b %-d')} – update it",
                f"{money(r['value'])} in {r['account']}. Renewed? Edit the maturity date and APY. Paid out? Remove it and "
                f"add the cash where it went (Import / add).")
        elif -10 <= days < 0:
            add(f"{base}:paid", "info", "Calendar", f"{what} matured {m.strftime('%b %-d')} – payout pending",
                f"{money(r['value'])} in {r['account']} should show up as cash within a few days.")

    # ---------------- tax & housekeeping
    taxable = {a: is_taxable(a, P) for a in {r["account"] for r in P}}
    harvest = {}
    for r in P:
        if r["cash"] or r.get("gain") is None or not taxable[r["account"]]:
            continue
        if r["gain"] <= -cfg["tlh_min"]:
            harvest.setdefault(r["symbol"], []).append(r)
    by_acct = {}
    for rs in harvest.values():
        for r in rs:
            by_acct.setdefault(r["account"], []).append(r)
    for acct, rs in by_acct.items():
        rs.sort(key=lambda r: r["gain"])
        if len(rs) <= 2:
            for r in rs:
                add(f"tlh:{acct}:{r['symbol']}", "info", "Tax",
                    f"Tax-loss harvest: {r['symbol']} is {money(r['gain'])} in {acct}",
                    "Selling books the loss to offset gains; buy a similar (not identical) fund to stay invested.")
        else:
            add(f"tlh:{acct}", "info", "Tax",
                f"Tax-loss harvest: {len(rs)} positions in {acct} are down {money(abs(sum(r['gain'] for r in rs)))} in total",
                "Largest: " + ", ".join(f"{r['symbol']} {money(r['gain'])}" for r in rs[:5]) +
                ". If this is a managed/direct-indexing account, it may already harvest these for you.")
    for s, rs in harvest.items():
        others = sorted({r["account"] for r in P if r["symbol"] == s} - {x["account"] for x in rs})
        if others:
            add(f"wash:{s}", "medium", "Tax", f"Wash-sale watch: {s} is also held in {', '.join(others)}",
                f"If you sell {s} at a loss, don't buy {s} in those accounts (including dividend reinvestment) "
                f"for 30 days before or after – in an IRA the loss is lost permanently.")

    for a in sorted({r["account"] for r in P}):
        rs = [r for r in P if r["account"] == a]
        v = sum(r["value"] for r in rs)
        c = sum(r["value"] for r in rs if r["cash"])
        if all(r.get("bank") or r["cash"] or r.get("symbol") == "CD" for r in rs):
            continue                      # a bank (checking / savings / CDs) is supposed to hold cash
        # taxable cash is often a deliberate reserve; cash inside an IRA / HSA can only be invested there
        days = (cash_days or {}).get(a, 0)
        if not is_taxable(a, P) and v and c >= 5000 and c / v * 100 > cfg["idle_cash_pct"] and days >= 30:
            add(f"idle:{a}", "info", "Housekeeping", f"{money(c)} has sat in cash in {a} for {days} days",
                "It can only be invested inside this account – put it to work toward your targets.")

    # ---------------- data
    for a in sorted({r["account"] for r in P}):
        dates = sorted(r["data_date"] for r in P if r["account"] == a and r.get("data_date"))
        if dates:
            age = (today - date.fromisoformat(dates[0])).days
            if age > cfg["stale_days"]:
                add(f"stale:{a}", "medium", "Data", f"{a} data is {age} days old",
                    "Download a fresh export and import it so shares and fund prices are current.")

    out.sort(key=lambda x: (LEVEL_ORDER[x["level"]], x["category"]))
    return out
