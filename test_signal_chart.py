"""signal_chart 與 sendPhoto 測試（2026-12-18 圖表層）。

合成 K 線驗證：波段偵測、結構分類（低點抬高／高點降低／
區間）、趨勢線、分段止盈與結構封頂、caption 內容與長度、
sendPhoto 重試與 caption 截斷、圖表失敗 fallback 純文字、
停用時訊息逐字不變（strong_alert_message／build_daily_message
未被圖表層改動）。
"""
import unittest

import signal_chart as sc
from telegram_send import (CAPTION_LIMIT, TelegramDeliveryError,
                           send_telegram_photo)


def make_candles(closes, spread=0.5):
    rows = []
    for c in closes:
        rows.append({'open': c, 'high': c + spread, 'low': c - spread,
                     'close': c})
    return rows


def zigzag(points, per=6):
    """points 為轉折價，線性插值產生 closes。"""
    closes = []
    for a, b in zip(points, points[1:]):
        for i in range(per):
            closes.append(a + (b - a) * i / per)
    closes.append(points[-1])
    return closes


class SwingTests(unittest.TestCase):
    def test_find_swings_basic(self):
        closes = zigzag([100, 90, 100, 90, 100])
        rows = make_candles(closes)
        sh, sl = sc.find_swings([r['high'] for r in rows],
                                [r['low'] for r in rows])
        self.assertEqual(len(sl), 2)
        self.assertEqual(len(sh), 1)
        self.assertAlmostEqual(sl[0][1], 89.5)
        self.assertAlmostEqual(sh[0][1], 100.5)

    def test_unconfirmed_tail_not_swing(self):
        # 最後 SWING_WINDOW 根內的轉折未確認，不應成為波段點。
        closes = zigzag([100, 90, 100]) + [95, 90]
        rows = make_candles(closes)
        sh, sl = sc.find_swings([r['high'] for r in rows],
                                [r['low'] for r in rows])
        self.assertTrue(all(i < len(rows) - sc.SWING_WINDOW
                            for i, _ in sl))


class StructureTests(unittest.TestCase):
    def test_higher_lows_rising(self):
        # 低點 90→94→97 抬高、高點 100→103→105 抬高 → 上行。
        closes = zigzag([100, 90, 100, 94, 103, 97, 105, 100, 108],
                        per=5)
        st = sc.analyze_structure(make_candles(closes))
        self.assertTrue(st['higher_lows'])
        self.assertIn(st['label'], ('趨勢上行', '震盪上行'))

    def test_lower_highs_falling(self):
        closes = zigzag([100, 110, 100, 106, 96, 102, 92, 98, 88],
                        per=5)
        st = sc.analyze_structure(make_candles(closes))
        self.assertTrue(st['lower_highs'])
        self.assertIn(st['label'], ('趨勢下行', '震盪下行'))

    def test_range_flat(self):
        closes = zigzag([100, 98, 100, 98, 100, 98, 100], per=5)
        st = sc.analyze_structure(make_candles(closes))
        self.assertEqual(st['label'], '區間震盪')

    def test_trendline_last_two_lows(self):
        closes = zigzag([100, 90, 100, 94, 103, 97, 105], per=5)
        st = sc.analyze_structure(make_candles(closes))
        tl = sc.trendline_points(st, '做多')
        self.assertIsNotNone(tl)
        self.assertLess(tl[0][1], tl[1][1])
        self.assertIsNone(sc.trendline_points(
            {'swing_lows': [(1, 1.0)]}, '做多'))

    def test_resistance_zone_above_price(self):
        closes = zigzag([100, 110, 100, 108, 102], per=5)
        st = sc.analyze_structure(make_candles(closes))
        z = st['resistance']
        self.assertIsNotNone(z)
        self.assertGreater(z['center'], st['last_close'])
        self.assertLess(z['low'], z['center'])
        self.assertGreater(z['high'], z['center'])

    def test_narrative_line(self):
        closes = zigzag([100, 90, 100, 94, 103, 97, 105, 100, 108],
                        per=5)
        st = sc.analyze_structure(make_candles(closes))
        line = sc.narrative_line('CKB-USDT-SWAP', '做多', st)
        self.assertTrue(line.startswith('#CKB-USDT-SWAP 小時級別呈現'))
        self.assertIn('低點持續抬高', line)


