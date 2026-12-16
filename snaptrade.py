"""Daily brokerage sync through SnapTrade Personal (free for personal use, read-only for Fidelity).

Keys live only on the computer running the app, in snaptrade.json (chmod 600). Set them in the dashboard
(Setup guide → SnapTrade) or with:  python app.py --snaptrade-setup
Each sync writes one CSV per brokerage into data/snaptrade/. Those files go through exactly the same
pipeline as a downloaded export (newest data wins per account, change log, history), so a manual CSV
import still works as a fallback and the two never double count.
"""
import base64
import csv
import hashlib
import hmac
import io
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
    ET = ZoneInfo("America/New_York")
except Exception:          # pragma: no cover
    ET = timezone.utc

API = "https://api.snaptrade.com"
MARKER = "# SnapTrade sync"
HEADER = ["Account", "Broker", "Symbol", "Description", "Kind", "Quantity", "Price", "Value", "Cost Basis", "Cash"]
KEEP_FILES = 6              # per brokerage; history lives in portfolio.db
CASH_SYMS = {"SPAXX", "FDRXX", "FZFXX", "FDLXX", "SPRXX", "FZDXX", "FCASH", "CORE", "SWVXX", "SNVXX", "SNOXX", "SNSXX",
             "VMFXX", "VMRXX", "VUSXX"}


class SnapTradeError(Exception):
    pass


def sign(path, query, consumer_key, body=None):
    """HMAC-SHA256 over {"content","path","query"} as compact sorted JSON (same as the official SDK)."""
    payload = {"content": None if not body else body, "path": path, "query": query}
    msg = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    return base64.b64encode(hmac.new(consumer_key.encode(), msg.encode(), hashlib.sha256).digest()).decode()


