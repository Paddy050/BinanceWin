"""一次性合併：把 2026-12-16 備份的 6 筆 signal_features 併入 Volume DB。

背景：Railway 掛載 Volume（/app/data）之前，signal_features 累積在
暫存檔案系統的舊容器 DB 中；備份下載路線經 Console 上傳被擋，改用
部署自動合併——本模組在 worker 啟動、init_signal_log 之後執行一次。

設計：
- 6 筆列資料內嵌於本檔 MERGE_ROWS（ZEC 3 筆 + SKHY 3 筆，皆為
  使用者自己的訊號特徵列，無憑證或個人資料），不讀外部檔案。
- 以 INSERT OR IGNORE 併入 signal_features，主鍵
  (venue, symbol, t, mode, grade) 重複者自動忽略（SKHY 可能與
  Volume 現有列同主鍵）；只插入目標表實際存在的欄位，缺欄位跳過。
- 完成後在 DB 同目錄寫旗標檔 .merge_20261216_done；之後啟動見
  旗標即跳過。旗標寫入失敗只 log 警告、不讓 worker 崩潰——
  INSERT OR IGNORE 本身冪等，下次啟動重跑也安全。
- 合併前後筆數寫入 log（merge_backup_once: signal_features N -> M），
  部署後看 Railway Logs 這行即可確認合併結果。
"""

import logging
import os
import sqlite3

LOG = logging.getLogger('binancewin.merge_backup')

__all__ = ["MERGE_FLAG_NAME", "MERGE_ROWS", "merge_backup_once"]

MERGE_FLAG_NAME = ".merge_20261216_done"

