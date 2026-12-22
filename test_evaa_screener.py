"""EVAA 型軋空候選掃描（影子量測）測試（2026-12-22）。

合成數據驗證：絕對／校準雙口徑評分（EVAA 型 10 分、
TRUST 型絕對 5／校準 6）、雙層門檻判定與邊界、冷卻去重
（相對 7 天、絕對 24 小時、升級不受相對冷卻阻擋、通知
失敗不消耗冷卻）、數據源失敗降級（DexScreener／幣安現貨
清單缺項 0 分、CoinGecko／OKX 失敗整輪跳過）、掃描快照
與通知記帳、7d/14d MFE/MAE 追蹤、週檢討段（無快照時
空字串）、通知文案。全部假 http，不碰網路。
"""
import sqlite3
import unittest

import evaa_screener as es

NOW_MS = 1_800_000_000_000
DAY_MS = 24 * 3600 * 1000


def evaa_like():
    return {
        'symbol': 'EVAAX', 'name': 'Evaa Like', 'inst_id': 'EVAAX-USDT-SWAP',
        'price': 1.18, 'market_cap': 7_800_000, 'fdv': 59_000_000,
        'float_pct': 13.24, 'oi_circ_ratio': 1.2, 'short_pct': 80.1,
        'funding_rate': -0.001, 'dex_liquidity_usd': 40_000,
        'dex_liq_mcap_pct': 0.51, 'no_binance_spot': True,
        'vol_usd_24h': 50_000_000,
    }


def trust_like():
    return {
        'symbol': 'TRUST', 'name': 'Intuition',
        'inst_id': 'TRUST-USDT-SWAP',
        'price': 0.0837, 'market_cap': 15_100_000, 'fdv': 83_700_000,
        'float_pct': 18.0, 'oi_circ_ratio': 0.064, 'short_pct': 70.9,
        'funding_rate': 0.000595, 'dex_liquidity_usd': 204_000,
        'dex_liq_mcap_pct': 1.35, 'no_binance_spot': True,
        'vol_usd_24h': 3_000_000,
    }


def scored(c):
    c = dict(c)
    c['score_abs'], c['breakdown_abs'] = es.score_candidate(
        c, es.OI_BANDS_ABSOLUTE)
    c['score_cal'], c['breakdown_cal'] = es.score_candidate(
        c, es.OI_BANDS_CALIBRATED)
    return c


class ScoringTests(unittest.TestCase):
    def test_evaa_like_scores_10_both(self):
        c = scored(evaa_like())
        self.assertEqual(c['score_abs'], 10)
        self.assertEqual(c['score_cal'], 10)
        self.assertEqual(c['breakdown_abs']['oi_ratio'], 3)
        self.assertIsNone(c['breakdown_abs']['unlock'])

    def test_trust_like_abs5_cal6(self):
        c = scored(trust_like())
        self.assertEqual(c['score_abs'], 5)
        self.assertEqual(c['score_cal'], 6)
        self.assertEqual(c['breakdown_abs']['oi_ratio'], 0)
        self.assertEqual(c['breakdown_cal']['oi_ratio'], 1)

    def test_oi_band_boundaries_strict(self):
        def oi_pts(ratio, bands):
            return es.score_candidate(
                {'oi_circ_ratio': ratio}, bands)[1]['oi_ratio']
        self.assertEqual(oi_pts(1.0, es.OI_BANDS_ABSOLUTE), 2)
        self.assertEqual(oi_pts(0.5, es.OI_BANDS_ABSOLUTE), 1)
        self.assertEqual(oi_pts(0.3, es.OI_BANDS_ABSOLUTE), 0)
        self.assertEqual(oi_pts(0.20, es.OI_BANDS_CALIBRATED), 2)
        self.assertEqual(oi_pts(0.10, es.OI_BANDS_CALIBRATED), 1)
        self.assertEqual(oi_pts(0.05, es.OI_BANDS_CALIBRATED), 0)

    def test_missing_features_score_zero_and_none(self):
        total, b = es.score_candidate({})
        self.assertEqual(total, 0)
        self.assertTrue(all(v is None for v in b.values()))


