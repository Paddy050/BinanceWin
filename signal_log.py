"""BinanceWin 訊號特徵記錄（signal_features）。

用途：把每次掃描產生的訊號特徵「攤平」存成一張可查詢的表，
讓之後的校準可以直接用 SQL 算各因子、各模式、各市場環境的
勝率 / 平均 R / 盈虧比，而不用再解析 v53 / tracking54 的 JSON payload。

設計原則（刻意保守）：
- 只有標準函式庫：sqlite3、json、time、math。沒有網路、沒有下單、
  沒有 Telegram、沒有 import 專案其他模組。
- 缺失的 OI / 資金費率一律存 NULL，絕不存 0（0 是一個合法的
  OI 變化值，代表「沒變」；NULL 代表「沒拿到資料」）。
- 所有浮點數欄位：不是有限數（NaN、inf、無法轉成數字）就存 NULL，
  絕不讓 NaN / inf 寫進資料庫。
- 記錄失敗絕對不能拖垮掃描：呼叫端（worker_patch.md）會用
  try/except 包住 log_signal / update_outcome。
- 本模組不 commit。呼叫端用 `with sqlite3.connect(DB) as c:` 時，
  離開 with 區塊會自動 commit；獨立使用時請自行 commit。

資料表 signal_features 的主鍵是 (venue, symbol, t, mode, grade)：
同一支標的、同一根訊號 K 線、同一種模式、同一等級，只會有一列。
v53 有 3 種 exit_mode（fixed / breakeven / trailing），但那是
「同一筆訊號的不同出場假設」，不是 3 筆訊號，所以這裡不分 exit_mode。
"""

import json
import math
import sqlite3
import time

__all__ = [
    "init_signal_log",
    "log_signal",
    "update_outcome",
    "feature_summary",
]

# 終端結果：寫入後就不再被覆寫（先到先贏）。
# '24H' 是 v53 simulate() 的到期寫法，對應 tracking54 的 'TIME'；
# update_outcome() 接受兩種寫法，查詢時請把 '24H' 當作 'TIME' 看待。
TERMINAL_OUTCOMES = frozenset({"TP", "SL", "TIME", "24H"})

_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS signal_features (
    venue TEXT NOT NULL,
    symbol TEXT NOT NULL,
    t INTEGER NOT NULL,
    direction TEXT,
    mode TEXT NOT NULL,
    grade TEXT NOT NULL,
    score INTEGER,
    adx REAL,
    rsi REAL,
    k REAL,
    d REAL,
    j REAL,
    macd_1h REAL,
    macd_4h REAL,
    volume_multiple REAL,
    atr REAL,
    atr_pct REAL,
    extension_atr REAL,
    room_r REAL,
    retest INTEGER,
    oi_change REAL,
    oi_change_24h REAL,
    funding_rate REAL,
    funding_pctile_7d REAL,
    cvd_proxy REAL,
    rvol REAL,
    change_24h REAL,
    btc_direction INTEGER,
    regime TEXT,
    spread_bps REAL,
    entry REAL,
    stop REAL,
    target REAL,
    lo REAL,
    hi REAL,
    outcome TEXT,
    net_pct REAL,
    r_multiple REAL,
    mfe REAL,
    mae REAL,
    exit_ms INTEGER,
    created_utc TEXT,
    PRIMARY KEY (venue, symbol, t, mode, grade)
)
"""


def _finite_float(value):
    """把 value 轉成有限浮點數；轉不出來、None、NaN、inf 都回傳 None。

    注意：0.0 是合法值，會原樣回傳；只有「沒有資料」才回傳 None。
    """
    if value is None:
        return None
    if isinstance(value, bool):
        # bool 是 int 的子類，但 True/False 在這裡沒有數值意義。
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _finite_int(value):
    """把 value 轉成整數；轉不出來、None、非有限數都回傳 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number


def _utc_now_iso():
    """現在的 UTC 時間，ISO 8601 字串（只用 time 模組，不靠 datetime）。"""
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())


# 新版新增的欄位（2026-12-11 雷達優化）。既有資料庫不會因為
# CREATE TABLE IF NOT EXISTS 而多出欄位，所以 init 時要逐欄檢查、
# 缺了就 ALTER TABLE 補上；新欄位一律可為 NULL，舊列不受影響。
_NEW_COLUMNS = (
    ("oi_change_24h", "REAL"),
    ("funding_pctile_7d", "REAL"),
    ("cvd_proxy", "REAL"),
    ("rvol", "REAL"),
    ("change_24h", "REAL"),
)


