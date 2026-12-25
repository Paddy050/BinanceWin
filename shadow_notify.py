"""影子通道即時推播降噪（2026-12-25 使用者定案）。

使用者要求「推播上來的就是可以操作的，不然通知太多看到就想
操作」：五條影子通道（早期突破、加速異動、放量殺盤竭盡、
蓄勢觀察、EVAA 型軋空候選）觸發照常記錄 DB／量測／冷卻，
但預設不即時推播 Telegram；即時推播只保留 v2 強訊號與
可操作計畫 A 級（每日候選名單維持早上推，候選／觀察本來
就只進每小時摘要）。每小時摘要加一行影子觸發統計，讓使用
者知道系統有在跑但不被轟炸。

逐通道 env 開關（設 1/true/yes/on 恢復即時推播，預設關）：
  SHADOW_NOTIFY_EARLY_BREAKOUT   早期突破
  SHADOW_NOTIFY_VELOCITY         加速異動（上行）
  SHADOW_NOTIFY_CAPITULATION     放量殺盤竭盡
  SHADOW_NOTIFY_ACCUM            蓄勢觀察
  SHADOW_NOTIFY_EVAA             EVAA 型軋空候選
  SHADOW_NOTIFY_ALL=1            一次恢復全部（個別開關優先）

抑制時 gate 回傳 True：各通道以 notify() 回傳值記帳
（notified=1）並消耗冷卻，回傳 True 讓記錄／冷卻／結果追蹤
與推播時代完全一致，只差沒有真的送出 Telegram。也就是
notified=1 在降噪期間代表「觸發已記錄且冷卻已消耗」，
不保證使用者有收到推播。
"""

import os
import time

CHANNELS = {
    'early_breakout': ('SHADOW_NOTIFY_EARLY_BREAKOUT', '早期突破'),
    'velocity': ('SHADOW_NOTIFY_VELOCITY', '加速異動'),
    'capitulation': ('SHADOW_NOTIFY_CAPITULATION', '放量殺盤竭盡'),
    'accum': ('SHADOW_NOTIFY_ACCUM', '蓄勢觀察'),
    'evaa': ('SHADOW_NOTIFY_EVAA', 'EVAA候選'),
}

_TRUTHY = {'1', 'true', 'yes', 'on'}


def _truthy(value):
    return str(value).strip().lower() in _TRUTHY


def shadow_notify_enabled(channel, env=None):
    """該影子通道是否即時推播。預設 False（降噪）；
    個別 env 優先，其次 SHADOW_NOTIFY_ALL。"""
    if env is None:
        env = os.environ
    env_name, _label = CHANNELS[channel]
    if env_name in env:
        return _truthy(env[env_name])
    return _truthy(env.get('SHADOW_NOTIFY_ALL', ''))


def shadow_notify_status(env=None):
    """啟動 log 用：逐通道 on/off 一行。"""
    return ' '.join(
        f"{channel}={'on' if shadow_notify_enabled(channel, env) else 'off'}"
        for channel in CHANNELS)


def gate_shadow_notify(channel, send, text, logger=None, env=None):
    """影子通道推播閘門。開啟時照常 send(text) 並回傳其結果；
    關閉時不送出、寫一行 log、回傳 True（記錄與冷卻照常）。"""
    if shadow_notify_enabled(channel, env):
        return send(text)
    if logger is not None:
        first = (text or '').split('\n', 1)[0][:80]
        logger.info('shadow notify suppressed channel=%s (%s)',
                    channel, first)
    return True


# 每小時摘要統計：(通道, 表, 時間欄位 ms, 額外條件)
_SUMMARY_SOURCES = (
    ('early_breakout', 'early_breakout_log', 'trigger_ts', ''),
    ('velocity', 'velocity_triggers', 'trigger_ts',
     " AND trigger_type<>'capitulation'"),
    ('capitulation', 'velocity_triggers', 'trigger_ts',
     " AND trigger_type='capitulation'"),
    ('accum', 'accum_alerts', 'alert_ts', ''),
    ('evaa', 'evaa_screener_alerts', 'alert_ts', ''),
)


def _short_symbol(symbol):
    return str(symbol).split('-')[0]


def shadow_digest_line(conn, now_ms=None, window_ms=3600 * 1000,
                       max_symbols=5):
    """每小時摘要一行：本小時各影子通道觸發數＋標的（截斷）。
    表不存在或查詢失敗的通道跳過；全無觸發回傳空字串
    （摘要逐字不變）。"""
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    since = now_ms - window_ms
    parts = []
    for channel, table, ts_col, cond in _SUMMARY_SOURCES:
        try:
            rows = conn.execute(
                f'SELECT symbol FROM {table} '
                f'WHERE {ts_col}>=?{cond} ORDER BY {ts_col}',
                (since,)).fetchall()
        except Exception:
            continue
        if not rows:
            continue
        symbols = []
        for (symbol,) in rows:
            short = _short_symbol(symbol)
            if short not in symbols:
                symbols.append(short)
        shown = '、'.join(symbols[:max_symbols])
        if len(symbols) > max_symbols:
            shown += f' 等{len(symbols)}檔'
        label = CHANNELS[channel][1]
        parts.append(f'{label} {len(rows)}（{shown}）')
    if not parts:
        return ''
    return '🔇 影子觸發（未即時推播）：' + '｜'.join(parts)
