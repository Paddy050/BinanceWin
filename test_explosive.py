"""explosive.py 的單元測試（stdlib unittest，合成 K 線，不連網）。"""

import unittest

from explosive import (
    atr,
    bearish_divergence,
    cooldown_ok,
    daily_count_ok,
    detect_pullback,
    detect_stage1,
    rsi_series,
    simulate_outcome,
    to_signal_features_row,
)

T0 = 1_796_688_000_000  # 2026-12-08 00:00 UTC


def bar(i, close, high=None, low=None, quote=100.0, open_=None):
    return {
        "t": T0 + i * 60_000,
        "o": open_ if open_ is not None else close,
        "h": high if high is not None else close,
        "l": low if low is not None else close,
        "c": close,
        "q": quote,
    }


def flat(n, price=0.002, quote=100.0):
    return [bar(i, price, high=price, low=price, quote=quote) for i in range(n)]


class TestStage1(unittest.TestCase):
    def test_no_trigger_on_flat_volume(self):
        # 價格橫盤、量也平：不觸發。
        bars = flat(61, price=0.002, quote=100.0)
        bars.append(bar(61, 0.0021, high=0.0021, low=0.002, quote=120.0))
        self.assertIsNone(detect_stage1(bars, 61, ref_close=0.002))

    def test_no_trigger_on_breakout_without_volume(self):
        # 突破前高，但成交額只有 50 USDT（< min_quote 且 RVOL 不足）。
        bars = flat(60, price=0.002, quote=100.0)
        bars.append(bar(60, 0.0021, high=0.0021, low=0.002, quote=50.0))
        self.assertIsNone(detect_stage1(bars, 60, ref_close=0.0019))

    def test_trigger_on_breakout_plus_rvol(self):
        # 突破前 30 分高點、成交額 40,000（>= 30,000 且為中位數 400 倍）。
        bars = flat(60, price=0.002, quote=100.0)
        bars.append(bar(60, 0.0025, high=0.0026, low=0.0024, quote=40_000.0))
        hit = detect_stage1(bars, 60, ref_close=0.002)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["direction"], "long")
        self.assertAlmostEqual(hit["rvol"], 400.0)
        self.assertAlmostEqual(hit["change_24h"], 0.25)

    def test_no_trigger_when_24h_change_too_small(self):
        # 即使突破＋放量，24h 漲幅只有 5%（< 20%），不是爆發型。
        bars = flat(60, price=0.002, quote=100.0)
        bars.append(bar(60, 0.0021, high=0.0021, low=0.002, quote=40_000.0))
        self.assertIsNone(detect_stage1(bars, 60, ref_close=0.002))

    def test_spread_veto(self):
        bars = flat(60, price=0.002, quote=100.0)
        bars.append(bar(60, 0.0025, high=0.0026, low=0.0024, quote=40_000.0))
        self.assertIsNone(detect_stage1(bars, 60, ref_close=0.002, spread_bps=45.0))
        self.assertIsNotNone(detect_stage1(bars, 60, ref_close=0.002, spread_bps=12.0))

    def test_short_direction(self):
        bars = flat(60, price=0.002, quote=100.0)
        bars.append(bar(60, 0.0015, high=0.0016, low=0.0014, quote=40_000.0))
        hit = detect_stage1(bars, 60, direction="short", ref_close=0.002)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["direction"], "short")

    def test_trigger_with_zero_median_baseline(self):
        # 薄市場：前 60 根大多零成交，中位數為 0。
        # 舊邏輯（中位數含零）會直接回傳 None，漏掉爆發第一根；
        # 新邏輯用非零成交額的中位數當基線，必須觸發。
        bars = [bar(i, 0.002, high=0.002, low=0.002,
                    quote=0.0 if i % 3 else 80.0) for i in range(60)]
        bars.append(bar(60, 0.0025, high=0.0026, low=0.0024, quote=40_000.0))
        hit = detect_stage1(bars, 60, ref_close=0.002)
        self.assertIsNotNone(hit)
        self.assertGreater(hit["rvol"], 3.0)

    def test_no_trigger_when_all_baseline_zero(self):
        bars = [bar(i, 0.002, high=0.002, low=0.002, quote=0.0) for i in range(60)]
        bars.append(bar(60, 0.0025, high=0.0026, low=0.0024, quote=40_000.0))
        self.assertIsNone(detect_stage1(bars, 60, ref_close=0.002))


