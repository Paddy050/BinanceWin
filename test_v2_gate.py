"""v2 主設定測試：五道門檻、冷卻、自動降級、Telegram 訊息欄位。

v2 是在既有強訊號之上再篩選：全部過關才是強訊號，未過關降級
為觀察。本測試覆蓋每道門檻的通過／降級邊界，不連網路、不下單。
"""
import sqlite3
import unittest
from unittest import mock

import v2_gate
from signal_log import init_signal_log
from v2_gate import (apply_v2_gate, auto_demote_state,
                     derivative_confirmations, evaluate_v2_gate)


def strong_row(**overrides):
    """一筆預設能通過數據／確認／空間門檻的強訊號列（預期 R 門檻
    另外用 mock 控制，以隔離其他門檻；定案門檻為 >= 0.0 且信心 ok）。"""
    row = {
        "direction": "偏多",
        "mode": "strict",
        "grade": "強訊號",
        "score": 100,
        "room_r": 2.5,
        "oi": 0.01,
        "oi_change_24h": 0.03,
        "funding": 0.0001,
        "funding_pctile_7d": 0.5,
        "cvd_proxy": 0.2,
        "adx": 30.0,
        "atr_pctile": 0.5,
        "lo": 99.0,
        "hi": 101.0,
        "stop": 97.0,
        "target": 106.0,
        "volume": 2.0,
        "retest": False,
    }
    row.update(overrides)
    return row


def pass_expected_r(score, regime):
    return 0.15, "ok"


class ConfigTest(unittest.TestCase):
    def test_defaults(self):
        self.assertTrue(v2_gate.V2_ENABLED)
        # 定案值：預期 R >= 0.0（原規劃 +0.10 無 ok 分箱可達）、
        # candle_age 上限 120 秒（原規劃 60 秒）。
        self.assertEqual(v2_gate.V2_MIN_EXPECTED_R, 0.0)
        self.assertTrue(v2_gate.V2_REQUIRE_CONFIDENCE_OK)
        self.assertEqual(v2_gate.V2_MAX_CANDLE_AGE_S, 120)
        self.assertEqual(v2_gate.V2_MIN_CONFIRMATIONS, 2)
        self.assertEqual(v2_gate.V2_MIN_ROOM_R, 2.0)
        self.assertEqual(v2_gate.V2_STRONG_COOLDOWN_MIN, 240)
        self.assertEqual(v2_gate.V2_AUTO_DEMOTE_WINDOW, 50)


class ConfirmationTest(unittest.TestCase):
    def test_long_all_confirm(self):
        n, detail = derivative_confirmations("偏多", 0.03, 0.5, 0.2)
        self.assertEqual(n, 3)
        self.assertTrue(all(detail.values()))

    def test_long_funding_overheated_not_confirm(self):
        n, detail = derivative_confirmations("偏多", 0.03, 0.85, 0.2)
        self.assertFalse(detail["funding"])
        self.assertEqual(n, 2)

    def test_long_funding_boundary_080_not_confirm(self):
        _, detail = derivative_confirmations("偏多", 0.03, 0.80, 0.2)
        self.assertFalse(detail["funding"])

    def test_short_confirmations(self):
        n, detail = derivative_confirmations("偏空", 0.02, 0.5, -0.3)
        self.assertEqual(n, 3)
        # 空頭過熱：分位 0.10（資金費深負）不確認。
        n, detail = derivative_confirmations("偏空", 0.02, 0.10, -0.3)
        self.assertFalse(detail["funding"])
        self.assertEqual(n, 2)

    def test_oi_not_rising_and_cvd_wrong_sign(self):
        n, detail = derivative_confirmations("偏多", -0.01, 0.5, -0.2)
        self.assertFalse(detail["oi"])
        self.assertFalse(detail["cvd"])
        self.assertEqual(n, 1)

    def test_missing_counts_as_not_confirm(self):
        n, detail = derivative_confirmations("偏多", None, None, None)
        self.assertEqual(n, 0)
        self.assertFalse(any(detail.values()))

    def test_cvd_zero_not_confirm(self):
        _, detail = derivative_confirmations("偏空", 0.01, 0.5, 0.0)
        self.assertFalse(detail["cvd"])