# 備份列（2026-12-16 自舊容器備份 scanner-backup-20261216-v2 擷取）。
MERGE_ROWS = [{'adx': 55.09802054936999,
  'adx_bucket': 'adx_ge25',
  'atr': 8.135130821994595,
  'atr_bucket': 'atr_high',
  'atr_pct': 1.2865121330288445,
  'atr_pctile': 0.8203883495145631,
  'btc_direction': 0,
  'created_utc': '2026-12-15T19:53:46+00:00',
  'cvd_proxy': -0.12419141039323181,
  'd': 67.62323637175358,
  'direction': '偏多',
  'entry': 632.34,
  'extension_atr': 1.5790108074818996,
  'feature_ages': '{"candle_age_s": 526.5, "oi_age_s": 0.1, "funding_age_s": 0.0}',
  'funding_rate': 0.0001,
  'grade': '觀察訊號',
  'hi': 634.3737827054987,
  'j': 98.14406248919781,
  'k': 77.79684507756832,
  'lo': 630.3062172945014,
  'macd_1h': 1.3681093531110058,
  'macd_4h': -9.198153862064224,
  'missing_features': '["oi_change", "oi_change_24h", "funding_pctile_7d", "rvol", "change_24h", '
                      '"spread_bps"]',
  'mode': 'balanced',
  'regime': '震盪',
  'regime_label': '震盪|adx_ge25|atr_high',
  'retest': 1,
  'room_r': 0.0008194910214149513,
  'rsi': 60.47950255151703,
  'score': 46,
  'shadow_confidence': 'ok',
  'shadow_expected_r': -0.1411,
  'stop': 620.1373037670081,
  'stop_atr_mult': 1.5000000000000022,
  'symbol': 'ZEC-USDT-SWAP',
  't': 1797363899999,
  'target': 656.7453924659839,
  'target_r': 2.0,
  'venue': 'OKX',
  'volume_multiple': 1.6470084647937968},
 {'adx': 55.09802054936999,
  'adx_bucket': 'adx_ge25',
  'atr': 8.135130821994595,
  'atr_bucket': 'atr_high',
  'atr_pct': 1.2865121330288445,
  'atr_pctile': 0.8203883495145631,
  'btc_direction': 0,
  'created_utc': '2026-12-15T19:53:46+00:00',
  'cvd_proxy': -0.12419141039323181,
  'd': 67.62323637175358,
  'direction': '偏多',
  'entry': 632.34,
  'extension_atr': 1.5790108074818996,
  'feature_ages': '{"candle_age_s": 526.5, "oi_age_s": 0.1, "funding_age_s": 0.0}',
  'funding_rate': 0.0001,
  'grade': '觀察訊號',
  'hi': 634.3737827054987,
  'j': 98.14406248919781,
  'k': 77.79684507756832,
  'lo': 630.3062172945014,
  'macd_1h': 1.3681093531110058,
  'macd_4h': -9.198153862064224,
  'missing_features': '["oi_change", "oi_change_24h", "funding_pctile_7d", "rvol", "change_24h", '
                      '"spread_bps"]',
  'mode': 'strict',
  'regime': '震盪',
  'regime_label': '震盪|adx_ge25|atr_high',
  'retest': 1,
  'room_r': 0.0008194910214149513,
  'rsi': 60.47950255151703,
  'score': 46,
  'shadow_confidence': 'ok',
  'shadow_expected_r': -0.1411,
  'stop': 620.1373037670081,
  'stop_atr_mult': 1.5000000000000022,
  'symbol': 'ZEC-USDT-SWAP',
  't': 1797363899999,
  'target': 656.7453924659839,
  'target_r': 2.0,
  'venue': 'OKX',
  'volume_multiple': 1.6470084647937968},
 {'adx': 55.09802054936999,
  'adx_bucket': 'adx_ge25',
  'atr': 8.135130821994595,
  'atr_bucket': 'atr_high',
  'atr_pct': 1.2865121330288445,
  'atr_pctile': 0.8203883495145631,
  'btc_direction': 0,
  'created_utc': '2026-12-15T19:53:46+00:00',
  'cvd_proxy': -0.12419141039323181,
  'd': 67.62323637175358,
  'direction': '偏多',
  'entry': 632.34,
  'extension_atr': 1.5790108074818996,
  'feature_ages': '{"candle_age_s": 526.5, "oi_age_s": 0.1, "funding_age_s": 0.0}',
  'funding_rate': 0.0001,
  'grade': '觀察訊號',
  'hi': 634.3737827054987,
  'j': 98.14406248919781,
  'k': 77.79684507756832,
  'lo': 630.3062172945014,
  'macd_1h': 1.3681093531110058,
  'macd_4h': -9.198153862064224,
  'missing_features': '["oi_change", "oi_change_24h", "funding_pctile_7d", "rvol", "change_24h", '
                      '"spread_bps"]',
  'mode': 'retest',
  'regime': '震盪',
  'regime_label': '震盪|adx_ge25|atr_high',
  'retest': 1,
  'room_r': 0.0008194910214149513,
  'rsi': 60.47950255151703,
  'score': 46,
  'shadow_confidence': 'ok',
  'shadow_expected_r': -0.1411,
  'stop': 620.1373037670081,
  'stop_atr_mult': 1.5000000000000022,
  'symbol': 'ZEC-USDT-SWAP',
  't': 1797363899999,
  'target': 656.7453924659839,
  'target_r': 2.0,
  'venue': 'OKX',
  'volume_multiple': 1.6470084647937968},
 {'adx': 23.321529842418435,
  'adx_bucket': 'adx_20_25',
  'atr': 0.8690535442213487,
  'atr_bucket': 'atr_mid',
  'atr_pct': 0.7290717652863664,
  'atr_pctile': 0.6504854368932039,
  'btc_direction': 0,
  'created_utc': '2026-12-15T20:00:40+00:00',
  'cvd_proxy': -0.24603217250892087,
  'd': 19.73429652450965,
  'direction': '偏空',
  'entry': 119.2,
  'extension_atr': 2.031059643747458,
  'feature_ages': '{"candle_age_s": 40.5, "oi_age_s": 0.1, "funding_age_s": 0.0}',
  'funding_rate': 9.9509125743e-06,
  'grade': '觀察訊號',
  'hi': 119.41726338605534,
  'j': 13.0652807969769,
  'k': 17.511291281998734,
  'lo': 118.98273661394467,
  'macd_1h': -0.12808459329453226,
  'macd_4h': -0.9637580146706797,
  'missing_features': '["oi_change", "oi_change_24h", "funding_pctile_7d", "rvol", "change_24h", '
                      '"spread_bps"]',
  'mode': 'balanced',
  'regime': '震盪',
  'regime_label': '震盪|adx_20_25|atr_mid',
  'retest': 0,
  'rsi': 30.85088935055265,
  'score': 62,
  'shadow_confidence': 'ok',
  'shadow_expected_r': -0.1411,
  'stop': 120.50358031633202,
  'stop_atr_mult': 1.4999999999999927,
  'symbol': 'SKHY-USDT-SWAP',
  't': 1797364799999,
  'target': 116.59283936733596,
  'target_r': 2.000000000000011,
  'venue': 'OKX',
  'volume_multiple': 1.4153075532829986},
 {'adx': 23.321529842418435,
  'adx_bucket': 'adx_20_25',
  'atr': 0.8690535442213487,
  'atr_bucket': 'atr_mid',
  'atr_pct': 0.7290717652863664,
  'atr_pctile': 0.6504854368932039,
  'btc_direction': 0,
  'created_utc': '2026-12-15T20:00:40+00:00',
  'cvd_proxy': -0.24603217250892087,
  'd': 19.73429652450965,
  'direction': '偏空',
  'entry': 119.2,
  'extension_atr': 2.031059643747458,
  'feature_ages': '{"candle_age_s": 40.5, "oi_age_s": 0.1, "funding_age_s": 0.0}',
  'funding_rate': 9.9509125743e-06,
  'grade': '觀察訊號',
  'hi': 119.41726338605534,
  'j': 13.0652807969769,
  'k': 17.511291281998734,
  'lo': 118.98273661394467,
  'macd_1h': -0.12808459329453226,
  'macd_4h': -0.9637580146706797,
  'missing_features': '["oi_change", "oi_change_24h", "funding_pctile_7d", "rvol", "change_24h", '
                      '"spread_bps"]',
  'mode': 'strict',
  'regime': '震盪',
  'regime_label': '震盪|adx_20_25|atr_mid',
  'retest': 0,
  'rsi': 30.85088935055265,
  'score': 62,
  'shadow_confidence': 'ok',
  'shadow_expected_r': -0.1411,
  'stop': 120.50358031633202,
  'stop_atr_mult': 1.4999999999999927,
  'symbol': 'SKHY-USDT-SWAP',
  't': 1797364799999,
  'target': 116.59283936733596,
  'target_r': 2.000000000000011,
  'venue': 'OKX',
  'volume_multiple': 1.4153075532829986},
 {'adx': 23.321529842418435,
  'adx_bucket': 'adx_20_25',
  'atr': 0.8690535442213487,
  'atr_bucket': 'atr_mid',
  'atr_pct': 0.7290717652863664,
  'atr_pctile': 0.6504854368932039,
  'btc_direction': 0,
  'created_utc': '2026-12-15T20:00:40+00:00',
  'cvd_proxy': -0.24603217250892087,
  'd': 19.73429652450965,
  'direction': '偏空',
  'entry': 119.2,
  'extension_atr': 2.031059643747458,
  'feature_ages': '{"candle_age_s": 40.5, "oi_age_s": 0.1, "funding_age_s": 0.0}',
  'funding_rate': 9.9509125743e-06,
  'grade': '觀察訊號',
  'hi': 119.41726338605534,
  'j': 13.0652807969769,
  'k': 17.511291281998734,
  'lo': 118.98273661394467,
  'macd_1h': -0.12808459329453226,
  'macd_4h': -0.9637580146706797,
  'missing_features': '["oi_change", "oi_change_24h", "funding_pctile_7d", "rvol", "change_24h", '
                      '"spread_bps"]',
  'mode': 'retest',
  'regime': '震盪',
  'regime_label': '震盪|adx_20_25|atr_mid',
  'retest': 0,
  'rsi': 30.85088935055265,
  'score': 62,
  'shadow_confidence': 'ok',
  'shadow_expected_r': -0.1411,
  'stop': 120.50358031633202,
  'stop_atr_mult': 1.4999999999999927,
  'symbol': 'SKHY-USDT-SWAP',
  't': 1797364799999,
  'target': 116.59283936733596,
  'target_r': 2.000000000000011,
  'venue': 'OKX',
  'volume_multiple': 1.4153075532829986}]

