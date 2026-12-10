"""BinanceWin 2026-12-11 雷達優化測試（stdlib unittest 為主）。

只測本次新增／修改的邏輯，不跑 worker.py / radar56.py 的即時迴圈、
不連網、不下單：
- signal_log：新欄位、舊庫遷移、具名寫入、feature_summary 新計數。
- worker：cvd_proxy_from_bars、funding_percentile、evaluate() 回傳
  macd_4h / cvd_proxy（評分與門檻不變）。
- radar56.score：零成交額中位數修正。
- explosive_radar：kline 轉換、冷卻／每日上限、signal_features 寫入。
"""
import json
import math
import os
import sqlite3
import sys
import tempfile
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# radar56.py 頂層 import websocket（Railway 部署環境有，本機測試環境
# 沒有）。這裡只 stub 模組本身，不 stub 任何交易邏輯；score() 不用它。
if "websocket" not in sys.modules:
    _ws_stub = types.ModuleType("websocket")
    _ws_stub.create_connection = lambda *args, **kwargs: None
    sys.modules["websocket"] = _ws_stub

from signal_log import feature_summary, init_signal_log, log_signal
from explosive_radar import (
    check_explosive_trigger,
    explosive_cooldown_ok,
    explosive_daily_ok,
    kline_to_bar,
    log_explosive_entry,
    log_explosive_stage1,
    record_explosive,
)
from radar56 import score, Bar
from worker import cvd_proxy_from_bars, funding_percentile

OLD_SCHEMA = """
CREATE TABLE signal_features (
    venue TEXT NOT NULL, symbol TEXT NOT NULL, t INTEGER NOT NULL,
    direction TEXT, mode TEXT NOT NULL, grade TEXT NOT NULL,
    score INTEGER, adx REAL, rsi REAL, k REAL, d REAL, j REAL,
    macd_1h REAL, macd_4h REAL, volume_multiple REAL, atr REAL,
    atr_pct REAL, extension_atr REAL, room_r REAL, retest INTEGER,
    oi_change REAL, funding_rate REAL, btc_direction INTEGER,
    regime TEXT, spread_bps REAL, entry REAL, stop REAL, target REAL,
    lo REAL, hi REAL, outcome TEXT, net_pct REAL, r_multiple REAL,
    mfe REAL, mae REAL, exit_ms INTEGER, created_utc TEXT,
    PRIMARY KEY (venue, symbol, t, mode, grade)
)
"""

BASE_R = {
    "direction": "偏多", "mode": "balanced", "grade": "強訊號",
    "t": 1789000000000, "score": 92, "adx": 30.0, "rsi": 60.0,
    "k": 70.0, "d": 65.0, "j": 80.0, "macd": 0.5, "macd_4h": 0.25,
    "volume": 2.0, "atr": 0.01, "extension_atr": 0.5, "room_r": 2.0,
    "retest": True, "oi": 0.02, "oi_change_24h": 0.05,
    "funding": 0.0001, "funding_pctile_7d": 0.8, "cvd_proxy": 0.6,
    "price": 1.0, "stop": 0.98, "target": 1.04, "lo": 0.99, "hi": 1.01,
}


