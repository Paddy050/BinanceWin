"""每日候選層測試（2026-12-18 使用者授權新增）。

覆蓋：候選門檻逐項、排名與同分決勝、零候選訊息、牛市風險
減半、兩層分開記帳、合計風控（月上限／合計單日停手／同方向
上限／同批 reserved）、分層單日停手只停該層、daily_candidates
記帳（含被擋挑選）、否決分層匹配、舊 DB tier 遷移、停用路徑
等價性。不連網路、不下單。
"""
import sqlite3
import unittest
from datetime import datetime, timezone
from pathlib import Path

import daily_candidates
from daily_candidates import (build_daily_message, candidate_filter,
                              daily_picks_for_date, guarantee_auto_off_status,
                              guarantee_eligible, init_daily_candidates,
                              record_daily_picks, select_daily_candidates)
from paper_exec import (REASON_DAILY_STOP, REASON_DAILY_STOP_COMBINED,
                        REASON_MAX_SAME_DIR, REASON_MONTHLY_CAP_NET,
                        REASON_VETO, TIER_CANDIDATE, TIER_STRONG,
                        build_weekly_review, effective_risk_pct, init_paper,
                        open_paper_trade, paper_plan_block, paper_status_line,
                        plan_paper_trade, register_veto, risk_state,
                        settle_paper)

NOW = datetime(2026, 12, 19, 0, 30, tzinfo=timezone.utc)  # 台北 08:30
T0 = int(NOW.timestamp() * 1000)


def fresh_conn():
    conn = sqlite3.connect(':memory:')
    init_paper(conn)
    init_daily_candidates(conn)
    return conn


def make_entry(symbol='BTC-USDT-SWAP', direction='偏多', score=90,
               expected_r=0.05, confidence='ok', confirmations=2,
               room_r=2.5, missing=None, candle_age_s=30.0,
               bull=False, auto_demoted=False, price=100.0, stop=None,
               target=None, regime='空頭'):
    if stop is None:
        stop = 98.0 if direction == '偏多' else 102.0
    if target is None:
        target = 104.0 if direction == '偏多' else 96.0
    r = {
        'direction': direction, 'grade': '候選訊號', 'mode': 'strict',
        'score': score, 'price': price, 'stop': stop, 'target': target,
        'atr': 1.3333, 'room_r': room_r, 'funding': 0.0001, 't': T0,
        'candle': NOW.isoformat(),
    }
    info = {
        'regime_label': '多頭' if bull else regime,
        'expected_r': expected_r, 'confidence': confidence,
        'confirmations': confirmations,
        'confirmation_detail': {}, 'room_r': room_r,
        'missing_features': list(missing or []),
        'candle_age_s': candle_age_s, 'reason_codes': [],
        'bull_regime': bull,
    }
    r['candidate_info'] = info
    return {'venue': 'OKX', 'symbol': symbol, 'r': r, 'info': info,
            'regime': '多頭' if bull else regime,
            'btc_direction': 1 if bull else -1,
            'auto_demoted': auto_demoted}


def insert_closed(conn, pnl, net_r, tier, closed_at=NOW, outcome='SL',
                  symbol='BTC-USDT-SWAP', direction='偏多'):
    conn.execute(
        'INSERT INTO paper_trades (venue,symbol,direction,signal_t,entry,'
        'stop,target,notional_usdt,risk_usdt,risk_pct,status,outcome,'
        'net_r,gross_r,pnl_usdt,opened_utc,closed_utc,tier) '
        "VALUES ('OKX',?,?,?,100,98,104,1250,25,2.0,'CLOSED',?,?,?,?,?,?,?)",
        (symbol, direction, T0, outcome, net_r, net_r, pnl,
         closed_at.isoformat(), closed_at.isoformat(), tier))
    conn.commit()


def open_candidate(conn, entry):
    plan = plan_paper_trade(conn, entry['venue'], entry['symbol'],
                            entry['r'], now=NOW, tier=TIER_CANDIDATE)
    assert plan['executable'], plan
    return open_paper_trade(conn, entry['venue'], entry['symbol'],
                            entry['r'], plan, now=NOW, tier=TIER_CANDIDATE)


