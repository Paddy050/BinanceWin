"""影子通道降噪測試（2026-12-25 使用者定案）。

預設五通道即時推播全關、env 逐通道恢復、抑制時記錄與冷卻
不中斷（gate 回 True）、每小時摘要影子觸發統計一行、早期
突破整合（降噪時只記帳不推播）。
"""
import sqlite3
import unittest
from pathlib import Path

import shadow_notify as sn

HERE = Path(__file__).resolve().parent


class SwitchTests(unittest.TestCase):
    def test_default_all_off(self):
        for channel in sn.CHANNELS:
            self.assertFalse(sn.shadow_notify_enabled(channel, {}),
                             channel)

    def test_env_per_channel(self):
        env = {'SHADOW_NOTIFY_CAPITULATION': '1'}
        self.assertTrue(sn.shadow_notify_enabled('capitulation', env))
        self.assertFalse(sn.shadow_notify_enabled('velocity', env))
        self.assertFalse(
            sn.shadow_notify_enabled('early_breakout', env))

    def test_all_and_individual_override(self):
        env = {'SHADOW_NOTIFY_ALL': 'true',
               'SHADOW_NOTIFY_EVAA': '0'}
        self.assertTrue(sn.shadow_notify_enabled('accum', env))
        self.assertFalse(sn.shadow_notify_enabled('evaa', env))

    def test_status_line(self):
        status = sn.shadow_notify_status(
            {'SHADOW_NOTIFY_VELOCITY': 'yes'})
        self.assertIn('velocity=on', status)
        self.assertIn('capitulation=off', status)
        self.assertIn('early_breakout=off', status)


class GateTests(unittest.TestCase):
    def test_suppressed_does_not_send_but_returns_true(self):
        sent = []
        result = sn.gate_shadow_notify(
            'capitulation', lambda t: sent.append(t) or True,
            '🩸 放量殺盤竭盡\nONDO', env={})
        self.assertTrue(result)  # 記帳＋冷卻照常消耗
        self.assertEqual(sent, [])

    def test_enabled_sends(self):
        sent = []
        result = sn.gate_shadow_notify(
            'capitulation', lambda t: sent.append(t) or True,
            '🩸 放量殺盤竭盡\nONDO',
            env={'SHADOW_NOTIFY_CAPITULATION': '1'})
        self.assertTrue(result)
        self.assertEqual(len(sent), 1)


class DigestLineTests(unittest.TestCase):
    def _db(self):
        conn = sqlite3.connect(':memory:')
        conn.execute('CREATE TABLE early_breakout_log '
                     '(symbol TEXT, trigger_ts INTEGER)')
        conn.execute('CREATE TABLE velocity_triggers '
                     '(symbol TEXT, trigger_ts INTEGER, '
                     'trigger_type TEXT)')
        conn.execute('CREATE TABLE accum_alerts '
                     '(symbol TEXT, alert_ts INTEGER)')
        conn.execute('CREATE TABLE evaa_screener_alerts '
                     '(symbol TEXT, alert_ts INTEGER)')
        return conn

    def test_counts_symbols_and_window(self):
        conn = self._db()
        now = 10_000_000_000
        conn.executemany(
            'INSERT INTO velocity_triggers VALUES (?,?,?)',
            [('ONDO-USDT-SWAP', now - 1000, 'capitulation'),
             ('AVAX-USDT-SWAP', now - 2000, 'capitulation'),
             ('MON-USDT-SWAP', now - 3000, 'capitulation'),
             ('ZEC-USDT-SWAP', now - 4000, 'velocity_5m'),
             ('OLD-USDT-SWAP', now - 7200 * 1000, 'capitulation')])
        conn.execute('INSERT INTO early_breakout_log VALUES (?,?)',
                     ('MU-USDT-SWAP', now - 5000))
        line = sn.shadow_digest_line(conn, now_ms=now)
        self.assertIn('影子觸發（未即時推播）', line)
        self.assertIn('放量殺盤竭盡 3（MON、AVAX、ONDO）', line)
        self.assertIn('加速異動 1（ZEC）', line)
        self.assertIn('早期突破 1（MU）', line)
        self.assertNotIn('OLD', line)

    def test_truncation_and_empty(self):
        conn = self._db()
        now = 10_000_000_000
        self.assertEqual(sn.shadow_digest_line(conn, now_ms=now), '')
        for i in range(7):
            conn.execute(
                'INSERT INTO accum_alerts VALUES (?,?)',
                (f'S{i}-USDT-SWAP', now - i * 1000))
        line = sn.shadow_digest_line(conn, now_ms=now)
        self.assertIn('蓄勢觀察 7', line)
        self.assertIn('等7檔', line)

    def test_missing_tables_skipped(self):
        conn = sqlite3.connect(':memory:')
        self.assertEqual(
            sn.shadow_digest_line(conn, now_ms=10_000_000_000), '')


class WorkerWiringTests(unittest.TestCase):
    def test_worker_gates_shadow_lanes_only(self):
        src = (HERE / 'worker.py').read_text(encoding='utf-8')
        for channel in ('evaa', 'accum'):
            self.assertIn(f"gate_shadow_notify('{channel}'", src)
        self.assertIn("gate_shadow_notify(channel,", src)
        self.assertIn("shadow_notify_enabled(\n"
                      "                                            "
                      "'early_breakout')", src)
        self.assertIn('shadow_digest_line(_snc)', src)
        self.assertIn('shadow_notify_status()', src)
        # A 級與強訊號推播不經降噪閘門
        self.assertNotIn("gate_shadow_notify('actionable", src)

    def test_early_breakout_quiet_records_without_push(self):
        from test_early_breakout import ScanIntegrationTests
        case = ScanIntegrationTests(
            'test_enabled_scan_triggers_and_records')
        case.setUpClass()
        stats, sent, eb_rows, _db = case._run_scan(
            True, shadow_notify=False)
        self.assertEqual(stats.get('early_breakout'), 1)
        self.assertEqual(eb_rows,
                         [('WLD-USDT-SWAP', 0, 'trend', 1)])
        self.assertEqual(
            [m for m, k in sent if k == 'early_breakout'], [])


if __name__ == '__main__':
    unittest.main()
