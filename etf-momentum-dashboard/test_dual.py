from datetime import datetime
import math
import unittest
from unittest.mock import patch

import dashboard
import shadow


class DualHistory(unittest.TestCase):
    def test_dividend_report_year_and_month_boundaries(self):
        history = [{"date": day, "000300": value} for day, value in
                   [("2024-12-30", 2), ("2024-12-31", 2.2), ("2025-01-02", 2.42),
                    ("2025-01-03", 2.31), ("2025-02-03", 2.64)]]
        series = [(day, 1, nav, "", "sh510880") for day, nav in
                  [("2024-12-31", 1.2), ("2025-01-02", .9),
                   ("2025-01-03", 1.08), ("2025-02-03", 1.32)]]
        report = dashboard.dividend_report(series, history)
        year = report["years"][1]
        self.assertAlmostEqual(year["ret"], .1)
        self.assertAlmostEqual(year["mdd"], -.25)
        self.assertEqual((year["draw_peak"], year["trough"]), ("2024-12-31", "2025-01-02"))
        self.assertAlmostEqual(year["months"]["01"]["ret"], -.1)
        self.assertAlmostEqual(year["months"]["02"]["ret"], 1.32 / 1.08 - 1)
        self.assertAlmostEqual(year["benchmark"], .2)
        self.assertAlmostEqual(report["daily"][0][2], 1.1)
        self.assertAlmostEqual(report["summary"]["mdd"], -.25)

    def test_dividend_report_matches_seed_and_partial_year(self):
        rows = dashboard.load_dual_history()
        report = dashboard.dividend_report(rows, dashboard.load_history())
        self.assertEqual(report["base_date"], "2013-09-06")
        self.assertEqual(set(report["years"][0]["months"]), {"09", "10", "11", "12"})
        self.assertEqual(len(report["daily"]), 3213)
        self.assertEqual(report["summary"]["nav"], rows[-1][2])
        self.assertAlmostEqual(math.prod(1 + y["ret"] for y in report["years"]), rows[-1][2])
        for year in report["years"]:
            self.assertAlmostEqual(math.prod(1 + m["ret"] for m in year["months"].values()), 1 + year["ret"])

    def test_first_day_and_common_cutoff(self):
        rows = dashboard.load_dual_history()
        self.assertEqual((rows[0][0], rows[-1][0], len(rows)), ("2013-09-09", dashboard.SEED, 3213))
        self.assertTrue(all(a[0] < b[0] for a, b in zip(rows, rows[1:])))
        self.assertTrue(all(row[3] in shadow.POOLS["original"] and row[4] in shadow.POOLS["dividend"] for row in rows))
        self.assertTrue(all(0.15 <= row[6] <= 1.05 and 0.15 <= row[8] <= 1.05 for row in rows))

    def test_roll_forward_needs_two_sources_and_preserves_seed(self):
        seed = dashboard.load_history()
        red = list(dashboard.load_shadow()["red"])
        day = "2026-12-01"
        now = datetime.fromisoformat(day + "T18:37:00+08:00")
        base_bars = {s: (seed[-1][s + "_close"], seed[-1][s + "_close"], 1) for s in dashboard.ETF}
        day_row = dashboard.append_day(seed, day, base_bars, 1, {s: ({}, {}) for s in dashboard.ETF})
        raw = {"extra": [day_row], "status": "ok"}
        data = {"red": red, "error": None}
        with patch.object(dashboard, "read_state", return_value=raw), patch.object(dashboard, "load_shadow", return_value=data):
            delayed = dashboard.dual_view(seed, now)
            trail_delayed = dashboard.momentum_view(now)
            data["red"].append([day, red[-1][1] * 1.02, red[-1][2] * 1.02, red[-1][2]])
            fresh = dashboard.dual_view(seed, now)
            trail_fresh = dashboard.momentum_view(now)
        self.assertTrue(delayed["stale"])
        self.assertEqual(delayed["as_of"], dashboard.SEED)
        self.assertFalse(fresh["stale"])
        self.assertEqual(fresh["as_of"], day)
        self.assertEqual(fresh["series"][:-1], delayed["series"])
        self.assertAlmostEqual(fresh["series"][-1][5], .02)
        self.assertTrue(trail_delayed["stale"])
        self.assertFalse(trail_fresh["stale"])
        self.assertEqual(trail_fresh["symbols"], shadow.SYMBOLS)
        self.assertEqual(trail_fresh["series"][:-1], trail_delayed["series"])
        self.assertEqual(trail_fresh["series"][-1][0], day)
        self.assertAlmostEqual(trail_fresh["series"][-1][-1], dashboard.momentum([r[2] for r in data["red"][-25:]]))

    def test_momentum_seed_has_same_dates_and_latest_scores(self):
        rows = dashboard.load_momentum_history()
        seed = dashboard.load_history()
        self.assertEqual([row[0] for row in rows], [row[0] for row in dashboard.load_dual_history()])
        self.assertTrue(all(len(row) == 6 and all(math.isfinite(v) and v >= -1 for v in row[1:]) for row in rows))
        for symbol, value in zip(dashboard.ETF, rows[-1][1:]):
            self.assertAlmostEqual(seed[-1][symbol + "_score"], value, places=10)

    def test_switch_cost_missing_open_and_deadband(self):
        a, b = "a", "b"
        previous = {a: 1.0, b: 2.0}
        close = {a: .99, b: 2.4}
        # Full switch (weight=1.0)
        value, held, aw, apw = dashboard.dual_next(1.0, a, b, previous, {a: 1.05, b: 2.2}, close, 1.0, 1.0, 1.0)
        self.assertEqual(held, b)
        self.assertAlmostEqual(value, 1.05 * (1 - dashboard.FEE) / (1 + dashboard.FEE) * 2.4 / 2.2)
        # Missing open keeps old holding
        v2, h2, *_ = dashboard.dual_next(1.0, a, b, previous, {a: 1.05, b: None}, close, 1.0, 1.0, 1.0)
        self.assertEqual((v2, h2), (.99, a))
        # Within 5% deadband on same symbol does not trade
        eq_db, h_db, _, apw_db, tr_db, _, cost_db = dashboard.step_portfolio(
            1.0, a, 0.70, 0.70, a, 0.73, previous, {a: 1.0, b: 2.0}, {a: 1.0, b: 2.0}
        )
        self.assertFalse(tr_db)
        self.assertEqual((cost_db, apw_db), (0.0, 0.70))
        # >= 5% drift on same symbol resizes
        _, _, _, apw_rs, tr_rs, _, cost_rs = dashboard.step_portfolio(
            1.0, a, 0.70, 0.70, a, 0.60, previous, {a: 1.0, b: 2.0}, {a: 1.0, b: 2.0}
        )
        self.assertTrue(tr_rs and cost_rs > 0 and apw_rs == 0.60)

    def test_rank_ensemble_prevents_short_window_hijack(self):
        # Even if 'c' has a massive +50.0 score in 20d, 'a' wins by consensus rank across 20/25/30d
        sc = {
            20: {"a": 1.0, "b": 0.5, "c": 50.0, "d": -0.1},
            25: {"a": 1.2, "b": 0.6, "c": 0.2,  "d": -0.1},
            30: {"a": 1.3, "b": 0.7, "c": 0.1,  "d": -0.1},
        }
        best, rmean, _ = dashboard.rank_ensemble(sc, ("a", "b", "c", "d"))
        self.assertEqual(best, "a")
        self.assertGreater(rmean["a"], rmean["c"])


if __name__ == "__main__":
    unittest.main()
