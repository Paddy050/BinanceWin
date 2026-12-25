"""早期突破觀察（影子量測）測試（2026-12-19）。

合成 15m K 線驗證：WLD 型築底突破觸發、量能不足不觸發、
24h 已噴出（>=+15%）不觸發、進行中 K 線永不觸發、12h
冷卻、結果更新（命中／未命中／同根模糊／未走完不定案）、
週檢討段（無觸發時空字串）、worker 發送 helper（附圖／
fallback／失敗回 False），以及停用時 scan_once 不寫 DB、
不發訊息、stats 無 early_breakout 鍵。
"""
import sqlite3
import tempfile
import unittest
from pathlib import Path

import early_breakout as eb

CANDLE_MS = 15 * 60 * 1000
START = (1_700_000_000_000 // CANDLE_MS) * CANDLE_MS


def make_candles(specs, start=START):
    """specs: (close, high, low, quote_volume) 序列 → K 線 dicts。"""
    rows = []
    prev_close = specs[0][0]
    for i, (close, high, low, qv) in enumerate(specs):
        open_ms = start + i * CANDLE_MS
        rows.append({
            'open_ms': open_ms, 'close_ms': open_ms + CANDLE_MS - 1,
            'open': prev_close, 'high': high, 'low': low,
            'close': close, 'quote_volume': qv,
        })
        prev_close = close
    return rows


def wld_like_specs(breakout_qv=1970.0, breakout_close=0.2276):
    """WLD 型：築底 0.2184-0.2266（前 16 根高點 0.2266），
    突破根收盤 0.2276、RVOL 1.97、24h +2.5%。"""
    specs = [(0.222, 0.2296, 0.2184, 1000.0)] * 104
    specs += [(0.222, 0.2266, 0.2184, 1000.0)] * 16
    specs.append((breakout_close, 0.2285, 0.2215, breakout_qv))
    return specs


def flat100_specs(follow):
    """價位 100 的築底＋突破（收盤 101）＋後續根序列。"""
    specs = [(100.0, 100.4, 99.6, 1000.0)] * 120
    specs.append((101.0, 101.3, 100.9, 3000.0))
    specs += follow
    return specs


def follow_flat(n, high=102.0, low=99.0, close=100.5):
    return [(close, high, low, 1000.0)] * n


class TriggerTests(unittest.TestCase):
    def test_wld_like_breakout_triggers(self):
        rows = make_candles(wld_like_specs())
        now = rows[-1]['close_ms'] + 1
        m = eb.evaluate_early_breakout(rows, now_ms=now)
        self.assertIsNotNone(m)
        self.assertAlmostEqual(m['trigger_close'], 0.2276)
        self.assertAlmostEqual(m['breakout_level'], 0.2266)
        self.assertAlmostEqual(m['base_low'], 0.2184)
        self.assertAlmostEqual(m['rvol'], 1.97)
        self.assertAlmostEqual(m['change_24h_pct'],
                               (0.2276 / 0.222 - 1) * 100, places=6)
        self.assertAlmostEqual(m['dist_above_base_low_pct'],
                               (0.2276 - 0.2184) / 0.2184 * 100, places=6)
        self.assertIsNotNone(m['atr_pctile'])
        self.assertEqual(m['trigger_ts'], rows[-1]['close_ms'])

    def test_no_trigger_without_volume(self):
        rows = make_candles(wld_like_specs(breakout_qv=1200.0))
        self.assertIsNone(eb.evaluate_early_breakout(
            rows, now_ms=rows[-1]['close_ms'] + 1))

    def test_no_trigger_without_breakout(self):
        rows = make_candles(wld_like_specs(breakout_close=0.2260))
        self.assertIsNone(eb.evaluate_early_breakout(
            rows, now_ms=rows[-1]['close_ms'] + 1))

    def test_no_trigger_when_24h_already_exploded(self):
        # 24h 前收盤 0.19 → 觸發時 +19.8% >= 15%，不重複提醒。
        specs = [(0.19, 0.192, 0.188, 1000.0)] * 30
        specs += [(0.222, 0.2266, 0.2184, 1000.0)] * 90
        specs.append((0.2276, 0.2285, 0.2215, 2500.0))
        rows = make_candles(specs)
        self.assertIsNone(eb.evaluate_early_breakout(
            rows, now_ms=rows[-1]['close_ms'] + 1))

    def test_insufficient_candles_no_trigger(self):
        rows = make_candles(wld_like_specs()[-50:])
        self.assertIsNone(eb.evaluate_early_breakout(
            rows, now_ms=rows[-1]['close_ms'] + 1))

    def test_in_progress_candle_never_triggers(self):
        rows = make_candles(wld_like_specs())
        # now 還在突破根收盤之前：該根視為進行中，必須排除。
        now = rows[-1]['close_ms'] - 1000
        self.assertIsNone(eb.evaluate_early_breakout(rows, now_ms=now))
        # 進行中的暴量暴漲根也不能觸發（前一根是築底根）。
        specs = wld_like_specs()[:-1]
        specs.append((0.30, 0.31, 0.29, 99999.0))
        rows2 = make_candles(specs)
        self.assertIsNone(eb.evaluate_early_breakout(
            rows2, now_ms=rows2[-1]['close_ms'] - 1))

    def test_message_fields(self):
        rows = make_candles(wld_like_specs())
        m = eb.evaluate_early_breakout(rows, now_ms=rows[-1]['close_ms'] + 1)
        text = eb.build_early_breakout_message('WLD-USDT-SWAP', m)
        self.assertIn('早期突破觀察（影子量測，非進場訊號）', text)
        self.assertIn('WLD-USDT-SWAP', text)
        self.assertIn('RVOL 1.97×', text)
        self.assertIn('24h 漲跌 +2.52%', text)
        self.assertIn('距區間低點 +4.21%', text)
        self.assertIn('僅供研究，不自動下單。', text)


class CooldownAndRecordTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        eb.init_early_breakout(self.conn)
        rows = make_candles(wld_like_specs())
        self.metrics = eb.evaluate_early_breakout(
            rows, now_ms=rows[-1]['close_ms'] + 1)

    def tearDown(self):
        self.conn.close()

    def test_record_and_dedupe(self):
        rid = eb.record_early_breakout_trigger(
            self.conn, 'WLD-USDT-SWAP', self.metrics, True)
        self.assertIsNotNone(rid)
        again = eb.record_early_breakout_trigger(
            self.conn, 'WLD-USDT-SWAP', self.metrics, True)
        self.assertIsNone(again)
        row = self.conn.execute(
            'SELECT notified, finalized FROM early_breakout_log'
        ).fetchone()
        self.assertEqual(row, (1, 0))

    def test_cooldown_12h(self):
        ts = self.metrics['trigger_ts']
        self.assertTrue(eb.early_breakout_cooldown_ok(
            self.conn, 'WLD-USDT-SWAP', ts))
        eb.record_early_breakout_trigger(
            self.conn, 'WLD-USDT-SWAP', self.metrics, True)
        self.assertFalse(eb.early_breakout_cooldown_ok(
            self.conn, 'WLD-USDT-SWAP', ts + 11 * 3600 * 1000))
        self.assertTrue(eb.early_breakout_cooldown_ok(
            self.conn, 'WLD-USDT-SWAP', ts + 12 * 3600 * 1000))
        self.assertTrue(eb.early_breakout_cooldown_ok(
            self.conn, 'DOGE-USDT-SWAP', ts + 3600 * 1000))

    def test_open_symbols(self):
        eb.record_early_breakout_trigger(
            self.conn, 'WLD-USDT-SWAP', self.metrics, False)
        self.assertEqual(eb.open_early_breakout_symbols(self.conn),
                         ['WLD-USDT-SWAP'])


class OutcomeTests(unittest.TestCase):
    def _setup_trigger(self, follow):
        conn = sqlite3.connect(':memory:')
        eb.init_early_breakout(conn)
        rows = make_candles(flat100_specs(follow))
        trigger_rows = rows[:121]
        m = eb.evaluate_early_breakout(
            trigger_rows, now_ms=trigger_rows[-1]['close_ms'] + 1)
        assert m is not None and m['trigger_close'] == 101.0
        eb.record_early_breakout_trigger(conn, 'TEST-USDT-SWAP', m, True)
        return conn, rows

    def _row(self, conn):
        cur = conn.execute(
            'SELECT mfe_4h_pct, mae_4h_pct, mfe_12h_pct, mae_12h_pct, '
            'mfe_24h_pct, mae_24h_pct, hit_5_before_3, ambiguous, '
            'finalized FROM early_breakout_log')
        return cur.fetchone()

    def test_hit_and_mfe_mae(self):
        follow = []
        for i in range(16):
            follow.append((103.0, 106.5 if i == 9 else 104.0, 100.2,
                           1000.0))
        follow += follow_flat(80, high=108.0, low=100.2, close=105.0)
        conn, rows = self._setup_trigger(follow)
        eb.update_early_breakout_outcomes(
            conn, 'TEST-USDT-SWAP', rows, now_ms=rows[-1]['close_ms'] + 1)
        r = self._row(conn)
        self.assertAlmostEqual(r[0], (106.5 / 101 - 1) * 100, places=6)
        self.assertAlmostEqual(r[4], (108.0 / 101 - 1) * 100, places=6)
        self.assertAlmostEqual(r[5], (100.2 / 101 - 1) * 100, places=6)
        self.assertEqual(r[6], 1)
        self.assertEqual(r[7], 0)
        self.assertEqual(r[8], 1)
        conn.close()

    def test_miss_down_first(self):
        follow = [(100.8, 101.5, 100.5, 1000.0),
                  (98.5, 100.8, 97.5, 1000.0)]
        follow += follow_flat(94)
        conn, rows = self._setup_trigger(follow)
        eb.update_early_breakout_outcomes(
            conn, 'TEST-USDT-SWAP', rows, now_ms=rows[-1]['close_ms'] + 1)
        r = self._row(conn)
        self.assertEqual(r[6], 0)
        self.assertEqual(r[7], 0)
        self.assertEqual(r[8], 1)
        conn.close()

    def test_ambiguous_same_candle(self):
        follow = [(102.0, 107.0, 97.0, 1000.0)]
        follow += follow_flat(95)
        conn, rows = self._setup_trigger(follow)
        eb.update_early_breakout_outcomes(
            conn, 'TEST-USDT-SWAP', rows, now_ms=rows[-1]['close_ms'] + 1)
        r = self._row(conn)
        self.assertIsNone(r[6])
        self.assertEqual(r[7], 1)
        self.assertEqual(r[8], 1)
        conn.close()

    def test_neither_touch_is_miss_after_24h(self):
        conn, rows = self._setup_trigger(follow_flat(96))
        eb.update_early_breakout_outcomes(
            conn, 'TEST-USDT-SWAP', rows, now_ms=rows[-1]['close_ms'] + 1)
        r = self._row(conn)
        self.assertEqual(r[6], 0)
        self.assertEqual(r[8], 1)
        self.assertAlmostEqual(r[4], (102.0 / 101 - 1) * 100, places=6)
        self.assertAlmostEqual(r[5], (99.0 / 101 - 1) * 100, places=6)
        conn.close()

    def test_partial_window_not_finalized(self):
        conn, rows = self._setup_trigger(follow_flat(8))
        eb.update_early_breakout_outcomes(
            conn, 'TEST-USDT-SWAP', rows, now_ms=rows[-1]['close_ms'] + 1)
        r = self._row(conn)
        self.assertIsNone(r[0])   # 4h 窗口未走完
        self.assertIsNone(r[6])   # 尚未觸及且未走完
        self.assertEqual(r[8], 0)
        conn.close()

    def test_hit_decided_before_24h_completes(self):
        follow = [(103.0, 104.0, 102.0, 1000.0),
                  (105.0, 106.2, 104.0, 1000.0)]
        follow += follow_flat(6)
        conn, rows = self._setup_trigger(follow)
        eb.update_early_breakout_outcomes(
            conn, 'TEST-USDT-SWAP', rows, now_ms=rows[-1]['close_ms'] + 1)
        r = self._row(conn)
        self.assertEqual(r[6], 1)   # 已觸及 +5%，命中先定案
        self.assertEqual(r[8], 0)   # 但 24h 未走完，不定案 MFE/MAE
        conn.close()


class ReviewSectionTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        eb.init_early_breakout(self.conn)

    def tearDown(self):
        self.conn.close()

    def test_empty_when_no_triggers(self):
        self.assertEqual(
            eb.build_early_breakout_review_section(self.conn), '')

    def test_section_reports_hit_rate_and_medians(self):
        # 兩筆定案：1 命中 1 未命中；一筆追蹤中。
        base_ts = START
        rows = [
            ('AAA-USDT-SWAP', base_ts, 101.0, 2.5, 1,
             6.93, -0.79, 1, 0, 1),
            ('BBB-USDT-SWAP', base_ts + CANDLE_MS, 50.0, 2.1, 1,
             1.0, -4.0, 0, 0, 1),
            ('CCC-USDT-SWAP', base_ts + 2 * CANDLE_MS, 10.0, 3.0, 1,
             None, None, None, 0, 0),
        ]
        for sym, ts, close, rvol, notified, mfe, mae, hit, amb, fin in rows:
            self.conn.execute(
                'INSERT INTO early_breakout_log (symbol, trigger_ts, '
                'trigger_close, breakout_level, base_low, rvol, '
                'change_24h_pct, notified, mfe_24h_pct, mae_24h_pct, '
                'hit_5_before_3, ambiguous, finalized, created_at) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (sym, ts, close, close * 0.99, close * 0.95, rvol, 2.0,
                 notified, mfe, mae, hit, amb, fin, ts))
        self.conn.commit()
        now = base_ts + 3 * CANDLE_MS
        section = eb.build_early_breakout_review_section(
            self.conn, now_ms=now)
        self.assertIn('早期突破觀察（影子量測）', section)
        self.assertIn('本週觸發 3 次', section)
        self.assertIn('命中 1/2（50%）', section)
        self.assertIn('中位 MFE +3.96%', section)
        self.assertIn('AAA-USDT-SWAP', section)
        self.assertIn('命中（+5% 先）', section)
        self.assertIn('追蹤中', section)


class WorkerSendTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import worker
        cls.worker = worker

    def setUp(self):
        w = self.worker
        self._orig = {name: getattr(w, name) for name in
                      ('candles', 'telegram', 'telegram_photo')}
        self.sent = []
        self.photos = []
        w.telegram = lambda msg, kind='notice': self.sent.append(
            (msg, kind))
        w.telegram_photo = lambda photo, caption, kind='notice': \
            self.photos.append((photo, caption, kind))
        rows = make_candles(wld_like_specs())
        self.metrics = eb.evaluate_early_breakout(
            rows, now_ms=rows[-1]['close_ms'] + 1)

    def tearDown(self):
        for name, fn in self._orig.items():
            setattr(self.worker, name, fn)

    def _df(self):
        import pandas as pd
        closes = [100 + (i % 7) for i in range(60)]
        return pd.DataFrame([{
            'open_ms': START + i * 3600000,
            'close_ms': START + i * 3600000 + 3599999,
            'open': c, 'high': c + 1.0, 'low': c - 1.0, 'close': c,
            'volume': 1.0, 'quote_volume': 1000.0,
        } for i, c in enumerate(closes)])

    def test_chart_success_sends_photo(self):
        w = self.worker
        w.candles = lambda *a, **k: self._df()
        ok = w.send_early_breakout_alert('OKX', 'WLD-USDT-SWAP',
                                         self.metrics)
        self.assertTrue(ok)
        self.assertEqual(len(self.photos), 1)
        self.assertIn('早期突破觀察（影子量測，非進場訊號）',
                      self.photos[0][1])
        self.assertEqual(self.sent, [])

    def test_chart_failure_falls_back_to_text(self):
        w = self.worker

        def boom(*a, **k):
            raise RuntimeError('no candles')

        w.candles = boom
        ok = w.send_early_breakout_alert('OKX', 'WLD-USDT-SWAP',
                                         self.metrics)
        self.assertTrue(ok)
        self.assertEqual(self.photos, [])
        self.assertEqual(len(self.sent), 1)
        self.assertIn('影子量測', self.sent[0][0])

    def test_delivery_failure_returns_false(self):
        w = self.worker
        w.candles = lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError('no candles'))

        def fail(msg, kind='notice'):
            raise RuntimeError('telegram down')

        w.telegram = fail
        ok = w.send_early_breakout_alert('OKX', 'WLD-USDT-SWAP',
                                         self.metrics)
        self.assertFalse(ok)