class Client:
    def __init__(self, client_id, consumer_key, timeout=30):
        self.client_id, self.consumer_key, self.timeout = client_id, consumer_key, timeout

    def get(self, path, params=None, _retry=2):
        q = urllib.parse.urlencode({"clientId": self.client_id, "timestamp": int(time.time()), **(params or {})})
        req = urllib.request.Request(f"{API}{path}?{q}", headers={
            "Signature": sign(path, q, self.consumer_key), "Accept": "application/json",
            "User-Agent": "portfolio-dashboard/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            body = e.read()[:300].decode(errors="replace")
            if e.code == 429 and _retry:
                time.sleep(min(30, float(e.headers.get("Retry-After") or 5)))
                return self.get(path, params, _retry - 1)
            if e.code in (401, 403):
                raise SnapTradeError(f"SnapTrade refused the keys ({e.code}). Re-run --snaptrade-setup with the keys from your SnapTrade dashboard.")
            raise SnapTradeError(f"SnapTrade {path} failed: HTTP {e.code} {body}")
        except urllib.error.URLError as e:
            raise SnapTradeError(f"Couldn't reach SnapTrade: {e.reason}")

    def connections(self):
        return self.get("/authorizations") or []

    def accounts(self):
        r = self.get("/accounts/all")
        return r.get("results", []) if isinstance(r, dict) else (r or [])

    def positions(self, account_id):
        r = self.get(f"/accounts/{account_id}/positions/all")
        return r.get("results", []) if isinstance(r, dict) else (r or [])

    def activities(self, account_id, start, end):
        """All transactions between two dates (YYYY-MM-DD), following pagination."""
        out, offset = [], 0
        while True:
            r = self.get(f"/accounts/{account_id}/activities", {"startDate": start, "endDate": end, "offset": offset, "limit": 1000})
            items = r.get("data", []) if isinstance(r, dict) else (r or [])
            out += items
            total = ((r.get("pagination") or {}).get("total") if isinstance(r, dict) else None) or 0
            offset += len(items)
            if not items or offset >= total:
                return out

    def balances(self, account_id):
        try:
            return self.get(f"/accounts/{account_id}/balances") or []
        except SnapTradeError:
            return []


# ----------------------------------------------------------------- helpers
def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None

def last4(s):
    d = re.sub(r"\D", "", str(s or ""))
    return d[-4:] if len(d) >= 4 else ""

def acct_last4(a):
    """Last 4 digits of an account number. Some brokers (E*TRADE) send a scrambled masked number like '****mUWQ'
    and the real one only in institution_account_id, so use the first field that actually has digits."""
    for f in ("masked_account_number", "institution_account_id", "number"):
        v = last4(a.get(f))
        if v:
            return v
    return ""

def strip_broker(label, broker):
    """'E*Trade Individual Brokerage' under broker 'E*TRADE' -> 'Individual Brokerage' (no 'E*TRADE E*Trade …')."""
    want, words = re.sub(r"[^a-z]", "", broker.lower()), label.split()
    for i in range(1, min(4, len(words) - 1) + 1):
        if re.sub(r"[^a-z]", "", " ".join(words[:i]).lower()) == want:
            return " ".join(words[i:])
    return label

KNOWN = [("fidelity", "Fidelity"), ("e*trade", "E*TRADE"), ("etrade", "E*TRADE"), ("e-trade", "E*TRADE"), ("e trade", "E*TRADE"), ("bank of america", "Bank of America"),
         ("merrill", "Merrill"), ("wells fargo", "Wells Fargo"), ("chase", "Chase"), ("schwab", "Schwab"),
         ("vanguard", "Vanguard"), ("robinhood", "Robinhood"), ("marcus", "Marcus"), ("ally", "Ally")]

GENERIC = {"fidelity", "plan", "account", "corporation", "corp", "inc", "the", "and", "of", "co", "company", "llc", "brokerage",
           "individual", "joint", "wros", "tod", "ira", "401k", "401(k)", "403b", "roth", "rollover", "traditional", "health",
           "savings", "checking", "investment", "investments", "trust", "retirement", "-", "&"}

def clean_label(label):
    label = re.sub(r"[^\x20-\x7E]", "", label or "")                       # mojibake / ® / ™
    label = re.sub(r"[\s\-–]*(?:\.{2,}|-|x|\*+)?\s*\d{4}\s*$", "", label)   # trailing "- 1234", "...5678"
    return re.sub(r"\s+", " ", label).strip(" -") or "Account"

def _words(name):
    name = re.sub(r"…\d{4}$", "", name.lower())
    return {w for w in re.findall(r"[a-z0-9()]+", name) if w not in GENERIC and not re.fullmatch(r"\d{3,}", w)}

def match_by_name(label, broker, known):
    """An existing account whose distinctive words cover this one's (e.g. 'ACME CORPORATION 401(K) PLAN' ->
    'Fidelity ACME 401(K) PLAN …1234' when the plan reports a different account number). Unique match only."""
    w = _words(label)
    if not w:
        return None
    hits = [k for k in known if k.lower().startswith(broker.lower()) and w <= _words(k) | {"corporation"} and _words(k)]
    hits = [k for k in hits if _words(k) <= w | _words(label)]
    return hits[0] if len(hits) == 1 else None

def _broker_label(name):
    n = (name or "").lower()
    for k, v in KNOWN:
        if k in n:
            return v
    return (name or "Brokerage").strip() or "Brokerage"

def _sym(inst, aliases):
    s = (inst.get("raw_symbol") or inst.get("symbol") or "").strip().upper()
    joined = re.sub(r"[.\-/]", "", s)
    return joined if joined in aliases else s       # BRK.B -> BRKB (matches Fidelity exports)

def _ts(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace(" ", "T").replace("Z", "+00:00"))
    except ValueError:
        return None

def _readings(units, price, cost_basis, bond=False):
    """(cost if cost_basis is the position total, cost if it's per share / per $100 face, today's value)."""
    if cost_basis is None or not units or cost_basis <= 0:
        return None
    scale = units / 100 if bond else units
    return cost_basis, cost_basis * scale, (scale * price if price else None)

def _vote(r):
    """'total' / 'unit' when one reading is plausible (within 4x of today's value) and the other isn't."""
    if not r or not r[2] or r[2] <= 0:
        return None
    ok = lambda c: 0.25 < c / r[2] < 4
    t, u = ok(r[0]), ok(r[1])
    return "total" if t and not u else "unit" if u and not t else None


def build_rows(account_name, broker, positions, balances, mode=None, net_value=None):
    """SnapTrade positions -> rows for the sync CSV, plus notes about anything odd.
    Whether cost_basis means per-share or total is decided once per account by majority vote
    (one brokerage reports it the same way for every holding), falling back to `mode`."""
    rows, notes = [], []
    cash_pos = 0.0
    items = []
    for p in positions:
        inst = p.get("instrument") or p.get("symbol") or {}
        if not isinstance(inst, dict):
            inst = {"symbol": str(inst)}
        kind = (inst.get("kind") or "").lower()
        units, price = _f(p.get("units")), _f(p.get("price"))
        if units is None or units == 0:
            continue
        sym = _sym(inst, build_rows.aliases)
        desc = inst.get("description") or sym
        if p.get("cash_equivalent") or sym in CASH_SYMS:
            v = units * (price or 1.0)
            cash_pos += v
            rows.append([account_name, broker, "CASH", f"{sym} {desc}".strip(), "cash", f"{v:.2f}", "1", f"{v:.2f}", f"{v:.2f}", "1"])
            continue
        if not sym:
            notes.append(f"skipped a position with no symbol in {account_name}")
            continue
        value = units * (price or 0)
        items.append((sym, desc, kind, units, price, value, _readings(units, price, _f(p.get("cost_basis")))))
    # Bonds: Fidelity sends units of $100 face with a per-$100 price, so units x price is the value. A brokerage that
    # sends full face value instead would be 100x too big - pick whichever reading matches the account's own total.
    bonds = [i for i, it in enumerate(items) if it[2] == "bond" and it[4] and it[4] < 200]
    if bonds and net_value:
        base = sum(it[5] for it in items) + cash_pos
        alt = base - sum(items[i][5] for i in bonds) * 0.99
        if abs(alt - net_value) < abs(base - net_value):
            for i in bonds:
                it = items[i]
                r = it[6] and (it[6][0], it[6][1] / 100, it[6][2] / 100 if it[6][2] else None)
                items[i] = (*it[:5], it[5] / 100, r)
    votes = [v for v in (_vote(it[6]) for it in items) if v]
    if votes:
        mode = max(("total", "unit"), key=votes.count)
    mode = mode or "total"
    for sym, desc, kind, units, price, value, r in items:
        cost = None if not r else (r[0] if mode == "total" else r[1])
        if r and r[2]:      # safety net: never keep a reading 50x off when the other one is plausible
            other = r[1] if mode == "total" else r[0]
            if not (0.02 < cost / r[2] < 50) and 0.25 < other / r[2] < 4:
                cost = other
        rows.append([account_name, broker, sym, desc, kind, f"{units:g}", "" if price is None else f"{price:g}",
                     f"{value:.2f}", "" if cost is None else f"{cost:.2f}", "0"])
    def usd(b):
        cur = b.get("currency")
        code = cur.get("code") if isinstance(cur, dict) else cur
        return code in (None, "", "USD")
    cash = sum(_f(b.get("cash")) or 0 for b in (balances or []) if isinstance(b, dict) and usd(b))
    if not cash_pos:                               # brokerages that report cash only as a balance
        if cash > 0.005:
            rows.append([account_name, broker, "CASH", "Cash", "cash", f"{cash:.2f}", "1", f"{cash:.2f}", f"{cash:.2f}", "1"])
    else:
        # The balance can hold more cash than the cash positions show - typically proceeds of a sale that hasn't
        # settled yet. Count the difference, minus any money-market fund that the balance may already include.
        mm = sum(it[5] for it in items if re.search(r"MONEY MARKET|MMKT|GOVT? CASH|TREASURY ONLY", it[1] or "", re.I))
        extra = cash - cash_pos - mm
        if extra > 1:
            if net_value and abs(sum(it[5] for it in items) + cash_pos + extra - net_value) > abs(sum(it[5] for it in items) + cash_pos - net_value):
                notes.append(f"{account_name}: SnapTrade's cash balance is ${cash:,.0f} but cash holdings add up to ${cash_pos:,.0f} – left as is")
            else:
                rows.append([account_name, broker, "CASH", "Cash (settling / not yet in core)", "cash", f"{extra:.2f}", "1", f"{extra:.2f}", f"{extra:.2f}", "1"])
    return rows, notes, ({mode} if items else set()), (mode if votes else None)
build_rows.aliases = set()


def stale_cash_fix(rows, nv):
    """SnapTrade's holdings feed can be ahead of its balances feed: right after a buy, the new shares show up while the
    cash that paid for them is still listed - counting the money twice. When holdings + cash overshoot SnapTrade's own
    account value and the stocks/funds alone already account for it, trim the cash to what the account value leaves.
    (A deposit doesn't trip this: cash and account value come from the same feed and move together.)"""
    if not nv:
        return rows, None
    cash = sum(float(r[7]) for r in rows if r[9] == "1")
    other = sum(float(r[7]) for r in rows if r[9] != "1")
    total = cash + other
    if cash < 1000 or total - nv <= max(500, 0.02 * nv) or other > nv * 1.02:
        return rows, None
    keep = max(0.0, nv - other)
    cut = cash - keep
    if cut < 500:
        return rows, None
    out = [list(r) for r in rows]
    for r in sorted((r for r in out if r[9] == "1"), key=lambda r: -float(r[7])):
        take = min(cut, float(r[7]))
        v = float(r[7]) - take
        r[5] = r[7] = r[8] = f"{v:.2f}"
        cut -= take
        if cut <= 0:
            break
    return out, (f"{{name}}: SnapTrade still lists ${cash:,.0f} of cash that already paid for new holdings – "
                 f"counting ${keep:,.0f} until its balances catch up")

def write_csv(folder, broker, rows, when):
    folder.mkdir(parents=True, exist_ok=True)
    et = when.astimezone()          # local time: same calendar day as the dashboard's snapshots
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([MARKER])
    w.writerow(HEADER)
    w.writerows(rows)
    w.writerow([])
    h12 = et.hour % 12 or 12
    w.writerow([f"Date downloaded {et:%b}-{et.day:02d}-{et.year} at {h12}:{et:%M} {'a' if et.hour < 12 else 'p'}.m (SnapTrade)"])
    name = f"SnapTrade_{re.sub(r'[^A-Za-z]', '', broker)}_{et:%Y-%m-%d}.csv"      # one per day, updated each sync
    p = folder / name
    tmp = p.with_suffix(".tmp")
    tmp.write_text(buf.getvalue())
    os.utime(tmp, (when.timestamp(), when.timestamp()))
    tmp.replace(p)
    # keep only the newest few per brokerage – older ones are already in the database
    mine = sorted(folder.glob(f"SnapTrade_{re.sub(r'[^A-Za-z]', '', broker)}_*.csv"))
    for old in mine[:-KEEP_FILES]:
        try:
            old.unlink()
        except OSError:
            pass
    return p


ACT_EVERY = 6 * 3600         # trade history changes once a day at most
ACT_BACK_DAYS = 10            # re-read a little overlap each time (late-posting trades, corrections)

def norm_activity(x, account):
    sym = x.get("symbol")
    if isinstance(sym, dict):
        sym = sym.get("raw_symbol") or sym.get("symbol") or ""
    sym = (sym or "").strip().upper()
    joined = re.sub(r"[.\-/]", "", sym)
    if joined in build_rows.aliases:
        sym = joined
    return dict(id=str(x.get("id") or ""), account=account, date=(x.get("trade_date") or x.get("settlement_date") or "")[:10],
                type=(x.get("type") or "").upper(), symbol=sym, units=_f(x.get("units")) or 0.0, price=_f(x.get("price")),
                amount=_f(x.get("amount")) or 0.0, fee=_f(x.get("fee")) or 0.0, description=(x.get("description") or "")[:200])


# ----------------------------------------------------------------- sync
class Sync:
    def __init__(self, root, folder, aliases=()):
        self.root, self.folder = Path(root), Path(folder)
        self.conf_file, self.state_file = self.root / "snaptrade.json", self.root / "snaptrade_state.json"
        build_rows.aliases = set(aliases)

    # keys
    def configured(self):
        return bool(self.keys())

    def keys(self):
        try:
            c = json.loads(self.conf_file.read_text())
            return c if c.get("client_id") and c.get("consumer_key") else None
        except Exception:
            return None

    def save_keys(self, client_id, consumer_key):
        tmp = self.conf_file.with_suffix(".tmp")
        tmp.write_text(json.dumps({"client_id": client_id.strip(), "consumer_key": consumer_key.strip()}))
        os.chmod(tmp, 0o600)
        tmp.replace(self.conf_file)

    def _activities(self, c, a, name, st, acts, now):
        """Fetch new transactions for one account (incremental; at most every ACT_EVERY seconds)."""
        from datetime import date, timedelta
        now = now or datetime.now(timezone.utc)
        seen = st.setdefault("acts", {}).get(a["id"], {})
        if seen.get("at") and (now - datetime.fromisoformat(seen["at"])).total_seconds() < ACT_EVERY:
            return
        t = (a.get("sync_status") or {}).get("transactions") or {}
        first = t.get("first_transaction_date") or (date.today() - timedelta(days=730)).isoformat()
        start = seen.get("last")
        start = (date.fromisoformat(start) - timedelta(days=ACT_BACK_DAYS)).isoformat() if start else first
        try:
            items = [norm_activity(x, name) for x in c.activities(a["id"], start, date.today().isoformat())]
        except SnapTradeError as e:
            if "HTTP 4" in str(e) and "401" not in str(e):
                return          # an account without transaction history shouldn't fail the whole sync
            raise
        acts[name] = acts.get(name, []) + items
        last = max([seen.get("last") or ""] + [i["date"] for i in items if i["date"]])
        st["acts"][a["id"]] = {"at": now.isoformat(), "last": last or None, "first": first, "name": name}

    def remove(self):
        for f in (self.conf_file, self.state_file):
            if f.exists():
                f.unlink()

    def state(self):
        try:
            return json.loads(self.state_file.read_text())
        except Exception:
            return {}

    def _save_state(self, s):
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(s, indent=1))
        tmp.replace(self.state_file)

    def client(self):
        k = self.keys()
        if not k:
            raise SnapTradeError("SnapTrade isn't set up. On the server run: python app.py --snaptrade-setup")
        return Client(k["client_id"], k["consumer_key"])

    def run(self, known_accounts, client=None, now=None, activities=True):
        """known_accounts: names already used by the dashboard (e.g. 'Fidelity Individual - TOD …1234'),
        matched on the last 4 digits so history continues under the same name."""
        st = self.state()
        fetched = now or datetime.now(timezone.utc)
        st["last_run"] = fetched.isoformat(timespec="seconds")
        try:
            c = client or self.client()
            conns = {x.get("id"): x for x in c.connections()}
            accts = c.accounts()
            by4 = {}
            for n in known_accounts:
                m = re.search(r"…(\d{4})$", n)
                if m:
                    by4.setdefault(m.group(1), n)
            per_broker, out_accts, notes, cost_kinds, broker_mode = {}, [], [], set(), {}
            acts = {}
            skipped = []
            snap4 = {acct_last4(a) for a in accts}
            for a in accts:
                kind = a.get("kind", "investment")
                if a.get("status") in ("closed", "archived"):
                    continue
                conn = conns.get(a.get("connection_id")) or {}
                broker = _broker_label((conn.get("brokerage") or {}).get("name") if isinstance(conn.get("brokerage"), dict) else conn.get("name"))
                l4 = acct_last4(a)
                label = strip_broker(clean_label(a.get('display_name') or a.get('raw_type') or 'Account'), broker)
                if kind not in ("investment", "deposit"):
                    skipped.append(f"{broker} {label} …{l4} ({kind.replace('_', ' ')})")
                    continue
                taken = {x["name"] for x in out_accts}
                free = [k for k in known_accounts if k not in taken and last4(k[-5:]) not in snap4]   # not claimed by number
                name = by4.get(l4) or match_by_name(label, broker, free) or f"{broker} {label} …{l4 or '????'}"
                if kind == "deposit":         # checking / savings: one cash line with the balance
                    amt = _f((a.get("net_value") or {}).get("amount"))
                    if amt is None:
                        amt = sum(_f(b.get("cash")) or 0 for b in c.balances(a["id"]) if isinstance(b, dict))
                    rows = [[name, broker, "CASH", label or "Bank balance", "deposit", f"{amt:.2f}", "1", f"{amt:.2f}", f"{amt:.2f}", "1"]] if amt else []
                    # Personal keys are on SnapTrade's real-time plan: what we just fetched is current, so date it now.
                    # (sync_status is SnapTrade's once-a-day cache stamp - kept only for reference.)
                    daily, synced = _ts((a.get("sync_status") or {}).get("balances")), fetched
                    g = per_broker.setdefault(broker, {"rows": [], "when": synced})
                    g["rows"] += rows
                    g["when"] = min(g["when"], synced)
                    out_accts.append(dict(name=name, matched=name in known_accounts, last4=l4, positions=len(rows), value=round(amt or 0, 2),
                                          synced=synced.isoformat(timespec="minutes"), broker=broker, kind="bank",
                                          daily=daily.isoformat(timespec="minutes") if daily else None))
                    continue
                if activities:
                    self._activities(c, a, name, st, acts, now)
                pos = c.positions(a["id"])
                bal = c.balances(a["id"])
                rows, n, kinds, voted = build_rows(name, broker, pos, bal, mode=broker_mode.get(broker),
                                                   net_value=_f((a.get("net_value") or {}).get("amount")))
                if voted:
                    broker_mode.setdefault(broker, voted)
                notes += n
                rows, fixed = stale_cash_fix(rows, _f((a.get("net_value") or {}).get("amount")))
                if fixed:
                    notes.append(fixed.replace("{name}", name))
                cost_kinds |= kinds
                daily, synced = _ts((a.get("sync_status") or {}).get("positions")), fetched
                g = per_broker.setdefault(broker, {"rows": [], "when": synced})
                g["rows"] += rows
                g["when"] = min(g["when"], synced)
                total = sum(float(r[7]) for r in rows)
                nv = _f((a.get("net_value") or {}).get("amount"))
                if nv and abs(total - nv) > max(500, 0.02 * nv):
                    notes.append(f"{name}: synced holdings add up to ${total:,.0f} but SnapTrade reports ${nv:,.0f}")
                out_accts.append(dict(name=name, matched=name in known_accounts, last4=l4, positions=len(rows), value=round(total, 2), reported=nv,
                                      synced=synced.isoformat(timespec="minutes"), broker=broker,
                                      daily=daily.isoformat(timespec="minutes") if daily else None))
            written = []
            for broker, g in per_broker.items():
                fp = hashlib.sha1(json.dumps(g["rows"], sort_keys=True).encode()).hexdigest()
                prev = (st.get("written") or {}).get(broker, {})
                p = write_csv(self.folder, broker, g["rows"], g["when"])
                st.setdefault("written", {})[broker] = {"hash": fp, "when": g["when"].isoformat(), "file": p.name}
                written.append(p.name)
            if skipped:
                notes.append("Not included (loans / credit / other): " + ", ".join(skipped))
            st.update(ok=True, error=None, last_ok=st["last_run"], accounts=out_accts, notes=notes[:20],
                      cost_basis=sorted({"per share" if k == "unit" else k for k in cost_kinds}),
                      connections=[dict(id=k, name=_broker_label((v.get("brokerage") or {}).get("name") if isinstance(v.get("brokerage"), dict) else v.get("name")),
                                        label=v.get("name"), disabled=bool(v.get("disabled"))) for k, v in conns.items()])
            self._save_state(st)
            return dict(ok=True, written=written, accounts=out_accts, notes=notes, activities=acts)
        except SnapTradeError as e:
            st.update(ok=False, error=str(e))
            self._save_state(st)
            return dict(ok=False, error=str(e))
