#!/usr/bin/env python3
"""Nightly backup of portfolio.db (consistent SQLite copy); keeps the newest 30 in ~/portfolio-backups."""
import datetime, glob, os, sqlite3
from pathlib import Path
root = Path(__file__).resolve().parent
dest = Path(os.environ.get("PORTFOLIO_BACKUPS", Path.home() / "portfolio-backups"))
dest.mkdir(parents=True, exist_ok=True)
src = sqlite3.connect(root / "portfolio.db")
out = sqlite3.connect(dest / f"portfolio-{datetime.date.today()}.db")
src.backup(out)
out.close()
for old in sorted(glob.glob(str(dest / "portfolio-*.db")))[:-30]:
    os.remove(old)
print("backup ok:", dest)