class TargetTests(unittest.TestCase):
    def test_staged_basic_long(self):
        tps = sc.staged_targets(100, 95, '做多')
        self.assertEqual([t[0] for t in tps], ['TP1', 'TP2', 'TP3'])
        self.assertAlmostEqual(tps[0][1], 105)
        self.assertAlmostEqual(tps[1][1], 107.5)
        self.assertAlmostEqual(tps[2][1], 110)

    def test_staged_short(self):
        tps = sc.staged_targets(100, 105, '做空')
        self.assertAlmostEqual(tps[0][1], 95)
        self.assertAlmostEqual(tps[2][1], 90)

    def test_structure_cap(self):
        # 結構位在 1.2R：TP2/TP3 封頂後去重，只剩 TP1 與封頂段。
        tps = sc.staged_targets(100, 95, '做多', struct_level=106)
        self.assertEqual(len(tps), 2)
        self.assertAlmostEqual(tps[0][1], 105)
        self.assertAlmostEqual(tps[1][1], 106)
        self.assertAlmostEqual(tps[1][2], 1.2)

    def test_structure_beyond_2r_no_cap(self):
        tps = sc.staged_targets(100, 95, '做多', struct_level=120)
        self.assertEqual(len(tps), 3)
        self.assertAlmostEqual(tps[2][1], 110)

    def test_invalid_inputs(self):
        self.assertEqual(sc.staged_targets(None, 95, '做多'), [])
        self.assertEqual(sc.staged_targets(100, 100, '做多'), [])


class CaptionTests(unittest.TestCase):
    def _r(self):
        return {'direction': '做多', 'score': 92, 'lo': 99.0,
                'hi': 101.0, 'price': 100.0, 'stop': 95.0,
                'target': 110.0, 'adx': 30.0, 'volume': 2.5,
                'oi': 0.03, 'funding': 0.0001, 'retest': True,
                'v2': {'expected_r': 0.12, 'room_r': 2.5,
                       'confirmations': 3, 'regime_label': '震盪'}}

    def test_strong_caption_keeps_risk_fields(self):
        closes = zigzag([100, 90, 100, 94, 103, 97, 105], per=5)
        st = sc.analyze_structure(make_candles(closes))
        tps = sc.staged_targets(100, 95, '做多',
                                sc.structure_level(st, '做多'))
        cap = sc.build_strong_caption('BTC-USDT-SWAP', self._r(), st,
                                      tps, '🧪 紙上執行（模擬）')
        for needle in ('止損 95', 'TP1', '預期R +0.12', '衍生品確認 3/3',
                       '🧪 紙上執行', '僅供研究，不自動下單',
                       '紙上結算以原 2R 目標為準'):
            self.assertIn(needle, cap)

    def test_candidate_caption(self):
        closes = zigzag([100, 90, 100, 94, 103, 97, 105], per=5)
        st = sc.analyze_structure(make_candles(closes))
        record = {'entry': {'rank': 1, 'symbol': 'ETH-USDT-SWAP',
                            'r': self._r(),
                            'info': {'expected_r': 0.05,
                                     'confidence': 'ok',
                                     'confirmations': 2,
                                     'regime_label': '震盪',
                                     'bull_regime': False}},
                  'plan': {'executable': True,
                           'position': {'notional_usdt': 10000,
                                        'risk_usdt': 25.0,
                                        'liq_mult': 4.2}}}
        cap = sc.build_candidate_caption(
            record, st, sc.staged_targets(100, 95, '做多'))
        for needle in ('候選層', '止損 95', '強平距離 4.2×止損',
                       '紙上分開追蹤', '僅供研究，不自動下單'):
            self.assertIn(needle, cap)

    def test_render_png(self):
        closes = zigzag([100, 90, 100, 94, 103, 97, 105, 100, 108],
                        per=8)
        rows = make_candles(closes)
        st = sc.analyze_structure(rows)
        png = sc.render_chart_png(rows, 'BTC-USDT-SWAP', '做多', 100,
                                  95, sc.staged_targets(100, 95, '做多'),
                                  st, 'STRONG')
        self.assertTrue(png.startswith(b'\x89PNG'))
        self.assertGreater(len(png), 10000)


