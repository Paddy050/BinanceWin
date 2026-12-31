"""ADX＋布林寬度百分位影子記錄測試（2026-12-31）。

只記錄不進門檻；本檔驗證 ADX 與 strategy53.adx 同公式、
強趨勢/盤整 ADX 高低、布林寬度與擠壓百分位、資料不足
NULL，以及 signal_features 與 actionable_plans 落欄與
舊 DB 補欄冪等。
"""
import math
import random
import sqlite3
import unittest

from trend_volatility import (adx_from_bars, bbw_series,
                              trend_volatility_from_bars)
from signal_log import init_signal_log, log_signal


def _bars(closes, spread=0.003, step_ms=900000):
    return [{'close_ms': (i + 1) * step_ms, 'open': c,
             'high': c * (1 + spread), 'low': c * (1 - spread),
             'close': c, 'quote_volume': 1000.0}
            for i, c in enumerate(closes)]


def _walk(n, seed=7, drift=0.0, vol=0.01):
    rng = random.Random(seed)
    price, closes = 100.0, []
    for _ in range(n):
        price *= 1 + drift + rng.uniform(-vol, vol)
        closes.append(price)
    return closes


class TestAdx(unittest.TestCase):
    def test_matches_strategy53_pandas_formula(self):
        import pandas as pd
        from strategy53 import adx as pandas_adx
        bars = _bars(_walk(220))
        df = pd.DataFrame(bars)
        self.assertAlmostEqual(adx_from_bars(bars),
                               pandas_adx(df), places=9)
        self.assertAlmostEqual(adx_from_bars(bars[:110]),
                               pandas_adx(df.iloc[:110]), places=9)

    def test_strong_trend_high_adx(self):
        closes = [100.0 * 1.01 ** i for i in range(120)]
        self.assertGreater(adx_from_bars(_bars(closes)), 50)

    def test_sideways_low_adx(self):
        closes = [100.0 + (1.0 if i % 2 else -1.0)
                  for i in range(160)]
        self.assertLess(adx_from_bars(_bars(closes)), 25)

    def test_under_50_bars_null(self):
        self.assertIsNone(adx_from_bars(_bars(_walk(49))))
        self.assertIsNotNone(adx_from_bars(_bars(_walk(50))))

    def test_flat_market_null_not_crash(self):
        # 完全平盤：DM 全 0、DX 無定義 → NULL 不猜。
        self.assertIsNone(adx_from_bars(_bars([100.0] * 120)))

    def test_nonfinite_and_garbage_null(self):
        bars = _bars(_walk(80))
        bars[10]['close'] = float('nan')
        self.assertIsNone(adx_from_bars(bars))
        self.assertIsNone(adx_from_bars(None))
        self.assertIsNone(adx_from_bars([{'high': 'x'}] * 80))


