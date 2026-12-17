"""即時 Telegram 通知測試（2026-12-11）。

只用 stdlib，不 import worker.py / radar56.py（它們 import requests、
numpy、pandas 且模組頂層有副作用），改用 ast 解析原始碼 + 單獨
exec 被測的純函式，驗證通知觸發路徑。

測試對象：
1. worker._strong_alert_due：第一次通知永遠不被冷卻擋住。
2. worker.scan_once：強訊號 Telegram 不再被 queue_tracking() 的回傳
   值擋住（舊寫法：同一幣種已有 WAIT/OPEN 追蹤列時直接 continue，
   最長可擋 24 小時）。
3. radar56.market_loop 爆發 Stage 1：冷卻／每日上限只在 Telegram
   成功發出後才登記，發送失敗不消耗冷卻。
4. 候選／觀察訊號維持每小時 digest，不擅自升級為強訊號。
5. 範圍控制：ALERT_COOLDOWN_MIN 預設仍為 120 分鐘、強訊號每輪
   只取前 3 名、強訊號 Telegram 文案不變。
"""

import ast
import re
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _source(name):
    return (HERE / name).read_text(encoding="utf-8")


def _function_source(tree, name):
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.get_source_segment(_source_cache, node)
    raise AssertionError(f"function {name} not found")


_source_cache = ""


def _load_helper():
    """只 exec worker.py 裡 _strong_alert_due 的函式定義，不執行模組。"""
    global _source_cache
    _source_cache = _source("worker.py")
    tree = ast.parse(_source_cache)
    seg = _function_source(tree, "_strong_alert_due")
    ns = {"ALERT_COOLDOWN_MIN": 120}
    exec(compile(ast.Module(body=[ast.parse(seg).body[0]], type_ignores=[]),
                 "worker._strong_alert_due", "exec"), ns)
    return ns["_strong_alert_due"]


class TestStrongAlertDue(unittest.TestCase):
    def setUp(self):
        # 注意：不要把純函式存成類別屬性，否則 self.due(...) 會把
        # self 當成第一個位置參數傳進去；存成實例屬性就不會綁定。
        self.due = _load_helper()

    def test_first_send_never_blocked_by_cooldown(self):
        self.assertTrue(self.due(None, 1_000_000))
        self.assertTrue(self.due("", 1_000_000))
        self.assertTrue(self.due("not-a-number", 1_000_000))

    def test_repeat_within_cooldown_is_suppressed(self):
        self.assertFalse(self.due(1_000_000, 1_000_000 + 60 * 60))
        self.assertFalse(self.due("1000000", 1_000_000 + 119 * 60))

    def test_repeat_after_cooldown_is_due(self):
        self.assertTrue(self.due(1_000_000, 1_000_000 + 120 * 60))
        self.assertTrue(self.due(1_000_000, 1_000_000 + 121 * 60))

    def test_explicit_cooldown_respected(self):
        self.assertFalse(self.due(0, 29 * 60, cooldown_min=30))
        self.assertTrue(self.due(0, 30 * 60, cooldown_min=30))


class TestWorkerScanOncePath(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = _source("worker.py")
        cls.tree = ast.parse(cls.src)
        for node in ast.walk(cls.tree):
            if isinstance(node, ast.FunctionDef) and node.name == "scan_once":
                cls.scan_src = ast.get_source_segment(cls.src, node)
                break
        else:
            raise AssertionError("scan_once not found")

    def test_queue_tracking_no_longer_guards_telegram(self):
        # 舊寫法：`if not queue_tracking(venue,symbol,r):continue` 直接擋通知。
        self.assertNotIn("if not queue_tracking", self.src)

    def test_telegram_sent_before_queue_tracking_in_scan(self):
        # v2：強訊號訊息改由 strong_alert_message() 組裝，呼叫順序不變。
        # 紙上層（2026-12-18）：訊息多帶 _paper_block 參數（紙上計畫
        # 區塊，停用時為空字串、訊息與原版一致），順序仍不變。
        tg = self.scan_src.find("telegram(strong_alert_message(symbol, r, _paper_block), kind='strong')")
        self.assertGreater(tg, 0, "strong-signal telegram call missing in scan_once")
        qt = self.scan_src.find("queue_tracking(venue,symbol,r)")
        self.assertGreater(qt, 0, "queue_tracking call missing in scan_once")
        self.assertLess(tg, qt, "telegram must come before queue_tracking")

    def test_telegram_still_gated_by_cooldown_helper(self):
        # v2：冷卻改用 V2_STRONG_COOLDOWN_MIN（240 分鐘），仍走同一 helper。
        self.assertIn(
            "_strong_alert_due(last, time.time(), "
            "cooldown_min=V2_STRONG_COOLDOWN_MIN)", self.scan_src)

    def test_cooldown_default_unchanged(self):
        self.assertIn("ALERT_COOLDOWN_MIN', '120'", self.src)

    def test_top3_cap_unchanged(self):
        self.assertIn("reverse=True)[:3]", self.scan_src)

    def test_strong_telegram_text_unchanged(self):
        # v2：訊息文字移到 strong_alert_message()，表頭與免責聲明不變，
        # 並新增市場狀態／預期R／確認項數／空間一行（見 test_v2_gate）。
        self.assertIn("telegram(strong_alert_message(symbol, r, _paper_block), kind='strong')", self.scan_src)
        self.assertIn('f"🎯 BinanceWin V5.6｜', self.src)
        self.assertIn("僅供研究，不自動下單", self.src)

    def test_notify_is_dead_code_documented(self):
        # notify()（v5）沒有任何呼叫點：強訊號實際走 scan_once 的
        # telegram，不是走 notify；此測試只是把現況寫下來，避免
        # 之後有人誤以為改 notify 就能改通知行為。
        calls = [ln for ln in self.src.splitlines()
                 if re.search(r"(?<![\w.])notify\(", ln)
                 and "def notify(" not in ln]
        self.assertEqual(calls, [])


class TestExplosiveStage1Order(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = _source("radar56.py")

    def test_record_after_successful_send(self):
        send_idx = self.src.find('send(f"🌋 爆發異動')
        self.assertGreater(send_idx, 0, "explosive Stage 1 send missing")
        rec_idx = self.src.find("record_explosive(db, sym, _trig)")
        self.assertGreater(rec_idx, 0, "record_explosive call missing")
        self.assertLess(send_idx, rec_idx,
                        "cooldown must be recorded only after Telegram succeeds")

    def test_stage1_still_cooldown_and_daily_capped(self):
        self.assertIn("explosive_cooldown_ok(db, sym", self.src)
        self.assertIn("explosive_daily_ok(db, sym", self.src)

    def test_stage2_still_logs_only_no_telegram(self):
        # Stage 2 只寫 signal_features，不發 Telegram、不升強訊號。
        # 從實際執行回踩的那一行開始切（不是 import 那一行，否則
        # 會把 Stage 1 的 send 也切進來）。
        seg = self.src[self.src.find("_res = check_explosive_pullback"):]
        self.assertIn("log_explosive_entry", seg)
        self.assertNotIn('send(f"🌋', seg)


class TestCandidateStaysHourlyDigest(unittest.TestCase):
    def test_digest_has_no_telegram_call(self):
        src = _source("digest55.py")
        self.assertNotIn("telegram(", src)
        self.assertNotIn("send(", src)
        self.assertIn("def build_digest", src)

    def test_worker_hourly_status_still_uses_digest(self):
        src = _source("worker.py")
        self.assertIn("build_digest(stats,now,sent", src)
        self.assertIn("def send_hourly_status", src)


if __name__ == "__main__":
    unittest.main()
