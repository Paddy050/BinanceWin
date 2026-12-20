"""紙上執行層測試（2026-12-18 Phase 1）。

覆蓋：倉位計算、強平縮倉／否決、成本折算 R、單日停手、月上限
雙口徑、同方向上限、禁止加倉跳過、結算（止損優先／跳空／強平／
24H 到期）、資金費、手動否決旗標、週檢討產出。不連網路、不下單。
"""
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone

import paper_exec
from paper_exec import (
    REASON_ALREADY_OPEN, REASON_DAILY_STOP, REASON_LIQ_COOLOFF,
    REASON_LIQ_DISTANCE, REASON_MAX_SAME_DIR, REASON_MONTHLY_CAP_GROSS,
    REASON_MONTHLY_CAP_NET, REASON_TOO_SMALL, REASON_VETO,
    build_weekly_review, close_paper_trade_manual, estimate_costs_r,
    init_paper, liquidation_price, open_paper_trade, paper_plan_block,
    paper_status_line, plan_paper_trade, plan_position, register_veto,
    risk_state, settle_paper, settle_position)

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)  # 台北 20:00
T0 = int(NOW.timestamp() * 1000)


def fresh_conn():
    conn = sqlite3.connect(':memory:')
    init_paper(conn)
    return conn


def strong_row(**overrides):
    row = {
        'direction': '偏多', 'grade': '強訊號', 'score': 100,
        'price': 100.0, 'stop': 98.0, 'target': 104.0, 'atr': 1.3333,
        'room_r': 2.5, 'funding': 0.0001, 't': T0,
        'candle': NOW.isoformat(), 'retest': False,
        'v2': {'regime_label': '空頭', 'expected_r': 0.05,
               'confirmations': 3, 'room_r': 2.5},
    }
    row.update(overrides)
    return row


def open_trade(conn, symbol='BTC-USDT-SWAP', direction='偏多', **kw):
    r = strong_row(direction=direction, **kw)
    plan = plan_paper_trade(conn, 'OKX', symbol, r, now=NOW)
    assert plan['executable'], plan
    return open_paper_trade(conn, 'OKX', symbol, r, plan, now=NOW)


def insert_closed(conn, pnl, net_r, closed_at, outcome='SL',
                  direction='偏多', symbol='BTC-USDT-SWAP'):
    conn.execute(
        'INSERT INTO paper_trades (venue,symbol,direction,signal_t,entry,'
        'stop,target,notional_usdt,risk_usdt,risk_pct,status,outcome,'
        'net_r,gross_r,pnl_usdt,opened_utc,closed_utc) '
        "VALUES ('OKX',?,?,?,100,98,104,2500,50,2.0,'CLOSED',?,?,?,"
        '?,?,?)',
        (symbol, direction, T0, outcome, net_r, net_r, pnl,
         closed_at.isoformat(), closed_at.isoformat()))
    conn.commit()


def bar(offset_min, o, h, l, c):
    close_ms = T0 + offset_min * 60000
    return {'open_ms': close_ms - 900000 + 1, 'close_ms': close_ms,
            'open': o, 'high': h, 'low': l, 'close': c}


