"""蓄勢觀察影子通道測試（2026-12-23）。

合成數據驗證：評分分項與邊界（壓縮／OI 堆積含已漲不給
分／空單／費率／位置）、K 線特徵、OI 快照對照與暖機、
管線（流動性與排除過濾、多空比覆蓋、降級）、冷卻去重、
通知失敗不消耗冷卻、24h/72h MFE/MAE 與命中/ambiguous、
週檢討段（無快照空字串）、通知文案。全部假 http。
"""
import sqlite3
import unittest

import accumulation_watch as aw
from evaa_screener import ScreenerDataError

NOW_MS = 1_800_000_000_000
HOUR_MS = 3600 * 1000
DAY_MS = 24 * HOUR_MS


def strong_features():
    return {
        'range_width_24h_pct': 3.0, 'atr_pctile': 0.10,
        'oi_change_24h_pct': 30.0, 'change_24h_pct': 1.0,
        'short_pct': 72.0, 'funding_rate': -0.0005,
        'ema50_dist_pct': 1.0,
    }


class ScoringTests(unittest.TestCase):
    def test_strong_scores_10(self):
        total, b = aw.score_accumulation(strong_features())
        self.assertEqual(total, 10)
        self.assertEqual(b, {'compression': 3, 'oi_buildup': 3,
                             'short_crowd': 2, 'funding': 1,
                             'position': 1})

    def test_compression_bands(self):
        f = strong_features()
        f['range_width_24h_pct'] = 5.0
        f['atr_pctile'] = 0.5
        _, b = aw.score_accumulation(f)
        self.assertEqual(b['compression'], 1)
        f['range_width_24h_pct'] = 9.0
        _, b = aw.score_accumulation(f)
        self.assertEqual(b['compression'], 0)

    def test_oi_buildup_requires_price_not_moved(self):
        f = strong_features()
        f['change_24h_pct'] = 6.0  # 已漲上去，OI 增加是追漲
        _, b = aw.score_accumulation(f)
        self.assertEqual(b['oi_buildup'], 0)
        f['change_24h_pct'] = -10.0  # 跌深 OI 增 = 空單堆積，給分
        _, b = aw.score_accumulation(f)
        self.assertEqual(b['oi_buildup'], 3)

    def test_oi_bands(self):
        f = strong_features()
        for oi, pts in ((25, 3), (15, 2), (8, 1), (7.9, 0)):
            f['oi_change_24h_pct'] = oi
            _, b = aw.score_accumulation(f)
            self.assertEqual(b['oi_buildup'], pts, oi)

    def test_short_funding_position_bands(self):
        f = strong_features()
        f['short_pct'] = 65
        _, b = aw.score_accumulation(f)
        self.assertEqual(b['short_crowd'], 1)
        f['short_pct'] = 60
        _, b = aw.score_accumulation(f)
        self.assertEqual(b['short_crowd'], 0)
        f['funding_rate'] = -0.0003  # 嚴格小於才給分
        _, b = aw.score_accumulation(f)
        self.assertEqual(b['funding'], 0)
        f['ema50_dist_pct'] = -3.0
        _, b = aw.score_accumulation(f)
        self.assertEqual(b['position'], 1)
        f['ema50_dist_pct'] = -3.1  # 深在 EMA50 下方逆勢不給分
        _, b = aw.score_accumulation(f)
        self.assertEqual(b['position'], 0)
        f['ema50_dist_pct'] = 5.1
        _, b = aw.score_accumulation(f)
        self.assertEqual(b['position'], 0)

    def test_missing_features_zero_and_none(self):
        total, b = aw.score_accumulation({})
        self.assertEqual(total, 0)
        self.assertTrue(all(v is None for v in b.values()))


def make_bars(n=160, base=100.0, end_ms=NOW_MS):
    """前段高波動緩降、後段窄幅橫盤的 1h 已收盤 K 線。"""
    bars = []
    for i in range(n):
        open_ms = end_ms - (n - i) * HOUR_MS
        if i < n - 48:
            close = base + (n - 48 - i) * 0.05
        else:
            close = base + (0.3 if i % 2 else -0.3)
        # 波動逐漸收縮：最新 ATR 應落在歷史低百分位
        spread = max(0.4, 3.0 * (1 - i / n))
        bars.append({
            'open_ms': open_ms, 'close_ms': open_ms + HOUR_MS - 1,
            'open': close, 'high': close + spread,
            'low': close - spread, 'close': close,
            'quote_volume': 1_000_000.0,
        })
    return bars


