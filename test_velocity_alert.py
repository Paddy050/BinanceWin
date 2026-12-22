"""加速異動影子通道測試（2026-12-23）。

合成數據驗證：5m/15m 觸發判定與邊界（漲幅、RVOL、
24h 上限、新鮮度守門）、tickers 快篩（流動性、排除、
24h 上限、排序上限）、冷卻去重與抑制記錄、通知失敗
不消耗冷卻、4h/12h/24h MFE/MAE 與命中/ambiguous、
週檢討段（無觸發空字串）、通知文案、降級。假 http。
"""
import sqlite3
import unittest

import velocity_alert as va
from evaa_screener import ScreenerDataError

NOW_MS = 1_800_000_000_000
MIN5_MS = 5 * 60 * 1000
HOUR_MS = 3600 * 1000


def make_5m_bars(n=60, last_change=0.03, last_vol_mult=5.0,
                 drift=0.0, end_ms=NOW_MS):
    """平盤 5m 根，最新根漲 last_change、量 last_vol_mult 倍。
    drift 為每根固定漲幅（15m 型測試用）。"""
    bars = []
    price = 100.0
    for i in range(n):
        open_ms = end_ms - (n - i) * MIN5_MS
        open_p = price
        if i == n - 1:
            close_p = open_p * (1 + last_change)
            vol = 1_000_000.0 * last_vol_mult
        else:
            close_p = open_p * (1 + drift)
            vol = 1_000_000.0
        bars.append({
            'open_ms': open_ms, 'close_ms': open_ms + MIN5_MS - 1,
            'open': open_p, 'high': max(open_p, close_p),
            'low': min(open_p, close_p), 'close': close_p,
            'quote_volume': vol,
        })
        price = close_p
    return bars


class EvaluateTests(unittest.TestCase):
    def test_5m_trigger(self):
        m = va.evaluate_velocity(make_5m_bars(), 5.0, now_ms=NOW_MS)
        self.assertIsNotNone(m)
        self.assertEqual(m['trigger_type'], '5m')
        self.assertAlmostEqual(m['change_5m_pct'], 3.0)
        self.assertAlmostEqual(m['rvol_5m'], 5.0)

    def test_below_change_threshold_no_trigger(self):
        m = va.evaluate_velocity(
            make_5m_bars(last_change=0.024), 5.0, now_ms=NOW_MS)
        self.assertIsNone(m)

    def test_below_rvol_no_trigger(self):
        m = va.evaluate_velocity(
            make_5m_bars(last_vol_mult=2.9), 5.0, now_ms=NOW_MS)
        self.assertIsNone(m)

    def test_24h_cap_blocks(self):
        m = va.evaluate_velocity(make_5m_bars(), 20.0, now_ms=NOW_MS)
        self.assertIsNone(m)
        m = va.evaluate_velocity(make_5m_bars(), 19.9, now_ms=NOW_MS)
        self.assertIsNotNone(m)

    def test_stale_bar_no_trigger(self):
        bars = make_5m_bars(end_ms=NOW_MS - 30 * 60 * 1000)
        self.assertIsNone(
            va.evaluate_velocity(bars, 5.0, now_ms=NOW_MS))

    def test_15m_trigger_without_5m(self):
        # 每根 +1.4% 連三根：單根未達 2.5%，15m 累計約 +4.26%；
        # 量只在最後三根放大。
        bars = make_5m_bars(last_change=0.014, last_vol_mult=5.0,
                            drift=0.0)
        for b in bars[-3:-1]:
            b['close'] = b['open'] * 1.014
            b['high'] = b['close']
            b['quote_volume'] = 5_000_000.0
        bars[-2]['open'] = bars[-3]['close']
        bars[-2]['close'] = bars[-2]['open'] * 1.014
        bars[-2]['high'] = bars[-2]['close']
        bars[-1]['open'] = bars[-2]['close']
        bars[-1]['close'] = bars[-1]['open'] * 1.014
        bars[-1]['high'] = bars[-1]['close']
        m = va.evaluate_velocity(bars, 5.0, now_ms=NOW_MS)
        self.assertIsNotNone(m)
        self.assertEqual(m['trigger_type'], '15m')
        self.assertGreaterEqual(m['change_15m_pct'], 4.0)

    def test_insufficient_bars(self):
        self.assertIsNone(va.evaluate_velocity(
            make_5m_bars(n=30), 5.0, now_ms=NOW_MS))


def make_cap_bars(low=97.0, close=99.5, high=100.2, vol_mult=5.0,
                  end_ms=NOW_MS):
    bars = make_5m_bars(last_change=0.0, last_vol_mult=vol_mult,
                        end_ms=end_ms)
    last = bars[-1]
    last.update({'open': 100.0, 'high': high, 'low': low,
                 'close': close})
    return bars