class RefZoneTests(unittest.TestCase):
    """影子量測參考區（2026-12-25）：+5%/-3% 區帶數值、
    REF 標籤、caption 說明、Y 軸不壓扁。"""

    def test_measure_ref_zones_values(self):
        z = sc.measure_ref_zones(763.26, breakout_level=762.44,
                                 ema50=766.5)
        self.assertAlmostEqual(z['target'], 763.26 * 1.05)
        self.assertAlmostEqual(z['invalidation'], 763.26 * 0.97)
        self.assertEqual(z['breakout'], 762.44)
        self.assertEqual(z['ema50'], 766.5)
        self.assertIsNone(sc.measure_ref_zones(None))
        self.assertIsNone(sc.measure_ref_zones(0))

    def test_render_ref_zones_labels_and_ylim(self):
        from unittest import mock
        import matplotlib.axes
        closes = zigzag([820, 750, 780, 756, 763.26], per=16)
        rows = make_candles(closes, spread=1.0)
        st = sc.analyze_structure(rows)
        texts, spans, ylims = [], [], []
        orig_text = matplotlib.axes.Axes.text
        orig_patch = matplotlib.axes.Axes.add_patch
        orig_ylim = matplotlib.axes.Axes.set_ylim

        def cap_text(self, x, y, s, *a, **k):
            texts.append(s)
            return orig_text(self, x, y, s, *a, **k)

        def cap_patch(self, patch, *a, **k):
            # 倉位框 Rectangle（寬 14.5）記錄 (y0, y1)
            if getattr(patch, 'get_width', lambda: None)() == 14.5:
                spans.append((patch.get_y(),
                              patch.get_y() + patch.get_height()))
            return orig_patch(self, patch, *a, **k)

        def cap_ylim(self, *a, **k):
            if len(a) == 2:
                ylims.append(a)
            return orig_ylim(self, *a, **k)

        with mock.patch.object(matplotlib.axes.Axes, 'text',
                               cap_text), \
                mock.patch.object(matplotlib.axes.Axes, 'add_patch',
                                  cap_patch), \
                mock.patch.object(matplotlib.axes.Axes, 'set_ylim',
                                  cap_ylim):
            png = sc.render_chart_png(
                rows, 'MU-USDT-SWAP', '做多', 763.26, None, [], st,
                'EARLY BREAKOUT',
                ref_zones=sc.measure_ref_zones(
                    763.26, breakout_level=762.44, ema50=766.5))
        self.assertTrue(png.startswith(b'\x89PNG'))
        joined = ' '.join(texts)
        for needle in ('REF target +5%', '801.42', 'REF invalid -3%',
                       '740.36', 'Breakout 762.44', 'EMA50 766.50'):
            self.assertIn(needle, joined)
        self.assertIn((763.26, 763.26 * 1.05), spans)
        self.assertIn((763.26 * 0.97, 763.26), spans)
        # Y 軸涵蓋區帶但擴張有上限（K 線範圍 749–821，軸高
        # 不超過 target、軸低不低於 invalidation 太多）。
        self.assertTrue(ylims)
        lo, hi = ylims[-1]
        self.assertLessEqual(hi, 821 + 5)
        self.assertGreaterEqual(lo, 763.26 * 0.97 - 5)
        self.assertLess(hi - lo, (821 - 749) * 1.8)

    def test_early_breakout_caption_ref_line(self):
        closes = zigzag([100, 90, 100, 94, 103], per=8)
        st = sc.analyze_structure(make_candles(closes))
        metrics = {'trigger_close': 763.26, 'breakout_level': 762.44,
                   'dist_above_base_low_pct': 0.85, 'rvol': 2.12,
                   'change_24h_pct': -0.64, 'atr_pctile': 0.43,
                   'base_width_pct': 0.73}
        cap = sc.build_early_breakout_caption('MU-USDT-SWAP',
                                              metrics, st)
        self.assertIn('量測參考區', cap)
        self.assertIn('非止盈／止損指令', cap)


