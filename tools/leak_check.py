#!/usr/bin/env python3
"""Stop personal data from being committed or pushed: your account numbers, account-name words (a child's name on
a 529, an employer's stock plan), your git identity and this computer's name. Standard library only.

    python3 tools/leak_check.py --staged             # pre-commit hook: the staged version of changed files
    python3 tools/leak_check.py --all                # every tracked file at HEAD
    python3 tools/leak_check.py --print-terms        # what it looks for (built from portfolio.db etc.)
    python3 tools/leak_check.py --all --terms FILE   # use a saved term list (a computer without your data)

Install as a hook:  printf '#!/bin/sh\\nexec python3 tools/leak_check.py --staged\\n' > .git/hooks/pre-commit
                    chmod +x .git/hooks/pre-commit
"""
import argparse
import json
import re
import socket
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMMON = set("""fidelity schwab vanguard etrade e*trade trade bank america wells fargo marcus ally chase merrill robinhood
individual joint wros tod roth ira rollover traditional brokerage account accounts checking savings regular everyday
advantage plus health hsa equity awards award designated beneficiary 401k 401(k) plan corporation corp inc llc trust cash cd cds rsu demo the and of for
way2save save adv banking local portfolio total home user users localhost localdomain github noreply dashboard portfolio-dashboard""".split())
# public company names (in code as tickers/fonts) only count when they look like an employer reference
EMPLOYER_CONTEXT = r"\s*(?:corp\w*\s*)?(?:rsu|401|espp|stock plan|plan\b)"
BINARY = (".png", ".jpg", ".ico", ".db", ".xlsx")


def git(*a):
    r = subprocess.run(["git", *a], cwd=ROOT, capture_output=True)
    return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else ""


def derive_terms():
    names = set()
    db = ROOT / "portfolio.db"
    if db.exists():
        try:
            with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as c:
                for t in ("account_daily", "snapshots"):
                    names |= {r[0] for r in c.execute(f"SELECT DISTINCT account FROM {t}")}
        except Exception as e:
            print("leak_check: couldn't read portfolio.db:", e, file=sys.stderr)
    for f, key in (("manual_holdings.json", "account"),):
        try:
            names |= {h.get(key, "") for h in json.loads((ROOT / f).read_text())}
        except Exception:
            pass
    terms = set()
    for n in names:
        terms |= set(re.findall(r"\d{4,}", n))                      # account-number fragments
        terms |= {w for w in re.findall(r"[A-Za-z][A-Za-z']{3,}", n) if w.lower() not in COMMON}
    for v in (git("config", "user.name"), git("config", "user.email"), socket.gethostname(), socket.getfqdn()):
        terms |= {x for x in re.split(r"[\s@.]+", v.strip()) if len(x) >= 4}
    return {t for t in terms if t.lower() not in COMMON and not t.startswith("Demo")}


def pattern(t):
    if t.isdigit():
        return rf"(?<!\d){re.escape(t)}(?!\d)"
    p = rf"\b{re.escape(t)}\b"
    return p + EMPLOYER_CONTEXT if t.isupper() and len(t) > 3 else p


def files_to_check(mode):
    if mode == "staged":
        names = [n for n in git("diff", "--cached", "--name-only", "--diff-filter=ACMR").splitlines() if n]
        return [(n, git("show", f":{n}")) for n in names if not n.endswith(BINARY)]
    names = [n for n in git("ls-files").splitlines() if n]
    return [(n, git("show", f"HEAD:{n}")) for n in names if not n.endswith(BINARY)]


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--staged", action="store_true")
    g.add_argument("--all", action="store_true")
    g.add_argument("--print-terms", action="store_true")
    ap.add_argument("--terms", help="file with one term per line (instead of reading portfolio.db)")
    a = ap.parse_args()
    terms = derive_terms()
    if a.terms:
        try:
            terms |= {t.strip() for t in Path(a.terms).read_text().splitlines() if t.strip()}
        except OSError as e:
            sys.exit(f"leak_check: can't read {a.terms}: {e}")
    if a.print_terms:
        print("\n".join(sorted(terms)))
        return
    email = git("config", "user.email").strip().lower()
    if email.endswith((".local", ".lan", ".internal", ".ts.net")) or not email:
        sys.exit(f"leak_check: git user.email '{email}' would publish this machine's name. Set your GitHub noreply address:\n"
                 '  git config user.email "<you>@users.noreply.github.com"')
    hits = []
    for name, text in files_to_check("staged" if a.staged else "all"):
        for t in terms:
            for m in re.finditer(pattern(t), text, re.I):
                hits.append((name, text.count("\n", 0, m.start()) + 1, t))
    if hits:
        for f, line, t in hits[:40]:
            print(f"  LEAK? {f}:{line}  '{t}'", file=sys.stderr)
        sys.exit("leak_check: blocked – remove the lines above (false alarm? add the word to COMMON in tools/leak_check.py).")
    if not a.staged:
        print(f"leak_check: clean ({len(terms)} terms)")


if __name__ == "__main__":
    main()