class CapitulationTests(unittest.TestCase):
    def test_trigger(self):
        m = va.evaluate_capitulation(
            make_cap_bars(), -8.0, 97.0, now_ms=NOW_MS)
        self.assertIsNotNone(m)
        self.assertEqual(m['trigger_type'], 'capitulation')
        self.assertAlmostEqual(m['dist_24h_low_pct'], 0.0)
        self.assertGreater(m['rebound_pct'], 1.0)
        self.assertGreaterEqual(m['lower_wick_ratio'], 0.40)

    def test_no_rebound_no_trigger(self):
        # 收在低點附近、下影線短 = 賣壓未被吸收
        m = va.evaluate_capitulation(
            make_cap_bars(close=97.2, high=100.2), -8.0, 97.0,
            now_ms=NOW_MS)
        self.assertIsNone(m)

    def test_not_at_24h_low_no_trigger(self):
        m = va.evaluate_capitulation(
            make_cap_bars(low=98.5, close=99.8), -8.0, 97.0,
            now_ms=NOW_MS)
        self.assertIsNone(m)  # 距 24h 低點 +1.55%

    def test_deep_fall_excluded(self):
        m = va.evaluate_capitulation(
            make_cap_bars(), -20.0, 97.0, now_ms=NOW_MS)
        self.assertIsNone(m)
        m = va.evaluate_capitulation(
            make_cap_bars(), -19.9, 97.0, now_ms=NOW_MS)
        self.assertIsNotNone(m)

    def test_low_rvol_no_trigger(self):
        m = va.evaluate_capitulation(
            make_cap_bars(vol_mult=2.9), -8.0, 97.0, now_ms=NOW_MS)
        self.assertIsNone(m)

    def test_cooldown_separate_from_upward(self):
        conn = sqlite3.connect(':memory:')
        va.init_velocity_alert(conn)
        cand = {'symbol': 'AAA', 'inst_id': 'AAA-USDT-SWAP',
                'vol_usd_24h': 10_000_000}
        up = {'trigger_type': '5m', 'trigger_ts': NOW_MS,
              'trigger_close': 103.0}
        va.record_trigger(conn, cand, up, notified=True)
        # 上行剛通知，竭盡冷卻不受影響；上行自身冷卻中
        self.assertTrue(va.alert_cooldown_ok(
            conn, 'AAA', NOW_MS + HOUR_MS, capitulation=True))
        self.assertFalse(va.alert_cooldown_ok(
            conn, 'AAA', NOW_MS + HOUR_MS, capitulation=False))

    def test_message_content(self):
        cand = {'symbol': 'ZEC'}
        metrics = {'trigger_close': 593.74, 'low_24h': 588.0,
                   'rvol_5m': 4.41, 'dist_24h_low_pct': 0.5,
                   'rebound_pct': 1.2, 'lower_wick_ratio': 0.55,
                   'change_24h_pct': -8.0, 'ema50_dist_pct': -4.0}
        text = va.build_capitulation_message(cand, metrics)
        self.assertIn('放量殺盤竭盡（影子量測，非進場訊號）', text)
        self.assertIn('RVOL 4.41×', text)
        self.assertIn('下跌中繼', text)
        self.assertIn('不自動下單', text)


def okx_candle_rows(bars):
    return [[str(b['open_ms']), str(b['open']), str(b['high']),
             str(b['low']), str(b['close']), '1000', '1000',
             str(b['quote_volume']), '1'] for b in reversed(bars)]


def make_fake_http(tickers_fail=False, cap=False):
    bars5 = make_cap_bars() if cap else make_5m_bars()
    bars1h = []
    for i in range(100):
        open_ms = NOW_MS - (100 - i) * HOUR_MS
        bars1h.append({
            'open_ms': open_ms, 'close_ms': open_ms + HOUR_MS - 1,
            'open': 100.0, 'high': 100.5, 'low': 99.5,
            'close': 100.0, 'quote_volume': 1_000_000.0})
    instruments = [
        {'instId': 'AAA-USDT-SWAP', 'settleCcy': 'USDT',
         'state': 'live', 'instCategory': '1'},
        {'instId': 'HOT-USDT-SWAP', 'settleCcy': 'USDT',
         'state': 'live', 'instCategory': '1'},
        {'instId': 'TINY-USDT-SWAP', 'settleCcy': 'USDT',
         'state': 'live', 'instCategory': '1'},
        {'instId': 'SOXL-USDT-SWAP', 'settleCcy': 'USDT',
         'state': 'live', 'instCategory': '3'},
    ]
    tickers = [
        {'instId': 'AAA-USDT-SWAP', 'last': '99.5' if cap else '103',
         'open24h': '108' if cap else '100', 'low24h': '97',
         'volCcy24h': '1000000'},
        {'instId': 'HOT-USDT-SWAP', 'last': '125', 'open24h': '100',
         'volCcy24h': '1000000'},  # 24h +25% 已噴完，快篩排除
        {'instId': 'TINY-USDT-SWAP', 'last': '103', 'open24h': '100',
         'volCcy24h': '1000'},  # 成交額低於下限
        {'instId': 'SOXL-USDT-SWAP', 'last': '40', 'open24h': '38',
         'volCcy24h': '1000000'},
    ]

    def http_get(url, timeout=20, retries=3, backoff=2.0):
        if tickers_fail:
            raise RuntimeError('boom')
        if 'public/instruments' in url:
            return {'data': instruments}
        if 'market/tickers' in url:
            return {'data': tickers}
        if 'market/candles' in url and 'bar=5m' in url:
            return {'data': okx_candle_rows(bars5)}
        if 'market/candles' in url and 'bar=1H' in url:
            return {'data': okx_candle_rows(bars1h)}
        raise AssertionError(url)

    return http_get