class TestSizing(unittest.TestCase):
    def test_basic_sizing(self):
        # 帳戶 10000、風險 0.5% → 50 USDT；止損距離 2% → 倉位 2500。
        pos, reason = plan_position(100.0, 98.0, '偏多')
        self.assertIsNone(reason)
        self.assertAlmostEqual(pos['risk_usdt'], 50.0)
        self.assertAlmostEqual(pos['notional_usdt'], 2500.0)
        self.assertAlmostEqual(pos['stop_dist_pct'], 2.0)
        # 強平距離 >= 3×止損距離
        self.assertGreaterEqual(pos['liq_mult'], 3.0)
        self.assertFalse(pos['shrunk'])

    def test_short_sizing(self):
        pos, reason = plan_position(100.0, 102.0, '偏空')
        self.assertIsNone(reason)
        self.assertGreater(pos['liq_price'], 100.0)
        self.assertGreaterEqual(pos['liq_mult'], 3.0)

    def test_liquidation_price_math(self):
        # 10 倍槓桿、mmr 0.5% → 距離 9.5%
        self.assertAlmostEqual(liquidation_price(100.0, '偏多', 10.0), 90.5)
        self.assertAlmostEqual(liquidation_price(100.0, '偏空', 10.0), 109.5)
        # 槓桿高到距離 <=0 → None
        self.assertIsNone(liquidation_price(100.0, '偏多', 500.0))

    def test_margin_cap_shrinks(self):
        # 止損距離 0.2%：需要 lev <= 1/(0.006+0.005)=90.9，但上限 20
        # → 保證金 = 25000/20=1250 < 上限 2500，不縮。
        # 止損距離 2%、槓桿上限改 5：保證金 500，不縮。
        # 用極小保證金上限觸發縮倉：
        pos, reason = plan_position(100.0, 98.0, '偏多', max_margin_pct=1.0)
        self.assertIsNone(reason)
        self.assertTrue(pos['shrunk'])
        self.assertAlmostEqual(pos['margin_usdt'], 100.0)
        self.assertLess(pos['risk_usdt'], 50.0)

    def test_too_small_veto(self):
        pos, reason = plan_position(100.0, 98.0, '偏多', max_margin_pct=0.01)
        self.assertIsNone(pos)
        self.assertEqual(reason, REASON_TOO_SMALL)

    def test_liq_distance_impossible_veto(self):
        # 止損距離 40%：需要強平距離 120% > 100%，1 倍槓桿也不行。
        pos, reason = plan_position(100.0, 60.0, '偏多')
        self.assertIsNone(pos)
        self.assertEqual(reason, REASON_LIQ_DISTANCE)

    def test_bad_geometry(self):
        pos, reason = plan_position(100.0, 101.0, '偏多')
        self.assertIsNone(pos)
        self.assertEqual(reason, 'bad_signal_geometry')


class TestCosts(unittest.TestCase):
    def test_costs_in_r(self):
        # 止損距離 2%、單邊費 5bps、滑價 2bps、資金費 0.01%×3 期（多單付）
        costs = estimate_costs_r(2.0, funding_rate=0.0001, direction='偏多')
        self.assertAlmostEqual(costs['fees_pct'], 0.10)
        self.assertAlmostEqual(costs['slippage_pct'], 0.04)
        self.assertAlmostEqual(costs['funding_pct'], 0.03)
        self.assertAlmostEqual(costs['total_r'], 0.17 / 2.0)
        self.assertTrue(costs['funding_known'])

    def test_short_funding_income(self):
        costs = estimate_costs_r(2.0, funding_rate=0.0001, direction='偏空')
        self.assertAlmostEqual(costs['funding_pct'], -0.03)

    def test_missing_funding(self):
        costs = estimate_costs_r(2.0, funding_rate=None)
        self.assertEqual(costs['funding_pct'], 0.0)
        self.assertFalse(costs['funding_known'])