class SignalLogV2Test(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")

    def tearDown(self):
        self.conn.close()

    def test_new_columns_on_fresh_db(self):
        init_signal_log(self.conn)
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(signal_features)")}
        for c in ("oi_change_24h", "funding_pctile_7d", "cvd_proxy", "rvol", "change_24h"):
            self.assertIn(c, cols)

    def test_migration_adds_columns_to_old_db(self):
        self.conn.execute(OLD_SCHEMA)
        init_signal_log(self.conn)
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(signal_features)")}
        for c in ("oi_change_24h", "funding_pctile_7d", "cvd_proxy", "rvol", "change_24h"):
            self.assertIn(c, cols)
        # 舊庫遷移後寫入新欄位，具名寫入不受欄位順序影響。
        self.assertTrue(log_signal(self.conn, "OKX", "BTC-USDT-SWAP", dict(BASE_R), 1, "多頭"))
        row = self.conn.execute(
            "SELECT macd_4h, oi_change_24h, funding_pctile_7d, cvd_proxy "
            "FROM signal_features").fetchone()
        self.assertEqual(row, (0.25, 0.05, 0.8, 0.6))

    def test_log_signal_new_fields(self):
        init_signal_log(self.conn)
        self.assertTrue(log_signal(self.conn, "OKX", "BTC-USDT-SWAP", dict(BASE_R), 1, "多頭"))
        row = self.conn.execute(
            "SELECT macd_4h, oi_change, oi_change_24h, funding_rate, "
            "funding_pctile_7d, cvd_proxy, rvol, change_24h "
            "FROM signal_features").fetchone()
        self.assertEqual(row, (0.25, 0.02, 0.05, 0.0001, 0.8, 0.6, None, None))

    def test_log_signal_old_style_row_stores_nulls(self):
        init_signal_log(self.conn)
        old = {k: v for k, v in BASE_R.items() if k not in (
            "macd_4h", "oi_change_24h", "funding_pctile_7d", "cvd_proxy")}
        self.assertTrue(log_signal(self.conn, "OKX", "BTC-USDT-SWAP", old, 1, "多頭"))
        row = self.conn.execute(
            "SELECT macd_4h, oi_change_24h, funding_pctile_7d, cvd_proxy "
            "FROM signal_features").fetchone()
        self.assertEqual(row, (None, None, None, None))

    def test_zero_oi_change_24h_is_not_null(self):
        # 0.0 是合法的 OI 變化值，必須存 0.0，不能變成 NULL。
        init_signal_log(self.conn)
        r = dict(BASE_R, oi_change_24h=0.0, funding_pctile_7d=0.0)
        self.assertTrue(log_signal(self.conn, "OKX", "BTC-USDT-SWAP", r, 1, "多頭"))
        row = self.conn.execute(
            "SELECT oi_change_24h, funding_pctile_7d FROM signal_features").fetchone()
        self.assertEqual(row, (0.0, 0.0))

    def test_feature_summary_new_counts(self):
        init_signal_log(self.conn)
        log_signal(self.conn, "OKX", "BTC-USDT-SWAP", dict(BASE_R), 1, "多頭")
        s = feature_summary(self.conn)
        self.assertEqual(s["total"], 1)
        self.assertEqual(s["null_oi_change_24h"], 0)
        self.assertEqual(s["null_funding_pctile_7d"], 0)
        self.assertEqual(s["null_cvd_proxy"], 0)


class WorkerHelpersTest(unittest.TestCase):
    def test_cvd_proxy_all_up(self):
        self.assertEqual(cvd_proxy_from_bars([2, 3], [1, 2], [100, 100]), 1.0)

    def test_cvd_proxy_all_down(self):
        self.assertEqual(cvd_proxy_from_bars([1, 2], [2, 3], [100, 100]), -1.0)

    def test_cvd_proxy_mixed_weighted(self):
        # 上漲 K 線 300 額、下漲 K 線 100 額：(300-100)/400 = 0.5
        self.assertAlmostEqual(
            cvd_proxy_from_bars([2, 1], [1, 2], [300, 100]), 0.5)

    def test_cvd_proxy_bad_inputs(self):
        self.assertIsNone(cvd_proxy_from_bars([], [], []))
        self.assertIsNone(cvd_proxy_from_bars([1], [1], [0]))
        self.assertIsNone(cvd_proxy_from_bars([1, 2], [1], [100, 100]))

    def test_funding_percentile_needs_10_samples(self):
        self.assertIsNone(funding_percentile([0.0001] * 9, 0.0001))
        self.assertAlmostEqual(
            funding_percentile([0.0001] * 9 + [0.0002], 0.0002), 1.0)
        self.assertAlmostEqual(
            funding_percentile([0.0001] * 5 + [0.0003] * 5, 0.0001), 0.5)
        self.assertIsNone(funding_percentile([0.0001] * 10, None))


class RadarScoreTest(unittest.TestCase):
    def _bars(self, quotes):
        # 60 根前置 K 線，每根間隔 1 分鐘，收盤價 100、高點 100。
        base = 1_700_000_000_000
        return [Bar(base + i * 60000, 100.0, 100.0, q) for i, q in enumerate(quotes)]

    def test_nonzero_median_ignores_zero_volume_bars(self):
        # 50 根零成交額＋10 根成交額 100：舊邏輯中位數為 0、回傳 None；
        # 新邏輯用非零中位數 100，成交額 1000 = 10×，且收盤破前高，應觸發。
        prev = self._bars([0] * 50 + [100] * 10)
        bar = Bar(prev[-1].t + 60000, 101.0, 101.0, 1000.0)
        hit = score(prev, bar, 30000, 3.0)
        # min_quote 30000 擋掉 1000 額，改用 min_quote=100 測中位數邏輯。
        hit = score(prev, bar, 100, 3.0)
        self.assertIsNotNone(hit)
        level, multiple = hit
        self.assertEqual(level, 100.0)
        self.assertAlmostEqual(multiple, 10.0)

    def test_all_zero_volume_returns_none(self):
        prev = self._bars([0] * 60)
        bar = Bar(prev[-1].t + 60000, 101.0, 101.0, 1000.0)
        self.assertIsNone(score(prev, bar, 100, 3.0))


class ExplosiveRadarTest(unittest.TestCase):
    def test_kline_to_bar_valid(self):
        bar = kline_to_bar({"t": 1000, "o": "1.0", "h": "1.1", "l": "0.9",
                            "c": "1.05", "q": "50000"})
        self.assertEqual(bar, {"t": 1000, "o": 1.0, "h": 1.1, "l": 0.9,
                               "c": 1.05, "q": 50000.0})

    def test_kline_to_bar_invalid(self):
        self.assertIsNone(kline_to_bar({"t": 1000, "o": "0", "h": "1.1",
                                        "l": "0.9", "c": "1.05", "q": "1"}))
        self.assertIsNone(kline_to_bar({"t": 1000, "o": "1.0", "h": "0.5",
                                        "l": "0.9", "c": "1.05", "q": "1"}))
        self.assertIsNone(kline_to_bar({"t": 1000}))

    def _radar_db(self):
        fd, path = tempfile.mkstemp(suffix=".sqlite3")
        os.close(fd)
        with sqlite3.connect(path) as c:
            c.execute("CREATE TABLE radar56 (key TEXT PRIMARY KEY, kind TEXT NOT NULL, sym TEXT, ts REAL NOT NULL, payload TEXT NOT NULL)")
        return path

    def test_cooldown_and_daily_cap(self):
        path = self._radar_db()
        try:
            now = 1796900000000  # 2026-12-10 左右（UTC 日內）
            self.assertTrue(explosive_cooldown_ok(path, "IOTXUSDT", now))
            self.assertTrue(explosive_daily_ok(path, "IOTXUSDT", now))
            trig = {"t": now, "price": 0.004, "breakout_level": 0.002,
                    "quote": 500000, "rvol": 10.0, "change_24h": 0.9,
                    "direction": "long"}
            record_explosive(path, "IOTXUSDT", trig)
            self.assertFalse(explosive_cooldown_ok(path, "IOTXUSDT", now + 30 * 60000))
            self.assertTrue(explosive_cooldown_ok(path, "IOTXUSDT", now + 61 * 60000))
            self.assertTrue(explosive_daily_ok(path, "IOTXUSDT", now + 61 * 60000))
            trig2 = dict(trig, t=now + 61 * 60000)
            record_explosive(path, "IOTXUSDT", trig2)
            self.assertFalse(explosive_daily_ok(path, "IOTXUSDT", now + 61 * 60000))
            # 隔日重置每日上限。
            self.assertTrue(explosive_daily_ok(path, "IOTXUSDT", now + 86400000))
        finally:
            os.unlink(path)

    def test_log_explosive_stage1_and_entry(self):
        conn = sqlite3.connect(":memory:")
        try:
            trig = {"t": 1796900000000, "price": 0.004, "breakout_level": 0.002,
                    "quote": 500000, "rvol": 10.0, "change_24h": 0.9,
                    "direction": "long"}
            self.assertTrue(log_explosive_stage1(conn, "Binance", "IOTXUSDT", trig))
            entry = {"entry": 0.004184, "stop": 0.003605, "target": 0.005342}
            self.assertTrue(log_explosive_entry(conn, "Binance", "IOTXUSDT", trig, entry))
            rows = conn.execute(
                "SELECT mode, grade, rvol, change_24h, entry FROM signal_features "
                "ORDER BY grade").fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0][1], "候選訊號")  # entry row
            self.assertEqual(rows[1][1], "觀察訊號")  # stage1 row
            self.assertTrue(all(r[0] == "explosive" for r in rows))
            self.assertEqual(rows[1][2], 10.0)
            self.assertEqual(rows[1][3], 0.9)
        finally:
            conn.close()

    def test_check_explosive_trigger_needs_breakout(self):
        # 平穩 K 線不觸發；爆發 K 線觸發（ref_close=None 時不檢查 24h）。
        bars = [{"t": 1000 + i * 60000, "o": 1.0, "h": 1.0, "l": 1.0,
                 "c": 1.0, "q": 100.0} for i in range(61)]
        self.assertIsNone(check_explosive_trigger(bars, 60))
        bars[60] = {"t": 1000 + 60 * 60000, "o": 1.0, "h": 1.2, "l": 1.0,
                    "c": 1.2, "q": 100000.0}
        trig = check_explosive_trigger(bars, 60)
        self.assertIsNotNone(trig)
        self.assertEqual(trig["direction"], "long")


