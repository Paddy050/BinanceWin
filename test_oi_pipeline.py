"""OI 管線修復測試（2026-12-18）。

背景：首夜檢查新列 OI 完整率全期 85.9%（驗收 ≥95%），
data_missing:oi_change_24h 為 0——缺的是 oi_change（1h）。
根因：舊 1h 回望窗 [60,75] 分鐘太窄，單次輪詢失敗、標的
被 K 線檢查跳過或容器重啟間隔就整窗失效；抓取失敗直接
回 None。本測試驗證：放寬窗 [30,120] 分鐘取最接近 60 分鐘
基準並記錄基準年齡、抓取失敗改用 oi53 最新一筆（年齡上限
內）且標記 oi_stale、太舊維持 None、health_check 的
oi_complete_pct_last_hour 量測。v2 數據門檻不變（缺資料
照常降級），本測試不涉及門檻。
"""
import os
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

import signal_log
import worker

MIN = 60000


class OiChangesWindowTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute(
            "CREATE TABLE oi53 (venue TEXT,symbol TEXT,t INTEGER,oi REAL,"
            "PRIMARY KEY(venue,symbol,t))")
        self.stamp = 1_800_000_000_000

    def put(self, minutes_ago, oi):
        self.conn.execute("INSERT INTO oi53 VALUES(?,?,?,?)",
                          ("OKX", "BTC-USDT-SWAP",
                           self.stamp - minutes_ago * MIN, oi))

    def test_baseline_at_100min_accepted_old_window_would_miss(self):
        # 只有 100 分鐘前一筆：舊窗 [60,75] 會 miss，新窗接受。
        self.put(100, 1000.0)
        oi_1h, _, age = worker._oi_changes(
            self.conn, "OKX", "BTC-USDT-SWAP", self.stamp, 1100.0)
        self.assertAlmostEqual(oi_1h, 0.1)
        self.assertEqual(age, 100 * 60)

    def test_baseline_closest_to_60min_wins(self):
        self.put(35, 900.0)
        self.put(58, 1000.0)
        self.put(115, 800.0)
        oi_1h, _, age = worker._oi_changes(
            self.conn, "OKX", "BTC-USDT-SWAP", self.stamp, 1100.0)
        self.assertAlmostEqual(oi_1h, 0.1)
        self.assertEqual(age, 58 * 60)

    def test_baseline_too_recent_or_too_old_rejected(self):
        self.put(20, 1000.0)
        self.put(180, 1000.0)
        oi_1h, _, age = worker._oi_changes(
            self.conn, "OKX", "BTC-USDT-SWAP", self.stamp, 1100.0)
        self.assertIsNone(oi_1h)
        self.assertIsNone(age)

    def test_24h_window_unchanged(self):
        self.put(24 * 60, 1000.0)
        _, oi_24h, _ = worker._oi_changes(
            self.conn, "OKX", "BTC-USDT-SWAP", self.stamp, 900.0)
        self.assertAlmostEqual(oi_24h, -0.1)


class DerivativesKeepLastGoodTest(unittest.TestCase):
    def setUp(self):
        fd, self.db = tempfile.mkstemp(suffix=".sqlite3")
        os.close(fd)
        self.old_db = worker.DB
        worker.DB = self.db
        worker.init53()
        self.now_ms = int(time.time() * 1000)

    def tearDown(self):
        worker.DB = self.old_db
        os.unlink(self.db)

    def put(self, minutes_ago, oi):
        with sqlite3.connect(self.db) as c:
            c.execute("INSERT INTO oi53 VALUES(?,?,?,?)",
                      ("OKX", "BTC-USDT-SWAP",
                       self.now_ms - minutes_ago * MIN, oi))

    def failing_fetch(self, venue, symbol):
        raise worker.MarketError("HTTP 429 simulated")

    def test_fetch_failure_uses_last_good_within_age_limit(self):
        self.put(70, 1000.0)
        self.put(10, 1050.0)  # 最新一筆 10 分鐘前
        with mock.patch.object(worker, "_fetch_oi", self.failing_fetch), \
             mock.patch.object(worker.time, "sleep", lambda s: None), \
             mock.patch.object(worker, "okx_get",
                               side_effect=worker.MarketError("down")):
            oi, funding, oi_24h, pctile, ages = worker.derivatives(
                "OKX", "BTC-USDT-SWAP", self.now_ms)
        # 以最新一筆（1050，10 分鐘前）對 70 分鐘前基準計算。
        self.assertAlmostEqual(oi, 1050.0 / 1000.0 - 1)
        self.assertEqual(ages.get("oi_stale"), 1)
        self.assertGreaterEqual(ages.get("oi_age_s", 0), 590)
        self.assertEqual(ages.get("oi_1h_baseline_age_s"), 60 * 60)

    def test_fetch_failure_last_good_too_old_returns_none(self):
        self.put(70, 1000.0)
        self.put(45, 1050.0)  # 最新一筆 45 分鐘前 > 1800 秒上限
        with mock.patch.object(worker, "_fetch_oi", self.failing_fetch), \
             mock.patch.object(worker.time, "sleep", lambda s: None), \
             mock.patch.object(worker, "okx_get",
                               side_effect=worker.MarketError("down")):
            oi, funding, oi_24h, pctile, ages = worker.derivatives(
                "OKX", "BTC-USDT-SWAP", self.now_ms)
        self.assertIsNone(oi)
        self.assertNotIn("oi_stale", ages)

    def test_fetch_success_records_baseline_age(self):
        self.put(62, 1000.0)
        with mock.patch.object(worker, "_fetch_oi",
                               lambda v, s: (1100.0, self.now_ms)), \
             mock.patch.object(worker, "okx_get",
                               return_value=[{"fundingRate": "0.0001"}]):
            oi, funding, oi_24h, pctile, ages = worker.derivatives(
                "OKX", "BTC-USDT-SWAP", self.now_ms)
        self.assertAlmostEqual(oi, 0.1)
        self.assertEqual(ages.get("oi_1h_baseline_age_s"), 62 * 60)
        self.assertNotIn("oi_stale", ages)


class HealthCompletenessTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        signal_log.init_signal_log(self.conn)

    def insert(self, t, oi_change, oi_24h):
        cols = [r[1] for r in self.conn.execute(
            "PRAGMA table_info(signal_features)").fetchall()]
        row = {c: None for c in cols}
        row.update({"venue": "OKX", "symbol": "BTC-USDT-SWAP", "t": t,
                    "mode": "strict", "grade": "觀察訊號",
                    "oi_change": oi_change, "oi_change_24h": oi_24h,
                    "created_utc": signal_log._utc_now_iso()})
        names = ",".join(row)
        marks = ",".join("?" * len(row))
        self.conn.execute(f"INSERT INTO signal_features ({names}) "
                          f"VALUES ({marks})", list(row.values()))

    def test_completeness_pct_last_hour(self):
        for i in range(4):
            self.insert(1000 + i, 0.01, 0.02)
        self.insert(2000, None, None)
        h = signal_log.health_check(self.conn)
        self.assertEqual(h["rows_last_hour"], 5)
        self.assertEqual(h["oi_complete_pct_last_hour"], 80.0)
        self.assertEqual(h["oi24h_complete_pct_last_hour"], 80.0)
        self.assertEqual(h["missing_oi"], 1)

    def test_completeness_none_when_no_rows(self):
        h = signal_log.health_check(self.conn)
        self.assertIsNone(h["oi_complete_pct_last_hour"])
        self.assertIsNone(h["oi24h_complete_pct_last_hour"])


if __name__ == "__main__":
    unittest.main()