class GateTest(unittest.TestCase):
    def evaluate(self, row=None, age=30.0, spread=None, demoted=False,
                 regime="空頭", btc=-1):
        return evaluate_v2_gate(row or strong_row(), regime, btc, age,
                                spread_bps=spread, auto_demoted=demoted)

    def test_full_pass_with_mocked_expected_r(self):
        with mock.patch.object(v2_gate, "shadow_expected_r",
                               pass_expected_r):
            passed, reasons, info = self.evaluate()
        self.assertTrue(passed)
        self.assertEqual(reasons, [])
        self.assertEqual(info["confirmations"], 3)
        self.assertEqual(info["expected_r"], 0.15)
        self.assertIn("空頭", info["regime_label"])

    def test_missing_key_feature_demotes(self):
        with mock.patch.object(v2_gate, "shadow_expected_r",
                               pass_expected_r):
            passed, reasons, info = self.evaluate(
                strong_row(oi_change_24h=None))
        self.assertFalse(passed)
        self.assertIn("關鍵特徵缺失", reasons)
        self.assertIn("oi_change_24h", info["missing_features"])

    def test_candle_age_boundary(self):
        # 定案上限 120 秒：120.0 通過、120.1 降級、缺值降級。
        with mock.patch.object(v2_gate, "shadow_expected_r",
                               pass_expected_r):
            passed, _, _ = self.evaluate(age=120.0)
            self.assertTrue(passed)
            passed, reasons, _ = self.evaluate(age=120.1)
            self.assertFalse(passed)
            self.assertIn("K線資料過舊", reasons)
            passed, reasons, _ = self.evaluate(age=None)
            self.assertFalse(passed)
            self.assertIn("K線資料過舊", reasons)

    def test_spread_gate(self):
        with mock.patch.object(v2_gate, "shadow_expected_r",
                               pass_expected_r):
            passed, _, _ = self.evaluate(spread=None)
            self.assertTrue(passed)  # 無逐筆價差時不以價差降級
            passed, reasons, _ = self.evaluate(spread=20.0)
            self.assertFalse(passed)
            self.assertIn("價差過大", reasons)
            passed, _, _ = self.evaluate(spread=15.0)
            self.assertTrue(passed)

    def test_expected_r_real_table_passes_at_final_threshold(self):
        # 定案門檻 >= 0.0：震盪 100 分箱 +0.0459（ok）可通過預期 R 門檻。
        passed, reasons, info = self.evaluate(regime="震盪", btc=0)
        self.assertTrue(passed)
        self.assertEqual(reasons, [])
        self.assertAlmostEqual(info["expected_r"], 0.0459)
        self.assertEqual(info["confidence"], "ok")

    def test_expected_r_negative_ok_bin_blocks(self):
        # 空頭 100 分箱 -0.0877（ok）：信心夠但預期 R 為負，未達門檻。
        passed, reasons, info = self.evaluate()
        self.assertFalse(passed)
        self.assertIn("預期R未達門檻", reasons)
        self.assertAlmostEqual(info["expected_r"], -0.0877)
        self.assertEqual(info["confidence"], "ok")

    def test_expected_r_zero_boundary(self):
        # 邊界：恰好 0.0 且信心 ok 通過；-0.0001 未達門檻。
        with mock.patch.object(v2_gate, "shadow_expected_r",
                               lambda score, regime: (0.0, "ok")):
            passed, _, _ = self.evaluate()
            self.assertTrue(passed)
        with mock.patch.object(v2_gate, "shadow_expected_r",
                               lambda score, regime: (-0.0001, "ok")):
            passed, reasons, _ = self.evaluate()
            self.assertFalse(passed)
            self.assertIn("預期R未達門檻", reasons)

    def test_expected_r_low_confidence_blocks(self):
        # 空頭 90_99 分箱 +0.099（n=112，low）：R 值達定案門檻，
        # 但信心 low 仍要擋。
        passed, reasons, info = self.evaluate(strong_row(score=95))
        self.assertFalse(passed)
        self.assertIn("預期R低信心", reasons)
        self.assertNotIn("預期R未達門檻", reasons)
        self.assertEqual(info["confidence"], "low")

    def test_confirmations_below_two_demotes(self):
        with mock.patch.object(v2_gate, "shadow_expected_r",
                               pass_expected_r):
            passed, reasons, _ = self.evaluate(
                strong_row(oi_change_24h=-0.02, cvd_proxy=-0.1))
        self.assertFalse(passed)
        self.assertIn("衍生品確認不足", reasons)

    def test_room_boundary_and_none(self):
        with mock.patch.object(v2_gate, "shadow_expected_r",
                               pass_expected_r):
            passed, _, _ = self.evaluate(strong_row(room_r=2.0))
            self.assertTrue(passed)
            passed, reasons, _ = self.evaluate(strong_row(room_r=1.99))
            self.assertFalse(passed)
            self.assertIn("盈虧空間不足", reasons)
            # room_r=None：前方無支撐／壓力（空間開放），視為通過。
            passed, _, _ = self.evaluate(strong_row(room_r=None))
            self.assertTrue(passed)

    def test_auto_demoted_blocks(self):
        with mock.patch.object(v2_gate, "shadow_expected_r",
                               pass_expected_r):
            passed, reasons, _ = self.evaluate(demoted=True)
        self.assertFalse(passed)
        self.assertIn("自動降級中", reasons)