class ClassifyTests(unittest.TestCase):
    def test_absolute_by_score(self):
        c = scored(evaa_like())
        self.assertEqual(es.classify_alert(c), es.TIER_ABSOLUTE)

    def test_absolute_by_oi_ratio_alone(self):
        c = {'score_abs': 3, 'score_cal': 3, 'oi_circ_ratio': 0.51,
             'short_pct': 50.0}
        self.assertEqual(es.classify_alert(c), es.TIER_ABSOLUTE)

    def test_absolute_by_short_pct_alone(self):
        c = {'score_abs': 2, 'score_cal': 2, 'oi_circ_ratio': 0.01,
             'short_pct': 75.1}
        self.assertEqual(es.classify_alert(c), es.TIER_ABSOLUTE)

    def test_boundaries_not_absolute(self):
        c = {'score_abs': 6, 'score_cal': 5, 'oi_circ_ratio': 0.5,
             'short_pct': 75.0}
        self.assertIsNone(es.classify_alert(c))

    def test_relative_by_calibrated_score(self):
        c = scored(trust_like())
        self.assertEqual(es.classify_alert(c), es.TIER_RELATIVE)

    def test_none_when_below_both(self):
        c = {'score_abs': 5, 'score_cal': 5, 'oi_circ_ratio': 0.25,
             'short_pct': 71.9}
        self.assertIsNone(es.classify_alert(c))


class CooldownTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        es.init_evaa_screener(self.conn)

    def test_relative_cooldown_7d(self):
        c = scored(trust_like())
        es.record_alert(self.conn, c, es.TIER_RELATIVE, NOW_MS, True)
        self.assertFalse(es.alert_cooldown_ok(
            self.conn, 'TRUST', es.TIER_RELATIVE, NOW_MS + 6 * DAY_MS))
        self.assertTrue(es.alert_cooldown_ok(
            self.conn, 'TRUST', es.TIER_RELATIVE, NOW_MS + 7 * DAY_MS))

    def test_absolute_escalation_bypasses_relative_cooldown(self):
        c = scored(trust_like())
        es.record_alert(self.conn, c, es.TIER_RELATIVE, NOW_MS, True)
        self.assertTrue(es.alert_cooldown_ok(
            self.conn, 'TRUST', es.TIER_ABSOLUTE, NOW_MS + 3600_000))

    def test_absolute_cooldown_24h(self):
        c = scored(evaa_like())
        es.record_alert(self.conn, c, es.TIER_ABSOLUTE, NOW_MS, True)
        self.assertFalse(es.alert_cooldown_ok(
            self.conn, 'EVAAX', es.TIER_ABSOLUTE, NOW_MS + 23 * 3600_000))
        self.assertTrue(es.alert_cooldown_ok(
            self.conn, 'EVAAX', es.TIER_ABSOLUTE, NOW_MS + 24 * 3600_000))

    def test_failed_delivery_does_not_consume_cooldown(self):
        c = scored(trust_like())
        es.record_alert(self.conn, c, es.TIER_RELATIVE, NOW_MS, False)
        self.assertTrue(es.alert_cooldown_ok(
            self.conn, 'TRUST', es.TIER_RELATIVE, NOW_MS + 3600_000))


# ---------------------------------------------------------------- fake http

