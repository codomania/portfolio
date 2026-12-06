"""How much of the portfolio rides on AI, and how that slice is trending.

Companies come from the look-through exposure (stocks held directly + funds' top holdings), sorted into:
  hardware   chips, memory, chip equipment, data-center networking/power
  platforms  the big AI clouds and AI software
  adjacent   companies whose story leans on AI but whose business mostly doesn't (Apple, Tesla, security software)
The trend is a basket of those holdings at today's dollar weights, rebuilt from daily closes, next to the S&P 500.
"""
from datetime import date, timedelta

HARDWARE = {"NVDA", "AMD", "AVGO", "TSM", "2330.TW", "MU", "ASML", "ASML.AS", "000660.KQ", "005930.KQ", "005930.KS",
            "000660.KS", "ANET", "APH", "MRVL", "SMCI", "VRT", "ARM", "LRCX", "AMAT", "KLAC", "INTC", "QCOM", "DELL",
            "CEG", "VST", "CRWV", "8035.T", "TXN", "ADI", "SNPS", "CDNS", "WDC", "STX", "COHR", "ALAB", "CLS"}
PLATFORMS = {"MSFT", "GOOGL", "GOOG", "META", "AMZN", "ORCL", "PLTR", "CRM", "NOW", "SNOW", "IBM", "ADBE", "0700.HK", "BABA", "9988.HK"}
ADJACENT = {"AAPL", "TSLA", "NET", "PANW", "CRWD", "ZS", "DDOG", "MDB", "SHOP", "UBER", "INTU"}
GROUPS = [("hardware", "AI chips & hardware", HARDWARE), ("platforms", "AI platforms (cloud & software)", PLATFORMS),
          ("adjacent", "AI-adjacent (Apple, Tesla, security…)", ADJACENT)]
BENCH = "VOO"                     # S&P 500 stand-in for the comparison line
WINDOWS = (("1W", 7), ("1M", 30), ("3M", 91))


def groups(expo):
    T, S = expo.get("total") or 0, (expo.get("buckets") or {}).get("stocks") or 0
    out = []
    for key, label, syms in GROUPS:
        mem = [dict(symbol=c["symbol"], name=c["name"], value=c["total"], direct=c["direct"], funds=c["funds"])
               for c in expo.get("companies", []) if c["symbol"] in syms and c["total"] > 0]
        mem.sort(key=lambda m: -m["value"])
        v = sum(m["value"] for m in mem)
        out.append(dict(key=key, label=label, value=v, pct=v / T * 100 if T else 0, pct_stocks=v / S * 100 if S else 0, members=mem))
    return out


def symbols(expo):
    return sorted({c["symbol"] for c in expo.get("companies", []) if any(c["symbol"] in g[2] for g in GROUPS)} | {BENCH})


def _series(weights, hist, dates):
    """Daily dollar value of today's holdings: sum of w * close(d) / close(last)."""
    last = {s: hist[s][max(hist[s])] for s in weights if hist.get(s)}
    vals, prev = [], {}
    for d in dates:
        v = 0.0
        for s, w in weights.items():
            if s not in last:
                continue
            c = hist[s].get(d, prev.get(s))
            if c is None:
                c = last[s]                # no data yet for this date: hold flat
            prev[s] = c
            v += w * c / last[s]
        vals.append(v)
    return vals


def _stats(dates, vals):
    if len(vals) < 2:
        return {}
    out, today = {}, date.fromisoformat(dates[-1])
    for lbl, days in WINDOWS:
        cut = (today - timedelta(days=days)).isoformat()
        i = next((k for k, d in enumerate(dates) if d >= cut), 0)
        out[lbl] = (vals[-1] / vals[i] - 1) * 100 if vals[i] else None
    hi = max(vals)
    out.update(high=hi, high_date=dates[vals.index(hi)], dd=(vals[-1] / hi - 1) * 100 if hi else 0, dd_usd=vals[-1] - hi)
    return out


def compute(expo, hist, dd_limit=10.0):
    G = groups(expo)
    T = expo.get("total") or 0
    res = dict(groups=G, total=T, direct=sum(g["value"] for g in G if g["key"] != "adjacent"),
               all=sum(g["value"] for g in G), dd_limit=dd_limit)
    res["direct_pct"] = res["direct"] / T * 100 if T else 0
    res["all_pct"] = res["all"] / T * 100 if T else 0
    top = sorted((m for g in G for m in g["members"]), key=lambda m: -m["value"])
    res["top"] = [dict(symbol=m["symbol"], value=m["value"], share=m["value"] / res["all"] * 100 if res["all"] else 0) for m in top[:6]]
    if not hist or not hist.get(BENCH):
        res["trend"] = None
        return res
    dates = sorted(d for d in hist[BENCH] if d >= (date.today() - timedelta(days=92)).isoformat())
    wd = {m["symbol"]: m["value"] for g in G if g["key"] != "adjacent" for m in g["members"]}
    wa = {m["symbol"]: m["value"] for g in G for m in g["members"]}
    sd, sa = _series(wd, hist, dates), _series(wa, hist, dates)
    sb = _series({BENCH: 1.0}, hist, dates)
    res["trend"] = dict(dates=dates, all=[round(v) for v in sa], direct=[round(v) for v in sd], bench=[round(v, 5) for v in sb],
                        s_all=_stats(dates, sa), s_direct=_stats(dates, sd), s_bench=_stats(dates, sb),
                        covered=sum(w for s, w in wa.items() if hist.get(s)) / res["all"] * 100 if res["all"] else 0)
    return res


def alerts(res):
    t = (res or {}).get("trend")
    if not t or not t["s_all"]:
        return []
    s, b, lim = t["s_all"], t["s_bench"], res["dd_limit"]
    if s["dd"] > -lim:
        return []
    lead = ", ".join(f"{m['symbol']} {m['share']:.0f}%" for m in res["top"][:3])
    return [dict(id=f"ai:dd:{int(-s['dd'] // 5) * 5}", level="high" if s["dd"] <= -2 * lim else "medium", category="Risk",
                 title=f"AI-linked holdings are {-s['dd']:.1f}% below their 3-month high (−${-s['dd_usd']:,.0f})",
                 detail=(f"About ${res['all']:,.0f} ({res['all_pct']:.0f}% of the portfolio) rides on AI – mostly {lead}. "
                         f"Over the last month that slice moved {s['1M']:+.1f}% vs {b.get('1M', 0):+.1f}% for the S&P 500. "
                         "See Allocation → AI exposure, and Invest → Reduce concentration for what to trim first."))]


def mock_hist(syms, days=95):
    import random
    out = {}
    for s in syms:
        rnd, p, d0 = random.Random(s), 100.0, date.today() - timedelta(days=days)
        drift = -0.0015 if s != BENCH else 0.0004
        h = {}
        for i in range(days + 1):
            d = d0 + timedelta(days=i)
            if d.weekday() < 5:
                p *= 1 + drift + rnd.gauss(0, 0.018 if s != BENCH else 0.008)
                h[d.isoformat()] = p
        out[s] = h
    return out