class PositionBoxTests(unittest.TestCase):
    """倉位框樣式（2026-12-25）：框座標、R/% 計算、多空方向、
    REF 框不標 R、render 標籤。"""

    def test_long_boxes(self):
        targets = sc.staged_targets(100, 97, '做多')
        b = sc.position_boxes(100, 97, targets, '做多')
        self.assertEqual((b['profit']['y0'], b['profit']['y1']),
                         (100, 106))
        self.assertAlmostEqual(b['profit']['r'], 2.0)
        self.assertAlmostEqual(b['profit']['pct'], 6.0)
        self.assertEqual((b['loss']['y0'], b['loss']['y1']), (97, 100))
        self.assertAlmostEqual(b['loss']['r'], -1.0)
        self.assertAlmostEqual(b['loss']['pct'], -3.0)

    def test_short_boxes_mirrored(self):
        targets = sc.staged_targets(100, 103, '做空')
        b = sc.position_boxes(100, 103, targets, '偏空')
        self.assertEqual((b['profit']['y0'], b['profit']['y1']),
                         (94, 100))
        self.assertAlmostEqual(b['profit']['pct'], 6.0)
        self.assertEqual((b['loss']['y0'], b['loss']['y1']), (100, 103))
        self.assertAlmostEqual(b['loss']['pct'], -3.0)

    def test_capped_target_and_invalid(self):
        # 結構封頂 1.2R：末段即封頂價，框不外推。
        targets = sc.staged_targets(100, 97, '做多', struct_level=103.6)
        b = sc.position_boxes(100, 97, targets, '做多')
        self.assertAlmostEqual(b['profit']['y1'], 103.6)
        self.assertAlmostEqual(b['profit']['r'], 1.2)
        self.assertIsNone(sc.position_boxes(100, 100, targets, '做多'))
        self.assertIsNone(sc.position_boxes(100, 97, [], '做多'))
        self.assertIsNone(sc.position_boxes(None, 97, targets, '做多'))

    def test_ref_boxes_no_r(self):
        z = sc.measure_ref_zones(763.26, breakout_level=762.44)
        b = sc.ref_position_boxes(763.26, z)
        self.assertAlmostEqual(b['profit']['y1'], 763.26 * 1.05)
        self.assertAlmostEqual(b['loss']['y0'], 763.26 * 0.97)
        self.assertNotIn('r', b['profit'])
        self.assertIsNone(sc.ref_position_boxes(763.26, None))

    def test_render_strong_box_labels(self):
        from unittest import mock
        import matplotlib.axes
        closes = zigzag([90, 100, 94, 103, 98, 105], per=14)
        rows = make_candles(closes, spread=0.6)
        st = sc.analyze_structure(rows)
        targets = sc.staged_targets(105, 101.85, '做多')
        texts, boxes = [], []
        orig_text = matplotlib.axes.Axes.text
        orig_patch = matplotlib.axes.Axes.add_patch

        def cap_text(self, x, y, s, *a, **k):
            texts.append(s)
            return orig_text(self, x, y, s, *a, **k)

        def cap_patch(self, patch, *a, **k):
            if getattr(patch, 'get_width', lambda: None)() == 14.5:
                boxes.append((patch.get_y(),
                              patch.get_y() + patch.get_height()))
            return orig_patch(self, patch, *a, **k)

        with mock.patch.object(matplotlib.axes.Axes, 'text',
                               cap_text), \
                mock.patch.object(matplotlib.axes.Axes, 'add_patch',
                                  cap_patch):
            png = sc.render_chart_png(rows, 'BTC-USDT-SWAP', '偏多',
                                      105, 101.85, targets, st,
                                      'STRONG')
        self.assertTrue(png.startswith(b'\x89PNG'))
        joined = ' '.join(texts)
        for needle in ('Entry 105.00', 'SL 101.85', 'TP1', 'TP3',
                       '+2.0R (+6.0%)', '-1.0R (-3.0%)'):
            self.assertIn(needle, joined)
        self.assertIn((105, 111.3), [(round(a, 4), round(b, 4))
                                      for a, b in boxes])
        self.assertIn((101.85, 105), [(round(a, 4), round(b, 4))
                                       for a, b in boxes])


