"""signal_log.py 的單元測試（只用標準函式庫，記憶體內 SQLite）。

執行方式（只跑這個檔案，不要跑專案原本的測試）：
    cd ~/workspace/binancewin-upgrade
    python3 -m unittest test_signal_log -v

注意：這裡不 import、不執行專案原本的任何程式碼，
測試對象只有本目錄的 signal_log.py。
"""

import math
import sqlite3
import unittest

from signal_log import (
    feature_summary,
    init_signal_log,
    log_signal,
    update_outcome,
)


def sample_row(**overrides):
    """一筆典型的 assess() 回傳 dict（balanced / 強訊號）。"""
    row = {
        "direction": "偏多",
        "mode": "balanced",
        "grade": "強訊號",
        "score": 92,
        "adx": 28.5,
        "rsi": 61.0,
        "k": 70.0,
        "d": 65.0,
        "j": 80.0,
        "macd": 0.0012,
        "volume": 2.3,
        "atr": 12.5,
        "extension_atr": 0.8,
        "room_r": 2.1,
        "retest": True,
        "oi": 0.015,
        "funding": 0.0002,
        "price": 100.0,
        "stop": 98.0,
        "target": 104.0,
        "lo": 99.5,
        "hi": 100.5,
        "t": 1796873600000,
    }
    row.update(overrides)
    return row