def init_signal_log(conn):
    """建立 signal_features 表（如果還沒有的話），並補齊新欄位。

    參數：
        conn: 一個 sqlite3 連線。呼叫端負責 commit。

    回傳：None。
    """
    conn.execute(_CREATE_TABLE_SQL)
    try:
        existing = {row[1] for row in conn.execute(
            "PRAGMA table_info(signal_features)").fetchall()}
    except sqlite3.OperationalError:
        return
    for name, coltype in _NEW_COLUMNS:
        if name not in existing:
            conn.execute(
                f"ALTER TABLE signal_features ADD COLUMN {name} {coltype}")


def log_signal(conn, venue, symbol, r, btc_direction, regime, spread_bps=None):
    """記錄一筆訊號（一個 mode 一列）。

    參數：
        conn: sqlite3 連線。
        venue: 例如 'OKX' / 'BingX'。
        symbol: 例如 'BTC-USDT-SWAP'。
        r: assess() 回傳的單筆訊號 dict。欄位都用 .get() 安全取值，
           缺欄位就存 NULL，不會因為少一個 key 就炸掉。
           預期欄位：direction, mode, grade, score, adx, rsi, k, d, j,
           macd（= 1h MACD 柱）, macd_4h（= 4h MACD 柱，worker.evaluate()
           已回傳，不再是 NULL）, volume（= 放量倍數）,
           atr, extension_atr, room_r, retest, oi（= OI 變化比率，1 小時）,
           oi_change_24h（= OI 24 小時變化比率）, funding（= 資金費率）,
           funding_pctile_7d（= 當前資金費率在過去 7 天的分位，0~1）,
           cvd_proxy（= K 線量價代理，見下方說明）, rvol（= 爆發通道
           成交額相對中位數倍數）, change_24h（= 爆發通道 24 小時漲跌幅）,
           price（= 進場參考價）, stop, target, lo, hi,
           t（訊號 K 線 close_ms）。

    cvd_proxy 的定義（量價代理，不是真正的 taker CVD）：
    最近 20 根已收盤 15m K 線，以收盤漲跌方向為符號、quote_volume
    為權重加總，再除以總成交額，值域 -1~1。正值代表近期成交額
    偏向收漲的 K 線，負值相反。OKX / BingX 的公開 K 線沒有
    taker 買賣拆分，所以真正的 CVD 目前沒有穩定公開來源，
    這欄先用代理值記錄，絕不假裝它是 taker CVD。
        btc_direction: 1（多頭）/ -1（空頭）/ 0（震盪）/ None（缺資料）。
        regime: 例如 '多頭' / '空頭' / '震盪' / '未知'，或 None。
        spread_bps: 買賣價差（bps），沒有就傳 None（存 NULL）。

    回傳：
        True：成功寫入一列。
        False：重複（主鍵已存在，INSERT OR IGNORE 沒寫入），
               或 r 不是 dict、缺少 t（主鍵必填），什麼都沒寫。
    """
    if not isinstance(r, dict):
        return False
    t = _finite_int(r.get("t"))
    if t is None:
        return False

    price = _finite_float(r.get("price"))
    atr = _finite_float(r.get("atr"))
    # atr_pct = 100 * atr / price；price <= 0 或缺資料時存 NULL。
    atr_pct = None
    if price is not None and price > 0 and atr is not None:
        atr_pct = 100.0 * atr / price
        if not math.isfinite(atr_pct):
            atr_pct = None

    # macd_4h：worker.evaluate() 已把 4h MACD 柱放進 r['macd_4h']，
    # 這裡直接取用；舊版 r 沒有該欄位時仍存 NULL，不用 1h 的值假裝。
    macd_4h = _finite_float(r.get("macd_4h", r.get("macd4")))

    # 具名欄位寫入：既有資料庫經 ALTER TABLE 補欄位後，欄位順序與
    # 新建表不同，位置寫入會錯欄；具名寫入不受欄位順序影響。
    row = {
        "venue": venue,
        "symbol": symbol,
        "t": t,
        "direction": r.get("direction"),
        "mode": r.get("mode") or "",
        "grade": r.get("grade") or "",
        "score": _finite_int(r.get("score")),
        "adx": _finite_float(r.get("adx")),
        "rsi": _finite_float(r.get("rsi")),
        "k": _finite_float(r.get("k")),
        "d": _finite_float(r.get("d")),
        "j": _finite_float(r.get("j")),
        "macd_1h": _finite_float(r.get("macd")),
        "macd_4h": macd_4h,
        "volume_multiple": _finite_float(r.get("volume")),
        "atr": atr,
        "atr_pct": atr_pct,
        "extension_atr": _finite_float(r.get("extension_atr", r.get("extension"))),
        "room_r": _finite_float(r.get("room_r")),
        "retest": 1 if r.get("retest") else 0,
        "oi_change": _finite_float(r.get("oi")),
        "oi_change_24h": _finite_float(r.get("oi_change_24h")),
        "funding_rate": _finite_float(r.get("funding")),
        "funding_pctile_7d": _finite_float(r.get("funding_pctile_7d")),
        "cvd_proxy": _finite_float(r.get("cvd_proxy")),
        "rvol": _finite_float(r.get("rvol")),
        "change_24h": _finite_float(r.get("change_24h")),
        "btc_direction": _finite_int(btc_direction),
        "regime": regime,
        "spread_bps": _finite_float(spread_bps),
        "entry": price,
        "stop": _finite_float(r.get("stop")),
        "target": _finite_float(r.get("target")),
        "lo": _finite_float(r.get("lo")),
        "hi": _finite_float(r.get("hi")),
        "outcome": None,  # 寫入時還不知道，等結算再用 update_outcome() 補
        "net_pct": None,
        "r_multiple": None,
        "mfe": None,
        "mae": None,
        "exit_ms": None,
        "created_utc": _utc_now_iso(),
    }
    columns = ", ".join(row.keys())
    placeholders = ", ".join("?" * len(row))
    cursor = conn.execute(
        f"INSERT OR IGNORE INTO signal_features ({columns}) "
        f"VALUES ({placeholders})",
        tuple(row.values()),
    )
    return cursor.rowcount > 0