class TestCandidateFilter(unittest.TestCase):
    def test_passes_baseline(self):
        ok, reasons = candidate_filter(make_entry())
        self.assertTrue(ok, reasons)
        self.assertEqual(reasons, [])

    def test_low_confidence_allowed(self):
        ok, _ = candidate_filter(make_entry(confidence='low',
                                            expected_r=-0.01))
        self.assertTrue(ok)

    def test_expected_r_floor(self):
        ok, reasons = candidate_filter(make_entry(expected_r=-0.06))
        self.assertFalse(ok)
        self.assertIn('expected_r', reasons)
        ok, _ = candidate_filter(make_entry(expected_r=-0.05))
        self.assertTrue(ok)
        ok, reasons = candidate_filter(make_entry(expected_r=None))
        self.assertFalse(ok)
        self.assertIn('expected_r', reasons)

    def test_derivatives_min_one(self):
        ok, reasons = candidate_filter(make_entry(confirmations=0))
        self.assertFalse(ok)
        self.assertIn('derivatives', reasons)
        ok, _ = candidate_filter(make_entry(confirmations=1))
        self.assertTrue(ok)

    def test_room_open_space_passes(self):
        ok, _ = candidate_filter(make_entry(room_r=None))
        self.assertTrue(ok)
        ok, reasons = candidate_filter(make_entry(room_r=1.4))
        self.assertFalse(ok)
        self.assertIn('room', reasons)
        ok, _ = candidate_filter(make_entry(room_r=1.5))
        self.assertTrue(ok)

    def test_data_gate(self):
        ok, reasons = candidate_filter(
            make_entry(missing=['oi_change_24h']))
        self.assertFalse(ok)
        self.assertIn('data_missing:oi_change_24h', reasons)
        ok, reasons = candidate_filter(make_entry(candle_age_s=121.0))
        self.assertFalse(ok)
        self.assertIn('candle_age', reasons)
        ok, _ = candidate_filter(make_entry(candle_age_s=120.0))
        self.assertTrue(ok)

    def test_auto_demoted_blocks_all(self):
        ok, reasons = candidate_filter(make_entry(auto_demoted=True))
        self.assertFalse(ok)
        self.assertIn('auto_demote', reasons)

    def test_bad_geometry(self):
        ok, reasons = candidate_filter(make_entry(stop=101.0))
        self.assertFalse(ok)
        self.assertIn('bad_geometry', reasons)

    def test_bull_regime_not_filtered(self):
        ok, reasons = candidate_filter(make_entry(bull=True))
        self.assertTrue(ok, reasons)


class TestSelection(unittest.TestCase):
    def test_ranking_by_expected_r(self):
        pool = [
            make_entry('AAA-USDT-SWAP', expected_r=0.01),
            make_entry('BBB-USDT-SWAP', expected_r=0.09),
            make_entry('CCC-USDT-SWAP', expected_r=0.05),
        ]
        sel = select_daily_candidates(pool, top_n=3)
        self.assertEqual([p['symbol'] for p in sel['picks']],
                         ['BBB-USDT-SWAP', 'CCC-USDT-SWAP', 'AAA-USDT-SWAP'])
        self.assertEqual([p['rank'] for p in sel['picks']], [1, 2, 3])
        self.assertEqual(sel['passed_count'], 3)

    def test_tie_break_confirmations_then_score(self):
        pool = [
            make_entry('AAA-USDT-SWAP', expected_r=0.05, confirmations=1,
                       score=99),
            make_entry('BBB-USDT-SWAP', expected_r=0.05, confirmations=3,
                       score=80),
            make_entry('CCC-USDT-SWAP', expected_r=0.05, confirmations=3,
                       score=95),
        ]
        sel = select_daily_candidates(pool, top_n=3)
        self.assertEqual([p['symbol'] for p in sel['picks']],
                         ['CCC-USDT-SWAP', 'BBB-USDT-SWAP', 'AAA-USDT-SWAP'])

    def test_top_n_and_fewer_than_n(self):
        pool = [make_entry(f'S{i}-USDT-SWAP', expected_r=0.01 * i)
                for i in range(5)]
        sel = select_daily_candidates(pool, top_n=3)
        self.assertEqual(len(sel['picks']), 3)
        self.assertEqual(sel['passed_count'], 5)
        sel2 = select_daily_candidates(pool[:2], top_n=3)
        self.assertEqual(len(sel2['picks']), 2)

    def test_rejection_counts_aggregated(self):
        pool = [
            make_entry('AAA-USDT-SWAP', missing=['oi_change_24h',
                                                 'cvd_proxy']),
            make_entry('BBB-USDT-SWAP', confirmations=0),
            make_entry('CCC-USDT-SWAP', expected_r=-0.2),
        ]
        sel = select_daily_candidates(pool)
        # 2026-12-19 混合保底：CCC 僅預期 R 未過，成為保底標的。
        self.assertEqual(sel['passed_count'], 0)
        self.assertTrue(sel['guarantee_pick'])
        self.assertEqual([p['symbol'] for p in sel['picks']],
                         ['CCC-USDT-SWAP'])
        self.assertTrue(sel['picks'][0]['guarantee'])
        self.assertEqual(sel['rejection_counts']['data_missing'], 2)
        self.assertEqual(sel['rejection_counts']['derivatives'], 1)
        self.assertEqual(sel['rejection_counts']['expected_r'], 1)

    def test_zero_candidate_message(self):
        pool = [make_entry('AAA-USDT-SWAP', confirmations=0),
                make_entry('BBB-USDT-SWAP', missing=['funding_rate'])]
        sel = select_daily_candidates(pool)
        msg = build_daily_message('2026-12-19', [], sel)
        self.assertIn('今日可操作候選（候選層）', msg)
        self.assertIn('今日無符合候選門檻的標的', msg)
        self.assertIn('候選池 2 檔', msg)
        self.assertIn('衍生品確認不足', msg)
        self.assertIn('門檻未自動放寬', msg)
        self.assertIn('候選層歷史期望值低於強訊號層', msg)


