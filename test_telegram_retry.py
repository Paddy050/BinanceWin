"""Telegram 發送重試測試（2026-12-16）。

修整點 ReadTimeoutError：telegram_send 長逾時＋timeout/連線/5xx
重試＋4xx 不重試＋最終失敗單行 warning 不崩潰；強訊號冷卻
仍只在發送成功後寫入（AST 檢查 scan_once 順序）。
"""
import ast
import unittest
from pathlib import Path

import requests

from telegram_send import (TG_RETRY_DELAYS, TG_TIMEOUT,
                           TelegramDeliveryError, send_telegram_message)

ROOT = Path(__file__).parent


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {'ok': True}

    def json(self):
        return self._payload


class ScriptedPost:
    """依腳本回應：元素是例外實例或 FakeResponse。"""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def __call__(self, url, json=None, timeout=None):
        self.calls.append({'url': url, 'json': json, 'timeout': timeout})
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def send(script, kind='strong'):
    post = ScriptedPost(script)
    sleeps = []
    result = send_telegram_message('TOKEN', 'CHAT', 'hello', kind=kind,
                                   post=post, sleep=sleeps.append)
    return result, post, sleeps


class TestRetryBehavior(unittest.TestCase):
    def test_timeout_then_success_retries_with_backoff(self):
        result, post, sleeps = send([
            requests.ReadTimeout('read timeout=30.0'),
            requests.ConnectTimeout('connect timeout'),
            FakeResponse(200),
        ])
        self.assertTrue(result)
        self.assertEqual(len(post.calls), 3)
        self.assertEqual(sleeps, [2.0, 5.0])
        # 每次嘗試都用長逾時 (connect 5, read 30)，不再是舊的 12 秒。
        for call in post.calls:
            self.assertEqual(call['timeout'], (5.0, 30.0))

    def test_connection_error_then_success(self):
        result, post, sleeps = send([
            requests.ConnectionError('connection reset'),
            FakeResponse(200),
        ])
        self.assertTrue(result)
        self.assertEqual(len(post.calls), 2)
        self.assertEqual(sleeps, [2.0])

    def test_5xx_retried_then_success(self):
        result, post, sleeps = send([
            FakeResponse(502),
            FakeResponse(200),
        ], kind='hourly')
        self.assertTrue(result)
        self.assertEqual(len(post.calls), 2)

    def test_telegram_5xx_error_code_retried(self):
        result, post, _ = send([
            FakeResponse(200, {'ok': False, 'error_code': 500,
                               'description': 'Internal Server Error'}),
            FakeResponse(200),
        ], kind='explosive')
        self.assertTrue(result)
        self.assertEqual(len(post.calls), 2)

    def test_4xx_not_retried(self):
        post = ScriptedPost([FakeResponse(400)])
        sleeps = []
        with self.assertLogs('binancewin', level='WARNING') as logs:
            with self.assertRaises(TelegramDeliveryError):
                send_telegram_message('TOKEN', 'CHAT', 'hello', kind='strong',
                                      post=post, sleep=sleeps.append)
        self.assertEqual(len(post.calls), 1)
        self.assertEqual(sleeps, [])
        self.assertTrue(any('Telegram delivery failed kind=strong attempts=1'
                            in line for line in logs.output))

    def test_telegram_4xx_error_code_not_retried(self):
        post = ScriptedPost([
            FakeResponse(200, {'ok': False, 'error_code': 403,
                               'description': 'bot was blocked'}),
        ])
        with self.assertLogs('binancewin', level='WARNING'):
            with self.assertRaises(TelegramDeliveryError):
                send_telegram_message('TOKEN', 'CHAT', 'hello', kind='hourly',
                                      post=post, sleep=lambda s: None)
        self.assertEqual(len(post.calls), 1)

    def test_retries_exhausted_raises_delivery_error_not_crash(self):
        post = ScriptedPost([requests.ReadTimeout('t')] * 4)
        sleeps = []
        with self.assertLogs('binancewin', level='WARNING') as logs:
            with self.assertRaises(TelegramDeliveryError):
                send_telegram_message('TOKEN', 'CHAT', 'hello', kind='hourly',
                                      post=post, sleep=sleeps.append)
        self.assertEqual(len(post.calls), 4)          # 首次＋3 次重試
        self.assertEqual(sleeps, [2.0, 5.0, 10.0])
        failed = [ln for ln in logs.output if 'delivery failed' in ln]
        self.assertEqual(len(failed), 1)               # 只寫一行 warning
        self.assertIn('kind=hourly attempts=4', failed[0])
        self.assertNotIn('Traceback', '\n'.join(logs.output))

    def test_missing_config_fails_without_post(self):
        post = ScriptedPost([])
        with self.assertLogs('binancewin', level='WARNING') as logs:
            with self.assertRaises(TelegramDeliveryError):
                send_telegram_message(None, 'CHAT', 'hello', kind='strong',
                                      post=post, sleep=lambda s: None)
        self.assertEqual(post.calls, [])
        self.assertTrue(any('kind=strong attempts=0' in ln
                            for ln in logs.output))

    def test_success_sends_exactly_once(self):
        # 成功後不重試、不重複送：同一次呼叫只打一次 API。
        result, post, sleeps = send([FakeResponse(200)])
        self.assertTrue(result)
        self.assertEqual(len(post.calls), 1)
        self.assertEqual(sleeps, [])
        self.assertEqual(post.calls[0]['json'],
                         {'chat_id': 'CHAT', 'text': 'hello'})

    def test_constants(self):
        self.assertEqual(TG_TIMEOUT, (5.0, 30.0))
        self.assertEqual(TG_RETRY_DELAYS, (2.0, 5.0, 10.0))