class ApplyGateTest(unittest.TestCase):
    def test_demote_and_pass(self):
        good = strong_row()
        bad = strong_row(room_r=1.0)
        watch = strong_row(grade="觀察訊號")
        rows = [good, bad, watch]
        with mock.patch.object(v2_gate, "shadow_expected_r",
                               pass_expected_r):
            demoted = apply_v2_gate(rows, "空頭", -1, 30.0)
        self.assertEqual(demoted, 1)
        self.assertEqual(good["grade"], "強訊號")
        self.assertTrue(good["v2_passed"])
        self.assertEqual(bad["grade"], "觀察訊號")
        self.assertTrue(bad["v2_demoted"])
        self.assertIn("盈虧空間不足", bad["v2_reasons"])
        # 非強訊號列完全不動。
        self.assertNotIn("v2", watch)
        self.assertEqual(watch["grade"], "觀察訊號")

    def test_disabled_gate_is_noop(self):
        row = strong_row(room_r=0.5)
        with mock.patch.object(v2_gate, "V2_ENABLED", False):
            demoted = apply_v2_gate([row], "空頭", -1, 999.0)
        self.assertEqual(demoted, 0)
        self.assertEqual(row["grade"], "強訊號")


class CooldownTest(unittest.TestCase):
    def test_four_hour_cooldown(self):
        import worker
        now = 1_000_000.0
        three_hours_ago = now - 3 * 3600
        four_hours_ago = now - 4 * 3600
        self.assertFalse(worker._strong_alert_due(
            three_hours_ago, now,
            cooldown_min=v2_gate.V2_STRONG_COOLDOWN_MIN))
        self.assertTrue(worker._strong_alert_due(
            four_hours_ago, now,
            cooldown_min=v2_gate.V2_STRONG_COOLDOWN_MIN))
        # 第一次通知永遠不被冷卻擋住（既有行為不變）。
        self.assertTrue(worker._strong_alert_due(
            None, now, cooldown_min=v2_gate.V2_STRONG_COOLDOWN_MIN))


class AutoDemoteTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        init_signal_log(self.conn)
        self.t = 1_700_000_000_000

    def tearDown(self):
        self.conn.close()

    def add_settled(self, r_values, grade="強訊號"):
        for value in r_values:
            self.t += 900_000
            self.conn.execute(
                "INSERT INTO signal_features "
                "(venue, symbol, t, mode, grade, outcome, r_multiple, "
                "exit_ms) VALUES ('OKX', 'BTC-USDT-SWAP', ?, 'strict', "
                "?, 'TP', ?, ?)",
                (self.t, grade, value, self.t))
        self.conn.commit()

    def test_negative_rolling_average_demotes(self):
        self.add_settled([-0.5] * 25)
        demoted, info = auto_demote_state(self.conn)
        self.assertTrue(demoted)
        self.assertEqual(info["n"], 25)
        self.assertAlmostEqual(info["avg_r"], -0.5)

    def test_positive_average_does_not_demote(self):
        self.add_settled([0.4] * 25)
        demoted, _ = auto_demote_state(self.conn)
        self.assertFalse(demoted)

    def test_too_few_samples_does_not_demote(self):
        self.add_settled([-1.0] * 5)
        demoted, info = auto_demote_state(self.conn)
        self.assertFalse(demoted)
        self.assertEqual(info["n"], 5)

    def test_recovery_when_average_returns_non_negative(self):
        self.add_settled([-0.5] * 25)
        demoted, _ = auto_demote_state(self.conn)
        self.assertTrue(demoted)
        # 新的正 R 結算把滾動平均拉回 >= 0（視窗取最近 50 筆）。
        self.add_settled([1.0] * 25)
        demoted, info = auto_demote_state(self.conn)
        self.assertFalse(demoted)
        self.assertGreaterEqual(info["avg_r"], 0)

    def test_watch_grade_rows_ignored(self):
        self.add_settled([-1.0] * 30, grade="觀察訊號")
        demoted, info = auto_demote_state(self.conn)
        self.assertFalse(demoted)
        self.assertEqual(info["n"], 0)

    def test_disabled_switch_never_demotes(self):
        self.add_settled([-0.5] * 25)
        with mock.patch.object(v2_gate, "V2_AUTO_DEMOTE_ENABLED", False):
            demoted, _ = auto_demote_state(self.conn)
        self.assertFalse(demoted)

    def test_missing_table_is_safe(self):
        empty = sqlite3.connect(":memory:")
        demoted, info = auto_demote_state(empty)
        self.assertFalse(demoted)
        self.assertEqual(info["n"], 0)
        empty.close()


class BullRegimeGateTest(unittest.TestCase):
    """2026-12-17 牛市狀態門檻：BTC 多頭時強訊號降級為觀察。

    證據：離線驗證時間外測試集牛市 -0.256R／熊市 +0.264R，
    校準表牛市分箱期望 R 全為負。此門檻只收緊、不放寬。
    """

    def evaluate(self, regime, btc):
        with mock.patch.object(v2_gate, "shadow_expected_r",
                               pass_expected_r):
            return evaluate_v2_gate(strong_row(), regime, btc, 30.0)

    def test_bull_regime_demotes_even_when_all_else_passes(self):
        passed, reasons, info = self.evaluate("多頭", 1)
        self.assertFalse(passed)
        self.assertIn("牛市狀態降級", reasons)
        self.assertIn("regime_bull", info["reason_codes"])
        self.assertTrue(info["bull_regime"])

    def test_bear_and_range_do_not_trigger(self):
        for regime, btc in (("空頭", -1), ("震盪", 0), ("未知", None)):
            passed, reasons, info = self.evaluate(regime, btc)
            self.assertTrue(passed, (regime, reasons))
            self.assertNotIn("regime_bull", info["reason_codes"])
            self.assertFalse(info["bull_regime"])

    def test_btc_direction_alone_marks_bull(self):
        passed, _, info = self.evaluate("未知", 1)
        self.assertFalse(passed)
        self.assertIn("regime_bull", info["reason_codes"])

    def test_env_disable_restores_pass(self):
        with mock.patch.object(v2_gate, "V2_BULL_REGIME_DEMOTE", False):
            passed, reasons, info = self.evaluate("多頭", 1)
        self.assertTrue(passed)
        self.assertNotIn("regime_bull", info["reason_codes"])
        # 關閉門檻不影響 bull_regime 的記錄值。
        self.assertTrue(info["bull_regime"])

    def test_apply_marks_reason_codes_on_row(self):
        row = strong_row()
        with mock.patch.object(v2_gate, "shadow_expected_r",
                               pass_expected_r):
            demoted = apply_v2_gate([row], "多頭", 1, 30.0)
        self.assertEqual(demoted, 1)
        self.assertEqual(row["grade"], "觀察訊號")
        self.assertIn("牛市狀態降級", row["v2_reasons"])
        self.assertIn("regime_bull", row["v2_reason_codes"])