class TestBullRiskHalving(unittest.TestCase):
    def test_effective_risk_pct(self):
        self.assertEqual(effective_risk_pct(TIER_STRONG, False), 0.5)
        self.assertEqual(effective_risk_pct(TIER_STRONG, True), 0.5)
        self.assertEqual(effective_risk_pct(TIER_CANDIDATE, False), 0.25)
        self.assertEqual(effective_risk_pct(TIER_CANDIDATE, True), 0.125)

    def test_candidate_plan_sizes(self):
        conn = fresh_conn()
        bear = make_entry('AAA-USDT-SWAP')
        plan = plan_paper_trade(conn, 'OKX', 'AAA-USDT-SWAP', bear['r'],
                                now=NOW, tier=TIER_CANDIDATE)
        self.assertTrue(plan['executable'], plan)
        self.assertAlmostEqual(plan['position']['risk_usdt'], 25.0)
        self.assertAlmostEqual(plan['position']['notional_usdt'], 1250.0)
        self.assertGreaterEqual(plan['position']['liq_mult'], 3.0)

        bull = make_entry('BBB-USDT-SWAP', bull=True)
        plan2 = plan_paper_trade(conn, 'OKX', 'BBB-USDT-SWAP', bull['r'],
                                 now=NOW, tier=TIER_CANDIDATE)
        self.assertTrue(plan2['executable'], plan2)
        self.assertAlmostEqual(plan2['position']['risk_usdt'], 12.5)
        self.assertAlmostEqual(plan2['position']['notional_usdt'], 625.0)
        block = paper_plan_block(plan2)
        self.assertIn('候選層', block)
        self.assertIn('牛市狀態：候選層紙上風險已減半', block)

    def test_daily_message_bull_flag(self):
        conn = fresh_conn()
        entry = make_entry('BBB-USDT-SWAP', bull=True)
        entry['rank'] = 1
        plan = plan_paper_trade(conn, 'OKX', 'BBB-USDT-SWAP', entry['r'],
                                now=NOW, tier=TIER_CANDIDATE)
        sel = {'pool_size': 1, 'passed_count': 1, 'rejection_counts': {}}
        msg = build_daily_message(
            '2026-12-19',
            [{'entry': entry, 'plan': plan, 'paper_status': 'planned'}],
            sel)
        self.assertIn('牛市狀態：候選照列，紙上風險已減半', msg)
        self.assertIn('紙上倉位 625 USDT', msg)
        self.assertIn('預期R +0.0500', msg)
        self.assertIn('衍生品確認 2/3', msg)


