"""日線結構層影子記錄測試（2026-12-31）。

只記錄不進門檻；本檔驗證日線 MACD 狀態判定、阻力/支撐
距離、資料不足 NULL、as_of 防未來函數，以及 signal_features
與 actionable_plans 落欄與舊 DB 補欄冪等。
"""
import sqlite3
import unittest

from daily_structure import daily_structure_from_bars
from signal_log import init_signal_log, log_signal

DAY_MS = 86400000


def _bars(closes, spread=0.005):
    return [{'close_ms': (i + 1) * DAY_MS, 'open': c,
             'high': c * (1 + spread), 'low': c * (1 - spread),
             'close': c} for i, c in enumerate(closes)]


def _rise_then_fall(fall_days):
    closes = [100.0]
    for _ in range(80):
        closes.append(closes[-1] * 1.005)
    for _ in range(fall_days):
        closes.append(closes[-1] * 0.98)
    return closes


class TestDailyMacdState(unittest.TestCase):
    def test_above_zero_and_trend_above(self):
        closes = [100.0]
        for _ in range(100):
            closes.append(closes[-1] * 1.005)
        r = daily_structure_from_bars(_bars(closes))
        self.assertEqual(r['daily_macd_state'], 'above_zero')
        self.assertGreater(r['daily_macd_hist_pct'], 0)
        self.assertEqual(r['daily_trend'], 'above')

    def test_below_zero_and_trend_below(self):
        r = daily_structure_from_bars(_bars(_rise_then_fall(30)))
        self.assertEqual(r['daily_macd_state'], 'below_zero')
        self.assertLess(r['daily_macd_hist_pct'], 0)
        self.assertEqual(r['daily_trend'], 'below')

    def test_crossing_down(self):
        # 穩定上漲後第一根 -2% 日線：hist 由正翻負。
        r = daily_structure_from_bars(_bars(_rise_then_fall(1)))
        self.assertEqual(r['daily_macd_state'], 'crossing_down')
        self.assertLess(r['daily_macd_hist_pct'], 0)

    def test_crossing_up(self):
        # 跌深後連漲 3 天 +1.5%：hist 由負翻正（水下翻上）。
        closes = _rise_then_fall(30)
        for _ in range(3):
            closes.append(closes[-1] * 1.015)
        r = daily_structure_from_bars(_bars(closes))
        self.assertEqual(r['daily_macd_state'], 'crossing_up')
        self.assertGreater(r['daily_macd_hist_pct'], 0)


class TestResistanceSupport(unittest.TestCase):
    def _ranged_bars(self):
        # 100 根在 100 附近震盪，做出明確波段高 110 / 低 90，
        # 現價 100：阻力約 +10%、支撐約 -10%（含 spread）。
        closes = [100.0] * 100
        bars = _bars(closes, spread=0.001)
        bars[50]['high'] = 110.0
        bars[60]['low'] = 90.0
        bars[70]['high'] = 105.0  # 較近的次高點，應被選為阻力
        return bars

    def test_nearest_swing_levels(self):
        r = daily_structure_from_bars(self._ranged_bars(),
                                      current_price=100.0)
        self.assertAlmostEqual(r['daily_resistance_pct'], 5.0,
                               places=6)
        self.assertAlmostEqual(r['daily_support_pct'], -10.0,
                               places=6)

    def test_breakout_above_all_swing_highs_is_none(self):
        r = daily_structure_from_bars(self._ranged_bars(),
                                      current_price=120.0)
        self.assertIsNone(r['daily_resistance_pct'])
        self.assertLess(r['daily_support_pct'], 0)

    def test_default_price_is_last_daily_close(self):
        r = daily_structure_from_bars(self._ranged_bars())
        self.assertAlmostEqual(r['daily_resistance_pct'], 5.0,
                               places=6)


