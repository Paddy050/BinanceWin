"""Railway Volume 持久化測試：只用標準函式庫與暫存目錄。

覆蓋：
1. 路徑解析三種情況：DB_PATH env 優先；無 env 且 data/ 存在用
   data/scanner.sqlite3；無 env 且無 data/ 維持 scanner.sqlite3。
2. persistent_mount_check：env 與 volume 為 True，ephemeral 為 False。
3. 啟動遷移：目標不存在時複製舊 DB 且資料完整；目標已有
   signal_features 資料時絕不覆蓋；目標表為空時遷移並保留空目標副本；
   同路徑與無舊 DB 時不動作。
4. 備份路徑：預設為 DB 所在目錄下的 backups/，BACKUP_DIR env 可覆寫。
5. ensure_db_ready 會建立目錄並回傳遷移狀態。

執行：python3 -m unittest test_db_volume -v
"""

import sqlite3
import tempfile
import unittest
from pathlib import Path

from db_path import (
    backup_dir_for,
    ensure_db_ready,
    legacy_db_path,
    migrate_legacy_db,
    persistent_mount_check,
    resolve_db_path,
)


def make_db(path, rows=0, marker="legacy"):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as c:
        c.execute("CREATE TABLE signal_features (id INTEGER PRIMARY KEY, note TEXT)")
        for i in range(rows):
            c.execute("INSERT INTO signal_features (note) VALUES (?)", (f"{marker}-{i}",))
    return path


def notes(path):
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as c:
        return [r[0] for r in c.execute("SELECT note FROM signal_features ORDER BY id")]


class ResolvePathTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_env_path_wins(self):
        (self.base / "data").mkdir()
        db, source = resolve_db_path(env={"DB_PATH": "/custom/x.sqlite3"}, app_dir=self.base)
        self.assertEqual(db, Path("/custom/x.sqlite3"))
        self.assertEqual(source, "env")

    def test_volume_dir_used_when_present(self):
        (self.base / "data").mkdir()
        db, source = resolve_db_path(env={}, app_dir=self.base)
        self.assertEqual(db, self.base / "data" / "scanner.sqlite3")
        self.assertEqual(source, "volume")

    def test_ephemeral_fallback_without_volume(self):
        db, source = resolve_db_path(env={}, app_dir=self.base)
        self.assertEqual(db, self.base / "scanner.sqlite3")
        self.assertEqual(source, "ephemeral")

    def test_blank_env_treated_as_unset(self):
        db, source = resolve_db_path(env={"DB_PATH": "  "}, app_dir=self.base)
        self.assertEqual(source, "ephemeral")
        self.assertEqual(db, self.base / "scanner.sqlite3")

    def test_persistent_mount_check(self):
        self.assertTrue(persistent_mount_check(Path("/x/y.sqlite3"), "env"))
        self.assertTrue(persistent_mount_check(self.base / "data" / "scanner.sqlite3", "volume"))
        self.assertFalse(persistent_mount_check(self.base / "scanner.sqlite3", "ephemeral"))

    def test_legacy_path(self):
        self.assertEqual(legacy_db_path(self.base), self.base / "scanner.sqlite3")


class BackupDirTest(unittest.TestCase):
    def test_default_under_db_dir(self):
        self.assertEqual(
            backup_dir_for(Path("/app/data/scanner.sqlite3"), env={}),
            Path("/app/data/backups"),
        )

    def test_env_override(self):
        self.assertEqual(
            backup_dir_for(Path("/app/data/scanner.sqlite3"), env={"BACKUP_DIR": "/elsewhere"}),
            Path("/elsewhere"),
        )


class MigrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.legacy = self.base / "scanner.sqlite3"
        self.target = self.base / "data" / "scanner.sqlite3"

    def tearDown(self):
        self.tmp.cleanup()

    def test_migrates_when_target_missing(self):
        make_db(self.legacy, rows=3)
        status = migrate_legacy_db(self.target, self.legacy)
        self.assertEqual(status, "migrated")
        self.assertEqual(notes(self.target), ["legacy-0", "legacy-1", "legacy-2"])
        with sqlite3.connect(f"file:{self.target}?mode=ro", uri=True) as c:
            self.assertEqual(c.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_never_overwrites_target_with_data(self):
        make_db(self.legacy, rows=3, marker="legacy")
        make_db(self.target, rows=2, marker="volume")
        status = migrate_legacy_db(self.target, self.legacy)
        self.assertEqual(status, "target_has_data")
        self.assertEqual(notes(self.target), ["volume-0", "volume-1"])

    def test_migrates_when_target_table_empty(self):
        make_db(self.legacy, rows=2)
        make_db(self.target, rows=0)
        status = migrate_legacy_db(self.target, self.legacy)
        self.assertEqual(status, "migrated")
        self.assertEqual(notes(self.target), ["legacy-0", "legacy-1"])
        preserved = list(self.target.parent.glob("scanner.sqlite3.pre-migration-*"))
        self.assertEqual(len(preserved), 1)

    def test_migrates_when_target_has_no_table(self):
        make_db(self.legacy, rows=1)
        self.target.parent.mkdir(parents=True)
        with sqlite3.connect(self.target) as c:
            c.execute("CREATE TABLE other (id INTEGER)")
        status = migrate_legacy_db(self.target, self.legacy)
        self.assertEqual(status, "migrated")
        self.assertEqual(notes(self.target), ["legacy-0"])

    def test_same_path_is_noop(self):
        make_db(self.legacy, rows=1)
        status = migrate_legacy_db(self.legacy, self.legacy)
        self.assertEqual(status, "same_path")
        self.assertEqual(notes(self.legacy), ["legacy-0"])

    def test_no_legacy_is_noop(self):
        status = migrate_legacy_db(self.target, self.legacy)
        self.assertEqual(status, "no_legacy")
        self.assertFalse(self.target.exists())


class EnsureReadyTest(unittest.TestCase):
    def test_creates_dir_and_migrates(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            make_db(base / "scanner.sqlite3", rows=2)
            (base / "data").mkdir()
            db, source = resolve_db_path(env={}, app_dir=base)
            status = ensure_db_ready(db, source, app_dir=base)
            self.assertEqual(status, "migrated")
            self.assertEqual(notes(db), ["legacy-0", "legacy-1"])


if __name__ == "__main__":
    unittest.main()