class TestTierAccountingAndCaps(unittest.TestCase):
    def test_tier_separated_risk_state(self):
        conn = fresh_conn()
        insert_closed(conn, pnl=100.0, net_r=2.0, tier=TIER_STRONG)
        insert_closed(conn, pnl=-25.0, net_r=-1.0, tier=TIER_CANDIDATE,
                      symbol='ETH-USDT-SWAP')
        state = risk_state(conn, NOW)
        self.assertAlmostEqual(state['month_net_usdt'], 75.0)
        self.assertAlmostEqual(state['today_r'], 1.0)
        self.assertAlmostEqual(
            state['tiers'][TIER_STRONG]['month_net_usdt'], 100.0)
        self.assertAlmostEqual(
            state['tiers'][TIER_CANDIDATE]['month_net_usdt'], -25.0)
        self.assertAlmostEqual(
            state['tiers'][TIER_CANDIDATE]['today_r'], -1.0)

    def test_candidate_trade_writes_tier(self):
        conn = fresh_conn()
        tid = open_candidate(conn, make_entry())
        row = conn.execute(
            'SELECT tier, risk_usdt FROM paper_trades WHERE id=?',
            (tid,)).fetchone()
        self.assertEqual(row[0], TIER_CANDIDATE)
        self.assertAlmostEqual(row[1], 25.0)
        attempt = conn.execute(
            "SELECT tier FROM paper_attempts WHERE action='OPENED'"
        ).fetchone()
        self.assertEqual(attempt[0], TIER_CANDIDATE)

    def test_per_tier_daily_stop_only_stops_that_tier(self):
        conn = fresh_conn()
        insert_closed(conn, pnl=-50.0, net_r=-2.0, tier=TIER_CANDIDATE)
        cand = make_entry('ETH-USDT-SWAP')
        plan = plan_paper_trade(conn, 'OKX', 'ETH-USDT-SWAP', cand['r'],
                                now=NOW, tier=TIER_CANDIDATE)
        self.assertEqual(plan['reason'], REASON_DAILY_STOP)
        plan2 = plan_paper_trade(conn, 'OKX', 'ETH-USDT-SWAP', cand['r'],
                                 now=NOW, tier=TIER_STRONG)
        self.assertTrue(plan2['executable'], plan2)

    def test_combined_daily_stop_stops_both(self):
        conn = fresh_conn()
        insert_closed(conn, pnl=-75.0, net_r=-1.5, tier=TIER_STRONG)
        insert_closed(conn, pnl=-37.5, net_r=-1.5, tier=TIER_CANDIDATE,
                      symbol='ETH-USDT-SWAP')
        cand = make_entry('SOL-USDT-SWAP')
        plan = plan_paper_trade(conn, 'OKX', 'SOL-USDT-SWAP', cand['r'],
                                now=NOW, tier=TIER_CANDIDATE)
        self.assertEqual(plan['reason'], REASON_DAILY_STOP_COMBINED)
        plan2 = plan_paper_trade(conn, 'OKX', 'SOL-USDT-SWAP', cand['r'],
                                 now=NOW, tier=TIER_STRONG)
        self.assertEqual(plan2['reason'], REASON_DAILY_STOP_COMBINED)

    def test_monthly_cap_counts_candidate_pnl(self):
        conn = fresh_conn()
        insert_closed(conn, pnl=-480.0, net_r=-1.0, tier=TIER_STRONG)
        insert_closed(conn, pnl=-30.0, net_r=-0.5, tier=TIER_CANDIDATE,
                      symbol='ETH-USDT-SWAP')
        cand = make_entry('SOL-USDT-SWAP')
        plan = plan_paper_trade(conn, 'OKX', 'SOL-USDT-SWAP', cand['r'],
                                now=NOW, tier=TIER_STRONG)
        self.assertEqual(plan['reason'], REASON_MONTHLY_CAP_NET)

    def test_max_same_direction_combined(self):
        conn = fresh_conn()
        open_candidate(conn, make_entry('AAA-USDT-SWAP'))
        strong = make_entry('BBB-USDT-SWAP')
        plan = plan_paper_trade(conn, 'OKX', 'BBB-USDT-SWAP', strong['r'],
                                now=NOW, tier=TIER_STRONG)
        self.assertTrue(plan['executable'], plan)
        open_paper_trade(conn, 'OKX', 'BBB-USDT-SWAP', strong['r'], plan,
                         now=NOW, tier=TIER_STRONG)
        third = make_entry('CCC-USDT-SWAP')
        plan2 = plan_paper_trade(conn, 'OKX', 'CCC-USDT-SWAP', third['r'],
                                 now=NOW, tier=TIER_CANDIDATE)
        self.assertEqual(plan2['reason'], REASON_MAX_SAME_DIR)

    def test_reserved_opens_count_toward_cap(self):
        conn = fresh_conn()
        entry = make_entry('CCC-USDT-SWAP')
        reserved = [('OKX', 'AAA-USDT-SWAP', '偏多'),
                    ('OKX', 'BBB-USDT-SWAP', '偏多')]
        plan = plan_paper_trade(conn, 'OKX', 'CCC-USDT-SWAP', entry['r'],
                                now=NOW, tier=TIER_CANDIDATE,
                                reserved_opens=reserved)
        self.assertEqual(plan['reason'], REASON_MAX_SAME_DIR)
        plan2 = plan_paper_trade(
            conn, 'OKX', 'CCC-USDT-SWAP', entry['r'], now=NOW,
            tier=TIER_CANDIDATE,
            reserved_opens=[('OKX', 'CCC-USDT-SWAP', '偏多')])
        self.assertEqual(plan2['reason'], 'already_open_same_symbol')

    def test_veto_tier_matching(self):
        conn = fresh_conn()
        register_veto(conn, 'OKX', 'BTC-USDT-SWAP', '偏多', NOW,
                      tier=TIER_STRONG)
        entry = make_entry()
        plan = plan_paper_trade(conn, 'OKX', 'BTC-USDT-SWAP', entry['r'],
                                now=NOW, tier=TIER_CANDIDATE)
        self.assertTrue(plan['executable'], plan)
        register_veto(conn, 'OKX', 'BTC-USDT-SWAP', '偏多', NOW,
                      tier=TIER_CANDIDATE)
        plan2 = plan_paper_trade(conn, 'OKX', 'BTC-USDT-SWAP', entry['r'],
                                 now=NOW, tier=TIER_CANDIDATE)
        self.assertEqual(plan2['reason'], REASON_VETO)
        register_veto(conn, '*', '*', '*', NOW, tier='*')
        plan3 = plan_paper_trade(conn, 'OKX', 'ETH-USDT-SWAP', entry['r'],
                                 now=NOW, tier=TIER_STRONG)
        self.assertEqual(plan3['reason'], REASON_VETO)

    def test_candidate_settlement_message_label(self):
        conn = fresh_conn()
        tid = open_candidate(conn, make_entry())
        messages = []
        bar = {'open_ms': T0 + 1, 'close_ms': T0 + 900000,
               'open': 100.5, 'high': 104.5, 'low': 100.0, 'close': 104.2}
        settled = settle_paper(conn, 'OKX', 'BTC-USDT-SWAP', [bar],
                               now=NOW, notify=messages.append)
        self.assertEqual(settled, 1)
        self.assertIn('紙上結算（候選層，模擬）', messages[0])
        self.assertIn('候選層累計', messages[0])
        row = conn.execute(
            'SELECT tier, status FROM paper_trades WHERE id=?',
            (tid,)).fetchone()
        self.assertEqual(row, (TIER_CANDIDATE, 'CLOSED'))

    def test_weekly_review_separates_tiers(self):
        conn = fresh_conn()
        insert_closed(conn, pnl=100.0, net_r=2.0, tier=TIER_STRONG,
                      outcome='TP')
        insert_closed(conn, pnl=-25.0, net_r=-1.0, tier=TIER_CANDIDATE,
                      symbol='ETH-USDT-SWAP')
        review = build_weekly_review(conn, NOW)
        self.assertIn('【兩層合計】', review)
        self.assertIn('【強訊號層】', review)
        self.assertIn('【候選層】', review)
        self.assertIn('結算 2 筆', review)
        self.assertIn('強訊號層本月：淨 +100 USDT', review)
        self.assertIn('候選層本月：淨 -25 USDT', review)
        self.assertIn('本月累計：淨 +75 USDT', review)