class TestLogSignal(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        init_signal_log(self.conn)

    def tearDown(self):
        self.conn.close()

    def _fetch_one(self, **where):
        columns = ", ".join(where) if where else "*"
        clause = " AND ".join(f"{k}=?" for k in where) if where else "1"
        return self.conn.execute(
            f"SELECT {columns} FROM signal_features WHERE {clause}",
            tuple(where.values()),
        ).fetchone()

    def test_insert_and_duplicate_ignore(self):
        """寫入一次成功，同一主鍵再寫一次會被忽略，回傳 False。"""
        first = log_signal(self.conn, "OKX", "BTC-USDT-SWAP",
                           sample_row(), 1, "多頭")
        second = log_signal(self.conn, "OKX", "BTC-USDT-SWAP",
                            sample_row(), 1, "多頭")
        self.assertTrue(first)
        self.assertFalse(second)
        count = self.conn.execute(
            "SELECT COUNT(*) FROM signal_features").fetchone()[0]
        self.assertEqual(count, 1)

    def test_same_signal_different_mode_is_separate_row(self):
        """同一個 t、不同 mode 是不同列（balanced / strict / retest 各一列）。"""
        for mode in ("balanced", "strict", "retest"):
            self.assertTrue(log_signal(
                self.conn, "OKX", "ETH-USDT-SWAP",
                sample_row(mode=mode), 1, "多頭"))
        count = self.conn.execute(
            "SELECT COUNT(*) FROM signal_features").fetchone()[0]
        self.assertEqual(count, 3)

    def test_missing_oi_funding_stored_as_null_not_zero(self):
        """OI / 資金費率缺資料時存 NULL，絕對不是 0。"""
        row = sample_row()
        del row["oi"]
        del row["funding"]
        self.assertTrue(log_signal(self.conn, "OKX", "BTC-USDT-SWAP",
                                   row, 1, "多頭"))
        oi, funding = self.conn.execute(
            "SELECT oi_change, funding_rate FROM signal_features"
        ).fetchone()
        self.assertIsNone(oi)
        self.assertIsNone(funding)

    def test_explicit_none_oi_funding_stored_as_null(self):
        """oi=None / funding=None 也存 NULL；但 oi=0.0 是合法值，要留著。"""
        self.assertTrue(log_signal(self.conn, "OKX", "BTC-USDT-SWAP",
                                   sample_row(oi=None, funding=None),
                                   1, "多頭"))
        oi, funding = self.conn.execute(
            "SELECT oi_change, funding_rate FROM signal_features"
        ).fetchone()
        self.assertIsNone(oi)
        self.assertIsNone(funding)

        self.assertTrue(log_signal(self.conn, "OKX", "ETH-USDT-SWAP",
                                   sample_row(oi=0.0, funding=0.0, t=1796873600001),
                                   1, "多頭"))
        oi, funding = self.conn.execute(
            "SELECT oi_change, funding_rate FROM signal_features "
            "WHERE symbol='ETH-USDT-SWAP'").fetchone()
        self.assertEqual(oi, 0.0)
        self.assertEqual(funding, 0.0)

    def test_nonfinite_values_become_null(self):
        """NaN / inf / 無法轉數字的欄位都變 NULL，寫入本身不能失敗。"""
        row = sample_row(
            adx=float("nan"), rsi=float("inf"), k="not-a-number",
            oi=float("nan"), funding=float("-inf"),
            volume="abc", room_r=float("nan"),
        )
        self.assertTrue(log_signal(self.conn, "OKX", "BTC-USDT-SWAP",
                                   row, 1, "多頭"))
        fetched = self.conn.execute(
            "SELECT adx, rsi, k, oi_change, funding_rate, "
            "volume_multiple, room_r FROM signal_features"
        ).fetchone()
        self.assertEqual(fetched, (None, None, None, None, None, None, None))

    def test_atr_pct_computed_and_zero_price_is_null(self):
        """atr_pct = 100*atr/price；price<=0 或缺資料時是 NULL。"""
        self.assertTrue(log_signal(self.conn, "OKX", "BTC-USDT-SWAP",
                                   sample_row(price=100.0, atr=12.5),
                                   1, "多頭"))
        atr_pct = self.conn.execute(
            "SELECT atr_pct FROM signal_features").fetchone()[0]
        self.assertAlmostEqual(atr_pct, 12.5)

        self.assertTrue(log_signal(self.conn, "OKX", "ETH-USDT-SWAP",
                                   sample_row(price=0, t=1796873600001),
                                   1, "多頭"))
        atr_pct = self.conn.execute(
            "SELECT atr_pct FROM signal_features "
            "WHERE symbol='ETH-USDT-SWAP'").fetchone()[0]
        self.assertIsNone(atr_pct)

    def test_log_signal_requires_t(self):
        """沒有 t（主鍵必填）就回傳 False，什麼都不寫。"""
        row = sample_row()
        del row["t"]
        self.assertFalse(log_signal(self.conn, "OKX", "BTC-USDT-SWAP",
                                    row, 1, "多頭"))
        self.assertFalse(log_signal(self.conn, "OKX", "BTC-USDT-SWAP",
                                    None, 1, "多頭"))
        count = self.conn.execute(
            "SELECT COUNT(*) FROM signal_features").fetchone()[0]
        self.assertEqual(count, 0)

    def test_outcome_update_from_null(self):
        """outcome 還是 NULL 時可以寫入終端結果，附帶欄位一起存。"""
        log_signal(self.conn, "OKX", "BTC-USDT-SWAP",
                   sample_row(), 1, "多頭")
        updated = update_outcome(
            self.conn, "OKX", "BTC-USDT-SWAP", 1796873600000,
            "balanced", "強訊號", "TP",
            net_pct=1.8, r_multiple=2.0, mfe=2.5, mae=0.4,
            exit_ms=1796877200000)
        self.assertTrue(updated)
        fetched = self.conn.execute(
            "SELECT outcome, net_pct, r_multiple, mfe, mae, exit_ms "
            "FROM signal_features").fetchone()
        self.assertEqual(fetched, ("TP", 1.8, 2.0, 2.5, 0.4, 1796877200000))

    def test_outcome_update_does_not_overwrite_terminal(self):
        """終端結果一旦寫入，之後不管是終端還是非終端，都不能覆寫。"""
        log_signal(self.conn, "OKX", "BTC-USDT-SWAP",
                   sample_row(), 1, "多頭")
        self.assertTrue(update_outcome(
            self.conn, "OKX", "BTC-USDT-SWAP", 1796873600000,
            "balanced", "強訊號", "TP", net_pct=1.8, r_multiple=2.0))
        # 非終端結果不能覆寫 TP。
        self.assertFalse(update_outcome(
            self.conn, "OKX", "BTC-USDT-SWAP", 1796873600000,
            "balanced", "強訊號", "OPEN", net_pct=0.5))
        # 另一個終端結果也不能覆寫 TP（先到先贏）。
        self.assertFalse(update_outcome(
            self.conn, "OKX", "BTC-USDT-SWAP", 1796873600000,
            "balanced", "強訊號", "SL", net_pct=-1.0, r_multiple=-1.0))
        outcome, net_pct = self.conn.execute(
            "SELECT outcome, net_pct FROM signal_features").fetchone()
        self.assertEqual(outcome, "TP")
        self.assertEqual(net_pct, 1.8)

    def test_nonterminal_outcome_can_be_replaced_by_terminal(self):
        """outcome 是 GAP 這類非終端結果時，終端結果可以覆寫它。"""
        log_signal(self.conn, "OKX", "BTC-USDT-SWAP",
                   sample_row(), 1, "多頭")
        self.assertTrue(update_outcome(
            self.conn, "OKX", "BTC-USDT-SWAP", 1796873600000,
            "balanced", "強訊號", "GAP"))
        self.assertTrue(update_outcome(
            self.conn, "OKX", "BTC-USDT-SWAP", 1796873600000,
            "balanced", "強訊號", "SL", net_pct=-1.2, r_multiple=-1.0))
        outcome = self.conn.execute(
            "SELECT outcome FROM signal_features").fetchone()[0]
        self.assertEqual(outcome, "SL")

    def test_update_outcome_missing_row_returns_false(self):
        """找不到列、或 outcome 是空的，都回傳 False。"""
        self.assertFalse(update_outcome(
            self.conn, "OKX", "BTC-USDT-SWAP", 1796873600000,
            "balanced", "強訊號", "TP"))
        log_signal(self.conn, "OKX", "BTC-USDT-SWAP",
                   sample_row(), 1, "多頭")
        self.assertFalse(update_outcome(
            self.conn, "OKX", "BTC-USDT-SWAP", 1796873600000,
            "balanced", "強訊號", ""))

    def test_update_outcome_keeps_existing_values_when_none_passed(self):
        """傳 None 的欄位保持原值，不會把已有的 mfe 蓋成 NULL。"""
        log_signal(self.conn, "OKX", "BTC-USDT-SWAP",
                   sample_row(), 1, "多頭")
        update_outcome(
            self.conn, "OKX", "BTC-USDT-SWAP", 1796873600000,
            "balanced", "強訊號", "TP", mfe=2.5)
        # 第二次更新只給 net_pct，mfe 應該還在。
        update_outcome(
            self.conn, "OKX", "BTC-USDT-SWAP", 1796873600000,
            "balanced", "強訊號", "TP")
        # 注意：第二次呼叫會因為已是終端結果而被擋下，所以 mfe 仍是 2.5。
        # 這裡驗證的是「被擋下時也不會清掉舊值」。
        mfe = self.conn.execute(
            "SELECT mfe FROM signal_features").fetchone()[0]
        self.assertEqual(mfe, 2.5)

    def test_feature_summary_counts(self):
        """feature_summary() 的分組計數和缺資料計數要正確。"""
        log_signal(self.conn, "OKX", "BTC-USDT-SWAP",
                   sample_row(), 1, "多頭")
        log_signal(self.conn, "OKX", "ETH-USDT-SWAP",
                   sample_row(mode="strict", grade="候選訊號",
                              oi=None, t=1796873600001),
                   -1, "空頭")
        log_signal(self.conn, "BingX", "SOL-USDT",
                   sample_row(mode="retest", grade="觀察訊號",
                              funding=None, t=1796873600002),
                   0, "震盪")
        update_outcome(self.conn, "OKX", "BTC-USDT-SWAP", 1796873600000,
                       "balanced", "強訊號", "TP", net_pct=1.0)
        summary = feature_summary(self.conn)
        self.assertEqual(summary["total"], 3)
        self.assertEqual(summary["by_grade"],
                         {"強訊號": 1, "候選訊號": 1, "觀察訊號": 1})
        self.assertEqual(summary["by_mode"],
                         {"balanced": 1, "strict": 1, "retest": 1})
        self.assertEqual(summary["by_regime"],
                         {"多頭": 1, "空頭": 1, "震盪": 1})
        self.assertEqual(summary["null_oi_change"], 1)
        self.assertEqual(summary["null_funding_rate"], 1)
        self.assertEqual(summary["with_outcome"], 1)
        self.assertEqual(summary["terminal_outcome"], 1)

    def test_feature_summary_empty_table(self):
        """空表回傳全 0，不拋錯。"""
        summary = feature_summary(self.conn)
        self.assertEqual(summary["total"], 0)
        self.assertEqual(summary["by_grade"], {})
        self.assertEqual(summary["null_oi_change"], 0)
        self.assertEqual(summary["null_funding_rate"], 0)

    def test_feature_summary_no_table(self):
        """表還沒建立時回傳全 0，不拋錯。"""
        conn = sqlite3.connect(":memory:")
        try:
            summary = feature_summary(conn)
            self.assertEqual(summary["total"], 0)
            self.assertEqual(summary["by_grade"], {})
        finally:
            conn.close()

    def test_nan_is_not_stored_anywhere(self):
        """整列寫入後，資料庫裡不應該出現 NaN（SQLite 會存成 NULL）。"""
        log_signal(self.conn, "OKX", "BTC-USDT-SWAP",
                   sample_row(adx=float("nan"), rsi=float("inf")),
                   1, "多頭")
        values = self.conn.execute(
            "SELECT adx, rsi FROM signal_features").fetchone()
        for value in values:
            self.assertFalse(
                isinstance(value, float) and math.isnan(value),
                "NaN 不應該寫進資料庫")
            self.assertFalse(
                isinstance(value, float) and math.isinf(value),
                "inf 不應該寫進資料庫")


if __name__ == "__main__":
    unittest.main()