class PipelineTests(unittest.TestCase):
    def test_screen_filters(self):
        cands, meta = va.build_candidates(http_get=make_fake_http())
        self.assertEqual([c['symbol'] for c in cands], ['AAA'])
        self.assertEqual(meta['screened'], 1)

    def test_tickers_failure_raises(self):
        with self.assertRaises(ScreenerDataError):
            va.build_candidates(http_get=make_fake_http(tickers_fail=True))

    def test_cycle_notifies_and_records(self):
        conn = sqlite3.connect(':memory:')
        va.init_velocity_alert(conn)
        sent = []
        summary = va.run_velocity_cycle(
            conn, lambda t: sent.append(t) or True,
            http_get=make_fake_http(), now_ms=NOW_MS,
            sleep=lambda s: None)
        self.assertEqual(summary['alerts_notified'], ['AAA'])
        self.assertIn('加速異動', sent[0])
        row = conn.execute(
            'SELECT trigger_type, notified, ema50_dist_pct '
            'FROM velocity_triggers').fetchone()
        self.assertEqual(row[0], '5m')
        self.assertEqual(row[1], 1)
        self.assertIsNotNone(row[2])

    def test_cooldown_suppresses_and_records(self):
        conn = sqlite3.connect(':memory:')
        va.init_velocity_alert(conn)
        sent = []
        notify = lambda t: sent.append(t) or True
        va.run_velocity_cycle(conn, notify, http_get=make_fake_http(),
                              now_ms=NOW_MS, sleep=lambda s: None)
        # 10 分鐘後同一根觸發 K 線仍新鮮，但冷卻 4 小時抑制
        summary = va.run_velocity_cycle(
            conn, notify, http_get=make_fake_http(),
            now_ms=NOW_MS + 10 * 60 * 1000, sleep=lambda s: None)
        self.assertEqual(len(sent), 1)
        self.assertEqual(summary['alerts_suppressed'], ['AAA'])
        rows = conn.execute(
            'SELECT notified FROM velocity_triggers '
            'ORDER BY trigger_ts').fetchall()
        # 同一觸發根 UNIQUE 去重，第二輪抑制記錄不重複寫入
        self.assertEqual([r[0] for r in rows], [1])

    def test_cycle_capitulation_notifies(self):
        conn = sqlite3.connect(':memory:')
        va.init_velocity_alert(conn)
        sent = []
        summary = va.run_velocity_cycle(
            conn, lambda t: sent.append(t) or True,
            http_get=make_fake_http(cap=True), now_ms=NOW_MS,
            sleep=lambda s: None)
        self.assertEqual(summary['alerts_notified'], ['AAA'])
        self.assertIn('放量殺盤竭盡', sent[0])
        row = conn.execute(
            'SELECT trigger_type, rebound_pct, dist_24h_low_pct '
            'FROM velocity_triggers').fetchone()
        self.assertEqual(row[0], 'capitulation')
        self.assertIsNotNone(row[1])

    def test_failed_delivery_does_not_consume_cooldown(self):
        conn = sqlite3.connect(':memory:')
        va.init_velocity_alert(conn)
        va.run_velocity_cycle(conn, lambda t: False,
                              http_get=make_fake_http(), now_ms=NOW_MS,
                              sleep=lambda s: None)
        self.assertTrue(va.alert_cooldown_ok(
            conn, 'AAA', NOW_MS + HOUR_MS))