class DirectionVocabularyTests(unittest.TestCase):
    """方向詞彙正規化：worker 傳「偏多／偏空」與圖表層
    「做多／做空」必須得到相同結果（2026-12-19 修復：
    修復前「偏多」被誤判為空，標題、區間帶與分段止盈
    方向全反）。"""

    def test_is_long_vocabularies(self):
        for d in ('做多', '偏多', 'long', 'LONG', ' 做多 '):
            self.assertTrue(sc.is_long(d), d)
        for d in ('做空', '偏空', 'short', 'SHORT', None, '', 1):
            self.assertFalse(sc.is_long(d), d)

    def test_staged_targets_worker_vocabulary(self):
        self.assertEqual(sc.staged_targets(100, 95, '偏多'),
                         sc.staged_targets(100, 95, '做多'))
        self.assertTrue(all(p > 100 for _, p, _ in
                            sc.staged_targets(100, 95, '偏多')))
        self.assertEqual(sc.staged_targets(100, 105, '偏空'),
                         sc.staged_targets(100, 105, '做空'))
        self.assertTrue(all(p < 100 for _, p, _ in
                            sc.staged_targets(100, 105, '偏空')))

    def test_structure_level_worker_vocabulary(self):
        st = {'resistance': {'low': 106.0, 'high': 108.0},
              'support': {'low': 92.0, 'high': 94.0}}
        self.assertEqual(sc.structure_level(st, '偏多'), 106.0)
        self.assertEqual(sc.structure_level(st, '做多'), 106.0)
        self.assertEqual(sc.structure_level(st, '偏空'), 94.0)
        self.assertEqual(sc.structure_level(st, '做空'), 94.0)

    def test_trendline_worker_vocabulary(self):
        st = {'swing_lows': [(1, 90.0), (5, 94.0)],
              'swing_highs': [(2, 110.0), (6, 106.0)]}
        self.assertEqual(sc.trendline_points(st, '偏多'),
                         sc.trendline_points(st, '做多'))
        self.assertEqual(sc.trendline_points(st, '偏多'),
                         [(1, 90.0), (5, 94.0)])
        self.assertEqual(sc.trendline_points(st, '偏空'),
                         [(2, 110.0), (6, 106.0)])

    def _render_capture(self, direction):
        """渲染並攔截標題與區間帶，驗證方向選擇。"""
        from unittest import mock
        import matplotlib.axes
        closes = zigzag([100, 90, 100, 94, 103, 97, 105, 100, 108],
                        per=8)
        rows = make_candles(closes)
        st = sc.analyze_structure(rows)
        st['resistance'] = {'center': 115.0, 'low': 114.0,
                            'high': 116.0}
        st['support'] = {'center': 85.0, 'low': 84.0, 'high': 86.0}
        titles, spans = [], []
        orig_title = matplotlib.axes.Axes.set_title
        orig_span = matplotlib.axes.Axes.axhspan

        def cap_title(self, label, *a, **k):
            titles.append(label)
            return orig_title(self, label, *a, **k)

        def cap_span(self, ymin, ymax, *a, **k):
            spans.append((ymin, ymax))
            return orig_span(self, ymin, ymax, *a, **k)

        with mock.patch.object(matplotlib.axes.Axes, 'set_title',
                               cap_title), \
                mock.patch.object(matplotlib.axes.Axes, 'axhspan',
                                  cap_span):
            png = sc.render_chart_png(
                rows, 'BTC-USDT-SWAP', direction, 100, 95,
                sc.staged_targets(100, 95, direction), st, 'STRONG')
        self.assertTrue(png.startswith(b'\x89PNG'))
        return titles, spans

    def test_render_title_and_zone_worker_vocabulary(self):
        titles, spans = self._render_capture('偏多')
        self.assertIn('LONG', titles[0])
        self.assertEqual(spans, [(114.0, 116.0)])
        titles, spans = self._render_capture('做多')
        self.assertIn('LONG', titles[0])
        self.assertEqual(spans, [(114.0, 116.0)])
        titles, spans = self._render_capture('偏空')
        self.assertIn('SHORT', titles[0])
        self.assertEqual(spans, [(84.0, 86.0)])
        titles, spans = self._render_capture('做空')
        self.assertIn('SHORT', titles[0])
        self.assertEqual(spans, [(84.0, 86.0)])