class TestDailyTableWrites(unittest.TestCase):
    def test_record_picks_including_blocked(self):
        conn = fresh_conn()
        opened_entry = make_entry('AAA-USDT-SWAP', expected_r=0.09)
        opened_entry['rank'] = 1
        tid = open_candidate(conn, opened_entry)
        blocked_entry = make_entry('BBB-USDT-SWAP', expected_r=0.05)
        blocked_entry['rank'] = 2
        records = [
            {'entry': opened_entry, 'paper_status': 'opened',
             'paper_trade_id': tid, 'block_reason': None},
            {'entry': blocked_entry, 'paper_status': 'blocked',
             'paper_trade_id': None, 'block_reason': 'daily_stop'},
        ]
        written = record_daily_picks(conn, '2026-12-19', records, now=NOW)
        self.assertEqual(written, 2)
        rows = daily_picks_for_date(conn, '2026-12-19')
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]['symbol'], 'AAA-USDT-SWAP')
        self.assertEqual(rows[0]['paper_status'], 'opened')
        self.assertEqual(rows[0]['paper_trade_id'], tid)
        self.assertAlmostEqual(rows[0]['expected_r'], 0.09)
        self.assertEqual(rows[1]['paper_status'], 'blocked')
        self.assertEqual(rows[1]['block_reason'], 'daily_stop')
        self.assertEqual(rows[1]['derivatives'], 2)

    def test_record_overwrites_same_day_rank(self):
        conn = fresh_conn()
        entry = make_entry('AAA-USDT-SWAP')
        entry['rank'] = 1
        record_daily_picks(conn, '2026-12-19',
                           [{'entry': entry, 'paper_status': 'planned'}],
                           now=NOW)
        record_daily_picks(conn, '2026-12-19',
                           [{'entry': entry, 'paper_status': 'opened',
                             'paper_trade_id': 7}], now=NOW)
        rows = daily_picks_for_date(conn, '2026-12-19')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['paper_status'], 'opened')