class TestRiskRules(unittest.TestCase):
    def test_daily_stop(self):
        conn = fresh_conn()
        insert_closed(conn, pnl=-100.0, net_r=-2.0, closed_at=NOW)
        plan = plan_paper_trade(conn, 'OKX', 'ETH-USDT-SWAP',
                                strong_row(), now=NOW)
        self.assertFalse(plan['executable'])
        self.assertEqual(plan['reason'], REASON_DAILY_STOP)

    def test_daily_stop_uses_taipei_day(self):
        conn = fresh_conn()
        # 台北昨日（UTC 12/17 15:00 = 台北 23:00 前一日）虧損不算今日。
        insert_closed(conn, pnl=-100.0, net_r=-2.0,
                      closed_at=datetime(2026, 12, 17, 15, 0,
                                         tzinfo=timezone.utc))
        plan = plan_paper_trade(conn, 'OKX', 'ETH-USDT-SWAP',
                                strong_row(), now=NOW)
        self.assertTrue(plan['executable'])

    def test_monthly_cap_net(self):
        conn = fresh_conn()
        insert_closed(conn, pnl=-500.0, net_r=-1.0,
                      closed_at=datetime(2026, 12, 5, tzinfo=timezone.utc))
        plan = plan_paper_trade(conn, 'OKX', 'ETH-USDT-SWAP',
                                strong_row(), now=NOW)
        self.assertEqual(plan['reason'], REASON_MONTHLY_CAP_NET)
        row = conn.execute(
            'SELECT value FROM paper_risk_state WHERE key LIKE '
            "'monthly_cap_trigger_%'").fetchone()
        self.assertEqual(row[0], REASON_MONTHLY_CAP_NET)

    def test_monthly_cap_gross(self):
        conn = fresh_conn()
        # 淨額為正（+100），但毛虧 600 已超上限 → 毛額口徑觸發。
        insert_closed(conn, pnl=700.0, net_r=3.0,
                      closed_at=datetime(2026, 12, 5, tzinfo=timezone.utc),
                      outcome='TP')
        insert_closed(conn, pnl=-600.0, net_r=-1.0,
                      closed_at=datetime(2026, 12, 6, tzinfo=timezone.utc))
        state = risk_state(conn, NOW)
        self.assertAlmostEqual(state['month_net_usdt'], 100.0)
        self.assertAlmostEqual(state['month_gross_loss_usdt'], 600.0)
        plan = plan_paper_trade(conn, 'OKX', 'ETH-USDT-SWAP',
                                strong_row(), now=NOW)
        self.assertEqual(plan['reason'], REASON_MONTHLY_CAP_GROSS)

    def test_max_same_direction(self):
        conn = fresh_conn()
        open_trade(conn, 'BTC-USDT-SWAP')
        open_trade(conn, 'ETH-USDT-SWAP')
        plan = plan_paper_trade(conn, 'OKX', 'SOL-USDT-SWAP',
                                strong_row(), now=NOW)
        self.assertEqual(plan['reason'], REASON_MAX_SAME_DIR)
        # 反方向不受影響
        plan2 = plan_paper_trade(
            conn, 'OKX', 'SOL-USDT-SWAP',
            strong_row(direction='偏空', stop=102.0, target=96.0), now=NOW)
        self.assertTrue(plan2['executable'])

    def test_no_averaging_skip(self):
        conn = fresh_conn()
        open_trade(conn, 'BTC-USDT-SWAP')
        plan = plan_paper_trade(conn, 'OKX', 'BTC-USDT-SWAP',
                                strong_row(), now=NOW)
        self.assertEqual(plan['reason'], REASON_ALREADY_OPEN)

    def test_liquidation_cooloff(self):
        conn = fresh_conn()
        insert_closed(conn, pnl=-50.0, net_r=-1.0, closed_at=NOW,
                      outcome='LIQ')
        plan = plan_paper_trade(conn, 'OKX', 'ETH-USDT-SWAP',
                                strong_row(), now=NOW)
        self.assertEqual(plan['reason'], REASON_LIQ_COOLOFF)
        later = NOW + timedelta(days=8)
        plan2 = plan_paper_trade(conn, 'OKX', 'ETH-USDT-SWAP',
                                 strong_row(t=int(later.timestamp() * 1000)),
                                 now=later)
        self.assertTrue(plan2['executable'])

    def test_manual_veto(self):
        conn = fresh_conn()
        register_veto(conn, 'OKX', 'BTC-USDT-SWAP', '偏多', NOW)
        plan = plan_paper_trade(conn, 'OKX', 'BTC-USDT-SWAP',
                                strong_row(), now=NOW)
        self.assertEqual(plan['reason'], REASON_VETO)
        # 否決已被消費，下一筆可開
        plan2 = plan_paper_trade(conn, 'OKX', 'BTC-USDT-SWAP',
                                 strong_row(), now=NOW)
        self.assertTrue(plan2['executable'])

    def test_veto_all_and_expiry(self):
        conn = fresh_conn()
        register_veto(conn, '*', '*', '*', NOW)
        plan = plan_paper_trade(conn, 'OKX', 'ETH-USDT-SWAP',
                                strong_row(), now=NOW)
        self.assertEqual(plan['reason'], REASON_VETO)
        # 過期否決不生效
        register_veto(conn, 'OKX', 'SOL-USDT-SWAP', '偏多',
                      NOW - timedelta(days=2))
        plan2 = plan_paper_trade(conn, 'OKX', 'SOL-USDT-SWAP',
                                 strong_row(), now=NOW)
        self.assertTrue(plan2['executable'])