class FakeResponse:
    def __init__(self, status=200, ok=True):
        self.status_code = status
        self._ok = ok

    def json(self):
        return {'ok': self._ok}


class PhotoSendTests(unittest.TestCase):
    def test_photo_success_and_caption_truncation(self):
        seen = {}

        def post(url, data=None, files=None, timeout=None):
            seen['url'] = url
            seen['caption'] = data['caption']
            seen['file'] = files['photo']
            return FakeResponse()

        ok = send_telegram_photo('tok', 'chat', b'pngbytes',
                                 'x' * 2000, kind='strong', post=post,
                                 sleep=lambda s: None)
        self.assertTrue(ok)
        self.assertIn('sendPhoto', seen['url'])
        self.assertEqual(len(seen['caption']), CAPTION_LIMIT)
        self.assertEqual(seen['file'][1], b'pngbytes')

    def test_photo_retry_then_success(self):
        calls = {'n': 0}

        def post(url, data=None, files=None, timeout=None):
            calls['n'] += 1
            if calls['n'] < 3:
                return FakeResponse(status=502, ok=False)
            return FakeResponse()

        ok = send_telegram_photo('tok', 'chat', b'p', 'cap',
                                 post=post, sleep=lambda s: None)
        self.assertTrue(ok)
        self.assertEqual(calls['n'], 3)

    def test_photo_4xx_no_retry(self):
        calls = {'n': 0}

        def post(url, data=None, files=None, timeout=None):
            calls['n'] += 1
            return FakeResponse(status=400, ok=False)

        with self.assertRaises(TelegramDeliveryError):
            send_telegram_photo('tok', 'chat', b'p', 'cap', post=post,
                                sleep=lambda s: None)
        self.assertEqual(calls['n'], 1)