def make_fake_http(fail=()):
    """合成宇宙：EVAAX（絕對）、TRUST（相對）、BTC（0 分）、
    SOXL（TradFi 排除）、USDC（穩定幣排除）。fail 為要拋
    例外的來源集合：okx/coingecko/binance/dexscreener。"""
    instruments = [
        {'instId': f'{s}-USDT-SWAP', 'settleCcy': 'USDT',
         'state': 'live', 'instCategory': cat, 'ctVal': '1'}
        for s, cat in [('EVAAX', '1'), ('TRUST', '1'), ('BTC', '1'),
                       ('SOXL', '3'), ('USDC', '1')]]
    tickers = [
        {'instId': 'EVAAX-USDT-SWAP', 'last': '1.18',
         'volCcy24h': '1000000'},
        {'instId': 'TRUST-USDT-SWAP', 'last': '0.0837',
         'volCcy24h': '1000000'},
        {'instId': 'BTC-USDT-SWAP', 'last': '90000',
         'volCcy24h': '1000'},
        {'instId': 'SOXL-USDT-SWAP', 'last': '38.8',
         'volCcy24h': '1000'},
        {'instId': 'USDC-USDT-SWAP', 'last': '1.0',
         'volCcy24h': '1000'},
    ]
    # EVAAX circ 6.62M, OI 7.94M -> ratio 1.2
    # TRUST circ 180M, OI 11.52M -> ratio 0.064
    # BTC circ 19.8M, OI 0.4M -> ratio ~0.02
    open_interest = [
        {'instId': 'EVAAX-USDT-SWAP', 'oiCcy': '7944000',
         'oiUsd': '9373920'},
        {'instId': 'TRUST-USDT-SWAP', 'oiCcy': '11520000',
         'oiUsd': '964224'},
        {'instId': 'BTC-USDT-SWAP', 'oiCcy': '400000',
         'oiUsd': '36000000000'},
    ]
    cg_rows = [
        {'symbol': 'evaax', 'name': 'Evaa Like', 'id': 'evaax',
         'current_price': 1.18, 'market_cap': 7_800_000,
         'fully_diluted_valuation': 59_000_000,
         'circulating_supply': 6_620_000, 'total_supply': 50_000_000},
        {'symbol': 'trust', 'name': 'Intuition', 'id': 'intuition',
         'current_price': 0.0837, 'market_cap': 15_100_000,
         'fully_diluted_valuation': 83_700_000,
         'circulating_supply': 180_000_000,
         'total_supply': 1_000_000_000},
        {'symbol': 'btc', 'name': 'Bitcoin', 'id': 'bitcoin',
         'current_price': 90000, 'market_cap': 1_782_000_000_000,
         'fully_diluted_valuation': 1_890_000_000_000,
         'circulating_supply': 19_800_000, 'total_supply': 21_000_000},
    ]
    funding = {'EVAAX-USDT-SWAP': -0.001, 'TRUST-USDT-SWAP': 0.000595,
               'BTC-USDT-SWAP': 0.0001}
    # short_pct: EVAAX 80.1 -> ratio 0.248; TRUST 70.9 -> 0.410;
    # BTC 45 -> 1.222
    ls_ratio = {'EVAAX': 0.2484, 'TRUST': 0.4105, 'BTC': 1.2222}
    dex_liq = {'EVAAX': 40_000, 'TRUST': 204_000, 'BTC': 60_000_000_000}
    dex_price = {'EVAAX': 1.18, 'TRUST': 0.0837, 'BTC': 90000}

    def http_get(url, timeout=20, retries=3, backoff=2.0):
        if 'okx.com' in url and 'okx' in fail:
            raise RuntimeError('okx down')
        if 'instruments' in url:
            return {'data': instruments}
        if 'tickers' in url:
            return {'data': tickers}
        if 'open-interest' in url:
            return {'data': open_interest}
        if 'funding-rate' in url:
            inst = url.split('instId=')[1]
            return {'data': [{'fundingRate': str(funding[inst])}]}
        if 'long-short-account-ratio' in url:
            ccy = url.split('ccy=')[1].split('&')[0]
            return {'data': [[str(NOW_MS), str(ls_ratio[ccy])]]}
        if 'binance.vision' in url:
            if 'binance' in fail:
                raise RuntimeError('binance mirror down')
            return {'symbols': [
                {'baseAsset': 'BTC', 'quoteAsset': 'USDT',
                 'status': 'TRADING'}]}
        if 'coingecko' in url:
            if 'coingecko' in fail:
                raise RuntimeError('coingecko down')
            return cg_rows if 'page=1' in url else []
        if 'dexscreener' in url:
            if 'dexscreener' in fail:
                raise RuntimeError('dexscreener down')
            sym = url.split('q=')[1]
            return {'pairs': [{
                'baseToken': {'symbol': sym},
                'quoteToken': {'symbol': 'USDT'},
                'liquidity': {'usd': dex_liq[sym]},
                'priceUsd': str(dex_price[sym])}]}
        raise AssertionError(f'unexpected url {url}')

    return http_get


class BuildCandidatesTests(unittest.TestCase):
    def test_pipeline_scores_and_exclusions(self):
        cands, meta = es.build_candidates(
            http_get=make_fake_http(), sleep=lambda s: None)
        self.assertEqual([c['symbol'] for c in cands],
                         ['EVAAX', 'TRUST', 'BTC'])
        self.assertEqual(meta['matched'], 3)
        self.assertEqual(meta['degraded'], [])
        evaax, trust, btc = cands
        self.assertEqual((evaax['score_abs'], evaax['score_cal']), (10, 10))
        self.assertEqual((trust['score_abs'], trust['score_cal']), (5, 6))
        self.assertEqual(btc['score_abs'], 0)
        self.assertFalse(btc['no_binance_spot'])
        self.assertTrue(trust['no_binance_spot'])

    def test_dexscreener_failure_degrades(self):
        cands, meta = es.build_candidates(
            http_get=make_fake_http(fail={'dexscreener'}),
            sleep=lambda s: None)
        self.assertIn('dexscreener', meta['degraded'])
        for c in cands:
            self.assertIsNone(c['dex_liq_mcap_pct'])
            self.assertIsNone(c['breakdown_abs']['dex_thin'])

    def test_binance_spot_failure_degrades(self):
        cands, meta = es.build_candidates(
            http_get=make_fake_http(fail={'binance'}),
            sleep=lambda s: None)
        self.assertIn('binance_spot', meta['degraded'])
        for c in cands:
            self.assertIsNone(c['no_binance_spot'])

    def test_coingecko_failure_skips_round(self):
        with self.assertRaises(es.ScreenerDataError):
            es.build_candidates(
                http_get=make_fake_http(fail={'coingecko'}),
                sleep=lambda s: None)

    def test_okx_failure_skips_round(self):
        with self.assertRaises(es.ScreenerDataError):
            es.build_candidates(
                http_get=make_fake_http(fail={'okx'}),
                sleep=lambda s: None)


class ScanCycleTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        es.init_evaa_screener(self.conn)
        self.sent = []

    def _notify(self, text):
        self.sent.append(text)
        return True

    def test_cycle_notifies_records_and_cools_down(self):
        summary = es.run_scan_cycle(
            self.conn, self._notify, http_get=make_fake_http(),
            now_ms=NOW_MS, sleep=lambda s: None)
        self.assertEqual(sorted(summary['alerts_notified']),
                         [('EVAAX', 'absolute'), ('TRUST', 'relative')])
        self.assertEqual(len(self.sent), 2)
        self.assertIn('絕對警報', self.sent[0])
        self.assertIn('影子量測，非進場訊號', self.sent[0])
        snap_n = self.conn.execute(
            'SELECT COUNT(*) FROM evaa_screener_snapshots').fetchone()[0]
        self.assertEqual(snap_n, 3)
        tiers = dict(self.conn.execute(
            'SELECT symbol, alert_tier FROM evaa_screener_snapshots'
        ).fetchall())
        self.assertEqual(tiers['EVAAX'], 'absolute')
        self.assertEqual(tiers['TRUST'], 'relative')
        self.assertIsNone(tiers['BTC'])
        # 第二輪同時間：雙雙冷卻抑制，不再通知
        summary2 = es.run_scan_cycle(
            self.conn, self._notify, http_get=make_fake_http(),
            now_ms=NOW_MS + 6 * 3600_000, sleep=lambda s: None)
        self.assertEqual(summary2['alerts_notified'], [])
        self.assertEqual(len(summary2['alerts_suppressed']), 2)
        self.assertEqual(len(self.sent), 2)

    def test_delivery_failure_recorded_and_retried(self):
        def failing_notify(text):
            raise RuntimeError('telegram down')
        summary = es.run_scan_cycle(
            self.conn, failing_notify, http_get=make_fake_http(),
            now_ms=NOW_MS, sleep=lambda s: None)
        self.assertEqual(summary['alerts_notified'], [])
        rows = self.conn.execute(
            'SELECT notified FROM evaa_screener_alerts').fetchall()
        self.assertEqual(sorted(r[0] for r in rows), [0, 0])
        # 冷卻未消耗：下一輪重試成功
        summary2 = es.run_scan_cycle(
            self.conn, self._notify, http_get=make_fake_http(),
            now_ms=NOW_MS + 6 * 3600_000, sleep=lambda s: None)
        self.assertEqual(len(summary2['alerts_notified']), 2)


class OutcomeTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        es.init_evaa_screener(self.conn)
        c = scored(trust_like())
        es.record_alert(self.conn, c, es.TIER_RELATIVE, NOW_MS, True)

    def _bars(self, days, peak_mult=1.6, trough_mult=0.8):
        bars = []
        for i in range(days * 6):  # 4h bars
            open_ms = NOW_MS + i * 4 * 3600_000
            high = 0.0837 * (peak_mult if i == 10 else 1.05)
            low = 0.0837 * (trough_mult if i == 20 else 0.95)
            bars.append({'open_ms': open_ms, 'high': high, 'low': low,
                         'close_ms': open_ms + 4 * 3600_000 - 1})
        return bars

    def test_outcomes_finalize_7d_and_14d(self):
        fetch = lambda inst: self._bars(15)
        updated = es.update_alert_outcomes(
            self.conn, fetch, now_ms=NOW_MS + 15 * DAY_MS)
        self.assertEqual(updated, 1)
        row = self.conn.execute(
            'SELECT mfe_7d_pct, mae_7d_pct, mfe_14d_pct, mae_14d_pct, '
            'hit_50, hit_100, finalized_7d, finalized_14d '
            'FROM evaa_screener_alerts').fetchone()
        self.assertAlmostEqual(row[0], 60.0, places=6)
        self.assertAlmostEqual(row[1], -20.0, places=6)
        self.assertAlmostEqual(row[2], 60.0, places=6)
        self.assertEqual(row[4], 1)   # +50% touched
        self.assertEqual(row[5], 0)   # +100% not touched
        self.assertEqual((row[6], row[7]), (1, 1))

    def test_incomplete_window_not_finalized(self):
        fetch = lambda inst: self._bars(3)
        es.update_alert_outcomes(
            self.conn, fetch, now_ms=NOW_MS + 3 * DAY_MS)
        row = self.conn.execute(
            'SELECT mfe_7d_pct, finalized_7d, hit_50 '
            'FROM evaa_screener_alerts').fetchone()
        self.assertIsNone(row[0])
        self.assertEqual(row[1], 0)
        # +60% peak is inside first 3 days: hit recorded early
        self.assertEqual(row[2], 1)

    def test_fetch_failure_skips(self):
        def fetch(inst):
            raise RuntimeError('delisted')
        updated = es.update_alert_outcomes(
            self.conn, fetch, now_ms=NOW_MS + 15 * DAY_MS)
        self.assertEqual(updated, 0)