class FeatureTests(unittest.TestCase):
    def test_candle_features_compressed_base(self):
        f = aw.candle_features(make_bars())
        self.assertAlmostEqual(f['price'], 100.3, places=6)
        self.assertLess(f['range_width_24h_pct'], 2.0)
        self.assertLessEqual(f['atr_pctile'], 0.25)
        self.assertIsNotNone(f['ema50_dist_pct'])
        self.assertLess(abs(f['change_24h_pct']), 1.0)

    def test_candle_features_short_history(self):
        f = aw.candle_features(make_bars(n=10))
        self.assertIsNone(f['change_24h_pct'])
        self.assertIsNone(f['range_width_24h_pct'])
        self.assertIsNone(f['ema50_dist_pct'])


def okx_candle_rows(bars):
    return [[str(b['open_ms']), str(b['open']), str(b['high']),
             str(b['low']), str(b['close']), '1000', '1000',
             str(b['quote_volume']), '1'] for b in reversed(bars)]


def make_fake_http(funding_fail=False, universe_fail=False):
    bars = make_bars()
    instruments = [
        {'instId': 'AAA-USDT-SWAP', 'settleCcy': 'USDT',
         'state': 'live', 'instCategory': '1'},
        {'instId': 'BBB-USDT-SWAP', 'settleCcy': 'USDT',
         'state': 'live', 'instCategory': '1'},
        {'instId': 'SOXL-USDT-SWAP', 'settleCcy': 'USDT',
         'state': 'live', 'instCategory': '3'},
        {'instId': 'USDC-USDT-SWAP', 'settleCcy': 'USDT',
         'state': 'live', 'instCategory': '1'},
        {'instId': 'TINY-USDT-SWAP', 'settleCcy': 'USDT',
         'state': 'live', 'instCategory': '1'},
    ]
    tickers = [
        {'instId': 'AAA-USDT-SWAP', 'last': '100.3',
         'volCcy24h': '100000'},
        {'instId': 'BBB-USDT-SWAP', 'last': '100.3',
         'volCcy24h': '50000'},
        {'instId': 'SOXL-USDT-SWAP', 'last': '40',
         'volCcy24h': '1000000'},
        {'instId': 'USDC-USDT-SWAP', 'last': '1',
         'volCcy24h': '1000000'},
        {'instId': 'TINY-USDT-SWAP', 'last': '1',
         'volCcy24h': '100'},  # 成交額低於下限
    ]
    oi = [
        {'instId': 'AAA-USDT-SWAP', 'oiCcy': '130000',
         'oiUsd': '13000000'},
        {'instId': 'BBB-USDT-SWAP', 'oiCcy': '100000',
         'oiUsd': '10000000'},
    ]

    def http_get(url, timeout=20, retries=3, backoff=2.0):
        if universe_fail:
            raise RuntimeError('boom')
        if 'public/instruments' in url:
            return {'data': instruments}
        if 'market/tickers' in url:
            return {'data': tickers}
        if 'public/open-interest' in url:
            return {'data': oi}
        if 'public/funding-rate' in url:
            if funding_fail:
                raise RuntimeError('funding down')
            return {'data': [{'fundingRate': '-0.0005'}]}
        if 'long-short-account-ratio' in url:
            # ratio 0.39 → 空單約 71.9%
            return {'data': [[str(NOW_MS), '0.39']]}
        if 'market/candles' in url:
            return {'data': okx_candle_rows(bars)}
        raise AssertionError(url)

    return http_get


def seeded_conn():
    conn = sqlite3.connect(':memory:')
    aw.init_accum_watch(conn)
    # 24 小時前快照：AAA OI 10M → 現在 13M（+30%）；
    # BBB OI 持平。
    aw.record_snapshots(conn, NOW_MS - DAY_MS, [
        {'symbol': 'AAA', 'inst_id': 'AAA-USDT-SWAP',
         'oi_usd': 10_000_000, 'score': 0, 'breakdown': {}},
        {'symbol': 'BBB', 'inst_id': 'BBB-USDT-SWAP',
         'oi_usd': 10_000_000, 'score': 0, 'breakdown': {}},
    ])
    return conn