class TestMigrationAndDisabledPaths(unittest.TestCase):
    def test_tier_migration_on_old_db(self):
        conn = sqlite3.connect(':memory:')
        conn.execute(
            'CREATE TABLE paper_trades (id INTEGER PRIMARY KEY '
            'AUTOINCREMENT, venue TEXT, symbol TEXT, direction TEXT, '
            'signal_t INTEGER, entry REAL, stop REAL, target REAL, '
            'notional_usdt REAL, risk_usdt REAL, risk_pct REAL, '
            "status TEXT DEFAULT 'OPEN', outcome TEXT, net_r REAL, "
            'gross_r REAL, pnl_usdt REAL, opened_utc TEXT, '
            'closed_utc TEXT)')
        conn.execute(
            'INSERT INTO paper_trades (venue,symbol,direction,signal_t,'
            'entry,stop,target,notional_usdt,risk_usdt,risk_pct,status,'
            'outcome,net_r,gross_r,pnl_usdt,opened_utc,closed_utc) '
            "VALUES ('OKX','BTC-USDT-SWAP','偏多',?,100,98,104,2500,50,"
            "2.0,'CLOSED','TP',2.0,2.0,100.0,?,?)",
            (T0, NOW.isoformat(), NOW.isoformat()))
        conn.commit()
        init_paper(conn)
        row = conn.execute('SELECT tier FROM paper_trades').fetchone()
        self.assertEqual(row[0], TIER_STRONG)
        state = risk_state(conn, NOW)
        self.assertAlmostEqual(
            state['tiers'][TIER_STRONG]['month_net_usdt'], 100.0)
        self.assertAlmostEqual(
            state['tiers'][TIER_CANDIDATE]['month_net_usdt'], 0.0)

    def test_status_line_default_unchanged(self):
        conn = fresh_conn()
        open_candidate(conn, make_entry())
        line = paper_status_line(conn, NOW)
        self.assertNotIn('候選層', line)
        line2 = paper_status_line(conn, NOW, include_candidate=True)
        self.assertIn('紙上候選層：持倉 1', line2)

    def test_strong_plan_block_unchanged(self):
        conn = fresh_conn()
        entry = make_entry()
        plan = plan_paper_trade(conn, 'OKX', 'BTC-USDT-SWAP', entry['r'],
                                now=NOW, tier=TIER_STRONG)
        block = paper_plan_block(plan)
        self.assertIn('🧪 紙上執行（模擬，非真實下單）', block)
        self.assertIn('倉位 2,500 USDT', block)
        self.assertNotIn('候選層', block)

    def test_worker_guards(self):
        src = (Path(__file__).resolve().parent / 'worker.py').read_text(
            encoding='utf-8')
        self.assertIn('if DAILY_CANDIDATE_ENABLED:\n                try:',
                      src)
        self.assertIn('if not DAILY_CANDIDATE_ENABLED:return', src)
        tg = src.find("kind='candidate')")
        self.assertGreater(tg, 0)
        open_idx = src.find("record['paper_trade_id']=open_paper_trade(")
        self.assertGreater(open_idx, tg)
        self.assertIn(
            "telegram(strong_alert_message(symbol, r, _paper_block), "
            "kind='strong')", src)


def insert_closed_guarantee(conn, net_r, symbol='BTC-USDT-SWAP'):
    conn.execute(
        'INSERT INTO paper_trades (venue,symbol,direction,signal_t,entry,'
        'stop,target,notional_usdt,risk_usdt,risk_pct,status,outcome,'
        'net_r,gross_r,pnl_usdt,opened_utc,closed_utc,tier,guarantee) '
        "VALUES ('OKX',?,'偏多',?,100,98,104,625,12.5,2.0,'CLOSED',"
        "'SL',?,?,?,?,?,?,?)",
        (symbol, T0, net_r, net_r, net_r * 12.5, NOW.isoformat(),
         NOW.isoformat(), TIER_CANDIDATE, 1))
    conn.commit()