def hourly_bars(closes, trigger_ts):
    """1h K 線 dicts：最後一根 close_ms == trigger_ts。"""
    n = len(closes)
    return [{
        'open_ms': trigger_ts - (n - i) * 3600000,
        'close_ms': trigger_ts - (n - 1 - i) * 3600000,
        'open': c, 'high': c, 'low': c, 'close': c,
        'quote_volume': 1000.0,
    } for i, c in enumerate(closes)]


class ClassifyTrendTests(unittest.TestCase):
    """順勢／逆勢分組（2026-12-20 預先登記定義）。"""

    TS = START + 200 * 3600000

    def test_trend_when_close_above_ema50(self):
        r = eb.classify_trend(101.0, self.TS,
                              hourly_bars([100.0] * 100, self.TS))
        self.assertEqual(r['trend_class'], 'trend')
        self.assertAlmostEqual(r['ema50_1h'], 100.0)
        self.assertAlmostEqual(r['ema50_dist_pct'], 1.0)

    def test_counter_trend_when_close_below_ema50(self):
        r = eb.classify_trend(99.0, self.TS,
                              hourly_bars([100.0] * 100, self.TS))
        self.assertEqual(r['trend_class'], 'counter_trend')
        self.assertAlmostEqual(r['ema50_dist_pct'], -1.0)

    def test_equal_to_ema50_is_trend(self):
        # 預先登記：trigger_close >= EMA50 為順勢。
        r = eb.classify_trend(100.0, self.TS,
                              hourly_bars([100.0] * 100, self.TS))
        self.assertEqual(r['trend_class'], 'trend')

    def test_ema50_math_sma_seed(self):
        # 前 50 根 100（種子 SMA=100），其後 50 根 102：
        # EMA 逐步收斂至 102，與評估重建腳本同算法。
        closes = [100.0] * 50 + [102.0] * 50
        k = 2 / 51
        expected = 100.0
        for _ in range(50):
            expected = 102.0 * k + expected * (1 - k)
        r = eb.classify_trend(101.0, self.TS,
                              hourly_bars(closes, self.TS))
        self.assertAlmostEqual(r['ema50_1h'], expected, places=9)
        self.assertEqual(r['trend_class'],
                         'trend' if 101.0 >= expected
                         else 'counter_trend')

    def test_insufficient_bars_unknown(self):
        r = eb.classify_trend(101.0, self.TS,
                              hourly_bars([100.0] * 59, self.TS))
        self.assertEqual(r['trend_class'], 'unknown')
        self.assertIsNone(r['ema50_1h'])
        self.assertEqual(r['ema50_bars'], 59)

    def test_future_and_in_progress_bars_excluded(self):
        # 觸發時刻之後的 1h 根（暴漲）不得進 EMA50。
        bars = hourly_bars([100.0] * 100, self.TS)
        bars.append({'open_ms': self.TS, 'close_ms': self.TS + 3600000,
                     'open': 200.0, 'high': 200.0, 'low': 200.0,
                     'close': 200.0, 'quote_volume': 1000.0})
        r = eb.classify_trend(101.0, self.TS, bars)
        self.assertEqual(r['trend_class'], 'trend')
        self.assertAlmostEqual(r['ema50_1h'], 100.0)
        self.assertEqual(r['ema50_bars'], 100)

    def test_empty_input_unknown(self):
        for bad in (None, [], [{'close_ms': 'x', 'close': None}]):
            r = eb.classify_trend(101.0, self.TS, bad)
            self.assertEqual(r['trend_class'], 'unknown')

    def test_should_notify_rules(self):
        self.assertFalse(eb.should_notify_early_breakout(
            'counter_trend', filter_enabled=True))
        self.assertTrue(eb.should_notify_early_breakout(
            'counter_trend', filter_enabled=False))
        self.assertTrue(eb.should_notify_early_breakout(
            'trend', filter_enabled=True))
        # EMA50 資料不足 fail-open：照常通知。
        self.assertTrue(eb.should_notify_early_breakout(
            'unknown', filter_enabled=True))

    def test_filter_default_off_env_can_reenable(self):
        # 2026-12-25 定案：預設關閉（逆勢照常通知），
        # env 設 1 可重新開啟過濾。
        import importlib
        import os
        from unittest import mock
        self.assertTrue(
            eb.should_notify_early_breakout('counter_trend'))
        with mock.patch.dict(
                os.environ,
                {'EARLY_BREAKOUT_FILTER_COUNTER_TREND': '1'}):
            reloaded = importlib.reload(eb)
            self.assertTrue(
                reloaded.EARLY_BREAKOUT_FILTER_COUNTER_TREND)
            self.assertFalse(
                reloaded.should_notify_early_breakout(
                    'counter_trend'))
        importlib.reload(eb)
        self.assertFalse(eb.EARLY_BREAKOUT_FILTER_COUNTER_TREND)

    def test_record_persists_trend_fields(self):
        conn = sqlite3.connect(':memory:')
        eb.init_early_breakout(conn)
        rows = make_candles(wld_like_specs())
        m = eb.evaluate_early_breakout(
            rows, now_ms=rows[-1]['close_ms'] + 1)
        m.update({'trend_class': 'counter_trend', 'ema50_1h': 0.30,
                  'ema50_dist_pct': -24.13, 'notify_suppressed': 1})
        eb.record_early_breakout_trigger(conn, 'WLD-USDT-SWAP', m,
                                         False)
        row = conn.execute(
            'SELECT notified, trend_class, ema50_1h, '
            'ema50_dist_pct, notify_suppressed, finalized '
            'FROM early_breakout_log').fetchone()
        self.assertEqual(row, (0, 'counter_trend', 0.30, -24.13, 1, 0))
        # 逆勢被過濾的觸發仍在未定案清單，結果照常追蹤。
        self.assertEqual(eb.open_early_breakout_symbols(conn),
                         ['WLD-USDT-SWAP'])
        conn.close()

    def test_migration_adds_columns_to_old_schema(self):
        conn = sqlite3.connect(':memory:')
        conn.execute(
            'CREATE TABLE early_breakout_log ('
            'id INTEGER PRIMARY KEY AUTOINCREMENT, '
            'symbol TEXT NOT NULL, trigger_ts INTEGER NOT NULL, '
            'trigger_close REAL NOT NULL, breakout_level REAL NOT NULL, '
            'base_low REAL NOT NULL, rvol REAL NOT NULL, '
            'change_24h_pct REAL NOT NULL, atr_pctile REAL, '
            'base_width_pct REAL, notified INTEGER NOT NULL DEFAULT 0, '
            'mfe_4h_pct REAL, mae_4h_pct REAL, mfe_12h_pct REAL, '
            'mae_12h_pct REAL, mfe_24h_pct REAL, mae_24h_pct REAL, '
            'hit_5_before_3 INTEGER, '
            'ambiguous INTEGER NOT NULL DEFAULT 0, '
            'finalized INTEGER NOT NULL DEFAULT 0, '
            'created_at INTEGER NOT NULL, outcome_updated_at INTEGER, '
            'UNIQUE(symbol, trigger_ts))')
        conn.execute(
            'INSERT INTO early_breakout_log (symbol, trigger_ts, '
            'trigger_close, breakout_level, base_low, rvol, '
            'change_24h_pct, notified, created_at) '
            'VALUES (?,?,?,?,?,?,?,?,?)',
            ('OLD-USDT-SWAP', START, 10.0, 9.9, 9.5, 2.0, 1.0, 1,
             START))
        conn.commit()
        eb.init_early_breakout(conn)
        cols = {r[1] for r in conn.execute(
            'PRAGMA table_info(early_breakout_log)')}
        self.assertTrue({'trend_class', 'ema50_1h', 'ema50_dist_pct',
                         'notify_suppressed'} <= cols)
        row = conn.execute(
            'SELECT trend_class, notify_suppressed '
            'FROM early_breakout_log').fetchone()
        self.assertEqual(row, (None, 0))  # 舊列不回填
        conn.close()

    def test_review_section_trend_counts(self):
        conn = sqlite3.connect(':memory:')
        eb.init_early_breakout(conn)
        base_ts = START
        rows = [
            ('AAA-USDT-SWAP', base_ts, 'trend', 0, 1),
            ('BBB-USDT-SWAP', base_ts + CANDLE_MS,
             'counter_trend', 1, 0),
            ('CCC-USDT-SWAP', base_ts + 2 * CANDLE_MS,
             'counter_trend', 1, 0),
            ('DDD-USDT-SWAP', base_ts + 3 * CANDLE_MS, None, 0, 1),
        ]
        for sym, ts, trend_class, suppressed, notified in rows:
            conn.execute(
                'INSERT INTO early_breakout_log (symbol, trigger_ts, '
                'trigger_close, breakout_level, base_low, rvol, '
                'change_24h_pct, trend_class, notified, '
                'notify_suppressed, created_at) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                (sym, ts, 100.0, 99.0, 95.0, 2.0, 1.0, trend_class,
                 notified, suppressed, ts))
        conn.commit()
        section = eb.build_early_breakout_review_section(
            conn, now_ms=base_ts + 4 * CANDLE_MS)
        self.assertIn('趨勢分組：順勢 1 次｜逆勢 2 次'
                      '（通知已過濾 2 次）｜未分類 1 次', section)
        self.assertIn('BBB-USDT-SWAP', section)
        self.assertIn('逆勢（通知已過濾）', section)
        conn.close()

    def test_message_trend_line(self):
        rows = make_candles(wld_like_specs())
        m = eb.evaluate_early_breakout(
            rows, now_ms=rows[-1]['close_ms'] + 1)
        # 無分組欄位時訊息維持原格式（無趨勢行）。
        self.assertNotIn('趨勢分組',
                         eb.build_early_breakout_message('WLD', m))
        m.update({'trend_class': 'trend', 'ema50_1h': 0.20,
                  'ema50_dist_pct': 13.8})
        text = eb.build_early_breakout_message('WLD-USDT-SWAP', m)
        self.assertIn('趨勢分組：順勢（觸發收盤在 1h EMA50 上方 '
                      '+13.80%）', text)
        self.assertIn('累積 100 次觸發後', text)