class MessageAndReviewTests(unittest.TestCase):
    def test_message_content(self):
        c = scored(trust_like())
        text = es.build_evaa_alert_message(c, es.TIER_RELATIVE)
        self.assertIn('相對觀察（OKX 校準）', text)
        self.assertIn('總分：絕對 5/10｜校準 6/10', text)
        self.assertIn('OI/流通 0.064', text)
        self.assertIn('空單 70.9%', text)
        self.assertIn('幣安現貨：無', text)
        self.assertIn('判讀：', text)
        self.assertIn('不自動下單', text)

    def test_breakdown_cal_column_shows_scores_not_max(self):
        # 回歸（2026-12-23）：HOME 首輪絕對警報訊息逐項校準欄
        # 誤印各項滿分（費率 0/1｜DEX薄 –/2｜無幣安現貨 0/1｜
        # 低流通 0/1），應為校準得分。HOME 數字：OI 比 0.156、
        # 空單 75.8%、費率 -0.0013%/8h、DEX 無數據、有幣安
        # 現貨、流通占比 43.9% → 絕對 2／校準 4。
        c = scored({
            'symbol': 'HOME', 'name': 'HOME',
            'inst_id': 'HOME-USDT-SWAP', 'price': 0.00579,
            'market_cap': 25_900_000, 'fdv': 59_000_000,
            'float_pct': 43.9, 'oi_circ_ratio': 0.156,
            'short_pct': 75.8, 'funding_rate': -0.000013,
            'dex_liquidity_usd': None, 'dex_liq_mcap_pct': None,
            'no_binance_spot': False, 'vol_usd_24h': 20_000_000,
        })
        self.assertEqual((c['score_abs'], c['score_cal']), (2, 4))
        text = es.build_evaa_alert_message(c, es.TIER_ABSOLUTE)
        self.assertIn(
            '逐項（絕對/校準）：OI比 0/2（滿分3）｜空單 2/2｜'
            '費率 0/0｜DEX薄 –/–｜無幣安現貨 0/0｜低流通 0/0｜'
            '解鎖 無數據', text)

    def test_interpretation_flags_low_fuel(self):
        c = trust_like()
        c['oi_circ_ratio'] = 0.01
        self.assertIn('燃料量級遠低於 EVAA',
                      es.interpretation_line(c))

    def test_review_empty_without_snapshots(self):
        conn = sqlite3.connect(':memory:')
        es.init_evaa_screener(conn)
        self.assertEqual(
            es.build_evaa_review_section(conn, now_ms=NOW_MS), '')

    def test_review_section_content(self):
        conn = sqlite3.connect(':memory:')
        es.init_evaa_screener(conn)
        sent = []
        es.run_scan_cycle(
            conn, lambda t: sent.append(t) or True,
            http_get=make_fake_http(), now_ms=NOW_MS,
            sleep=lambda s: None)
        section = es.build_evaa_review_section(
            conn, now_ms=NOW_MS + DAY_MS)
        self.assertIn('EVAA 型軋空候選（影子量測）', section)
        self.assertIn('掃描 1 輪｜通知 2 次', section)
        self.assertIn('絕對警報 1／相對觀察 1', section)
        self.assertIn('EVAAX 10/10 分', section)
        self.assertIn('TRUST', section)
        self.assertIn('追蹤中', section)


if __name__ == '__main__':
    unittest.main()