class TestPullback(unittest.TestCase):
    def _trigger(self, price=0.0025, level=0.002):
        return {"direction": "long", "t": T0 + 60 * 60_000, "price": price,
                "breakout_level": level, "base": level, "quote": 40_000.0,
                "rvol": 400.0, "median_quote": 100.0, "change_24h": 0.25,
                "spread_bps": None}

    def _spike_bars(self):
        # 觸發後：先衝到 0.004（spike top），再回吐到 0.003 附近。
        bars = [bar(61, 0.0030, high=0.0032, low=0.0029, quote=30_000.0),
                bar(62, 0.0038, high=0.0040, low=0.0037, quote=50_000.0),
                bar(63, 0.0032, high=0.0033, low=0.0030, quote=20_000.0),
                bar(64, 0.0029, high=0.0030, low=0.0028, quote=15_000.0)]
        return bars

    def test_no_entry_on_spike_top_without_pullback(self):
        # 只有噴發、沒有回吐到 38.2%：不進場。
        trig = self._trigger()
        bars = flat(61, price=0.002, quote=100.0) + [
            bar(61, 0.0039, high=0.0040, low=0.0038, quote=50_000.0),
            bar(62, 0.0039, high=0.0040, low=0.0038, quote=20_000.0),
            bar(63, 0.00385, high=0.0039, low=0.0038, quote=15_000.0),
        ]
        self.assertIsNone(detect_pullback(bars, trig, 61))

    def test_entry_on_pullback_then_rebreak(self):
        trig = self._trigger()
        bars = flat(61, price=0.002, quote=100.0) + self._spike_bars() + [
            # 回踩低點 0.0028 後盤整，再突破最近 5 根高點 0.0030
            bar(65, 0.0029, high=0.00295, low=0.00285, quote=12_000.0),
            bar(66, 0.0031, high=0.0032, low=0.0030, quote=18_000.0),
        ]
        out = detect_pullback(bars, trig, 61)
        self.assertIsNotNone(out)
        self.assertFalse(out.get("vetoed", False))
        self.assertAlmostEqual(out["entry"], 0.0031)
        # 停損 = 回踩低點 0.0028 × (1 - 0.5%)
        self.assertAlmostEqual(out["stop"], 0.0028 * 0.995)
        # 目標 = 進場 + 2 × 風險
        self.assertAlmostEqual(out["target"], 0.0031 + 2 * (0.0031 - 0.0028 * 0.995))

    def test_risk_too_small_skipped(self):
        # 回踩太淺：進場 0.00332、回踩低點 0.0032，風險只有 4.1% < 5%，
        # 停損落在 1m 雜訊內，跳過不進場。
        trig = self._trigger()
        bars = flat(61, price=0.002, quote=100.0) + [
            bar(61, 0.0030, high=0.0032, low=0.0029, quote=30_000.0),
            bar(62, 0.0038, high=0.0040, low=0.0037, quote=50_000.0),
            bar(63, 0.0032, high=0.00325, low=0.0032, quote=20_000.0),
            bar(64, 0.00325, high=0.00328, low=0.00322, quote=15_000.0),
            bar(65, 0.00332, high=0.00335, low=0.0033, quote=18_000.0),
        ]
        out = detect_pullback(bars, trig, 61)
        self.assertIsNotNone(out)
        self.assertTrue(out.get("skipped"))
        self.assertEqual(out["reason"], "risk_too_small")
        self.assertLess(out["risk_pct"], 0.05)

    def test_rsi_divergence_veto(self):
        trig = self._trigger()
        bars = flat(61, price=0.002, quote=100.0) + self._spike_bars() + [
            bar(65, 0.0029, high=0.00295, low=0.00285, quote=12_000.0),
            bar(66, 0.0031, high=0.0032, low=0.0030, quote=18_000.0),
        ]
        # 價格新高、RSI 更低 → 否決
        out = detect_pullback(bars, trig, 61,
                              swing_highs=[(0.0040, 92.0), (0.0041, 78.0)])
        self.assertIsNotNone(out)
        self.assertTrue(out.get("vetoed"))
        self.assertEqual(out["reason"], "rsi_bearish_divergence")

    def test_pullback_window_expires(self):
        trig = self._trigger()
        # 回踩發生在 6 小時窗口之後：不進場
        bars = flat(61, price=0.002, quote=100.0)
        for i in range(61, 61 + 400):
            bars.append(bar(i, 0.0039, high=0.0040, low=0.0038, quote=5_000.0))
        bars.append(bar(461, 0.0029, high=0.0030, low=0.0028, quote=15_000.0))
        bars.append(bar(462, 0.0031, high=0.0032, low=0.0030, quote=18_000.0))
        self.assertIsNone(detect_pullback(bars, trig, 61))

    def test_breakout_failed_abort(self):
        # 回踩時收盤價跌破突破位（base）：突破失敗，放棄，不進場。
        trig = self._trigger()
        bars = flat(61, price=0.002, quote=100.0) + [
            bar(61, 0.0030, high=0.0032, low=0.0029, quote=30_000.0),
            bar(62, 0.0038, high=0.0040, low=0.0037, quote=50_000.0),
            bar(63, 0.0019, high=0.0020, low=0.0018, quote=20_000.0),
            bar(64, 0.0025, high=0.0026, low=0.0024, quote=18_000.0),
        ]
        out = detect_pullback(bars, trig, 61)
        self.assertIsNotNone(out)
        self.assertTrue(out.get("aborted"))
        self.assertEqual(out["reason"], "breakout_failed")


