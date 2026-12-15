"""一次性合併測試：插入、重複鍵忽略、旗標跳過、欄位缺失容忍。

合併把備份 6 筆 signal_features 併入 Volume DB；INSERT OR IGNORE
冪等、旗標檔存在即跳過、旗標寫入失敗不崩潰。本測試不連網路。
"""
import os
import sqlite3
import tempfile
import unittest

from merge_backup_once import MERGE_FLAG_NAME, MERGE_ROWS, merge_backup_once
from signal_log import init_signal_log


class EmbeddedRowsTest(unittest.TestCase):
    def test_six_rows_with_unique_primary_keys(self):
        self.assertEqual(len(MERGE_ROWS), 6)
        keys = {(r["venue"], r["symbol"], r["t"], r["mode"], r["grade"])
                for r in MERGE_ROWS}
        self.assertEqual(len(keys), 6)
        symbols = {r["symbol"] for r in MERGE_ROWS}
        self.assertEqual(symbols, {"ZEC-USDT-SWAP", "SKHY-USDT-SWAP"})


class MergeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "scanner.sqlite3")
        self.conn = sqlite3.connect(self.db_path)
        init_signal_log(self.conn)
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def count(self):
        return self.conn.execute(
            "SELECT COUNT(*) FROM signal_features").fetchone()[0]

    def test_merge_inserts_all_six_and_writes_flag(self):
        result = merge_backup_once(self.conn, db_path=self.db_path)
        self.assertEqual(result["status"], "merged")
        self.assertEqual(result["before"], 0)
        self.assertEqual(result["after"], 6)
        self.assertEqual(result["inserted"], 6)
        self.assertEqual(result["ignored"], 0)
        self.assertEqual(self.count(), 6)
        flag = os.path.join(self.tmp.name, MERGE_FLAG_NAME)
        self.assertTrue(os.path.exists(flag))

    def test_duplicate_primary_keys_ignored(self):
        # 先塞一筆 SKHY balanced（與備份同主鍵），合併時應被忽略。
        skhy = next(r for r in MERGE_ROWS
                    if r["symbol"] == "SKHY-USDT-SWAP"
                    and r["mode"] == "balanced")
        self.conn.execute(
            "INSERT INTO signal_features (venue, symbol, t, mode, grade, "
            "score) VALUES (?, ?, ?, ?, ?, 999)",
            (skhy["venue"], skhy["symbol"], skhy["t"], skhy["mode"],
             skhy["grade"]))
        self.conn.commit()
        result = merge_backup_once(self.conn, db_path=self.db_path)
        self.assertEqual(result["status"], "merged")
        self.assertEqual(result["before"], 1)
        self.assertEqual(result["after"], 6)  # 1 + 5 新插入
        self.assertEqual(result["inserted"], 5)
        self.assertEqual(result["ignored"], 1)
        # 既有列不被覆蓋（score 仍為 999）。
        score = self.conn.execute(
            "SELECT score FROM signal_features WHERE symbol=? AND mode=?",
            ("SKHY-USDT-SWAP", "balanced")).fetchone()[0]
        self.assertEqual(score, 999)

    def test_flag_skips_second_run(self):
        first = merge_backup_once(self.conn, db_path=self.db_path)
        self.assertEqual(first["status"], "merged")
        second = merge_backup_once(self.conn, db_path=self.db_path)
        self.assertEqual(second["status"], "skipped")
        self.assertEqual(self.count(), 6)

    def test_rerun_without_flag_is_idempotent(self):
        merge_backup_once(self.conn, db_path=self.db_path)
        os.remove(os.path.join(self.tmp.name, MERGE_FLAG_NAME))
        result = merge_backup_once(self.conn, db_path=self.db_path)
        self.assertEqual(result["status"], "merged")
        self.assertEqual(result["inserted"], 0)
        self.assertEqual(result["ignored"], 6)
        self.assertEqual(self.count(), 6)

    def test_missing_target_columns_tolerated(self):
        # 目標表只有主鍵＋score：其餘欄位跳過，仍可插入。
        conn = sqlite3.connect(os.path.join(self.tmp.name, "old.sqlite3"))
        conn.execute(
            "CREATE TABLE signal_features (venue TEXT, symbol TEXT, "
            "t INTEGER, mode TEXT, grade TEXT, score REAL, "
            "PRIMARY KEY (venue, symbol, t, mode, grade))")
        conn.commit()
        result = merge_backup_once(
            conn, flag_path=os.path.join(self.tmp.name, "flag2"))
        self.assertEqual(result["status"], "merged")
        self.assertEqual(result["inserted"], 6)
        conn.close()

    def test_row_missing_primary_key_field_skipped(self):
        rows = [dict(MERGE_ROWS[0])]
        del rows[0]["grade"]
        result = merge_backup_once(self.conn, db_path=self.db_path,
                                   rows=rows)
        self.assertEqual(result["status"], "merged")
        self.assertEqual(result["inserted"], 0)
        self.assertEqual(self.count(), 0)

    def test_flag_write_failure_does_not_crash(self):
        # 旗標路徑指向不存在的目錄：合併照常完成、狀態標記失敗。
        bad_flag = os.path.join(self.tmp.name, "nope", MERGE_FLAG_NAME)
        result = merge_backup_once(self.conn, flag_path=bad_flag)
        self.assertEqual(result["status"], "merged_flag_failed")
        self.assertEqual(result["inserted"], 6)
        self.assertEqual(self.count(), 6)

    def test_missing_table_retries_later(self):
        conn = sqlite3.connect(":memory:")
        result = merge_backup_once(
            conn, flag_path=os.path.join(self.tmp.name, "flag3"))
        self.assertEqual(result["status"], "no_table")
        self.assertFalse(os.path.exists(
            os.path.join(self.tmp.name, "flag3")))
        conn.close()


if __name__ == "__main__":
    unittest.main()