_PRIMARY_KEY = ("venue", "symbol", "t", "mode", "grade")


def _flag_path_for(db_path, conn):
    """旗標檔路徑：DB 同目錄；db_path 未給時由連線的 database_list 推。"""
    path = db_path
    if not path:
        try:
            for row in conn.execute("PRAGMA database_list"):
                if row[1] == "main" and row[2]:
                    path = row[2]
                    break
        except sqlite3.Error:
            path = None
    directory = os.path.dirname(os.path.abspath(path)) if path else os.getcwd()
    return os.path.join(directory, MERGE_FLAG_NAME)


def _count(conn):
    return conn.execute("SELECT COUNT(*) FROM signal_features").fetchone()[0]


def merge_backup_once(conn, db_path=None, flag_path=None, rows=None, log=None):
    """執行一次性合併。回傳結果 dict，永遠不拋錯。

    status: 'merged'（已合併並寫旗標）、'merged_flag_failed'
    （已合併但旗標寫入失敗，下次啟動會冪等重跑）、'skipped'
    （旗標已存在）、'no_table'（signal_features 不存在，不寫旗標，
    下次啟動重試）、'failed'（SQL 錯誤已 rollback，不寫旗標）。
    """
    log = log or LOG
    rows = MERGE_ROWS if rows is None else rows
    result = {"status": "failed", "before": None, "after": None,
              "inserted": 0, "ignored": 0, "flag_path": None}
    try:
        flag = flag_path or _flag_path_for(db_path, conn)
    except Exception:
        log.warning("merge_backup_once: cannot resolve flag path; skipping")
        return result
    result["flag_path"] = flag
    if os.path.exists(flag):
        log.info("merge_backup_once: flag %s exists; skipping", flag)
        result["status"] = "skipped"
        return result
    try:
        columns = {row[1] for row in
                   conn.execute("PRAGMA table_info(signal_features)")}
        if not columns:
            log.warning("merge_backup_once: signal_features table missing; "
                        "will retry next startup")
            result["status"] = "no_table"
            return result
        before = _count(conn)
        inserted = 0
        for row in rows:
            use = [name for name in row if name in columns]
            # 主鍵欄位缺任一就無法安全插入，跳過該列。
            if any(name not in use for name in _PRIMARY_KEY):
                continue
            sql = ("INSERT OR IGNORE INTO signal_features ("
                   + ", ".join(use) + ") VALUES ("
                   + ", ".join("?" * len(use)) + ")")
            cursor = conn.execute(sql, [row[name] for name in use])
            if cursor.rowcount and cursor.rowcount > 0:
                inserted += cursor.rowcount
        conn.commit()
        after = _count(conn)
    except sqlite3.Error:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        log.warning("merge_backup_once: merge failed; rolled back, "
                    "will retry next startup", exc_info=True)
        return result
    result.update(before=before, after=after, inserted=inserted,
                  ignored=len(rows) - inserted)
    log.info("merge_backup_once: signal_features %d -> %d "
             "(inserted %d, ignored %d)", before, after, inserted,
             result["ignored"])
    try:
        with open(flag, "w", encoding="utf-8") as fh:
            fh.write("merged before=%d after=%d inserted=%d\n"
                     % (before, after, inserted))
        result["status"] = "merged"
    except OSError:
        # 旗標寫入失敗不拖垮 worker：INSERT OR IGNORE 冪等，
        # 下次啟動重跑會全部被忽略，只多一行 log。
        log.warning("merge_backup_once: merged but flag write failed "
                    "(%s); next startup will re-run idempotently", flag)
        result["status"] = "merged_flag_failed"
    return result