class TestSettlement(unittest.TestCase):
    def _trade(self, **kw):
        trade = {'direction': '偏多', 'signal_t': T0, 'entry': 100.0,
                 'stop': 98.0, 'target': 104.0, 'liq_price': 94.0,
                 'funding_rate': 0.0, 'notional_usdt': 2500.0,
                 'risk_pct': 2.0}
        trade.update(kw)
        return trade

    def test_tp_settlement(self):
        result = settle_position(self._trade(),
                                 [bar(15, 100.5, 104.5, 100.0, 104.2)])
        self.assertEqual(result['outcome'], 'TP')
        self.assertAlmostEqual(result['gross_r'], 2.0)
        # 成本：費 0.10% + 滑價 0.04% = 0.14% → 0.07R
        self.assertAlmostEqual(result['net_r'], 2.0 - 0.07)
        self.assertAlmostEqual(result['pnl_usdt'], (4.0 - 0.14) / 100 * 2500)

    def test_stop_first_same_bar(self):
        # 同根同時觸及 SL 與 TP → SL 優先
        result = settle_position(self._trade(),
                                 [bar(15, 100.0, 105.0, 97.0, 102.0)])
        self.assertEqual(result['outcome'], 'SL')
        self.assertAlmostEqual(result['exit_price'], 98.0)

    def test_gap_through_stop(self):
        result = settle_position(self._trade(),
                                 [bar(15, 97.0, 97.5, 96.5, 97.2)])
        self.assertEqual(result['outcome'], 'SL')
        self.assertAlmostEqual(result['exit_price'], 97.0)

    def test_gap_through_liquidation(self):
        result = settle_position(self._trade(),
                                 [bar(15, 93.0, 93.5, 92.5, 93.2)])
        self.assertEqual(result['outcome'], 'LIQ')
        self.assertAlmostEqual(result['exit_price'], 94.0)
        self.assertLess(result['gross_r'], -1.0)

    def test_24h_expiry(self):
        bars = [bar(15 * i, 100.0, 101.0, 99.0, 100.5) for i in range(1, 97)]
        result = settle_position(self._trade(), bars)
        self.assertEqual(result['outcome'], '24H')
        self.assertAlmostEqual(result['exit_price'], 100.5)

    def test_not_settled_yet(self):
        result = settle_position(self._trade(),
                                 [bar(15, 100.0, 101.0, 99.0, 100.5)])
        self.assertIsNone(result)

    def test_funding_charge(self):
        # 持有跨 2 個 8h 期（16h 後達標），費率 0.01%：多單付 0.02%
        bars = [bar(15 * i, 100.0, 101.0, 99.0, 100.5) for i in range(1, 64)]
        bars.append(bar(15 * 64, 100.5, 104.5, 100.0, 104.2))
        result = settle_position(self._trade(funding_rate=0.0001), bars)
        self.assertEqual(result['outcome'], 'TP')
        self.assertEqual(result['funding_periods'], 2)
        self.assertAlmostEqual(result['funding_usdt'], 0.02 / 100 * 2500)

    def test_settle_paper_writes_and_notifies(self):
        conn = fresh_conn()
        tid = open_trade(conn)
        messages = []
        settled = settle_paper(conn, 'OKX', 'BTC-USDT-SWAP',
                               [bar(15, 100.5, 104.5, 100.0, 104.2)],
                               now=NOW, notify=messages.append)
        self.assertEqual(settled, 1)
        row = conn.execute(
            'SELECT status, outcome, net_r FROM paper_trades WHERE id=?',
            (tid,)).fetchone()
        self.assertEqual(row[0], 'CLOSED')
        self.assertEqual(row[1], 'TP')
        self.assertEqual(len(messages), 1)
        self.assertIn('紙上結算（模擬）', messages[0])

    def test_manual_close(self):
        conn = fresh_conn()
        tid = open_trade(conn)
        result = close_paper_trade_manual(conn, tid, 101.0, NOW)
        self.assertEqual(result['outcome'], 'MANUAL')
        self.assertAlmostEqual(result['gross_r'], 0.5)
        self.assertIsNone(close_paper_trade_manual(conn, tid, 101.0, NOW))

    # --- 2026-12-20 結算通知重複修復：通知恰好一次 ---------------------

    def _notified_flag(self, conn, tid):
        return conn.execute(
            'SELECT settle_notified FROM paper_trades WHERE id=?',
            (tid,)).fetchone()[0]

    def test_settle_twice_notifies_once(self):
        conn = fresh_conn()
        tid = open_trade(conn)
        messages = []
        bars = [bar(15, 100.5, 104.5, 100.0, 104.2)]
        settled = settle_paper(conn, 'OKX', 'BTC-USDT-SWAP', bars,
                               now=NOW, notify=messages.append)
        self.assertEqual(settled, 1)
        self.assertEqual(len(messages), 1)
        self.assertEqual(self._notified_flag(conn, tid), 1)
        # 重跑 settle（下一輪掃描）：不重複結算、不重複通知。
        settled2 = settle_paper(conn, 'OKX', 'BTC-USDT-SWAP', bars,
                                now=NOW + timedelta(minutes=15),
                                notify=messages.append)
        self.assertEqual(settled2, 0)
        self.assertEqual(len(messages), 1)

    def test_claim_is_single_winner(self):
        conn = fresh_conn()
        tid = open_trade(conn)
        settle_paper(conn, 'OKX', 'BTC-USDT-SWAP',
                     [bar(15, 100.5, 104.5, 100.0, 104.2)], now=NOW)
        self.assertTrue(
            paper_exec._claim_settle_notification(conn, tid))
        self.assertFalse(
            paper_exec._claim_settle_notification(conn, tid))

    def test_confirmed_notify_failure_released_and_swept_once(self):
        from telegram_send import TelegramDeliveryError

        conn = fresh_conn()
        tid = open_trade(conn)
        attempts = []

        def failing_notify(message):
            attempts.append(message)
            raise TelegramDeliveryError('confirmed failure')

        settled = settle_paper(conn, 'OKX', 'BTC-USDT-SWAP',
                               [bar(15, 100.5, 104.5, 100.0, 104.2)],
                               now=NOW, notify=failing_notify)
        self.assertEqual(settled, 1)
        self.assertEqual(len(attempts), 1)
        # 確認失敗釋放領取，等待補發掃描。
        self.assertEqual(self._notified_flag(conn, tid), 0)

        messages = []
        settled2 = settle_paper(conn, 'OKX', 'BTC-USDT-SWAP', [],
                                now=NOW + timedelta(minutes=15),
                                notify=messages.append)
        self.assertEqual(settled2, 0)
        self.assertEqual(len(messages), 1)
        self.assertIn('紙上結算（模擬）', messages[0])
        self.assertEqual(self._notified_flag(conn, tid), 1)

        # 補發成功後不再重複。
        settle_paper(conn, 'OKX', 'BTC-USDT-SWAP', [],
                     now=NOW + timedelta(minutes=30),
                     notify=messages.append)
        self.assertEqual(len(messages), 1)

    def test_uncertain_notify_failure_keeps_claim_no_resend(self):
        from telegram_send import TelegramDeliveryError

        conn = fresh_conn()
        tid = open_trade(conn)

        def uncertain_notify(message):
            raise TelegramDeliveryError('may be delivered', uncertain=True)

        settled = settle_paper(conn, 'OKX', 'BTC-USDT-SWAP',
                               [bar(15, 100.5, 104.5, 100.0, 104.2)],
                               now=NOW, notify=uncertain_notify)
        self.assertEqual(settled, 1)
        # 可能已送達：保留領取，補發掃描不得再發（重複通知成因）。
        self.assertEqual(self._notified_flag(conn, tid), 1)
        messages = []
        settle_paper(conn, 'OKX', 'BTC-USDT-SWAP', [],
                     now=NOW + timedelta(minutes=15),
                     notify=messages.append)
        self.assertEqual(messages, [])

    def test_manual_close_not_swept_for_telegram(self):
        conn = fresh_conn()
        tid = open_trade(conn)
        close_paper_trade_manual(conn, tid, 101.0, NOW)
        self.assertEqual(self._notified_flag(conn, tid), 1)
        messages = []
        settle_paper(conn, 'OKX', 'BTC-USDT-SWAP', [],
                     now=NOW + timedelta(minutes=15),
                     notify=messages.append)
        self.assertEqual(messages, [])

    def test_migration_backfills_closed_rows_as_notified(self):
        # 舊 schema（無 settle_notified）：已結算列遷移後視為已通知，
        # 補發掃描不得把歷史結算重送一次；OPEN 列維持 0。
        conn = sqlite3.connect(':memory:')
        conn.execute(
            'CREATE TABLE paper_trades (id INTEGER PRIMARY KEY '
            'AUTOINCREMENT, venue TEXT, symbol TEXT, direction TEXT, '
            'signal_t INTEGER, entry REAL, stop REAL, target REAL, '
            'liq_price REAL, funding_rate REAL, notional_usdt REAL, '
            'risk_pct REAL, status TEXT DEFAULT \'OPEN\', outcome TEXT, '
            'exit_price REAL, exit_ms INTEGER, gross_r REAL, net_r REAL, '
            'pnl_usdt REAL, fees_usdt REAL, slippage_usdt REAL, '
            'funding_usdt REAL, opened_utc TEXT, closed_utc TEXT, '
            "tier TEXT DEFAULT 'strong', guarantee INTEGER DEFAULT 0)")
        conn.execute(
            "INSERT INTO paper_trades (venue,symbol,direction,signal_t,"
            "entry,stop,target,notional_usdt,risk_pct,status,outcome,"
            "gross_r,net_r,pnl_usdt,opened_utc,closed_utc) VALUES "
            "('OKX','BTC-USDT-SWAP','偏多',?,100,98,104,2500,2.0,"
            "'CLOSED','SL',-1.0,-1.19,-14.8,?,?)",
            (T0, NOW.isoformat(), NOW.isoformat()))
        conn.execute(
            "INSERT INTO paper_trades (venue,symbol,direction,signal_t,"
            "entry,stop,target,notional_usdt,risk_pct,status) VALUES "
            "('OKX','BTC-USDT-SWAP','偏多',?,100,98,104,2500,2.0,'OPEN')",
            (T0,))
        conn.commit()
        init_paper(conn)
        flags = [r[0] for r in conn.execute(
            'SELECT settle_notified FROM paper_trades ORDER BY id')]
        self.assertEqual(flags, [1, 0])
        messages = []
        settle_paper(conn, 'OKX', 'BTC-USDT-SWAP', [],
                     now=NOW + timedelta(minutes=15),
                     notify=messages.append)
        self.assertEqual(messages, [])