class TestStrongSignalNoDuplicate(unittest.TestCase):
    """強訊號不重複：冷卻 state 只在 telegram() 成功回傳後寫入。"""

    @classmethod
    def setUpClass(cls):
        cls.src = (ROOT / 'worker.py').read_text(encoding='utf-8')
        tree = ast.parse(cls.src)
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == 'scan_once':
                cls.scan_src = ast.get_source_segment(cls.src, node)
                break
        else:
            raise AssertionError('scan_once not found')

    def test_cooldown_written_only_after_telegram(self):
        tg = self.scan_src.find(
            "telegram(strong_alert_message(symbol, r, _paper_block), kind='strong')")
        self.assertGreater(tg, 0)
        set_state = self.scan_src.find('set_state(key,time.time())')
        self.assertGreater(set_state, tg,
                           'cooldown must be recorded only after send succeeds')

    def test_telegram_uses_retrying_sender(self):
        self.assertIn('send_telegram_message(token, chat, message, kind=kind',
                      self.src)
        self.assertNotIn('timeout=TIMEOUT)', self.src.split('def telegram')[1]
                         .split('def ')[0])

    def test_hourly_jitter_before_send(self):
        seg = self.src[self.src.find('def send_hourly_status'):]
        seg = seg[:seg.find('def backup_database')]
        self.assertIn("telegram(message, kind='hourly')", seg)
        self.assertLess(seg.find('random.uniform(3, 15)'),
                        seg.find("telegram(message, kind='hourly')"))

    def test_delivery_error_logged_without_traceback_at_callers(self):
        # 整點心跳與每日報告：發送失敗走 warning 分支，不走 LOG.exception。
        self.assertIn('except TelegramDeliveryError:', self.src)
        self.assertIn("LOG.warning('Hourly status delivery failed; retrying later')",
                      self.src)
        self.assertIn("LOG.warning('Daily report delivery failed; will retry')",
                      self.src)

    def test_tracking_notice_uses_kind_and_warning(self):
        src = (ROOT / 'tracking54.py').read_text(encoding='utf-8')
        self.assertIn("kind='tracking'", src)
        self.assertIn('Tracking notice delivery failed', src)


if __name__ == '__main__':
    unittest.main()