def update_outcome(conn, venue, symbol, t, mode, grade, outcome,
                   net_pct=None, r_multiple=None, mfe=None, mae=None,
                   exit_ms=None):
    """補上（或更正）一筆訊號的結算結果。

    保護規則（先到先贏）：
    - 找不到該列：回傳 False，什麼都不做。
    - 該列 outcome 還是 NULL：任何 outcome 都可以寫入。
    - 該列 outcome 已經是終端結果（TP / SL / TIME / 24H）：
      不再覆寫，回傳 False。結算結果一旦確定就不該被翻盤。
    - 該列 outcome 是非終端結果（例如 'GAP' / 'EXPIRED' / 'OPEN'）：
      只有新的 outcome 是終端結果時才覆寫。

    欄位更新方式：傳入 None 的欄位保持原值（COALESCE），
    不會把已經有的 net_pct / mfe 蓋成 NULL。
    '24H'（v53 的寫法）和 'TIME'（tracking54 的寫法）視為同一種
    終端結果，查詢時請統一看待。

    參數：
        conn, venue, symbol, t, mode, grade：定位到 log_signal() 寫的那一列。
        outcome：例如 'TP' / 'SL' / 'TIME' / '24H' / 'GAP' / 'EXPIRED'。
        net_pct, r_multiple, mfe, mae, exit_ms：有就傳，缺就傳 None。

    回傳：
        True：有更新到一列。False：沒找到列、outcome 是空的、
        或被上述保護規則擋下。
    """
    if not outcome:
        return False
    existing = conn.execute(
        "SELECT outcome FROM signal_features "
        "WHERE venue=? AND symbol=? AND t=? AND mode=? AND grade=?",
        (venue, symbol, t, mode, grade),
    ).fetchone()
    if existing is None:
        return False
    current = existing[0]
    if current in TERMINAL_OUTCOMES:
        # 終端結果已定，不再覆寫。
        return False
    if current is not None and outcome not in TERMINAL_OUTCOMES:
        # 已有非終端結果時，只有終端結果可以覆寫它。
        return False
    cursor = conn.execute(
        "UPDATE signal_features SET "
        "outcome=?, "
        "net_pct=COALESCE(?, net_pct), "
        "r_multiple=COALESCE(?, r_multiple), "
        "mfe=COALESCE(?, mfe), "
        "mae=COALESCE(?, mae), "
        "exit_ms=COALESCE(?, exit_ms) "
        "WHERE venue=? AND symbol=? AND t=? AND mode=? AND grade=?",
        (
            outcome,
            _finite_float(net_pct),
            _finite_float(r_multiple),
            _finite_float(mfe),
            _finite_float(mae),
            _finite_int(exit_ms),
            venue, symbol, t, mode, grade,
        ),
    )
    return cursor.rowcount > 0


