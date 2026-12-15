"""Railway Volume 持久化：DB 路徑解析、啟動遷移與備份路徑。

背景：Railway 容器的檔案系統是暫存的，每次重新部署都會遺失。
把 Volume 掛載到 /app/data 後，DB 必須放在掛載點上才不會被清掉。

路徑解析順序（resolve_db_path）：
1. 環境變數 DB_PATH 有設定（非空）→ 用它。
2. 未設定但 <app_dir>/data 目錄存在（Volume 掛載點，Railway 上即 /app/data）
   → <app_dir>/data/scanner.sqlite3。
3. 否則維持舊行為 → <app_dir>/scanner.sqlite3（暫存，重新部署會遺失）。

啟動遷移（migrate_legacy_db）：目標 DB 不存在，或 signal_features
表不存在/為空，且舊路徑 DB 存在且與目標不同路徑時，用 sqlite3
backup API 把舊 DB 複製到目標路徑。目標已有 signal_features 資料時
絕不覆蓋。

本模組只用標準函式庫，不碰評分、門檻或通知邏輯。
"""
import logging
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

LOG = logging.getLogger('binancewin.db_path')

DB_FILENAME = 'scanner.sqlite3'
VOLUME_DIRNAME = 'data'  # Railway 上即 /app/data


def _app_dir(app_dir=None):
    return Path(app_dir) if app_dir is not None else Path(__file__).resolve().parent


def resolve_db_path(env=None, app_dir=None):
    """回傳 (db_path, source)，source 為 'env' / 'volume' / 'ephemeral'。"""
    env = os.environ if env is None else env
    base = _app_dir(app_dir)
    configured = (env.get('DB_PATH') or '').strip()
    if configured:
        return Path(configured), 'env'
    volume_dir = base / VOLUME_DIRNAME
    if volume_dir.is_dir():
        return volume_dir / DB_FILENAME, 'volume'
    return base / DB_FILENAME, 'ephemeral'


def legacy_db_path(app_dir=None):
    """舊的暫存路徑（遷移來源）。"""
    return _app_dir(app_dir) / DB_FILENAME


def persistent_mount_check(db_path, source):
    """目標是否落在持久化位置：env 指定路徑，或 Volume 掛載點 /app/data。"""
    return source in ('env', 'volume')


def backup_dir_for(db_path, env=None):
    """備份目錄：BACKUP_DIR 環境變數優先，否則 DB 所在目錄下的 backups/。"""
    env = os.environ if env is None else env
    configured = (env.get('BACKUP_DIR') or '').strip()
    if configured:
        return Path(configured)
    return Path(db_path).parent / 'backups'


def _signal_features_rows(db_file):
    """signal_features 筆數；檔案不存在/表不存在/讀取失敗回傳 None。"""
    if not Path(db_file).exists():
        return None
    try:
        with sqlite3.connect(f'file:{db_file}?mode=ro', uri=True, timeout=30) as c:
            row = c.execute(
                "SELECT COUNT(*) FROM sqlite_master "
                "WHERE type='table' AND name='signal_features'").fetchone()
            if not row or row[0] == 0:
                return None
            return c.execute('SELECT COUNT(*) FROM signal_features').fetchone()[0]
    except sqlite3.Error:
        return None


def _same_path(a, b):
    try:
        return Path(a).resolve() == Path(b).resolve()
    except OSError:
        return Path(a).absolute() == Path(b).absolute()


def migrate_legacy_db(target, legacy, log=None):
    """需要時把舊 DB 複製到目標路徑；回傳狀態字串並寫 log。

    狀態：'same_path' / 'no_legacy' / 'target_has_data' / 'migrated' / 'failed'
    """
    log = log or LOG
    target, legacy = Path(target), Path(legacy)
    if _same_path(target, legacy):
        log.info('DB migration skipped: target is the legacy path (%s)', target)
        return 'same_path'
    if not legacy.exists():
        log.info('DB migration skipped: no legacy DB at %s', legacy)
        return 'no_legacy'
    target_rows = _signal_features_rows(target)
    if target_rows:
        log.info('DB migration skipped: target %s already has %s signal_features rows',
                 target, target_rows)
        return 'target_has_data'
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
            preserved = target.with_name(f'{target.name}.pre-migration-{stamp}')
            os.replace(target, preserved)
            log.info('DB migration: preserved empty target as %s', preserved)
        tmp = target.with_name(f'{target.name}.migrating')
        if tmp.exists():
            tmp.unlink()
        with sqlite3.connect(f'file:{legacy}?mode=ro', uri=True, timeout=30) as src, \
                sqlite3.connect(tmp, timeout=30) as dst:
            src.backup(dst)
        with sqlite3.connect(f'file:{tmp}?mode=ro', uri=True, timeout=30) as check:
            integrity = check.execute('PRAGMA integrity_check').fetchone()[0]
        if integrity != 'ok':
            tmp.unlink(missing_ok=True)
            log.error('DB migration failed: integrity_check=%s for %s', integrity, tmp)
            return 'failed'
        os.replace(tmp, target)
        rows = _signal_features_rows(target)
        log.info('DB migration done: %s -> %s (signal_features rows=%s, integrity=ok)',
                 legacy, target, rows)
        return 'migrated'
    except Exception:
        log.exception('DB migration failed: %s -> %s', legacy, target)
        return 'failed'


def ensure_db_ready(db_path, source, app_dir=None, log=None):
    """啟動時呼叫：確保目錄存在、必要時遷移舊 DB，並印出驗證 log。"""
    log = log or LOG
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    status = migrate_legacy_db(db_path, legacy_db_path(app_dir), log=log)
    log.info('DB_PATH=%s persistent_mount_check=%s db_path_source=%s migration=%s',
             db_path, persistent_mount_check(db_path, source), source, status)
    return status
