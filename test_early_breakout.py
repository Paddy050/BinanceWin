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


class ScanIntegrationTests(unittest.TestCase):
    """scan_once 整合：啟用時觸發寫 DB＋發訊息；停用時全無。"""

    @classmethod
    def setUpClass(cls):
        import worker
        cls.worker = worker

    def _run_scan(self, enabled, fresh=True):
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

        def fake_candles(venue, symbol, interval, limit=220):
            return d15 if interval == '15m' else flat

        sent = []
        orig = {name: getattr(w, name) for name in
                ('DB', 'candles', 'okx_universe', 'equity_universe',
                 'derivatives', 'telegram', 'telegram_photo',
                 'EARLY_BREAKOUT_ENABLED', 'SIGNAL_CHART_ENABLED')}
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
            w.init_db()
            if enabled:
                with sqlite3.connect(db, timeout=30) as conn:
                    eb.init_early_breakout(conn)
            stats = w.scan_once()
            eb_rows = []
            if enabled:
                with sqlite3.connect(db, timeout=30) as conn:
                    eb_rows = conn.execute(
                        'SELECT symbol, notified FROM '
                        'early_breakout_log').fetchall()
            return stats, sent, eb_rows, db
        finally:
            for name, value in orig.items():
                setattr(w, name, value)
            tmp.cleanup()

    def test_enabled_scan_triggers_and_records(self):
        stats, sent, eb_rows, _db = self._run_scan(True)
        self.assertEqual(stats.get('early_breakout'), 1)
        self.assertEqual(eb_rows, [('WLD-USDT-SWAP', 1)])
        eb_msgs = [m for m, k in sent if k == 'early_breakout']
        self.assertEqual(len(eb_msgs), 1)
        self.assertIn('早期突破觀察', eb_msgs[0])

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