class WorkerChartPathTests(unittest.TestCase):
    """worker 附圖路徑：失敗 fallback、caption 超限補發、停用等價。"""

    def setUp(self):
        import worker
        self.worker = worker
        self.sent = []
        self.photos = []
        self._orig_tg = worker.telegram
        self._orig_photo = worker.telegram_photo
        self._orig_candles = worker.candles
        worker.telegram = lambda m, kind='notice': self.sent.append(
            (m, kind)) or True
        worker.telegram_photo = lambda p, c, kind='notice': \
            self.photos.append((p, c, kind)) or True

    def tearDown(self):
        self.worker.telegram = self._orig_tg
        self.worker.telegram_photo = self._orig_photo
        self.worker.candles = self._orig_candles

    def _df(self):
        import pandas as pd
        closes = zigzag([100, 90, 100, 94, 103, 97, 105, 100, 108],
                        per=8)
        return pd.DataFrame(make_candles(closes))

    def test_chart_success_sends_photo(self):
        w = self.worker
        w.candles = lambda *a, **k: self._df()
        r = {'direction': '做多', 'price': 100.0, 'stop': 95.0}
        ok = w.send_signal_with_chart(
            'OKX', 'BTC-USDT-SWAP', r,
            lambda st, tg: ('caption text', 'short'), 'STRONG',
            'strong', 'fallback text')
        self.assertTrue(ok)
        self.assertEqual(len(self.photos), 1)
        self.assertEqual(self.photos[0][1], 'caption text')
        self.assertEqual(self.sent, [])

    def test_worker_vocabulary_long_targets_above_entry(self):
        # worker 實際傳入 r['direction']='偏多'：caption_builder
        # 收到的分段止盈必須在進場上方（修復前被誤判為空，
        # TP 全落在進場下方）。
        w = self.worker
        w.candles = lambda *a, **k: self._df()
        seen = {}

        def builder(st, tg):
            seen['targets'] = tg
            return 'cap', 'short'

        r = {'direction': '偏多', 'price': 100.0, 'stop': 95.0}
        ok = w.send_signal_with_chart(
            'OKX', 'BTC-USDT-SWAP', r, builder, 'STRONG',
            'strong', 'fallback text')
        self.assertTrue(ok)
        self.assertTrue(seen['targets'])
        self.assertTrue(all(p > 100 for _, p, _ in seen['targets']))

    def test_worker_vocabulary_short_targets_below_entry(self):
        w = self.worker
        w.candles = lambda *a, **k: self._df()
        seen = {}

        def builder(st, tg):
            seen['targets'] = tg
            return 'cap', 'short'

        r = {'direction': '偏空', 'price': 100.0, 'stop': 105.0}
        ok = w.send_signal_with_chart(
            'OKX', 'BTC-USDT-SWAP', r, builder, 'STRONG',
            'strong', 'fallback text')
        self.assertTrue(ok)
        self.assertTrue(seen['targets'])
        self.assertTrue(all(p < 100 for _, p, _ in seen['targets']))

    def test_long_caption_splits(self):
        w = self.worker
        w.candles = lambda *a, **k: self._df()
        r = {'direction': '做多', 'price': 100.0, 'stop': 95.0}
        long_cap = 'x' * 1500
        w.send_signal_with_chart(
            'OKX', 'BTC-USDT-SWAP', r,
            lambda st, tg: (long_cap, 'short cap'), 'STRONG',
            'strong', 'fallback text')
        self.assertEqual(self.photos[0][1], 'short cap')
        self.assertEqual(self.sent[0][0], long_cap)

    def test_chart_failure_falls_back_to_text(self):
        w = self.worker

        def boom(*a, **k):
            raise RuntimeError('no candles')

        w.candles = boom
        r = {'direction': '做多', 'price': 100.0, 'stop': 95.0}
        ok = w.send_signal_with_chart(
            'OKX', 'BTC-USDT-SWAP', r,
            lambda st, tg: ('cap', 'short'), 'STRONG', 'strong',
            'fallback text')
        self.assertTrue(ok)
        self.assertEqual(self.photos, [])
        self.assertEqual(self.sent[0][0], 'fallback text')

    def test_photo_failure_falls_back_to_text(self):
        w = self.worker
        w.candles = lambda *a, **k: self._df()

        def photo_boom(p, c, kind='notice'):
            raise TelegramDeliveryError('photo failed')

        w.telegram_photo = photo_boom
        r = {'direction': '做多', 'price': 100.0, 'stop': 95.0}
        ok = w.send_signal_with_chart(
            'OKX', 'BTC-USDT-SWAP', r,
            lambda st, tg: ('cap', 'short'), 'STRONG', 'strong',
            'fallback text')
        self.assertTrue(ok)
        self.assertEqual(self.sent[0][0], 'fallback text')

    def test_disabled_messages_unchanged(self):
        # 停用路徑沿用原函式：strong_alert_message 與
        # build_daily_message 的輸出不含圖表層敘述。
        w = self.worker
        r = {'direction': '做多', 'score': 92, 'lo': 99.0, 'hi': 101.0,
             'price': 100.0, 'stop': 95.0, 'target': 110.0,
             'adx': 30.0, 'volume': 2.5, 'oi': 0.03,
             'funding': 0.0001, 'retest': True, 'v2': {}}
        msg = w.strong_alert_message('BTC-USDT-SWAP', r, '')
        self.assertTrue(msg.startswith('🎯 BinanceWin V5.6｜'))
        self.assertNotIn('小時級別呈現', msg)
        self.assertIn('僅供研究，不自動下單', msg)


if __name__ == '__main__':
    unittest.main()