class TestBbw(unittest.TestCase):
    def test_bbw_pct_formula(self):
        closes = _walk(60)
        series = bbw_series(closes)
        window = closes[-20:]
        mean = sum(window) / 20
        sd = math.sqrt(sum((x - mean) ** 2 for x in window) / 20)
        self.assertAlmostEqual(series[-1], 4 * sd / mean * 100)
        self.assertIsNone(series[18])
        self.assertIsNotNone(series[19])

    def test_squeeze_low_percentile(self):
        # 前段大波動、末段極安靜 → 當前帶寬百分位接近 0。
        closes = _walk(200, vol=0.02)
        last = closes[-1]
        closes += [last * (1 + 0.0001 * (1 if i % 2 else -1))
                   for i in range(20)]
        r = trend_volatility_from_bars(_bars(closes))
        self.assertIsNotNone(r['bbw_pct_15m'])
        self.assertLess(r['bbw_percentile_15m'], 10)

    def test_expansion_high_percentile(self):
        closes = _walk(200, vol=0.001)
        last = closes[-1]
        closes += [last * (1 + 0.03 * (1 if i % 2 else -1))
                   for i in range(20)]
        r = trend_volatility_from_bars(_bars(closes))
        self.assertGreater(r['bbw_percentile_15m'], 90)

    def test_percentile_needs_100_prior(self):
        # 119 根 → 帶寬值 100 個、過去值 99 個 <100 → 百分位
        # NULL，但 bbw_pct 與 adx 仍有值。
        r = trend_volatility_from_bars(_bars(_walk(119)))
        self.assertIsNotNone(r['bbw_pct_15m'])
        self.assertIsNone(r['bbw_percentile_15m'])
        r = trend_volatility_from_bars(_bars(_walk(120)))
        self.assertIsNotNone(r['bbw_percentile_15m'])

    def test_window_capped_at_220_bars(self):
        # 超過 220 根只取最近 220，兩路徑定義一致。
        closes = _walk(400)
        full = trend_volatility_from_bars(_bars(closes))
        tail = trend_volatility_from_bars(_bars(closes[-220:]))
        self.assertEqual(full, tail)

    def test_hourly_adx_and_missing_hourly(self):
        bars15 = _bars(_walk(220))
        bars1h = _bars(_walk(110, seed=3), step_ms=3600000)
        r = trend_volatility_from_bars(bars15, bars1h)
        self.assertIsNotNone(r['adx_15m'])
        self.assertIsNotNone(r['adx_1h'])
        r = trend_volatility_from_bars(bars15)
        self.assertIsNone(r['adx_1h'])
        self.assertIsNotNone(r['adx_15m'])

    def test_garbage_never_raises(self):
        for bad in (None, [], [{'close': 'x'}], 'nope', 42):
            r = trend_volatility_from_bars(bad, bad)
            self.assertEqual(set(r.values()), {None})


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
            'adx_15m': 31.5, 'adx_1h': 27.2,
            'bbw_pct_15m': 2.4, 'bbw_percentile_15m': 8.0}))
        row = conn.execute(
            'SELECT adx_15m, adx_1h, bbw_pct_15m,'
            ' bbw_percentile_15m FROM signal_features').fetchone()
        self.assertEqual(row, (31.5, 27.2, 2.4, 8.0))

    def test_missing_are_null(self):
        conn = sqlite3.connect(':memory:')
        init_signal_log(conn)
        self.assertTrue(self._log(conn, {}))
        row = conn.execute(
            'SELECT adx_15m, adx_1h, bbw_pct_15m,'
            ' bbw_percentile_15m FROM signal_features').fetchone()
        self.assertEqual(row, (None, None, None, None))

    def test_old_db_migration_idempotent(self):
        conn = sqlite3.connect(':memory:')
        conn.execute(
            'CREATE TABLE signal_features (venue TEXT, symbol TEXT,'
            ' t INTEGER, mode TEXT, grade TEXT,'
            ' PRIMARY KEY (venue, symbol, t, mode, grade))')
        init_signal_log(conn)
        init_signal_log(conn)
        cols = {r[1] for r in conn.execute(
            'PRAGMA table_info(signal_features)')}
        for name in ('adx_15m', 'adx_1h', 'bbw_pct_15m',
                     'bbw_percentile_15m'):
            self.assertIn(name, cols)


class TestActionablePlanColumns(unittest.TestCase):
    def test_plan_table_has_columns_idempotent(self):
        import actionable_plan as ap
        conn = sqlite3.connect(':memory:')
        ap.init_actionable_plan(conn)
        ap.init_actionable_plan(conn)
        cols = {r[1] for r in conn.execute(
            'PRAGMA table_info(actionable_plans)')}
        for name in ('adx_15m', 'adx_1h', 'bbw_pct_15m',
                     'bbw_percentile_15m'):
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
        self.assertIn('adx_15m', cols)
        self.assertIn('bbw_percentile_15m', cols)


if __name__ == '__main__':
    unittest.main()