class PipelineTests(unittest.TestCase):
    def test_build_candidates_filters_and_scores(self):
        conn = seeded_conn()
        cands, meta = aw.build_candidates(
            conn, http_get=make_fake_http(), now_ms=NOW_MS,
            sleep=lambda s: None)
        symbols = [c['symbol'] for c in cands]
        self.assertEqual(symbols, ['AAA', 'BBB'])  # 排除 tradfi/穩定幣/低量
        aaa = cands[0]
        self.assertAlmostEqual(aaa['oi_change_24h_pct'], 30.0)
        self.assertGreater(aaa['short_pct'], 70)
        self.assertGreaterEqual(aaa['score'], 9)
        self.assertFalse(meta['oi_warmup'])
        self.assertEqual(meta['degraded'], [])

    def test_oi_warmup_without_history(self):
        conn = sqlite3.connect(':memory:')
        aw.init_accum_watch(conn)
        cands, meta = aw.build_candidates(
            conn, http_get=make_fake_http(), now_ms=NOW_MS,
            sleep=lambda s: None)
        self.assertTrue(meta['oi_warmup'])
        self.assertIsNone(cands[0]['oi_change_24h_pct'])
        self.assertIsNone(cands[0]['breakdown']['oi_buildup'])

    def test_funding_failure_degrades(self):
        conn = seeded_conn()
        cands, meta = aw.build_candidates(
            conn, http_get=make_fake_http(funding_fail=True),
            now_ms=NOW_MS, sleep=lambda s: None)
        self.assertIn('funding', meta['degraded'])
        self.assertIsNone(cands[0]['funding_rate'])

    def test_universe_failure_raises(self):
        conn = seeded_conn()
        with self.assertRaises(ScreenerDataError):
            aw.build_candidates(
                conn, http_get=make_fake_http(universe_fail=True),
                now_ms=NOW_MS, sleep=lambda s: None)


class CycleTests(unittest.TestCase):
    def test_cycle_notifies_above_threshold_and_records(self):
        conn = seeded_conn()
        sent = []
        summary = aw.run_accum_cycle(
            conn, lambda t: sent.append(t) or True,
            http_get=make_fake_http(), now_ms=NOW_MS,
            sleep=lambda s: None)
        self.assertIn('AAA', summary['alerts_notified'])
        self.assertTrue(any('蓄勢觀察' in t for t in sent))
        rows = conn.execute(
            'SELECT COUNT(*) FROM accum_snapshots WHERE scan_ts=?',
            (NOW_MS,)).fetchone()[0]
        self.assertEqual(rows, 2)

    def test_cooldown_suppresses_second_cycle(self):
        conn = seeded_conn()
        sent = []
        notify = lambda t: sent.append(t) or True
        aw.run_accum_cycle(conn, notify, http_get=make_fake_http(),
                           now_ms=NOW_MS, sleep=lambda s: None)
        first = len(sent)
        summary = aw.run_accum_cycle(
            conn, notify, http_get=make_fake_http(),
            now_ms=NOW_MS + HOUR_MS, sleep=lambda s: None)
        self.assertEqual(len(sent), first)
        self.assertIn('AAA', summary['alerts_suppressed'])

    def test_failed_delivery_does_not_consume_cooldown(self):
        conn = seeded_conn()
        aw.run_accum_cycle(conn, lambda t: False,
                           http_get=make_fake_http(), now_ms=NOW_MS,
                           sleep=lambda s: None)
        self.assertTrue(aw.alert_cooldown_ok(
            conn, 'AAA', NOW_MS + HOUR_MS))


def outcome_bars(start_ms, hours, path):
    """path: 每小時 (high, low) 相對基準價的倍數。"""
    bars = []
    for i in range(hours):
        high_mult, low_mult = path(i)
        open_ms = start_ms + i * HOUR_MS
        bars.append({
            'open_ms': open_ms, 'close_ms': open_ms + HOUR_MS - 1,
            'open': 100.0, 'high': 100.0 * high_mult,
            'low': 100.0 * low_mult, 'close': 100.0,
            'quote_volume': 1.0,
        })
    return bars