class ScanIntegrationTests(unittest.TestCase):
    """scan_once 整合：啟用時觸發寫 DB＋發訊息；停用時全無。"""

    @classmethod
    def setUpClass(cls):
        import worker
        cls.worker = worker

    def _run_scan(self, enabled, fresh=True, hourly_close=0.20,
                  filter_counter=None, hourly_fail=False,
                  hourly_bars=100, shadow_notify=True):
        import time as _time

        import pandas as pd
        w = self.worker
        tmp = tempfile.TemporaryDirectory()
        db = Path(tmp.name) / 'scan.sqlite3'
        specs = wld_like_specs()
        if fresh:
            # 觸發根收盤貼近現在，過 worker 的新鮮度守門。
            start = (int(_time.time() * 1000) // CANDLE_MS) * CANDLE_MS \
                - len(specs) * CANDLE_MS
            rows = make_candles(specs, start=start)
        else:
            rows = make_candles(specs)

        def df_of(specs_rows):
            return pd.DataFrame([{
                'open_ms': r['open_ms'], 'open': r['open'],
                'high': r['high'], 'low': r['low'], 'close': r['close'],
                'volume': 1.0, 'quote_volume': r['quote_volume'],
                'close_ms': r['close_ms'],
            } for r in specs_rows])

        d15 = df_of(rows)
        flat = df_of(make_candles(
            [(100.0, 100.5, 99.5, 1000.0)] * 110))
        # 標的 1h K 線：收盤固定 hourly_close，EMA50 即該值；
        # 預設 0.20 < 觸發收盤 0.2276 → 順勢。hourly_close
        # 設 0.30 → 逆勢。
        trigger_ts = rows[-1]['close_ms']
        hourly = pd.DataFrame([{
            'open_ms': trigger_ts - (hourly_bars - i) * 3600000,
            'open': hourly_close, 'high': hourly_close,
            'low': hourly_close, 'close': hourly_close,
            'volume': 1.0, 'quote_volume': 1000.0,
            'close_ms': trigger_ts - (hourly_bars - 1 - i) * 3600000,
        } for i in range(hourly_bars)])

        def fake_candles(venue, symbol, interval, limit=220):
            if interval == '15m':
                return d15
            if interval == '1h' and symbol == 'WLD-USDT-SWAP':
                if hourly_fail and limit >= 300:
                    raise RuntimeError('no hourly candles')
                return hourly
            return flat

        sent = []
        orig = {name: getattr(w, name) for name in
                ('DB', 'candles', 'okx_universe', 'equity_universe',
                 'derivatives', 'telegram', 'telegram_photo',
                 'EARLY_BREAKOUT_ENABLED', 'SIGNAL_CHART_ENABLED',
                 'EARLY_BREAKOUT_FILTER_COUNTER_TREND')}
        try:
            w.DB = db
            w.candles = fake_candles
            w.okx_universe = lambda: ['WLD-USDT-SWAP']
            w.equity_universe = lambda venue: ([], [])
            w.derivatives = lambda *a, **k: (0.01, 0.0001, 0.01, 0.5, {})
            w.telegram = lambda msg, kind='notice': sent.append(
                (msg, kind))
            w.telegram_photo = lambda *a, **k: None
            w.EARLY_BREAKOUT_ENABLED = enabled
            w.SIGNAL_CHART_ENABLED = False
            if filter_counter is not None:
                w.EARLY_BREAKOUT_FILTER_COUNTER_TREND = filter_counter
            w.init_db()
            if enabled:
                with sqlite3.connect(db, timeout=30) as conn:
                    eb.init_early_breakout(conn)
            # 降噪（2026-12-25）：影子推播預設關，本整合測試
            # 預設明示開啟以驗證推播路徑；shadow_notify=False
            # 驗證降噪時只記帳不推播。
            import os as _os
            from unittest import mock as _mock
            _env = {'SHADOW_NOTIFY_EARLY_BREAKOUT':
                    '1' if shadow_notify else '0'}
            with _mock.patch.dict(_os.environ, _env):
                stats = w.scan_once()
            eb_rows = []
            if enabled:
                with sqlite3.connect(db, timeout=30) as conn:
                    eb_rows = conn.execute(
                        'SELECT symbol, notified, trend_class, '
                        'notify_suppressed FROM '
                        'early_breakout_log').fetchall()
            return stats, sent, eb_rows, db
        finally:
            for name, value in orig.items():
                setattr(w, name, value)
            tmp.cleanup()

    def test_enabled_scan_triggers_and_records(self):
        stats, sent, eb_rows, _db = self._run_scan(True)
        self.assertEqual(stats.get('early_breakout'), 1)
        self.assertEqual(eb_rows,
                         [('WLD-USDT-SWAP', 1, 'trend', 0)])
        eb_msgs = [m for m, k in sent if k == 'early_breakout']
        self.assertEqual(len(eb_msgs), 1)
        self.assertIn('早期突破觀察', eb_msgs[0])
        self.assertIn('趨勢分組：順勢', eb_msgs[0])

    def test_counter_trend_scan_suppresses_notification(self):
        # 1h EMA50=0.30 > 觸發收盤 0.2276 → 逆勢：不發
        # Telegram，但照常記帳（影子記錄不中斷）。
        stats, sent, eb_rows, _db = self._run_scan(
            True, hourly_close=0.30, filter_counter=True)
        self.assertEqual(stats.get('early_breakout'), 1)
        self.assertEqual(eb_rows, [('WLD-USDT-SWAP', 0,
                                    'counter_trend', 1)])
        self.assertEqual([m for m, k in sent if k == 'early_breakout'],
                         [])

    def test_counter_trend_notified_when_filter_off(self):
        stats, sent, eb_rows, _db = self._run_scan(
            True, hourly_close=0.30, filter_counter=False)
        self.assertEqual(stats.get('early_breakout'), 1)
        self.assertEqual(eb_rows, [('WLD-USDT-SWAP', 1,
                                    'counter_trend', 0)])
        eb_msgs = [m for m, k in sent if k == 'early_breakout']
        self.assertEqual(len(eb_msgs), 1)
        self.assertIn('趨勢分組：逆勢', eb_msgs[0])

    def test_counter_trend_notified_by_default(self):
        # 2026-12-25 定案恢復逆勢通知：不覆寫 env 常數時
        # （模組預設關閉）逆勢觸發照常發 Telegram，分組
        # 照常記錄、notify_suppressed=0。
        self.assertFalse(eb.EARLY_BREAKOUT_FILTER_COUNTER_TREND)
        stats, sent, eb_rows, _db = self._run_scan(
            True, hourly_close=0.30)
        self.assertEqual(stats.get('early_breakout'), 1)
        self.assertEqual(eb_rows, [('WLD-USDT-SWAP', 1,
                                    'counter_trend', 0)])
        eb_msgs = [m for m, k in sent if k == 'early_breakout']
        self.assertEqual(len(eb_msgs), 1)
        self.assertIn('趨勢分組：逆勢', eb_msgs[0])

    def test_ema50_missing_notifies_as_trend(self):
        # 1h 抓取失敗 → unknown，fail-open 照常通知。
        stats, sent, eb_rows, _db = self._run_scan(
            True, hourly_fail=True)
        self.assertEqual(stats.get('early_breakout'), 1)
        self.assertEqual(eb_rows,
                         [('WLD-USDT-SWAP', 1, 'unknown', 0)])
        eb_msgs = [m for m, k in sent if k == 'early_breakout']
        self.assertEqual(len(eb_msgs), 1)
        self.assertIn('EMA50 資料不足', eb_msgs[0])

    def test_ema50_insufficient_bars_notifies_as_trend(self):
        # 已收盤 1h 根數 < 60 → unknown，照常通知。
        stats, sent, eb_rows, _db = self._run_scan(
            True, hourly_close=0.30, hourly_bars=59)
        self.assertEqual(stats.get('early_breakout'), 1)
        self.assertEqual(eb_rows,
                         [('WLD-USDT-SWAP', 1, 'unknown', 0)])
        self.assertEqual(
            len([m for m, k in sent if k == 'early_breakout']), 1)

    def test_stale_candles_do_not_trigger(self):
        stats, sent, eb_rows, _db = self._run_scan(True, fresh=False)
        self.assertEqual(stats.get('early_breakout'), 0)
        self.assertEqual(eb_rows, [])
        self.assertEqual([m for m, k in sent if k == 'early_breakout'],
                         [])

    def test_disabled_scan_writes_nothing(self):
        stats, sent, _eb_rows, db = self._run_scan(False)
        self.assertNotIn('early_breakout', stats)
        self.assertEqual([m for m, k in sent if k == 'early_breakout'],
                         [])


if __name__ == '__main__':
    unittest.main()
