"""可操作計畫層（影子驗證）測試（2026-12-25）。

合成觸發與 15m K 線驗證：四通道確認條件、失效優先、逾時
作廢、共振評分（單通道必 B、兩通道+品質達 A）、計畫計算
多空鏡像、A 級冷卻、攝取去重與共振窗、紙上獨立 tier
結算與合計口徑隔離、評估門檻判定。
"""
import sqlite3
import unittest

import actionable_plan as ap
import paper_exec as pe

CANDLE_MS = 15 * 60 * 1000
T0 = (1_700_000_000_000 // CANDLE_MS) * CANDLE_MS


def bars(specs, start=T0):
    """specs: (close, high, low) 序列，觸發後逐根。"""
    rows = []
    prev = specs[0][0]
    for i, (close, high, low) in enumerate(specs):
        open_ms = start + (i + 1) * CANDLE_MS
        rows.append({'open_ms': open_ms,
                     'close_ms': open_ms + CANDLE_MS - 1,
                     'open': prev, 'high': high, 'low': low,
                     'close': close})
        prev = close
    return rows


def pending(channel, **kw):
    base = {'channel': channel, 'symbol': 'WLD',
            'inst_id': 'WLD-USDT-SWAP', 'direction': '偏多',
            'trigger_ts': T0, 'trigger_price': 0.2573,
            'ref_level': None, 'ref_low': 0.2517, 'ema50': 0.2582}
    base.update(kw)
    return base


class ConfirmationTests(unittest.TestCase):
    def test_capitulation_ema50_reclaim(self):
        r = ap.evaluate_confirmation(
            pending('capitulation'), bars([(0.2590, 0.2600, 0.2550)]))
        self.assertEqual(r['status'], 'CONFIRMED')
        self.assertIn('EMA50', r['reason'])

    def test_capitulation_higher_low(self):
        # 未站上 EMA50，但回測低點不破且收盤高於觸發價。
        r = ap.evaluate_confirmation(
            pending('capitulation'), bars([(0.2578, 0.2580, 0.2520)]))
        self.assertEqual(r['status'], 'CONFIRMED')

    def test_invalidation_beats_confirmation(self):
        r = ap.evaluate_confirmation(
            pending('capitulation'), bars([(0.2500, 0.2590, 0.2490)]))
        self.assertEqual(r['status'], 'INVALIDATED')

    def test_early_breakout_retest_and_new_high(self):
        p = pending('early_breakout', trigger_price=100.0,
                    ref_level=99.0, ref_low=95.0, ema50=None)
        r = ap.evaluate_confirmation(p, bars([(99.5, 100.0, 99.1)]))
        self.assertEqual(r['status'], 'CONFIRMED')
        r2 = ap.evaluate_confirmation(p, bars([(101.0, 101.5, 100.2)]))
        self.assertEqual(r2['status'], 'CONFIRMED')

    def test_velocity_hold_zone(self):
        p = pending('velocity', trigger_price=105.0, ref_level=100.0,
                    ref_low=99.0, ema50=None)
        r = ap.evaluate_confirmation(p, bars([(103.0, 104.0, 100.5)]))
        self.assertEqual(r['status'], 'CONFIRMED')
        r2 = ap.evaluate_confirmation(p, bars([(98.0, 102.0, 97.0)]))
        self.assertEqual(r2['status'], 'INVALIDATED')

    def test_accumulation_breakout_proxy(self):
        p = pending('accumulation', trigger_price=100.0,
                    ref_level=100.5, ref_low=97.0, ema50=None)
        r = ap.evaluate_confirmation(p, bars([(100.6, 101.0, 100.0)]))
        self.assertEqual(r['status'], 'CONFIRMED')

    def test_expired_after_confirm_bars(self):
        p = pending('accumulation', trigger_price=100.0,
                    ref_level=100.5, ref_low=97.0, ema50=None)
        flat = bars([(100.1, 100.3, 99.9)] * 4)
        r = ap.evaluate_confirmation(p, flat)
        self.assertEqual(r['status'], 'EXPIRED')

    def test_waiting_before_window_full(self):
        p = pending('accumulation', trigger_price=100.0,
                    ref_level=100.5, ref_low=97.0, ema50=None)
        r = ap.evaluate_confirmation(p, bars([(100.1, 100.3, 99.9)]))
        self.assertEqual(r['status'], 'WAITING')


class ResonanceTests(unittest.TestCase):
    def test_single_channel_always_b(self):
        events = [{'channel': 'capitulation', 'quality_bonus': 2.0}]
        score, channels = ap.resonance_score(events)
        self.assertEqual(score, 3.0)
        self.assertEqual(ap.grade_for(score, confirmed=True), 'B')

    def test_two_channels_plus_quality_is_a(self):
        events = [{'channel': 'capitulation', 'quality_bonus': 2.0},
                  {'channel': 'accumulation', 'quality_bonus': 1.0}]
        score, channels = ap.resonance_score(events)
        # 通道分 3 + 品質分上限 2 = 5
        self.assertEqual(score, 5.0)
        self.assertEqual(channels, ['accumulation', 'capitulation'])
        self.assertEqual(ap.grade_for(score, confirmed=True), 'A')
        self.assertEqual(ap.grade_for(score, confirmed=False), 'B')

    def test_two_channels_no_quality_is_b(self):
        events = [{'channel': 'velocity', 'quality_bonus': 0},
                  {'channel': 'early_breakout', 'quality_bonus': 0}]
        score, _ = ap.resonance_score(events)
        self.assertEqual(score, 3.0)
        self.assertEqual(ap.grade_for(score, confirmed=True), 'B')

    def test_quality_bonus_rules(self):
        self.assertEqual(ap.quality_bonus(
            'capitulation', {'rvol_5m': 40, 'rebound_pct': 2.22}), 2.0)
        self.assertEqual(ap.quality_bonus(
            'early_breakout', {'rvol': 2.0, 'trend_class': 'trend'}), 1.0)
        self.assertEqual(ap.quality_bonus(
            'accumulation', {'score': 9}), 2.0)
        self.assertEqual(ap.quality_bonus('velocity', {}), 0.0)


class PlanTests(unittest.TestCase):
    def test_long_plan_math(self):
        plan = ap.build_plan('WLD', '偏多', 0.2573, 0.2504)
        self.assertAlmostEqual(plan['tp1'], 0.2573 + 0.0069, places=6)
        self.assertAlmostEqual(plan['tp2'], 0.2573 + 2 * 0.0069, places=6)
        self.assertAlmostEqual(plan['risk_pct'], 0.0069 / 0.2573 * 100,
                               places=4)
        self.assertAlmostEqual(
            plan['example_notional_usdt'],
            25.0 / (plan['risk_pct'] / 100.0), places=4)
        self.assertLess(plan['entry_zone_low'], plan['entry'])

    def test_short_plan_mirror(self):
        plan = ap.build_plan('BTC', '偏空', 100.0, 103.0)
        self.assertEqual(plan['tp1'], 97.0)
        self.assertEqual(plan['tp2'], 94.0)
        self.assertGreater(plan['entry_zone_high'], plan['entry'])

    def test_bad_geometry_none(self):
        self.assertIsNone(ap.build_plan('WLD', '偏多', 100.0, 101.0))
        self.assertIsNone(ap.build_plan('WLD', '偏空', 100.0, 99.0))
        self.assertIsNone(ap.build_plan('WLD', '偏多', 0, -1))

    def test_message_marks_shadow(self):
        plan = ap.build_plan('WLD', '偏多', 0.2573, 0.2504)
        text = ap.build_plan_message(plan, 5, ['capitulation',
                                               'accumulation'],
                                     '收盤站上 EMA50')
        self.assertIn('影子驗證，非進場指令', text)
        self.assertIn('actionable_shadow', text)
        self.assertIn('TP2', text)


class IngestAndProcessTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        ap.init_actionable_plan(self.conn)
        pe.init_paper(self.conn)
        self.conn.execute(
            'CREATE TABLE velocity_triggers (id INTEGER PRIMARY KEY,'
            'symbol TEXT,inst_id TEXT,trigger_type TEXT,'
            'trigger_ts INTEGER,trigger_close REAL,change_5m_pct REAL,'
            'rvol_5m REAL,change_15m_pct REAL,rvol_15m REAL,'
            'ema50_dist_pct REAL,low_24h REAL,rebound_pct REAL)')
        self.conn.execute(
            'CREATE TABLE accum_alerts (id INTEGER PRIMARY KEY,'
            'symbol TEXT,inst_id TEXT,alert_ts INTEGER,price REAL,'
            'score INTEGER,range_width_24h_pct REAL,'
            'ema50_dist_pct REAL,notified INTEGER)')
        self.conn.commit()

    def _wld_capitulation(self, ts=T0):
        self.conn.execute(
            'INSERT INTO velocity_triggers VALUES '
            "(1,'WLD','WLD-USDT-SWAP','capitulation',?,0.2573,"
            '-1.0,40.0,NULL,NULL,-0.33,0.2517,2.22)', (ts,))
        self.conn.commit()

    def _wld_accumulation(self, ts=T0):
        self.conn.execute(
            'INSERT INTO accum_alerts VALUES '
            "(1,'WLD','WLD-USDT-SWAP',?,0.2550,8,6.0,-0.5,1)",
            (ts,))
        self.conn.commit()

    def test_ingest_dedupe_and_window(self):
        self._wld_capitulation()
        self.assertEqual(ap.ingest_triggers(self.conn, now_ms=T0 + 1000), 1)
        self.assertEqual(ap.ingest_triggers(self.conn, now_ms=T0 + 2000), 0)
        # 共振窗外觸發不攝取
        self.conn.execute(
            'INSERT INTO velocity_triggers VALUES '
            "(2,'OLD','OLD-USDT-SWAP','capitulation',?,1.0,"
            '0,5.0,NULL,NULL,0,0.9,1.5)',
            (T0 - 7 * 3600 * 1000,))
        self.conn.commit()
        self.assertEqual(ap.ingest_triggers(self.conn, now_ms=T0 + 3000), 0)

    def test_single_channel_confirmed_b_no_notify(self):
        self._wld_capitulation()
        ap.ingest_triggers(self.conn, now_ms=T0 + 1000)
        notified = []
        summary = ap.process_pending(
            self.conn,
            fetch_bars=lambda inst: bars([(0.2590, 0.2600, 0.2550)]),
            notify_plan=lambda t, p, pend: notified.append(t) or True,
            now_ms=T0 + CANDLE_MS)
        self.assertEqual(summary['confirmed_b'], ['WLD'])
        self.assertEqual(notified, [])
        self.assertIn('WLD', ap.b_digest_line(
            self.conn, now_ms=T0 + CANDLE_MS))

    def test_resonance_confirmed_a_notifies_and_opens_paper(self):
        self._wld_capitulation()
        self._wld_accumulation()
        ap.ingest_triggers(self.conn, now_ms=T0 + 1000)
        notified = []
        summary = ap.process_pending(
            self.conn,
            fetch_bars=lambda inst: bars([(0.2590, 0.2600, 0.2550)]),
            notify_plan=lambda t, p, pend: notified.append((t, p)) or True,
            now_ms=T0 + CANDLE_MS)
        # 竭盡確認即 A（共振已成立）；蓄勢 pending 隨後確認但
        # A 冷卻已消耗，降 B 不重複推播。
        self.assertEqual(summary['confirmed_a'], ['WLD'])
        self.assertEqual(len(notified), 1)
        self.assertIn('影子驗證', notified[0][0])
        row = self.conn.execute(
            "SELECT tier,status FROM paper_trades").fetchall()
        self.assertEqual(row, [('actionable_shadow', 'OPEN')])

    def test_a_cooldown_suppresses_second(self):
        self._wld_capitulation()
        self._wld_accumulation()
        ap.ingest_triggers(self.conn, now_ms=T0 + 1000)
        ap.process_pending(
            self.conn,
            fetch_bars=lambda inst: bars([(0.2590, 0.2600, 0.2550)]),
            notify_plan=lambda t, p, pend: True,
            now_ms=T0 + CANDLE_MS)
        self.assertFalse(ap.a_cooldown_ok(
            self.conn, 'WLD', T0 + 2 * CANDLE_MS))
        self.assertTrue(ap.a_cooldown_ok(
            self.conn, 'WLD', T0 + 13 * 3600 * 1000))

    def test_expired_pending_recorded(self):
        self._wld_accumulation()
        ap.ingest_triggers(self.conn, now_ms=T0 + 1000)
        flat = bars([(0.2555, 0.2560, 0.2540)] * 4)
        summary = ap.process_pending(
            self.conn, fetch_bars=lambda inst: flat,
            notify_plan=lambda t, p, pend: True,
            now_ms=T0 + 5 * CANDLE_MS)
        self.assertEqual(summary['expired'], ['WLD'])
        status = self.conn.execute(
            'SELECT status FROM actionable_pending').fetchone()[0]
        self.assertEqual(status, 'EXPIRED')


class StaleGuardTests(unittest.TestCase):
    """進場過期守門（2026-12-26 LIT 案例）：推播前現價偏離
    進場區或確認太舊，A 降 B 記 entry_stale、不推不開倉。"""

    def _plan(self):
        # LIT 案例幾何：基準 2.629、止損 2.46893（風險 6.09%）
        return ap.build_plan('LIT', '偏多', 2.629, 2.46893)

    def test_fresh_in_zone_ok(self):
        g = ap.stale_guard(self._plan(), 2.625, T0, T0 + 5 * 60 * 1000)
        self.assertTrue(g['ok'])
        self.assertIsNone(g['reason_code'])
        self.assertEqual(g['beyond_zone_pct'], 0.0)

    def test_spike_above_zone_stale(self):
        # 衝高 2.7067：超出進場區上緣約 +2.95% > 1.5% 門檻
        g = ap.stale_guard(self._plan(), 2.7067, T0,
                           T0 + 5 * 60 * 1000)
        self.assertFalse(g['ok'])
        self.assertEqual(g['reason_code'], 'entry_stale')
        self.assertEqual(g['detail'], 'price_deviation')
        self.assertGreater(g['beyond_zone_pct'], 1.5)

    def test_half_r_threshold_binds_small_risk(self):
        plan = ap.build_plan('WLD', '偏多', 100.0, 98.0)  # 風險 2%
        # 門檻 = min(1.5, 1.0) = 1.0；偏離邊緣 1.2% 即過期
        g = ap.stale_guard(plan, 101.2, T0, T0)
        self.assertFalse(g['ok'])
        self.assertAlmostEqual(g['threshold_pct'], 1.0)

    def test_old_confirm_stale_even_in_zone(self):
        g = ap.stale_guard(self._plan(), 2.625, T0,
                           T0 + 21 * 60 * 1000)
        self.assertFalse(g['ok'])
        self.assertEqual(g['detail'], 'confirm_age')

    def test_price_unavailable_fail_closed(self):
        g = ap.stale_guard(self._plan(), None, T0, T0)
        self.assertFalse(g['ok'])
        self.assertEqual(g['detail'], 'price_unavailable')

    def test_message_shows_times_and_live_price(self):
        plan = self._plan()
        plan.update({'trigger_ts': T0, 'confirm_ts': T0 + CANDLE_MS,
                     'live_price': 2.625, 'deviation_pct': -0.15})
        text = ap.build_plan_message(
            plan, 5, ['capitulation', 'velocity'], '回踩不破觸發區')
        self.assertIn('觸發 ', text)
        self.assertIn('推播現價 2.625', text)
        self.assertIn('距基準 -0.15%', text)


class StaleGuardProcessTests(unittest.TestCase):
    def setUp(self):
        IngestAndProcessTests.setUp(self)

    _wld_capitulation = IngestAndProcessTests._wld_capitulation
    _wld_accumulation = IngestAndProcessTests._wld_accumulation
    def test_price_deviation_downgrades_a_to_b(self):
        self._wld_capitulation()
        self._wld_accumulation()
        ap.ingest_triggers(self.conn, now_ms=T0 + 1000)
        notified = []
        summary = ap.process_pending(
            self.conn,
            fetch_bars=lambda inst: bars([(0.2590, 0.2600, 0.2550)]),
            notify_plan=lambda t, p, pend: notified.append(t) or True,
            fetch_price=lambda inst: 0.2590 * 1.03,
            now_ms=T0 + CANDLE_MS)
        self.assertEqual(summary['confirmed_a'], [])
        self.assertIn('WLD', summary['suppressed_stale'])
        self.assertEqual(notified, [])
        row = self.conn.execute(
            'SELECT grade,reason_code,notified,paper_trade_id '
            'FROM actionable_plans ORDER BY id LIMIT 1').fetchone()
        self.assertEqual(row, ('B', 'entry_stale', 0, None))
        self.assertEqual(self.conn.execute(
            'SELECT COUNT(*) FROM paper_trades').fetchone()[0], 0)
        self.assertIn('entry_stale', ap.b_digest_line(
            self.conn, now_ms=T0 + CANDLE_MS))

    def test_late_ingested_old_confirm_downgrades(self):
        # 觸發 2 小時前、確認根早已收盤，現在才攝取處理：
        # 基準價回溯，守門以 confirm_age 降 B。
        self._wld_capitulation()
        self._wld_accumulation()
        late = T0 + 2 * 3600 * 1000
        ap.ingest_triggers(self.conn, now_ms=late)
        notified = []
        summary = ap.process_pending(
            self.conn,
            fetch_bars=lambda inst: bars([(0.2590, 0.2600, 0.2550)]),
            notify_plan=lambda t, p, pend: notified.append(t) or True,
            fetch_price=lambda inst: 0.2590,
            now_ms=late)
        self.assertEqual(summary['confirmed_a'], [])
        self.assertIn('WLD', summary['suppressed_stale'])
        self.assertEqual(notified, [])

    def test_fresh_a_still_notifies_with_live_price(self):
        self._wld_capitulation()
        self._wld_accumulation()
        ap.ingest_triggers(self.conn, now_ms=T0 + 1000)
        notified = []
        summary = ap.process_pending(
            self.conn,
            fetch_bars=lambda inst: bars([(0.2590, 0.2600, 0.2550)]),
            notify_plan=lambda t, p, pend: notified.append(t) or True,
            fetch_price=lambda inst: 0.2595,
            now_ms=T0 + CANDLE_MS)
        self.assertEqual(summary['confirmed_a'], ['WLD'])
        self.assertIn('推播現價', notified[0])
        row = self.conn.execute(
            "SELECT reason_code,live_price FROM actionable_plans "
            "WHERE grade='A'").fetchone()
        self.assertEqual(row, (None, 0.2595))

    def test_existing_db_columns_migrated(self):
        conn = sqlite3.connect(':memory:')
        conn.execute(
            'CREATE TABLE actionable_plans (id INTEGER PRIMARY KEY,'
            'symbol TEXT,inst_id TEXT,direction TEXT,grade TEXT,'
            'score REAL,channels TEXT,entry REAL,entry_zone_low REAL,'
            'entry_zone_high REAL,stop REAL,tp1 REAL,tp2 REAL,'
            'risk_pct REAL,confirm_ts INTEGER,notified INTEGER,'
            'paper_trade_id INTEGER,created_at INTEGER)')
        ap.init_actionable_plan(conn)
        cols = {r[1] for r in conn.execute(
            'PRAGMA table_info(actionable_plans)')}
        self.assertTrue({'reason_code', 'live_price',
                         'deviation_pct', 'trigger_ts'} <= cols)


class PaperTierTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        pe.init_paper(self.conn)

    def _open_actionable(self):
        r = {'direction': '偏多', 'price': 100.0, 'stop': 97.0,
             'target': 106.0, 't': T0, 'candle': None,
             'funding': None}
        plan = pe.plan_paper_trade(self.conn, 'OKX', 'WLD-USDT-SWAP',
                                   r, tier=pe.TIER_ACTIONABLE)
        self.assertTrue(plan['executable'], plan)
        # 風險 0.25% × 10,000 = 25 USDT
        self.assertAlmostEqual(plan['position']['risk_usdt'], 25.0,
                               places=4)
        return pe.open_paper_trade(self.conn, 'OKX', 'WLD-USDT-SWAP',
                                   r, plan, tier=pe.TIER_ACTIONABLE)

    def test_actionable_settles_separately(self):
        self._open_actionable()
        settle_bars = bars([(106.5, 107.0, 100.5)])
        pe.settle_paper(self.conn, 'OKX', 'WLD-USDT-SWAP', settle_bars)
        row = self.conn.execute(
            'SELECT tier,status,outcome,net_r FROM paper_trades'
        ).fetchone()
        self.assertEqual(row[0], 'actionable_shadow')
        self.assertEqual(row[1], 'CLOSED')
        self.assertEqual(row[2], 'TP')
        self.assertGreater(row[3], 1.5)
        # 合計口徑（強訊號+候選）不受影子層污染
        from datetime import datetime, timezone
        state = pe.risk_state(self.conn, datetime.now(timezone.utc))
        self.assertEqual(state['month_net_usdt'], 0.0)
        self.assertGreater(
            state['tiers'][pe.TIER_ACTIONABLE]['month_net_usdt'], 0)

    def test_evaluation_verdicts(self):
        ap.init_actionable_plan(self.conn)
        ev = ap.evaluation_status(self.conn)
        self.assertEqual(ev['settled'], 0)
        self.assertIn('樣本累積中', ev['verdict'])
        # 灌入 40 筆結算（平均 +0.5R、勝率 50%）→ 升級討論
        for i in range(40):
            net_r = 1.5 if i % 2 == 0 else -0.5
            self.conn.execute(
                'INSERT INTO paper_trades (venue,symbol,direction,'
                'entry,stop,status,net_r,tier) VALUES '
                "('OKX','WLD-USDT-SWAP','偏多',100,97,'CLOSED',?,"
                "'actionable_shadow')", (net_r,))
        self.conn.commit()
        ev = ap.evaluation_status(self.conn)
        self.assertEqual(ev['settled'], 40)
        self.assertIn('升級討論', ev['verdict'])


if __name__ == '__main__':
    unittest.main()