class DemotionReasonCodesTest(unittest.TestCase):
    """降級原因碼：每道門檻有機器可讀代碼，供 Scan complete 統計。"""

    def evaluate(self, row=None, age=30.0, spread=None, demoted=False,
                 regime="空頭", btc=-1):
        with mock.patch.object(v2_gate, "shadow_expected_r",
                               pass_expected_r):
            return evaluate_v2_gate(row or strong_row(), regime, btc, age,
                                    spread_bps=spread, auto_demoted=demoted)

    def test_missing_feature_code_names_the_feature(self):
        _, _, info = self.evaluate(strong_row(oi_change_24h=None, cvd_proxy=None))
        self.assertIn("data_missing:oi_change_24h", info["reason_codes"])
        self.assertIn("data_missing:cvd_proxy", info["reason_codes"])

    def test_each_gate_has_a_code(self):
        _, _, info = self.evaluate(age=999.0)
        self.assertIn("candle_age", info["reason_codes"])
        _, _, info = self.evaluate(spread=99.0)
        self.assertIn("spread", info["reason_codes"])
        _, _, info = self.evaluate(strong_row(cvd_proxy=-0.5,
                                              funding_pctile_7d=0.95))
        self.assertIn("derivatives", info["reason_codes"])
        _, _, info = self.evaluate(strong_row(room_r=1.0))
        self.assertIn("room", info["reason_codes"])
        _, _, info = self.evaluate(demoted=True)
        self.assertIn("auto_demote", info["reason_codes"])

    def test_expected_r_and_confidence_codes(self):
        with mock.patch.object(v2_gate, "shadow_expected_r",
                               lambda s, r: (-0.2, "ok")):
            _, _, info = evaluate_v2_gate(strong_row(), "空頭", -1, 30.0)
        self.assertIn("expected_r", info["reason_codes"])
        with mock.patch.object(v2_gate, "shadow_expected_r",
                               lambda s, r: (0.05, "low")):
            _, _, info = evaluate_v2_gate(strong_row(), "空頭", -1, 30.0)
        self.assertIn("confidence", info["reason_codes"])

    def test_passing_signal_has_no_codes(self):
        passed, reasons, info = self.evaluate()
        self.assertTrue(passed)
        self.assertEqual(info["reason_codes"], [])

    def test_counts_merge_data_missing_and_skip_passed(self):
        bull = strong_row()
        missing = strong_row(oi_change_24h=None)
        good = strong_row()
        with mock.patch.object(v2_gate, "shadow_expected_r",
                               pass_expected_r):
            apply_v2_gate([bull], "多頭", 1, 30.0)
            apply_v2_gate([missing, good], "空頭", -1, 30.0)
        counts = v2_gate.demotion_reason_counts([bull, missing, good])
        self.assertEqual(counts, {"regime_bull": 1, "data_missing": 1})
        self.assertEqual(v2_gate.format_demotion_breakdown(counts),
                         "data_missing:1,regime_bull:1")
        self.assertEqual(v2_gate.format_demotion_breakdown({}), "")

    def test_config_default_bull_demote_enabled(self):
        self.assertTrue(v2_gate.V2_BULL_REGIME_DEMOTE)


class TelegramMessageTest(unittest.TestCase):
    def test_strong_message_has_v2_fields(self):
        import worker
        row = strong_row()
        with mock.patch.object(v2_gate, "shadow_expected_r",
                               pass_expected_r):
            apply_v2_gate([row], "空頭", -1, 30.0)
        message = worker.strong_alert_message("BTC-USDT-SWAP", row)
        self.assertIn("市場狀態 空頭|adx_ge25|atr_mid", message)
        self.assertIn("預期R +0.15", message)
        self.assertIn("衍生品確認 3/3", message)
        self.assertIn("空間 2.5R", message)
        self.assertIn("BTC-USDT-SWAP 偏多 100分", message)

    def test_message_open_room_text(self):
        import worker
        row = strong_row(room_r=None)
        with mock.patch.object(v2_gate, "shadow_expected_r",
                               pass_expected_r):
            apply_v2_gate([row], "空頭", -1, 30.0)
        message = worker.strong_alert_message("SOL-USDT-SWAP", row)
        self.assertIn("空間 開放", message)

    def test_message_without_v2_info_still_works(self):
        import worker
        message = worker.strong_alert_message("ETH-USDT-SWAP",
                                              strong_row())
        self.assertIn("ETH-USDT-SWAP", message)
        self.assertNotIn("預期R", message)


if __name__ == "__main__":
    unittest.main()