class EvaluateTest(unittest.TestCase):
    def test_evaluate_returns_macd4h_and_cvd_proxy(self):
        import numpy as np
        import pandas as pd
        from worker import evaluate
        # 220 根穩定上漲的 15m K 線；1h/4h/5m 各 110 根同向。
        def frame(n, start, step):
            closes = [start + i * step for i in range(n)]
            t0 = 1_700_000_000_000
            return pd.DataFrame({
                "open_ms": [t0 + i * 900000 for i in range(n)],
                "open": [c - step / 2 for c in closes],
                "high": [c + step / 2 for c in closes],
                "low": [c - step for c in closes],
                "close": closes,
                "volume": [100.0] * n,
                "quote_volume": [10000.0] * n,
                "close_ms": [t0 + i * 900000 + 899999 for i in range(n)],
            })
        d15 = frame(220, 100.0, 0.05)
        d1h = frame(110, 100.0, 0.2)
        d4h = frame(110, 100.0, 0.8)
        d5m = frame(110, 100.0, 0.02)
        # 讓最新一根放量突破：成交額放大、收盤高於前 20 根高點。
        d15.loc[219, "quote_volume"] = 50000.0
        d15.loc[219, "close"] = d15.loc[219, "close"] + 1.0
        d15.loc[219, "high"] = d15.loc[219, "close"] + 0.1
        result = evaluate(d15, d1h, d4h, d5m, historical=True)
        self.assertIsNotNone(result)
        self.assertIn("macd_4h", result)
        self.assertTrue(math.isfinite(result["macd_4h"]))
        self.assertIn("cvd_proxy", result)
        self.assertTrue(-1.0 <= result["cvd_proxy"] <= 1.0)
        # 評分與門檻不變：score 仍是 0~100 的整數。
        self.assertIsInstance(result["score"], int)
        self.assertTrue(0 <= result["score"] <= 100)


if __name__ == "__main__":
    unittest.main()