def feature_summary(conn):
    """快速檢查 signal_features 的資料健康度。

    回傳一個 dict，範例：
        {
            'total': 1234,
            'by_grade': {'強訊號': 103, '候選訊號': 791, ...},
            'by_mode': {'balanced': 400, 'strict': 400, 'retest': 434},
            'by_regime': {'多頭': 300, '震盪': 934},
            'null_oi_change': 1190,      # OI 缺資料的筆數
            'null_funding_rate': 12,     # 資金費率缺資料的筆數
            'null_oi_change_24h': 1190,  # OI 24h 缺資料的筆數
            'null_funding_pctile_7d': 1234,  # 資金費 7 天分位缺資料（歷史不足 10 筆）
            'null_cvd_proxy': 0,         # CVD 代理缺資料的筆數
            'with_outcome': 900,         # 已有結算結果的筆數
            'terminal_outcome': 850,     # 已是終端結果的筆數
        }

    表還不存在時回傳全 0 的 dict，不會拋錯。
    """
    summary = {
        "total": 0,
        "by_grade": {},
        "by_mode": {},
        "by_regime": {},
        "null_oi_change": 0,
        "null_funding_rate": 0,
        "null_oi_change_24h": 0,
        "null_funding_pctile_7d": 0,
        "null_cvd_proxy": 0,
        "with_outcome": 0,
        "terminal_outcome": 0,
    }
    try:
        summary["total"] = conn.execute(
            "SELECT COUNT(*) FROM signal_features"
        ).fetchone()[0]
        for column, key in (("grade", "by_grade"), ("mode", "by_mode"),
                            ("regime", "by_regime")):
            rows = conn.execute(
                f"SELECT {column}, COUNT(*) FROM signal_features "
                f"GROUP BY {column}"
            ).fetchall()
            summary[key] = {str(name): count for name, count in rows}
        summary["null_oi_change"] = conn.execute(
            "SELECT COUNT(*) FROM signal_features WHERE oi_change IS NULL"
        ).fetchone()[0]
        summary["null_funding_rate"] = conn.execute(
            "SELECT COUNT(*) FROM signal_features WHERE funding_rate IS NULL"
        ).fetchone()[0]
        # 新欄位在舊資料庫上可能尚未補齊：欄位不存在時計為全部缺失，
        # 而不是讓健康檢查炸掉。
        for column, key in (("oi_change_24h", "null_oi_change_24h"),
                            ("funding_pctile_7d", "null_funding_pctile_7d"),
                            ("cvd_proxy", "null_cvd_proxy")):
            try:
                summary[key] = conn.execute(
                    f"SELECT COUNT(*) FROM signal_features WHERE {column} IS NULL"
                ).fetchone()[0]
            except sqlite3.OperationalError:
                summary[key] = summary["total"]
        summary["with_outcome"] = conn.execute(
            "SELECT COUNT(*) FROM signal_features WHERE outcome IS NOT NULL"
        ).fetchone()[0]
        placeholders = ",".join("?" * len(TERMINAL_OUTCOMES))
        summary["terminal_outcome"] = conn.execute(
            f"SELECT COUNT(*) FROM signal_features "
            f"WHERE outcome IN ({placeholders})",
            tuple(TERMINAL_OUTCOMES),
        ).fetchone()[0]
    except sqlite3.OperationalError:
        # 表還沒建立：回傳全 0，不要讓健康檢查本身炸掉。
        return {
            "total": 0,
            "by_grade": {},
            "by_mode": {},
            "by_regime": {},
            "null_oi_change": 0,
            "null_funding_rate": 0,
            "null_oi_change_24h": 0,
            "null_funding_pctile_7d": 0,
            "null_cvd_proxy": 0,
            "with_outcome": 0,
            "terminal_outcome": 0,
        }
    return summary