class TestMessagesAndReview(unittest.TestCase):
    def test_plan_block_executable(self):
        conn = fresh_conn()
        plan = plan_paper_trade(conn, 'OKX', 'BTC-USDT-SWAP',
                                strong_row(), now=NOW)
        block = paper_plan_block(plan)
        self.assertIn('紙上執行（模擬，非真實下單）', block)
        self.assertIn('倉位 2,500 USDT', block)
        self.assertIn('預估成本', block)

    def test_plan_block_blocked(self):
        conn = fresh_conn()
        insert_closed(conn, pnl=-100.0, net_r=-2.0, closed_at=NOW)
        plan = plan_paper_trade(conn, 'OKX', 'BTC-USDT-SWAP',
                                strong_row(), now=NOW)
        block = paper_plan_block(plan)
        self.assertIn('本筆未開倉', block)
        self.assertIn('單日紙上虧損已達停手線', block)

    def test_status_line(self):
        conn = fresh_conn()
        open_trade(conn)
        line = paper_status_line(conn, NOW)
        self.assertIn('紙上（模擬）：持倉 1', line)

    def test_weekly_review(self):
        conn = fresh_conn()
        insert_closed(conn, pnl=100.0, net_r=2.0, closed_at=NOW,
                      outcome='TP')
        insert_closed(conn, pnl=-50.0, net_r=-1.0, closed_at=NOW,
                      outcome='SL', symbol='ETH-USDT-SWAP')
        register_veto(conn, 'OKX', 'SOL-USDT-SWAP', '偏多', NOW)
        plan_paper_trade(conn, 'OKX', 'SOL-USDT-SWAP', strong_row(), now=NOW)
        review = build_weekly_review(conn, NOW)
        self.assertIn('紙上執行週檢討（模擬）', review)
        self.assertIn('結算 2 筆', review)
        self.assertIn('勝率 50%', review)
        self.assertIn('手動否決 1 筆', review)
        self.assertIn('本月累計', review)

    def test_attempts_recorded(self):
        conn = fresh_conn()
        open_trade(conn)
        rows = conn.execute(
            'SELECT action FROM paper_attempts').fetchall()
        self.assertEqual([r[0] for r in rows], ['OPENED'])