class FibonacciTests(unittest.TestCase):
    def test_up_leg_levels(self):
        # 低點在前（idx1=90）、高點在後（idx3=110）：上行波段。
        fib = sc.fibonacci_levels([100, 95, 105, 110, 108],
                                  [98, 90, 100, 104, 102])
        self.assertEqual(fib['direction'], 'up')
        self.assertEqual((fib['swing_low'], fib['swing_high']), (90, 110))
        rets = dict(fib['retracements'])
        self.assertAlmostEqual(rets[0.382], 110 - 0.382 * 20)
        self.assertAlmostEqual(rets[0.5], 100.0)
        self.assertAlmostEqual(rets[0.618], 110 - 0.618 * 20)
        self.assertAlmostEqual(dict(fib['extensions'])[1.272],
                               90 + 1.272 * 20)

    def test_down_leg_mirrored(self):
        # 高點在前、低點在後：下行波段，回撤在低點上方。
        fib = sc.fibonacci_levels([110, 105, 100, 95],
                                  [104, 100, 95, 90])
        self.assertEqual(fib['direction'], 'down')
        rets = dict(fib['retracements'])
        self.assertAlmostEqual(rets[0.5], 100.0)
        self.assertAlmostEqual(rets[0.618], 90 + 0.618 * 20)
        self.assertAlmostEqual(dict(fib['extensions'])[1.272],
                               110 - 1.272 * 20)

    def test_degenerate_inputs(self):
        self.assertIsNone(sc.fibonacci_levels([], []))
        self.assertIsNone(sc.fibonacci_levels([100, 100], [100, 100]))
        self.assertIsNone(sc.fibonacci_levels([100], [90, 80]))
        self.assertIsNone(sc.fibonacci_levels([None], [90]))

    def test_line_nearest_and_tp_relation(self):
        closes = zigzag([90, 110, 102], per=8)
        st = sc.analyze_structure(make_candles(closes, spread=0.0))
        self.assertIsNotNone(st['fibonacci'])
        line = sc.fibonacci_line(st, 100.0,
                                 sc.staged_targets(100, 95, '做多'))
        self.assertIn('斐波那契', line)
        self.assertIn('0.500 回撤位', line)
        self.assertIn('1.272 延伸位', line)
        self.assertIn('未驗證預測力', line)

    def test_line_entry_outside_range_and_no_fib(self):
        closes = zigzag([90, 110, 102], per=8)
        st = sc.analyze_structure(make_candles(closes, spread=0.0))
        # 進場在區間外仍給事實敘述（最近位階＋距離），不崩潰。
        line = sc.fibonacci_line(st, 130.0)
        self.assertIn('斐波那契', line)
        self.assertEqual(sc.fibonacci_line({}, 100.0), '')
        self.assertEqual(sc.fibonacci_line(st, None), '')

    def test_render_draws_fib_labels_not_on_ref(self):
        closes = zigzag([90, 110, 100, 108], per=10)
        rows = make_candles(closes)
        st = sc.analyze_structure(rows)
        tps = sc.staged_targets(105, 100, '做多')
        png = sc.render_chart_png(rows, 'BTC-USDT-SWAP', '做多', 105,
                                  100, tps, st, 'STRONG')
        self.assertTrue(png.startswith(b'\x89PNG'))
        # REF 圖不畫 Fib（量測圖保持乾淨）也不崩潰。
        png2 = sc.render_chart_png(
            rows, 'MU-USDT-SWAP', '做多', 105, None, [], st,
            'EARLY BREAKOUT',
            ref_zones=sc.measure_ref_zones(105, 104, 106))
        self.assertTrue(png2.startswith(b'\x89PNG'))

    def test_caption_includes_fib_line(self):
        closes = zigzag([90, 110, 100, 108], per=10)
        st = sc.analyze_structure(make_candles(closes))
        tps = sc.staged_targets(105, 100, '做多')
        r = {'direction': '做多', 'score': 90, 'lo': 104.0, 'hi': 106.0,
             'price': 105.0, 'stop': 100.0, 'target': 115.0,
             'adx': 30.0, 'volume': 2.0, 'oi': 0.02,
             'funding': 0.0001, 'retest': False, 'v2': {}}
        cap = sc.build_strong_caption('BTC-USDT-SWAP', r, st, tps)
        self.assertIn('斐波那契', cap)
        self.assertIn('不影響計畫數字', cap)