class OutcomeTests(unittest.TestCase):
    def _alert(self, conn):
        cand = {'symbol': 'AAA', 'inst_id': 'AAA-USDT-SWAP',
                'price': 100.0, 'score': 9, 'breakdown': {}}
        return aw.record_alert(conn, cand, NOW_MS, notified=True)

    def test_hit_and_mfe_mae_finalized(self):
        conn = sqlite3.connect(':memory:')
        aw.init_accum_watch(conn)
        self._alert(conn)
        bars = outcome_bars(
            NOW_MS, 80,
            lambda i: (1.06, 0.99) if i == 10 else (1.01, 0.995))
        updated = aw.update_alert_outcomes(
            conn, lambda inst: bars, now_ms=NOW_MS + 80 * HOUR_MS)
        self.assertEqual(updated, 1)
        row = conn.execute(
            'SELECT mfe_24h_pct, mae_24h_pct, mfe_72h_pct, '
            'hit_5_before_3, ambiguous, finalized FROM accum_alerts'
        ).fetchone()
        self.assertAlmostEqual(row[0], 6.0)
        self.assertAlmostEqual(row[2], 6.0)
        self.assertEqual(row[3], 1)
        self.assertEqual(row[4], 0)
        self.assertEqual(row[5], 1)

    def test_ambiguous_same_bar(self):
        conn = sqlite3.connect(':memory:')
        aw.init_accum_watch(conn)
        self._alert(conn)
        bars = outcome_bars(
            NOW_MS, 80,
            lambda i: (1.06, 0.96) if i == 5 else (1.01, 0.995))
        aw.update_alert_outcomes(
            conn, lambda inst: bars, now_ms=NOW_MS + 80 * HOUR_MS)
        row = conn.execute(
            'SELECT hit_5_before_3, ambiguous, finalized '
            'FROM accum_alerts').fetchone()
        self.assertIsNone(row[0])
        self.assertEqual(row[1], 1)
        self.assertEqual(row[2], 1)

    def test_not_finalized_before_72h(self):
        conn = sqlite3.connect(':memory:')
        aw.init_accum_watch(conn)
        self._alert(conn)
        bars = outcome_bars(NOW_MS, 30, lambda i: (1.02, 0.99))
        aw.update_alert_outcomes(
            conn, lambda inst: bars, now_ms=NOW_MS + 30 * HOUR_MS)
        row = conn.execute(
            'SELECT mfe_24h_pct, mfe_72h_pct, finalized '
            'FROM accum_alerts').fetchone()
        self.assertIsNotNone(row[0])
        self.assertIsNone(row[1])
        self.assertEqual(row[2], 0)


class MessageAndReviewTests(unittest.TestCase):
    def test_message_content(self):
        cand = dict(strong_features())
        cand.update({'symbol': 'AAA', 'price': 100.3,
                     'change_24h_pct': 1.0})
        cand['score'], cand['breakdown'] = aw.score_accumulation(cand)
        text = aw.build_accum_alert_message(cand)
        self.assertIn('蓄勢觀察（影子量測，非進場訊號）', text)
        self.assertIn('蓄勢總分 10/10', text)
        self.assertIn('壓縮 3/3｜OI堆積 3/3｜空單 2/2', text)
        self.assertIn('判讀：', text)
        self.assertIn('不自動下單', text)

    def test_review_empty_without_snapshots(self):
        conn = sqlite3.connect(':memory:')
        aw.init_accum_watch(conn)
        self.assertEqual(
            aw.build_accum_review_section(conn, now_ms=NOW_MS), '')

    def test_review_section_content(self):
        conn = seeded_conn()
        aw.run_accum_cycle(conn, lambda t: True,
                           http_get=make_fake_http(), now_ms=NOW_MS,
                           sleep=lambda s: None)
        section = aw.build_accum_review_section(
            conn, now_ms=NOW_MS + DAY_MS)
        self.assertIn('蓄勢觀察（影子量測）', section)
        self.assertIn('掃描 2 輪', section)
        self.assertIn('AAA', section)
        self.assertIn('40 次', section)


if __name__ == '__main__':
    unittest.main()