class TestInsufficientAndGuards(unittest.TestCase):
    def test_under_60_bars_all_null(self):
        r = daily_structure_from_bars(_bars([100.0] * 59))
        self.assertTrue(all(v is None for v in r.values()))

    def test_exactly_60_bars_ok(self):
        closes = [100.0]
        for _ in range(59):
            closes.append(closes[-1] * 1.005)
        r = daily_structure_from_bars(_bars(closes))
        self.assertIsNotNone(r['daily_macd_state'])

    def test_nonfinite_is_null(self):
        closes = [100.0] * 80
        closes[-1] = float('nan')
        r = daily_structure_from_bars(_bars(closes))
        self.assertTrue(all(v is None for v in r.values()))

    def test_as_of_excludes_future_bars(self):
        # as_of 切在第 59 根收盤：只剩 59 根 → 全 NULL，
        # 證明確認切面之後的日線不會被用進來。
        bars = _bars([100.0 + i for i in range(100)])
        r = daily_structure_from_bars(bars, as_of_ms=59 * DAY_MS)
        self.assertTrue(all(v is None for v in r.values()))
        r2 = daily_structure_from_bars(bars, as_of_ms=100 * DAY_MS)
        self.assertIsNotNone(r2['daily_macd_state'])

    def test_garbage_never_raises(self):
        r = daily_structure_from_bars([{'close': 'x'}])
        self.assertTrue(all(v is None for v in r.values()))
        r = daily_structure_from_bars(None)
        self.assertTrue(all(v is None for v in r.values()))


class TestSignalLogColumns(unittest.TestCase):
    def _log(self, conn, extra):
        r = {'t': 1798677000000, 'direction': '偏多', 'mode': 'strict',
             'grade': '強訊號', 'score': 90, 'price': 100.0,
             'stop': 98.0, 'target': 104.0}
        r.update(extra)
        return log_signal(conn, 'OKX', 'BTC-USDT-SWAP', r, 1, '多頭')

    def test_columns_written(self):
        conn = sqlite3.connect(':memory:')
        init_signal_log(conn)
        self.assertTrue(self._log(conn, {
            'daily_macd_state': 'crossing_up',
            'daily_macd_hist_pct': 0.32,
            'daily_resistance_pct': 4.4,
            'daily_support_pct': -6.1,
            'daily_trend': 'below'}))
        row = conn.execute(
            'SELECT daily_macd_state, daily_macd_hist_pct,'
            ' daily_resistance_pct, daily_support_pct, daily_trend'
            ' FROM signal_features').fetchone()
        self.assertEqual(row, ('crossing_up', 0.32, 4.4, -6.1,
                               'below'))

    def test_missing_and_invalid_are_null(self):
        conn = sqlite3.connect(':memory:')
        init_signal_log(conn)
        self.assertTrue(self._log(conn, {
            'daily_macd_state': 'bogus', 'daily_trend': 'sideways'}))
        row = conn.execute(
            'SELECT daily_macd_state, daily_macd_hist_pct,'
            ' daily_resistance_pct, daily_trend'
            ' FROM signal_features').fetchone()
        self.assertEqual(row, (None, None, None, None))

    def test_old_db_migration_idempotent(self):
        conn = sqlite3.connect(':memory:')
        conn.execute(
            'CREATE TABLE signal_features (venue TEXT, symbol TEXT,'
            ' t INTEGER, mode TEXT, grade TEXT,'
            ' PRIMARY KEY (venue, symbol, t, mode, grade))')
        init_signal_log(conn)
        init_signal_log(conn)  # 第二次不得報錯（冪等）
        cols = {r[1] for r in conn.execute(
            'PRAGMA table_info(signal_features)')}
        for name in ('daily_macd_state', 'daily_macd_hist_pct',
                     'daily_resistance_pct', 'daily_support_pct',
                     'daily_trend'):
            self.assertIn(name, cols)


class TestActionablePlanColumns(unittest.TestCase):
    def test_plan_table_has_daily_columns(self):
        import actionable_plan as ap
        conn = sqlite3.connect(':memory:')
        ap.init_actionable_plan(conn)
        ap.init_actionable_plan(conn)  # 冪等
        cols = {r[1] for r in conn.execute(
            'PRAGMA table_info(actionable_plans)')}
        for name in ('daily_macd_state', 'daily_macd_hist_pct',
                     'daily_resistance_pct', 'daily_support_pct',
                     'daily_trend'):
            self.assertIn(name, cols)

    def test_old_plans_db_migration_idempotent(self):
        import actionable_plan as ap
        conn = sqlite3.connect(':memory:')
        conn.execute(
            'CREATE TABLE actionable_plans (id INTEGER PRIMARY KEY,'
            ' symbol TEXT, direction TEXT, grade TEXT, entry REAL,'
            ' stop REAL, confirm_ts INTEGER, notified INTEGER,'
            ' created_at INTEGER)')
        ap.init_actionable_plan(conn)
        ap.init_actionable_plan(conn)
        cols = {r[1] for r in conn.execute(
            'PRAGMA table_info(actionable_plans)')}
        self.assertIn('daily_macd_state', cols)
        self.assertIn('daily_trend', cols)


if __name__ == '__main__':
    unittest.main()