class TestGuaranteePick(unittest.TestCase):
    """混合保底（2026-12-19 使用者批准）：零通過取最佳 1 名。"""

    def test_zero_pass_day_produces_one_guarantee_pick(self):
        pool = [
            make_entry('AAA-USDT-SWAP', expected_r=-0.30),
            make_entry('BBB-USDT-SWAP', expected_r=-0.08),
            make_entry('CCC-USDT-SWAP', expected_r=-0.15),
        ]
        sel = select_daily_candidates(pool)
        self.assertEqual(sel['passed_count'], 0)
        self.assertTrue(sel['guarantee_pick'])
        self.assertEqual(len(sel['picks']), 1)
        pick = sel['picks'][0]
        self.assertEqual(pick['symbol'], 'BBB-USDT-SWAP')  # 預期 R 最高
        self.assertEqual(pick['rank'], 1)
        self.assertTrue(pick['guarantee'])

    def test_normal_day_unaffected(self):
        pool = [
            make_entry('AAA-USDT-SWAP', expected_r=0.02),
            make_entry('BBB-USDT-SWAP', expected_r=-0.20),
        ]
        sel = select_daily_candidates(pool)
        self.assertEqual(sel['passed_count'], 1)
        self.assertFalse(sel['guarantee_pick'])
        self.assertEqual([p['symbol'] for p in sel['picks']],
                         ['AAA-USDT-SWAP'])
        self.assertNotIn('guarantee', sel['picks'][0])

    def test_empty_pool_still_no_target(self):
        sel = select_daily_candidates([])
        self.assertEqual(sel['picks'], [])
        self.assertFalse(sel['guarantee_pick'])
        msg = build_daily_message('2026-12-19', [], sel)
        self.assertIn('今日無符合候選門檻的標的', msg)

    def test_guarantee_requires_non_floor_checks(self):
        # 數據門檻未過者不可保底；預期 R 缺值不可保底。
        self.assertFalse(guarantee_eligible(
            make_entry(missing=['oi_change'], expected_r=-0.2)))
        self.assertFalse(guarantee_eligible(
            make_entry(confirmations=0, expected_r=-0.2)))
        self.assertFalse(guarantee_eligible(
            make_entry(room_r=1.0, expected_r=-0.2)))
        self.assertFalse(guarantee_eligible(
            make_entry(auto_demoted=True, expected_r=-0.2)))
        self.assertFalse(guarantee_eligible(
            make_entry(expected_r=None)))
        self.assertTrue(guarantee_eligible(
            make_entry(expected_r=-0.2)))
        pool = [make_entry('AAA-USDT-SWAP', missing=['oi_change'],
                           expected_r=-0.06),
                make_entry('BBB-USDT-SWAP', expected_r=-0.40)]
        sel = select_daily_candidates(pool)
        self.assertEqual([p['symbol'] for p in sel['picks']],
                         ['BBB-USDT-SWAP'])

    def test_guarantee_risk_halved_and_flagged(self):
        self.assertEqual(
            effective_risk_pct(TIER_CANDIDATE, False, guarantee=True),
            0.125)
        self.assertEqual(
            effective_risk_pct(TIER_CANDIDATE, True, guarantee=True),
            0.0625)
        conn = fresh_conn()
        entry = make_entry('BBB-USDT-SWAP', expected_r=-0.08)
        entry['rank'] = 1
        entry['guarantee'] = True
        plan = plan_paper_trade(conn, 'OKX', 'BBB-USDT-SWAP', entry['r'],
                                now=NOW, tier=TIER_CANDIDATE,
                                guarantee=True)
        self.assertTrue(plan['executable'], plan)
        self.assertTrue(plan['guarantee'])
        self.assertAlmostEqual(plan['position']['risk_usdt'], 12.5)
        self.assertAlmostEqual(plan['position']['notional_usdt'], 625.0)
        tid = open_paper_trade(conn, 'OKX', 'BBB-USDT-SWAP', entry['r'],
                               plan, now=NOW, tier=TIER_CANDIDATE)
        row = conn.execute(
            'SELECT guarantee, risk_usdt FROM paper_trades WHERE id=?',
            (tid,)).fetchone()
        self.assertEqual(row[0], 1)
        self.assertAlmostEqual(row[1], 12.5)
        sel = {'pool_size': 3, 'passed_count': 0,
               'rejection_counts': {'expected_r': 3},
               'guarantee_pick': True}
        msg = build_daily_message(
            '2026-12-19',
            [{'entry': entry, 'plan': plan, 'paper_status': 'planned'}],
            sel)
        self.assertIn('保底標的（低信心，預期R 未達門檻）', msg)
        self.assertIn('預期R -0.0800', msg)
        self.assertIn('紙上倉位 625 USDT', msg)

    def test_guarantee_can_be_risk_blocked_and_recorded(self):
        conn = fresh_conn()
        insert_closed(conn, pnl=-50.0, net_r=-2.0, tier=TIER_CANDIDATE)
        entry = make_entry('BBB-USDT-SWAP', expected_r=-0.08)
        entry['rank'] = 1
        entry['guarantee'] = True
        plan = plan_paper_trade(conn, 'OKX', 'BBB-USDT-SWAP', entry['r'],
                                now=NOW, tier=TIER_CANDIDATE,
                                guarantee=True)
        self.assertEqual(plan['reason'], REASON_DAILY_STOP)
        record_daily_picks(
            conn, '2026-12-19',
            [{'entry': entry, 'paper_status': 'blocked',
              'paper_trade_id': None, 'block_reason': plan['reason']}],
            now=NOW)
        rows = daily_picks_for_date(conn, '2026-12-19')
        self.assertEqual(rows[0]['guarantee'], 1)
        self.assertEqual(rows[0]['paper_status'], 'blocked')
        self.assertEqual(rows[0]['block_reason'], REASON_DAILY_STOP)

    def test_auto_off_triggers_at_threshold(self):
        conn = fresh_conn()
        for i in range(9):
            insert_closed_guarantee(conn, -0.5, symbol=f'S{i}-USDT-SWAP')
        status = guarantee_auto_off_status(conn, now=NOW)
        self.assertEqual(status['settled_n'], 9)
        self.assertFalse(status['disabled'])  # 未滿 10 筆不觸發
        insert_closed_guarantee(conn, -0.5, symbol='S9-USDT-SWAP')
        status = guarantee_auto_off_status(conn, now=NOW)
        self.assertEqual(status['settled_n'], 10)
        self.assertAlmostEqual(status['mean_r'], -0.5)
        self.assertTrue(status['disabled'])
        row = conn.execute(
            "SELECT value FROM paper_risk_state "
            "WHERE key='candidate_guarantee_auto_off'").fetchone()
        self.assertIsNotNone(row)
        self.assertIn('settled_n=10', row[0])
        # 觸發後保底不再產生挑選，訊息註明已自動停用。
        pool = [make_entry('AAA-USDT-SWAP', expected_r=-0.2)]
        sel = select_daily_candidates(pool, guarantee_allowed=False)
        self.assertEqual(sel['picks'], [])
        sel['guarantee_auto_off'] = status
        msg = build_daily_message('2026-12-19', [], sel)
        self.assertIn('保底已自動停用', msg)
        self.assertIn('已結算保底標的 10 筆', msg)
        self.assertIn('平均淨 R -0.50', msg)

    def test_auto_off_not_triggered_when_mean_ok(self):
        conn = fresh_conn()
        for i in range(10):
            insert_closed_guarantee(conn, -0.1, symbol=f'S{i}-USDT-SWAP')
        status = guarantee_auto_off_status(conn, now=NOW)
        self.assertEqual(status['settled_n'], 10)
        self.assertAlmostEqual(status['mean_r'], -0.1)
        self.assertFalse(status['disabled'])

    def test_weekly_review_reports_guarantee_separately(self):
        conn = fresh_conn()
        insert_closed_guarantee(conn, -0.5)
        insert_closed_guarantee(conn, 1.0, symbol='ETH-USDT-SWAP')
        review = build_weekly_review(conn, NOW)
        self.assertIn('【保底標的（候選層子集）】', review)
        self.assertIn('累計結算 2 筆', review)
        self.assertIn('平均 +0.25R', review)
        self.assertIn('保底自動停用門檻', review)

    def test_guarantee_migration_on_old_db(self):
        conn = sqlite3.connect(':memory:')
        conn.execute(
            'CREATE TABLE daily_candidates (date_tpe TEXT NOT NULL, '
            'rank INTEGER NOT NULL, symbol TEXT, '
            'PRIMARY KEY (date_tpe, rank))')
        conn.execute(
            "INSERT INTO daily_candidates VALUES ('2026-12-18',1,"
            "'BTC-USDT-SWAP')")
        conn.commit()
        init_daily_candidates(conn)
        row = conn.execute(
            'SELECT guarantee FROM daily_candidates').fetchone()
        self.assertEqual(row[0], 0)
        init_paper(conn)
        cols = {r[1] for r in conn.execute(
            'PRAGMA table_info(paper_trades)')}
        self.assertIn('guarantee', cols)

    def test_disabled_restores_old_behavior(self):
        pool = [
            make_entry('AAA-USDT-SWAP', missing=['oi_change_24h',
                                                 'cvd_proxy']),
            make_entry('BBB-USDT-SWAP', confirmations=0),
            make_entry('CCC-USDT-SWAP', expected_r=-0.2),
        ]
        original = daily_candidates.CANDIDATE_GUARANTEE_ENABLED
        try:
            daily_candidates.CANDIDATE_GUARANTEE_ENABLED = False
            sel = select_daily_candidates(pool)
        finally:
            daily_candidates.CANDIDATE_GUARANTEE_ENABLED = original
        self.assertEqual(sel['picks'], [])
        self.assertFalse(sel['guarantee_pick'])
        self.assertEqual(sel['rejection_counts']['expected_r'], 1)
        msg = build_daily_message('2026-12-19', [], sel)
        self.assertIn('今日無符合候選門檻的標的', msg)
        self.assertNotIn('保底', msg)
        self.assertIn('門檻未自動放寬湊數；強訊號層照常即時通知。', msg)


if __name__ == '__main__':
    unittest.main()
