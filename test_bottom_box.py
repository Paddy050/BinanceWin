"""bottom_box.py 底部箱體分形影子記錄測試（2027-01-02）。"""
import math
import sqlite3
import unittest

from bottom_box import (BOTTOM_BOX_COLUMNS, bottom_box_from_bars)

DAY_MS = 24 * 3600 * 1000


def make_bars(closes, highs=None, lows=None, start_ms=0):
    bars = []
    for i, close in enumerate(closes):
        high = highs[i] if highs else close * 1.01
        low = lows[i] if lows else close * 0.99
        bars.append({
            "close_ms": start_ms + (i + 1) * DAY_MS,
            "open": close, "high": high, "low": low, "close": close,
        })
    return bars


def bottom_box_closes(box_days=60, box_level=10.0):
    """前高 40 跌到 10 附近橫盤 box_days 天的收盤序列。"""
    closes = [40.0 - i * 1.0 for i in range(30)]  # 40 -> 11
    closes += [box_level + (0.3 if i % 2 else -0.3)
               for i in range(box_days)]
    return closes


class BottomBoxTest(unittest.TestCase):
    def test_in_box_detected(self):
        bars = make_bars(bottom_box_closes() + [10.0])
        result = bottom_box_from_bars(bars)
        self.assertEqual(result["bottom_box_source"], "daily_box_v1")
        self.assertEqual(result["box_state"], "in_box")
        self.assertGreaterEqual(result["box_days"], 60)
        self.assertGreater(result["box_top_pct"], 0)
        self.assertLess(result["box_bottom_pct"], 0)
        self.assertGreater(result["box_width_pct"], 0)
        self.assertGreaterEqual(result["box_position_pct"], 0)
        self.assertLessEqual(result["box_position_pct"], 100)

    def test_breakout_above_trigger(self):
        bars = make_bars(bottom_box_closes() + [12.0])
        result = bottom_box_from_bars(bars)
        self.assertEqual(result["box_state"], "breakout")
        self.assertLess(result["breakout_trigger_pct"], 0)
        self.assertGreater(result["box_position_pct"], 100)

    def test_below_box(self):
        bars = make_bars(bottom_box_closes() + [8.0])
        result = bottom_box_from_bars(bars)
        self.assertEqual(result["box_state"], "below_box")
        self.assertGreater(result["box_bottom_pct"], 0)
        self.assertLess(result["box_position_pct"], 0)

    def test_trigger_is_nearer_of_top_and_trendline(self):
        bars = make_bars(bottom_box_closes() + [10.0])
        result = bottom_box_from_bars(bars)
        if result["desc_trendline_pct"] is not None:
            self.assertAlmostEqual(
                result["breakout_trigger_pct"],
                min(result["box_top_pct"],
                    result["desc_trendline_pct"]))
        else:
            self.assertAlmostEqual(result["breakout_trigger_pct"],
                                   result["box_top_pct"])

    def test_descending_trendline_present(self):
        # 兩個遞減的波段高點：30 在 idx 10、20 在 idx 40，
        # 之後底部橫盤；趨勢線外推應在現價上方不遠處。
        closes = [10.0] * 100
        highs = [10.1] * 100
        lows = [9.9] * 100
        highs[10] = 30.0
        highs[40] = 20.0
        closes[10] = 25.0
        closes[40] = 18.0
        bars = make_bars(closes, highs=highs, lows=lows)
        result = bottom_box_from_bars(bars)
        self.assertIsNotNone(result["desc_trendline_pct"])
        # 線由 (10,30) 到 (40,20)，斜率 -1/3，外推到 idx99：
        # 30 - 89/3 = 0.333，低於現價 10 -> 帶號為負。
        self.assertLess(result["desc_trendline_pct"], 0)

    def test_no_box_when_at_highs(self):
        # 高位橫盤：箱體中軸距前高不到 -25%，不是底部箱體。
        closes = [38.0 + (0.3 if i % 2 else -0.3) for i in range(90)]
        bars = make_bars(closes + [38.0])
        result = bottom_box_from_bars(bars)
        self.assertEqual(result["box_state"], "no_box")
        self.assertEqual(result["box_days"], 20)
        # 量測照記，不宣稱箱體成立。
        self.assertIsNotNone(result["box_top_pct"])

    def test_no_box_when_trending(self):
        closes = [40.0 * (0.98 ** i) for i in range(90)]
        bars = make_bars(closes)
        result = bottom_box_from_bars(bars)
        self.assertEqual(result["box_state"], "no_box")

    def test_insufficient_bars_unavailable(self):
        bars = make_bars([10.0] * 59)
        result = bottom_box_from_bars(bars)
        self.assertEqual(result["bottom_box_source"], "unavailable")
        self.assertIsNone(result["box_state"])
        self.assertIsNone(result["box_top_pct"])

    def test_exactly_min_bars(self):
        bars = make_bars(bottom_box_closes(box_days=29) + [10.0])
        self.assertEqual(len(bars), 60)
        result = bottom_box_from_bars(bars)
        self.assertEqual(result["bottom_box_source"], "daily_box_v1")

    def test_as_of_excludes_future_bars(self):
        closes = bottom_box_closes() + [10.0, 50.0]
        bars = make_bars(closes)
        as_of = bars[-2]["close_ms"]
        result = bottom_box_from_bars(bars, as_of_ms=as_of)
        self.assertEqual(result["box_state"], "in_box")

    def test_current_price_basis(self):
        bars = make_bars(bottom_box_closes() + [10.0])
        result = bottom_box_from_bars(bars, current_price=12.0)
        self.assertEqual(result["box_state"], "breakout")

    def test_garbage_input_unavailable(self):
        for bad in (None, [], [{"close_ms": 1}], "x",
                    make_bars([float("nan")] * 70),
                    make_bars([-1.0] * 70)):
            result = bottom_box_from_bars(bad)
            self.assertEqual(result["bottom_box_source"],
                             "unavailable")

    def test_columns_definition(self):
        names = [name for name, _ in BOTTOM_BOX_COLUMNS]
        self.assertEqual(names, [
            "bottom_box_source", "box_state", "box_top_pct",
            "box_bottom_pct", "box_width_pct", "box_position_pct",
            "box_days", "desc_trendline_pct",
            "breakout_trigger_pct"])


class BottomBoxStorageTest(unittest.TestCase):
    def test_signal_features_round_trip_and_migration(self):
        import signal_log
        conn = sqlite3.connect(":memory:")
        # 舊 DB：先建沒有新欄位的表，init 應冪等補欄。
        conn.execute(
            "CREATE TABLE signal_features (venue TEXT, symbol TEXT, "
            "t INTEGER, mode TEXT, grade TEXT, "
            "PRIMARY KEY (venue, symbol, t, mode, grade))")
        signal_log.init_signal_log(conn)
        signal_log.init_signal_log(conn)
        cols = {r[1] for r in conn.execute(
            "PRAGMA table_info(signal_features)")}
        for name, _ in BOTTOM_BOX_COLUMNS:
            self.assertIn(name, cols)

    def test_actionable_plans_migration_idempotent(self):
        import actionable_plan
        conn = sqlite3.connect(":memory:")
        actionable_plan.init_actionable_plan(conn)
        actionable_plan.init_actionable_plan(conn)
        cols = {r[1] for r in conn.execute(
            "PRAGMA table_info(actionable_plans)")}
        for name, _ in BOTTOM_BOX_COLUMNS:
            self.assertIn(name, cols)


if __name__ == "__main__":
    unittest.main()