class TestWorkerIntegrationOrder(unittest.TestCase):
    """worker 整合順序（原始碼層級，與 test_radar_notify 同手法）：
    紙上開倉必須在強訊號 Telegram 成功之後，紙上計畫失敗不擋通知。"""

    @classmethod
    def setUpClass(cls):
        from pathlib import Path
        cls.src = (Path(__file__).resolve().parent / 'worker.py').read_text(
            encoding='utf-8')

    def test_paper_open_after_telegram(self):
        tg = self.src.find(
            "telegram(strong_alert_message(symbol, r, _paper_block), kind='strong')")
        self.assertGreater(tg, 0)
        open_idx = self.src.find('open_paper_trade(_pc,venue,symbol,r,_paper_plan)')
        self.assertGreater(open_idx, tg,
                           'paper trade must open only after telegram success')

    def test_paper_plan_failure_does_not_block_alert(self):
        self.assertIn("LOG.warning('paper plan failed %s',symbol)", self.src)
        self.assertIn("LOG.warning('paper settle failed %s',symbol)", self.src)

    def test_disabled_path_keeps_original_message(self):
        # paper_block 預設空字串時 strong_alert_message 不加紙上區塊。
        self.assertIn("def strong_alert_message(symbol, r, paper_block='')",
                      self.src)
        self.assertIn('if paper_block:', self.src)


if __name__ == '__main__':
    unittest.main()
