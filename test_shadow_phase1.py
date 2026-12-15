"""影子精進第一階段（2026-12-16）測試：只用標準函式庫，記憶體內 SQLite。

覆蓋：
1. 數據品質：缺值存 NULL 且 missing_features 明確標記、feature_ages 記錄延遲。
2. 市場狀態標籤：regime_label 組合 BTC 趨勢 × ADX 區間 × ATR 百分位區間。
3. 影子預期 R：分狀態查表、低信心標記、未知狀態 fallback。
4. 止損距離：stop_atr_mult 與 target_r 計算。
5. 健康檢查：health_check 筆數與最後寫入時間。
6. 影子保證：log_signal 不改變 r 的評分欄位、舊資料庫自動補欄位。

執行：python3 -m unittest test_shadow_phase1 -v
"""

import json
import sqlite3
import time
import unittest

from signal_log import (
    health_check,
    init_signal_log,
    log_signal,
    regime_label,
    shadow_expected_r,
)


def sample_row(**overrides):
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
        "macd_4h": 0.0008,
        "volume": 2.3,
        "atr": 10.0,
        "extension_atr": 0.8,
        "room_r": 2.1,
        "retest": True,
        "oi": 0.05,
        "oi_change_24h": 0.12,
        "funding": 0.0001,
        "funding_pctile_7d": 0.6,
        "cvd_proxy": 0.3,
        "price": 1500.0,
        "stop": 1480.0,
        "target": 1540.0,
        "lo": 1495.0,
        "hi": 1505.0,
        "t": int(time.time() * 1000),
        "oi_age_s": 12.0,
        "funding_age_s": 30.0,
        "atr_pctile": 0.8,
    }
    row.update(overrides)
    return row


