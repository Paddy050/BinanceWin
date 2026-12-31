"""影子特徵測試（2026-12-31）：RSI 背離＋清算成交量節點代理。

只記錄不進門檻；本檔同時驗證 signal_features 與
actionable_plans 落欄、舊 DB 補欄、缺數據存 NULL/unavailable。
"""
import sqlite3
import unittest

from shadow_features import (liq_proxy, rsi_divergence,
                             shadow_features_from_bars)
from signal_log import init_signal_log, log_signal


def _closes_bearish():
    # 先急漲（RSI 衝高）再緩漲創新高（RSI 回落）→ bearish 背離
    closes = [100.0]
    for _ in range(30):
        closes.append(closes[-1] * 1.01)
    for i in range(41):
        closes.append(closes[-1] * (1.003 if i % 2 == 0 else 0.9985))
    return closes


def _closes_bullish():
    closes = [100.0]
    for _ in range(30):
        closes.append(closes[-1] * 0.99)
    for i in range(41):
        closes.append(closes[-1] * (0.997 if i % 2 == 0 else 1.0015))
    return closes


def _bars(closes, volume=1000.0):
    return [{'close_ms': (i + 1) * 900000, 'open': c, 'high': c * 1.001,
             'low': c * 0.999, 'close': c, 'quote_volume': volume}
            for i, c in enumerate(closes)]


class TestRsiDivergence(unittest.TestCase):
    def test_bearish(self):
        r = rsi_divergence(_closes_bearish())
        self.assertEqual(r['rsi_divergence'], 'bearish')
        self.assertGreater(r['rsi_div_strength'], 0)
        self.assertGreater(r['rsi_div_extreme_pct'], 0)

    def test_bullish(self):
        r = rsi_divergence(_closes_bullish())
        self.assertEqual(r['rsi_divergence'], 'bullish')
        self.assertGreater(r['rsi_div_strength'], 0)
        self.assertLess(r['rsi_div_extreme_pct'], 0)

    def test_none_when_no_new_extreme(self):
        closes = [100.0 + (i % 5) for i in range(80)]
        r = rsi_divergence(closes)
        self.assertEqual(r['rsi_divergence'], 'none')
        self.assertEqual(r['rsi_div_strength'], 0.0)

    def test_insufficient_data_is_null(self):
        r = rsi_divergence([100.0] * 30)
        self.assertIsNone(r['rsi_divergence'])
        self.assertIsNone(r['rsi_div_strength'])

    def test_nonfinite_is_null(self):
        closes = _closes_bearish()
        closes[-1] = float('nan')
        self.assertIsNone(rsi_divergence(closes)['rsi_divergence'])


class TestLiqProxy(unittest.TestCase):
    def _series(self):
        # 96 根：前 48 根在 90 附近大成交量、後 48 根在 110
        # 附近小量，現價 100 → 下方節點 share 應大於上方。
        closes = [90.0] * 48 + [110.0] * 47 + [100.0]
        highs = [c * 1.01 for c in closes]
        lows = [c * 0.99 for c in closes]
        volumes = [10000.0] * 48 + [100.0] * 48
        return highs, lows, closes, volumes

    def test_volume_node_proxy(self):
        r = liq_proxy(*self._series())
        self.assertEqual(r['liq_proxy_source'], 'volume_node_proxy_24h')
        self.assertGreater(r['liq_proxy_above_pct'], 0)
        self.assertLess(r['liq_proxy_below_pct'], 0)
        self.assertGreater(r['liq_proxy_below_share'],
                           r['liq_proxy_above_share'])

    def test_insufficient_bars_unavailable(self):
        r = liq_proxy([101.0] * 30, [99.0] * 30, [100.0] * 30,
                      [1.0] * 30)
        self.assertEqual(r['liq_proxy_source'], 'unavailable')
        self.assertIsNone(r['liq_proxy_above_pct'])

    def test_zero_volume_unavailable(self):
        r = liq_proxy([101.0] * 96, [99.0] * 96, [100.0] * 96,
                      [0.0] * 96)
        self.assertEqual(r['liq_proxy_source'], 'unavailable')

    def test_from_bars_never_raises(self):
        r = shadow_features_from_bars([{'close': 'x'}])
        self.assertEqual(r['liq_proxy_source'], 'unavailable')
        self.assertIsNone(r['rsi_divergence'])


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
            'rsi_divergence': 'bearish', 'rsi_div_strength': 12.5,
            'rsi_div_extreme_pct': 0.8,
            'liq_proxy_source': 'volume_node_proxy_24h',
            'liq_proxy_above_pct': 3.2, 'liq_proxy_below_pct': -4.1,
            'liq_proxy_above_share': 0.2, 'liq_proxy_below_share': 0.35}))
        row = conn.execute(
            'SELECT rsi_divergence, rsi_div_strength, liq_proxy_source,'
            ' liq_proxy_above_pct, liq_proxy_below_share'
            ' FROM signal_features').fetchone()
        self.assertEqual(row, ('bearish', 12.5,
                               'volume_node_proxy_24h', 3.2, 0.35))

    def test_missing_is_null_and_unavailable(self):
        conn = sqlite3.connect(':memory:')
        init_signal_log(conn)
        self.assertTrue(self._log(conn, {}))
        row = conn.execute(
            'SELECT rsi_divergence, rsi_div_strength, liq_proxy_source,'
            ' liq_proxy_above_pct FROM signal_features').fetchone()
        self.assertEqual(row, (None, None, 'unavailable', None))

    def test_old_db_migration(self):
        conn = sqlite3.connect(':memory:')
        conn.execute(
            'CREATE TABLE signal_features (venue TEXT, symbol TEXT,'
            ' t INTEGER, mode TEXT, grade TEXT,'
            ' PRIMARY KEY (venue, symbol, t, mode, grade))')
        init_signal_log(conn)
        cols = {r[1] for r in conn.execute(
            'PRAGMA table_info(signal_features)')}
        for name in ('rsi_divergence', 'liq_proxy_source',
                     'liq_proxy_below_share'):
            self.assertIn(name, cols)


class TestActionablePlanColumns(unittest.TestCase):
    def test_plan_row_has_shadow_columns(self):
        import actionable_plan as ap
        conn = sqlite3.connect(':memory:')
        ap.init_actionable_plan(conn)
        cols = {r[1] for r in conn.execute(
            'PRAGMA table_info(actionable_plans)')}
        for name in ('rsi_divergence', 'rsi_div_strength',
                     'liq_proxy_source', 'liq_proxy_above_pct'):
            self.assertIn(name, cols)

    def test_old_plans_db_migration(self):
        import actionable_plan as ap
        conn = sqlite3.connect(':memory:')
        conn.execute(
            'CREATE TABLE actionable_plans (id INTEGER PRIMARY KEY,'
            ' symbol TEXT, direction TEXT, grade TEXT, entry REAL,'
            ' stop REAL, confirm_ts INTEGER, notified INTEGER,'
            ' created_at INTEGER)')
        ap.init_actionable_plan(conn)
        cols = {r[1] for r in conn.execute(
            'PRAGMA table_info(actionable_plans)')}
        self.assertIn('rsi_divergence', cols)
        self.assertIn('liq_proxy_source', cols)


if __name__ == '__main__':
    unittest.main()
