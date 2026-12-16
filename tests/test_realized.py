"""Regression tests for the realized-gains pipeline (made-up accounts and numbers only).

Each test is a bug the dashboard actually had:
- an older short-term file next to a newer all-terms file counted sales twice
- all-terms files labelled every sale long-term and read the wrong gain column
- an old Fidelity Tax Summary pinned totals to its date, hiding later sales
- SnapTrade listed cash that had already paid for new shares (double counting)
Run: .venv/bin/python -m unittest discover -s tests -q
"""
import os, sys, tempfile, unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import realized as R          # noqa: E402
import snaptrade as S         # noqa: E402

ACCT = "X12345678"            # made-up account number
FOOT = ["", "Date downloaded {} at 9:00 a.m. ET"]


def _write(folder, name, lines, stamp=None, mtime=None):
    p = Path(folder) / name
    body = list(lines) + ([FOOT[0], FOOT[1].format(stamp)] if stamp else [])
    p.write_text("\n".join(body) + "\n")
    if mtime:
        os.utime(p, (mtime, mtime))
    return p


def short_file(folder, rows, stamp, suffix=""):
    head = "Symbol(CUSIP),Security Description,Quantity,Date Acquired,Date Sold,Proceeds,Cost Basis,Short Term Gain/Loss"
    lines = [head] + [f"{s}(000000000),{s} FUND,{q},{a},{d},${p},${c},{'+' if p >= c else '-'}${abs(p - c):.2f}" for s, q, a, d, p, c in rows]
    return _write(folder, f"Realized_Gain_Loss_Account_{ACCT}_shortTerm{suffix}.csv", lines, stamp)


def all_file(folder, rows, stamp, suffix=""):
    """rows: (symbol, qty, acquired, sold, proceeds, cost, term)"""
    head = "Symbol(CUSIP),Security Description,Quantity,Date Acquired,Date Sold,Proceeds,Cost Basis,Short Term Gain/Loss,Long Term Gain/Loss"
    out = [head]
    for s, q, a, d, p, c, t in rows:
        g = f"{'+' if p >= c else '-'}${abs(p - c):.2f}"
        st, lt = (g, " --") if t == "Short" else (" --", g)
        out.append(f"{s}(000000000),{s} FUND,{q},{a},{d},${p},${c},{st},{lt}")
    return _write(folder, f"Realized_Gain_Loss_Account_{ACCT}_allTerm{suffix}.csv", out, stamp)


def summary_file(folder, st, lt, stamp):
    lines = ["Description,Amount", f"Net Short-term,${st}", f"Net Long-term,${lt}", f"Total Realized Gain/Loss,${st + lt}"]
    return _write(folder, f"Tax_Summary_2026_Account_{ACCT}.csv", lines, stamp)


def totals(folder, year=2026):
    lots, files, errors, dupes, summaries = R.load(folder, year)
    lots = lots + R.reconcile(lots, summaries)
    st = round(sum(l["gain"] for l in lots if l["term"] == "Short"), 2)
    lt = round(sum(l["gain"] for l in lots if l["term"] == "Long"), 2)
    return st, lt, lots, files


class RealizedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_all_terms_file_reads_each_rows_term(self):
        all_file(self.d, [("AAA", 10, "01/05/2026", "06/01/2026", 900.0, 1000.0, "Short"),
                          ("BBB", 5, "01/05/2024", "06/01/2026", 700.0, 500.0, "Long")], "Dec-10-2026")
        st, lt, lots, _ = totals(self.d)
        self.assertEqual((st, lt), (-100.0, 200.0))
        self.assertEqual({l["symbol"]: l["term"] for l in lots}, {"AAA": "Short", "BBB": "Long"})

    def test_old_short_file_next_to_newer_all_terms_is_not_double_counted(self):
        short_file(self.d, [("AAA", 10, "01/05/2026", "06/01/2026", 900.0, 1000.0)], "Nov-26-2026")
        all_file(self.d, [("AAA", 10, "01/05/2026", "06/01/2026", 900.0, 1000.0, "Short"),
                          ("CCC", 2, "02/05/2026", "12/01/2026", 250.0, 200.0, "Short")], "Dec-10-2026")
        st, lt, _, _ = totals(self.d)
        self.assertEqual(st, -50.0)

    def test_newest_copy_of_the_same_export_wins(self):
        all_file(self.d, [("AAA", 10, "01/05/2026", "06/01/2026", 900.0, 1000.0, "Short")], "Dec-01-2026")
        all_file(self.d, [("AAA", 10, "01/05/2026", "06/01/2026", 900.0, 1000.0, "Short"),
                          ("DDD", 1, "03/01/2026", "12/09/2026", 50.0, 80.0, "Short")], "Dec-10-2026", suffix="-2")
        st, _, _, files = totals(self.d)
        self.assertEqual(st, -130.0)
        self.assertEqual([f["file"] for f in files if f["used"]], [f"Realized_Gain_Loss_Account_{ACCT}_allTerm-2.csv"])

    def test_old_tax_summary_does_not_override_newer_sales(self):
        summary_file(self.d, -100.0, 0.0, "Nov-28-2026")
        all_file(self.d, [("AAA", 10, "01/05/2026", "06/01/2026", 900.0, 1000.0, "Short"),
                          ("EEE", 10, "02/05/2026", "12/15/2026", 500.0, 2500.0, "Short")], "Dec-16-2026")
        st, _, lots, _ = totals(self.d)
        self.assertEqual(st, -2100.0)
        self.assertFalse(any(l["symbol"].startswith("(other") for l in lots))

    def test_tax_summary_still_fills_a_term_with_no_detail(self):
        short_file(self.d, [("AAA", 10, "01/05/2026", "06/01/2026", 900.0, 1000.0)], "Nov-20-2026")
        summary_file(self.d, -100.0, 750.0, "Nov-28-2026")
        st, lt, _, _ = totals(self.d)
        self.assertEqual((st, lt), (-100.0, 750.0))

    def test_superseded_lists_only_replaced_files(self):
        short_file(self.d, [("AAA", 10, "01/05/2026", "06/01/2026", 900.0, 1000.0)], "Nov-26-2026")
        summary_file(self.d, -100.0, 0.0, "Nov-28-2026")
        all_file(self.d, [("AAA", 10, "01/05/2026", "06/01/2026", 900.0, 1000.0, "Short"),
                          ("EEE", 10, "02/05/2026", "12/15/2026", 500.0, 2500.0, "Short")], "Dec-16-2026")
        before = totals(self.d)[:2]
        gone = R.superseded(self.d, 2026)
        self.assertEqual(sorted(gone), sorted([f"Realized_Gain_Loss_Account_{ACCT}_shortTerm.csv", f"Tax_Summary_2026_Account_{ACCT}.csv"]))
        for n in gone:
            os.remove(Path(self.d) / n)
        self.assertEqual(totals(self.d)[:2], before)        # moving them aside never changes a total


class SnapTradeCashTests(unittest.TestCase):
    def row(self, sym, value, cash):
        return ["Acct …0001", "Broker", sym, sym, "cash" if cash else "etf", f"{value:.2f}", "1", f"{value:.2f}", "", "1" if cash else "0"]

    def test_cash_that_already_bought_shares_is_trimmed(self):
        rows = [self.row("VTI", 500000.0, False), self.row("NEW", 60000.0, False), self.row("CASH", 61000.0, True)]
        out, note = S.stale_cash_fix(rows, 561500.0)                 # broker total: shares + ~1.5K cash
        self.assertIsNotNone(note)
        self.assertAlmostEqual(sum(float(r[7]) for r in out), 561500.0, places=2)

    def test_a_deposit_is_left_alone(self):
        rows = [self.row("VTI", 500000.0, False), self.row("CASH", 50000.0, True)]
        out, note = S.stale_cash_fix(rows, 550000.0)                 # broker total already includes the new cash
        self.assertIsNone(note)
        self.assertEqual(out, rows)


if __name__ == "__main__":
    unittest.main()
