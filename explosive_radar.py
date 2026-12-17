"""BinanceWin 爆發型異動通道的即時接線（影子／觀察模式）。

把 explosive.py 接進 radar56.py 的 1m 觀察迴圈，規則：
- Stage 1 只發「🌋 爆發異動｜觀察中」訊息，不發強訊號、不改
  15 分鐘強訊號的 Telegram 文案。
- Stage 1 / Stage 2 只寫 signal_features（mode='explosive'，
  Stage 1 grade='觀察訊號'，Stage 2 grade='候選訊號'），
  影子模式期間絕不升為強訊號。
- 每幣種冷卻 60 分鐘、每日上限 2 次（與 explosive.DEFAULTS 一致），
  狀態存在 radar56 表（kind='explosive'），與 radar56 的 move
  冷卻共用同一張表、不同 kind。
- 本模組只有純函式＋SQLite 讀寫，不連網、不下單、不發 Telegram；
  呼叫端（radar56.market_loop）會用 try/except 包住，爆發通道
  出錯絕不能拖垮原本的雷達迴圈。

K 線來源：radar56 標準化的 1m bar dict（t/o/h/l/c/q，2026-12-17
起由 OKX／BingX 公開 REST 提供已收盤 K 線），不是 radar56.Bar
（Bar 沒有 open/low，無法直接餵給 explosive）。
"""

import json
import math
import sqlite3
import time

from explosive import DEFAULTS, cooldown_ok, daily_count_ok, detect_pullback, detect_stage1
from signal_log import init_signal_log, log_signal

__all__ = [
    "kline_to_bar",
    "explosive_cooldown_ok",
    "explosive_daily_ok",
    "record_explosive",
    "log_explosive_stage1",
    "log_explosive_entry",
    "check_explosive_trigger",
]


def kline_to_bar(k):
    """把 websocket 1m kline dict 轉成 explosive 用的 bar dict。

    缺欄位、非數字、價格 <= 0、成交額 < 0、高低價不合理時回傳 None。
    """
    try:
        bar = {
            "t": int(k["t"]),
            "o": float(k["o"]),
            "h": float(k["h"]),
            "l": float(k["l"]),
            "c": float(k["c"]),
            "q": float(k["q"]),
        }
    except (KeyError, TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in bar.values()):
        return None
    if bar["o"] <= 0 or bar["h"] <= 0 or bar["l"] <= 0 or bar["c"] <= 0:
        return None
    if bar["q"] < 0 or bar["h"] < max(bar["o"], bar["c"]) or bar["l"] > min(bar["o"], bar["c"]):
        return None
    return bar


def _explosive_times(db, sym):
    """讀出該幣種所有 explosive 觸發的時間戳（毫秒）。"""
    try:
        with sqlite3.connect(db, timeout=5) as c:
            rows = c.execute(
                "SELECT payload FROM radar56 WHERE kind='explosive' AND sym=?",
                (sym,),
            ).fetchall()
    except sqlite3.OperationalError:
        return []
    times = []
    for (payload,) in rows:
        try:
            times.append(int(json.loads(payload)["t"]))
        except (KeyError, TypeError, ValueError):
            continue
    return times


def explosive_cooldown_ok(db, sym, now_ms, cooldown_min=None):
    """同幣種距離上次觸發是否已滿冷卻期（預設 60 分鐘）。"""
    if cooldown_min is None:
        cooldown_min = DEFAULTS["cooldown_min"]
    times = _explosive_times(db, sym)
    if not times:
        return True
    return cooldown_ok(max(times), now_ms, cooldown_min)


def explosive_daily_ok(db, sym, now_ms, max_per_day=None):
    """同幣種當日（UTC 日）觸發是否未達上限（預設 2 次）。"""
    if max_per_day is None:
        max_per_day = DEFAULTS["max_alerts_per_day"]
    return daily_count_ok(_explosive_times(db, sym), now_ms, max_per_day)


def record_explosive(db, sym, trigger):
    """把一次觸發記進 radar56 表（kind='explosive'），供冷卻／每日上限用。"""
    with sqlite3.connect(db, timeout=5) as c:
        c.execute(
            "INSERT OR IGNORE INTO radar56 VALUES (?,?,?,?,?)",
            (f"explosive:{sym}:{trigger['t']}", "explosive", sym,
             time.time(), json.dumps(trigger, ensure_ascii=False)),
        )


def _log_explosive(conn, venue, symbol, trigger, grade, entry_info=None):
    """寫一列 signal_features（mode='explosive'）。"""
    init_signal_log(conn)
    r = {
        "direction": "偏多" if trigger["direction"] == "long" else "偏空",
        "mode": "explosive",
        "grade": grade,
        "t": trigger["t"],
        "price": trigger["price"],
        "rvol": trigger.get("rvol"),
        "change_24h": trigger.get("change_24h"),
    }
    if entry_info:
        r.update({
            "entry": entry_info.get("entry"),
            "stop": entry_info.get("stop"),
            "target": entry_info.get("target"),
        })
    # btc_direction / regime：爆發通道不判斷大盤方向，存 NULL。
    return log_signal(conn, venue, symbol, r, None, None)


def log_explosive_stage1(conn, venue, symbol, trigger):
    """Stage 1 觸發：寫 signal_features，grade='觀察訊號'。"""
    return _log_explosive(conn, venue, symbol, trigger, "觀察訊號")


def log_explosive_entry(conn, venue, symbol, trigger, entry_info):
    """Stage 2 回踩確認完成：再寫一列，grade='候選訊號'。

    與 Stage 1 的列主鍵不同（grade 不同），兩列並存；影子模式
    期間不升為強訊號，結算結果之後由追蹤流程補上。
    """
    return _log_explosive(conn, venue, symbol, trigger, "候選訊號", entry_info)


def check_explosive_trigger(bars, idx, *, direction="long"):
    """對 bars[idx] 跑 Stage 1 檢查。

    ref_close：有 1440 根（24 小時）歷史時取 1440 根前的收盤價；
    歷史不足時不檢查 24 小時漲幅（detect_stage1 允許 ref_close=None），
    並在回傳的 trigger 上註明 ref_close 為 None。
    """
    ref_close = None
    if idx >= 1440:
        ref_close = bars[idx - 1440]["c"]
    trigger = detect_stage1(bars, idx, direction=direction, ref_close=ref_close)
    return trigger


def check_explosive_pullback(bars, trigger, start_idx):
    """對已觸發的 trigger 跑 Stage 2 回踩確認（純函式包裝）。"""
    return detect_pullback(bars, trigger, start_idx)