class TestOutcome(unittest.TestCase):
    def test_tp_then_sl_priority(self):
        bars = [bar(0, 0.0030, high=0.0031, low=0.0029, quote=10_000.0),
                bar(1, 0.0032, high=0.0036, low=0.0029, quote=10_000.0),
                bar(2, 0.0034, high=0.0035, low=0.0033, quote=10_000.0)]
        # 目標 0.0034、停損 0.0028：第 1 根同時碰到目標與停損（低 0.0029 未碰停損）
        out = simulate_outcome(bars, 0, 0.0030, 0.0028, 0.0034)
        self.assertEqual(out["outcome"], "TP")
        self.assertAlmostEqual(out["r"], 2.0)

    def test_stop_first_on_ambiguous_bar(self):
        bars = [bar(0, 0.0030, high=0.0031, low=0.0029, quote=10_000.0),
                bar(1, 0.0030, high=0.0036, low=0.0027, quote=10_000.0)]
        out = simulate_outcome(bars, 0, 0.0030, 0.0028, 0.0034)
        self.assertEqual(out["outcome"], "SL")  # 同根先算停損

    def test_time_expiry(self):
        bars = [bar(i, 0.0030, high=0.0031, low=0.0029, quote=10_000.0) for i in range(5)]
        out = simulate_outcome(bars, 0, 0.0030, 0.0028, 0.0034, expiry_min=2)
        self.assertEqual(out["outcome"], "TIME")


class TestIndicatorsAndGuards(unittest.TestCase):
    def test_atr_and_rsi_smoke(self):
        bars = [bar(i, 0.002 + i * 0.0001, high=0.0022 + i * 0.0001,
                    low=0.0019 + i * 0.0001, quote=100.0) for i in range(30)]
        self.assertIsNotNone(atr(bars))
        rs = rsi_series([b["c"] for b in bars])
        self.assertIsNotNone(rs[-1])
        self.assertGreater(rs[-1], 50.0)
        self.assertIsNone(atr(bars[:5]))
        self.assertTrue(all(x is None for x in rsi_series([0.002] * 5)))

    def test_bearish_divergence(self):
        self.assertTrue(bearish_divergence([(0.0040, 92.0), (0.0041, 78.0)]))
        self.assertFalse(bearish_divergence([(0.0040, 92.0), (0.0041, 95.0)]))
        self.assertFalse(bearish_divergence([(0.0040, 92.0)]))

    def test_cooldown_blocks_second_trigger(self):
        t = T0 + 3_600_000
        self.assertFalse(cooldown_ok(t, t + 30 * 60_000, cooldown_min=60))
        self.assertTrue(cooldown_ok(t, t + 60 * 60_000, cooldown_min=60))
        self.assertTrue(cooldown_ok(None, t, cooldown_min=60))

    def test_daily_cap(self):
        day = (T0 // 86_400_000) * 86_400_000
        now = day + 20 * 3_600_000
        self.assertTrue(daily_count_ok([day + 1 * 3_600_000], now, max_per_day=2))
        self.assertFalse(daily_count_ok([day + 1 * 3_600_000, day + 2 * 3_600_000],
                                        now, max_per_day=2))

    def test_signal_features_row(self):
        trig = {"direction": "long", "t": T0, "price": 0.0025,
                "breakout_level": 0.002, "base": 0.002, "quote": 40_000.0,
                "rvol": 400.0, "median_quote": 100.0, "change_24h": 0.25,
                "spread_bps": None}
        row = to_signal_features_row("IOTXUSDT", trig, None)
        self.assertEqual(row["mode"], "explosive")
        self.assertEqual(row["grade"], "觀察訊號")
        row2 = to_signal_features_row("IOTXUSDT", trig,
                                      {"entry": 0.0031, "stop": 0.0028,
                                       "target": 0.0037, "entry_t": T0 + 60_000,
                                       "spike_top": 0.004, "pullback_low": 0.0028})
        self.assertEqual(row2["grade"], "候選訊號")
        self.assertAlmostEqual(row2["entry"], 0.0031)


if __name__ == "__main__":
    unittest.main()