class ShadowPhase1Test(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        init_signal_log(self.conn)

    def fetch(self):
        cur = self.conn.execute("SELECT * FROM signal_features")
        cols = [d[0] for d in cur.description]
        rows = cur.fetchall()
        self.assertEqual(len(rows), 1)
        return dict(zip(cols, rows[0]))

    def test_missing_features_marked_not_zero(self):
        r = sample_row(oi=None, funding=None, cvd_proxy=None,
                       oi_change_24h=None, funding_pctile_7d=None)
        self.assertTrue(log_signal(self.conn, "OKX", "ETH-USDT-SWAP", r, 1, "多頭"))
        row = self.fetch()
        self.assertIsNone(row["oi_change"])
        self.assertIsNone(row["funding_rate"])
        missing = json.loads(row["missing_features"])
        for name in ("oi_change", "funding_rate", "cvd_proxy",
                     "oi_change_24h", "funding_pctile_7d", "spread_bps"):
            self.assertIn(name, missing)
        self.assertNotIn("macd_4h", missing)

    def test_feature_ages_recorded(self):
        r = sample_row()
        self.assertTrue(log_signal(self.conn, "OKX", "ETH-USDT-SWAP", r, -1, "空頭"))
        ages = json.loads(self.fetch()["feature_ages"])
        self.assertEqual(ages["oi_age_s"], 12.0)
        self.assertEqual(ages["funding_age_s"], 30.0)
        self.assertIn("candle_age_s", ages)
        self.assertGreaterEqual(ages["candle_age_s"], 0)

    def test_regime_label_composition(self):
        self.assertEqual(regime_label(-1, 28.5, 0.8), "空頭|adx_ge25|atr_high")
        self.assertEqual(regime_label(1, 10.0, 0.1), "多頭|adx_lt20|atr_low")
        self.assertEqual(regime_label(0, 22.0, 0.5), "震盪|adx_20_25|atr_mid")
        self.assertEqual(regime_label(None, None, None), "未知|na|na")
        r = sample_row()
        log_signal(self.conn, "OKX", "ETH-USDT-SWAP", r, -1, "空頭")
        row = self.fetch()
        self.assertEqual(row["regime_label"], "空頭|adx_ge25|atr_high")
        self.assertEqual(row["adx_bucket"], "adx_ge25")
        self.assertEqual(row["atr_bucket"], "atr_high")
        self.assertAlmostEqual(row["atr_pctile"], 0.8)

    def test_shadow_expected_r_lookup(self):
        # 空頭 85_89 箱：n=618 >= 200，信心 ok
        value, conf = shadow_expected_r(85, "空頭")
        self.assertAlmostEqual(value, 0.0367)
        self.assertEqual(conf, "ok")
        # 多頭 90_99 箱：n=90 < 200，低信心
        value, conf = shadow_expected_r(92, "多頭")
        self.assertAlmostEqual(value, 0.0)
        self.assertEqual(conf, "low")
        # 未知狀態 fallback 整體表且低信心
        value, conf = shadow_expected_r(100, "未知")
        self.assertAlmostEqual(value, -0.0458)
        self.assertEqual(conf, "low")
        # score 缺失
        value, conf = shadow_expected_r(None, "空頭")
        self.assertIsNone(value)
        self.assertEqual(conf, "low")
        # 寫入列
        r = sample_row(score=85)
        log_signal(self.conn, "OKX", "ETH-USDT-SWAP", r, -1, "空頭")
        row = self.fetch()
        self.assertAlmostEqual(row["shadow_expected_r"], 0.0367)
        self.assertEqual(row["shadow_confidence"], "ok")

    def test_stop_distance_recorded(self):
        r = sample_row()  # price 1500, stop 1480, atr 10, target 1540
        log_signal(self.conn, "OKX", "ETH-USDT-SWAP", r, 1, "多頭")
        row = self.fetch()
        self.assertAlmostEqual(row["stop_atr_mult"], 2.0)
        self.assertAlmostEqual(row["target_r"], 2.0)
        self.assertAlmostEqual(row["room_r"], 2.1)

    def test_stop_distance_missing_inputs(self):
        r = sample_row(atr=None, stop=None)
        log_signal(self.conn, "OKX", "ETH-USDT-SWAP", r, 1, "多頭")
        row = self.fetch()
        self.assertIsNone(row["stop_atr_mult"])
        self.assertIsNone(row["target_r"])

    def test_health_check(self):
        empty = health_check(sqlite3.connect(":memory:"))
        self.assertEqual(empty["total"], 0)
        log_signal(self.conn, "OKX", "ETH-USDT-SWAP", sample_row(), 1, "多頭")
        log_signal(self.conn, "OKX", "BTC-USDT-SWAP",
                   sample_row(t=int(time.time() * 1000) - 1000, oi=None), 1, "多頭")
        h = health_check(self.conn)
        self.assertEqual(h["total"], 2)
        self.assertIsNotNone(h["last_created_utc"])
        self.assertIsNotNone(h["last_signal_t"])
        self.assertEqual(h["rows_last_hour"], 2)
        self.assertEqual(h["rows_last_24h"], 2)
        self.assertEqual(h["missing_oi"], 1)

    def test_log_signal_does_not_mutate_scoring_fields(self):
        r = sample_row()
        before = {k: r[k] for k in ("score", "grade", "mode", "stop", "target")}
        log_signal(self.conn, "OKX", "ETH-USDT-SWAP", r, 1, "多頭")
        for k, v in before.items():
            self.assertEqual(r[k], v)

    def test_old_database_gets_new_columns(self):
        conn = sqlite3.connect(":memory:")
        conn.execute(
            "CREATE TABLE signal_features (venue TEXT, symbol TEXT, t INTEGER,"
            " mode TEXT, grade TEXT, PRIMARY KEY (venue, symbol, t, mode, grade))")
        init_signal_log(conn)
        cols = {row[1] for row in conn.execute("PRAGMA table_info(signal_features)")}
        for name in ("missing_features", "feature_ages", "regime_label",
                     "stop_atr_mult", "shadow_expected_r", "shadow_confidence"):
            self.assertIn(name, cols)


if __name__ == "__main__":
    unittest.main()