def outcome_bars(start_ms, quarters, path):
    bars = []
    for i in range(quarters):
        high_mult, low_mult = path(i)
        open_ms = start_ms + i * 15 * 60 * 1000
        bars.append({
            'open_ms': open_ms,
            'close_ms': open_ms + 15 * 60 * 1000 - 1,
            'open': 100.0, 'high': 100.0 * high_mult,
            'low': 100.0 * low_mult, 'close': 100.0,
            'quote_volume': 1.0,
        })
    return bars


class OutcomeTests(unittest.TestCase):
    def _trigger(self, conn):
        cand = {'symbol': 'AAA', 'inst_id': 'AAA-USDT-SWAP',
                'vol_usd_24h': 10_000_000}
        metrics = {'trigger_type': '5m', 'trigger_ts': NOW_MS,
                   'trigger_close': 100.0, 'change_5m_pct': 3.0,
                   'rvol_5m': 5.0, 'change_15m_pct': 3.0,
                   'rvol_15m': 2.0, 'change_24h_pct': 5.0,
                   'ema50_dist_pct': 1.0}
        return va.record_trigger(conn, cand, metrics, notified=True)

    def test_hit_and_horizons_finalized(self):
        conn = sqlite3.connect(':memory:')
        va.init_velocity_alert(conn)
        self._trigger(conn)
        bars = outcome_bars(
            NOW_MS, 100,
            lambda i: (1.06, 0.99) if i == 8 else (1.01, 0.995))
        updated = va.update_trigger_outcomes(
            conn, lambda inst: bars, now_ms=NOW_MS + 25 * HOUR_MS)
        self.assertEqual(updated, 1)
        row = conn.execute(
            'SELECT mfe_4h_pct, mfe_24h_pct, hit_5_before_3, '
            'ambiguous, finalized FROM velocity_triggers').fetchone()
        self.assertAlmostEqual(row[0], 6.0)
        self.assertAlmostEqual(row[1], 6.0)
        self.assertEqual(row[2], 1)
        self.assertEqual(row[4], 1)

    def test_ambiguous_same_bar(self):
        conn = sqlite3.connect(':memory:')
        va.init_velocity_alert(conn)
        self._trigger(conn)
        bars = outcome_bars(
            NOW_MS, 100,
            lambda i: (1.06, 0.96) if i == 4 else (1.01, 0.995))
        va.update_trigger_outcomes(
            conn, lambda inst: bars, now_ms=NOW_MS + 25 * HOUR_MS)
        row = conn.execute(
            'SELECT hit_5_before_3, ambiguous FROM velocity_triggers'
        ).fetchone()
        self.assertIsNone(row[0])
        self.assertEqual(row[1], 1)

    def test_miss_down_first(self):
        conn = sqlite3.connect(':memory:')
        va.init_velocity_alert(conn)
        self._trigger(conn)
        bars = outcome_bars(
            NOW_MS, 100,
            lambda i: (1.01, 0.96) if i == 4 else (1.02, 0.99))
        va.update_trigger_outcomes(
            conn, lambda inst: bars, now_ms=NOW_MS + 25 * HOUR_MS)
        row = conn.execute(
            'SELECT hit_5_before_3, finalized FROM velocity_triggers'
        ).fetchone()
        self.assertEqual(row[0], 0)
        self.assertEqual(row[1], 1)


class MessageAndReviewTests(unittest.TestCase):
    def test_message_content(self):
        cand = {'symbol': 'AAA'}
        metrics = {'trigger_type': '5m+15m', 'trigger_close': 103.0,
                   'change_5m_pct': 3.0, 'rvol_5m': 5.0,
                   'change_15m_pct': 4.5, 'rvol_15m': 3.5,
                   'change_24h_pct': 6.0, 'ema50_dist_pct': 2.0}
        text = va.build_velocity_alert_message(cand, metrics)
        self.assertIn('加速異動（影子量測，非進場訊號）', text)
        self.assertIn('觸發型態 5m+15m', text)
        self.assertIn('RVOL 5.00×', text)
        self.assertIn('不自動下單', text)

    def test_review_empty_without_triggers(self):
        conn = sqlite3.connect(':memory:')
        va.init_velocity_alert(conn)
        self.assertEqual(
            va.build_velocity_review_section(conn, now_ms=NOW_MS), '')

    def test_review_section_content(self):
        conn = sqlite3.connect(':memory:')
        va.init_velocity_alert(conn)
        va.run_velocity_cycle(conn, lambda t: True,
                              http_get=make_fake_http(), now_ms=NOW_MS,
                              sleep=lambda s: None)
        section = va.build_velocity_review_section(
            conn, now_ms=NOW_MS + HOUR_MS)
        self.assertIn('加速異動（影子量測）', section)
        self.assertIn('觸發 1 次｜通知 1 次', section)
        self.assertIn('AAA', section)
        self.assertIn('40 次', section)


if __name__ == '__main__':
    unittest.main()
