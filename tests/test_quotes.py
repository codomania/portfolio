"""Index quotes: a stale Yahoo index quote must not show yesterday's move as today's (made-up numbers)."""
import sys, unittest
from datetime import datetime
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app  # noqa: E402

T = lambda s: int(datetime.fromisoformat(s).timestamp())


class IndexQuoteTests(unittest.TestCase):
    def test_stale_index_is_carried_forward_by_its_etf(self):
        q = {"^GSPC": dict(ok=True, price=6900.0, prev_close=7000.0, mtime=T("2026-12-15 15:00")),
             "SPY": dict(ok=True, price=101.0, prev_close=100.0, mtime=T("2026-12-16 15:00"))}
        f = app.fix_index_quotes(q)["^GSPC"]
        self.assertAlmostEqual(f["prev_close"], 6900.0)
        self.assertAlmostEqual(f["price"], 6969.0)            # +1% like SPY, not yesterday's -1.4%

    def test_fresh_index_is_left_alone(self):
        q = {"^GSPC": dict(ok=True, price=6969.0, prev_close=6900.0, mtime=T("2026-12-16 16:00")),
             "SPY": dict(ok=True, price=101.0, prev_close=100.0, mtime=T("2026-12-16 15:00"))}
        self.assertEqual(app.fix_index_quotes(q)["^GSPC"], q["^GSPC"])


if __name__ == "__main__":
    unittest.main()
