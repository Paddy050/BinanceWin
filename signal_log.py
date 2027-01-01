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
    "health_check",
    "shadow_expected_r",
    "regime_label",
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
    missing_features TEXT,
    feature_ages TEXT,
    regime_label TEXT,
    adx_bucket TEXT,
    atr_pctile REAL,
    atr_bucket TEXT,
    stop_atr_mult REAL,
    target_r REAL,
    shadow_expected_r REAL,
    shadow_confidence TEXT,
    rsi_divergence TEXT,
    rsi_div_strength REAL,
    rsi_div_extreme_pct REAL,
    liq_proxy_source TEXT,
    liq_proxy_above_pct REAL,
    liq_proxy_below_pct REAL,
    liq_proxy_above_share REAL,
    liq_proxy_below_share REAL,
    daily_macd_state TEXT,
    daily_macd_hist_pct REAL,
    daily_resistance_pct REAL,
    daily_support_pct REAL,
    daily_trend TEXT,
    adx_15m REAL,
    adx_1h REAL,
    bbw_pct_15m REAL,
    bbw_percentile_15m REAL,
    bottom_box_source TEXT,
    box_state TEXT,
    box_top_pct REAL,
    box_bottom_pct REAL,
    box_width_pct REAL,
    box_position_pct REAL,
    box_days INTEGER,
    desc_trendline_pct REAL,
    breakout_trigger_pct REAL,
    PRIMARY KEY (venue, symbol, t, mode, grade)
)
"""

# ---------------------------------------------------------------------------
# 影子預期 R 校準表（2026-12-16 第一階段，純記錄、不進評分、不發通知）
#
# 來源：離線驗證數據 signals.csv，balanced mode 去重後 10,632 筆已結算
# 訊號（29 個標的，2026-09-17 至 2026-12-09 UTC）。結果定義：下一根
# 15m 開盤進場、止損優先、24h 到期；net_pct 含 16 bps 來回手續費＋
# 滑價，資金費成本未計（結果偏樂觀）。
#
# 方法：依市場狀態（regime：多頭／空頭／震盪，來自 BTC 方向）× 現行
# score 分箱，計算每箱的平均 R（r_mult），再用收縮估計往該狀態的
# 整體平均 R 拉：shrunk = (n*箱平均 + 50*狀態平均) / (n+50)。
# 下表存的是收縮後的期望 R 與該箱樣本數 n。
#
# 注意：這是全樣本（in-sample）查表，絕不代表樣本外表現。離線驗證
# 已證明單一切分數字不穩定（score 前 20% 在較早 fold 為 -0.311R）。
# 第一階段（2026-12-16）只影子記錄；v2 主設定（同日使用者授權）
# 把它用作強訊號的預期 R 門檻（v2_gate.py，定案 >= 0.0 且信心
# ok；原規劃 +0.10 因本表無任何 ok 分箱可達、強訊號會歸零而
# 未採用），性質仍是「用全樣本估計做選擇性篩選」，不是樣本外
# 證據，更不是獲利保證。真實訊號
# 累積滿 100 筆後必須用新數據重新校準與驗證。樣本數 < 200 的
# 分箱標記低信心（low），其餘標記 ok。
# ---------------------------------------------------------------------------
_SHADOW_CALIBRATION = {
    # regime: {score_bin: (shrunk_expected_r, n)}
    "多頭": {
        "lt75": (-0.2874, 485),
        "75_84": (-0.2187, 720),
        "85_89": (-0.2434, 722),
        "90_99": (0.0, 90),
        "100": (-0.1355, 449),
    },
    "空頭": {
        "lt75": (0.0209, 293),
        "75_84": (-0.0111, 589),
        "85_89": (0.0367, 618),
        "90_99": (0.099, 112),
        "100": (-0.0877, 539),
    },
    "震盪": {
        "lt75": (-0.1411, 1243),
        "75_84": (-0.1388, 1799),
        "85_89": (-0.2111, 2189),
        "90_99": (0.0903, 151),
        "100": (0.0459, 633),
    },
    # 狀態未知或缺資料時的整體對照（全樣本 10,632 筆）
    "_all": {
        "lt75": (-0.1534, 2021),
        "75_84": (-0.1332, 3108),
        "85_89": (-0.1745, 3529),
        "90_99": (0.113, 353),
        "100": (-0.0458, 1621),
    },
}

# 樣本數低於此值的分箱標記低信心。
_SHADOW_LOW_CONFIDENCE_N = 200


def _score_bin(score):
    """把現行 score 分箱（與離線校準表一致）；score 缺失回傳 None。"""
    value = _finite_float(score)
    if value is None:
        return None
    if value < 75:
        return "lt75"
    if value < 85:
        return "75_84"
    if value < 90:
        return "85_89"
    if value < 100:
        return "90_99"
    return "100"


def shadow_expected_r(score, regime):
    """影子預期 R：依 regime × score 分箱查校準表。

    回傳 (expected_r, confidence)：
    - expected_r：收縮後的歷史平均 R；score 缺失時回傳 (None, 'low')。
    - confidence：該箱樣本數 >= 200 為 'ok'，否則 'low'。
    regime 不在表中（未知／缺資料）時用整體對照表並標記 'low'。
    第一階段為純記錄；v2 主設定（v2_gate.py）以它為預期 R 門檻
    （定案 >= 0.0 且信心 ok），呼叫端須理解這是全樣本估計、
    非樣本外證據。
    """
    sbin = _score_bin(score)
    if sbin is None:
        return None, "low"
    table = _SHADOW_CALIBRATION.get(regime)
    fallback = table is None
    if fallback:
        table = _SHADOW_CALIBRATION["_all"]
    expected, n = table[sbin]
    confidence = "ok" if (n >= _SHADOW_LOW_CONFIDENCE_N and not fallback) else "low"
    return expected, confidence


def _adx_bucket(adx):
    """ADX 區間標籤：<20 弱、20-25 中、>=25 強；缺資料回傳 'na'。"""
    value = _finite_float(adx)
    if value is None:
        return "na"
    if value < 20:
        return "adx_lt20"
    if value < 25:
        return "adx_20_25"
    return "adx_ge25"


def _atr_bucket(atr_pctile):
    """ATR 百分位區間標籤（0~1）；缺資料回傳 'na'。"""
    value = _finite_float(atr_pctile)
    if value is None:
        return "na"
    if value < 0.33:
        return "atr_low"
    if value < 0.67:
        return "atr_mid"
    return "atr_high"


def regime_label(btc_direction, adx, atr_pctile):
    """組合市場狀態標籤：BTC 趨勢 × ADX 區間 × ATR 百分位區間。

    只記錄不篩選。回傳例如 '空頭|adx_ge25|atr_high'；
    BTC 方向缺資料時第一段為 '未知'。
    """
    btc = _finite_int(btc_direction)
    trend = {1: "多頭", -1: "空頭", 0: "震盪"}.get(btc, "未知")
    return f"{trend}|{_adx_bucket(adx)}|{_atr_bucket(atr_pctile)}"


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
    # 2026-12-16 影子精進第一階段：數據品質、狀態標籤、止損距離、
    # 影子預期 R。全部只記錄，不影響評分、門檻與通知。
    ("missing_features", "TEXT"),
    ("feature_ages", "TEXT"),
    ("regime_label", "TEXT"),
    ("adx_bucket", "TEXT"),
    ("atr_pctile", "REAL"),
    ("atr_bucket", "TEXT"),
    ("stop_atr_mult", "REAL"),
    ("target_r", "REAL"),
    ("shadow_expected_r", "REAL"),
    ("shadow_confidence", "TEXT"),
    # 2026-12-31 影子特徵：RSI 背離＋清算熱力圖成交量節點代理
    # （shadow_features.py）。只記錄，不進評分/門檻/通知；
    # liq_proxy 不是真實清算數據，source 欄位標明代理方式。
    ("rsi_divergence", "TEXT"),
    ("rsi_div_strength", "REAL"),
    ("rsi_div_extreme_pct", "REAL"),
    ("liq_proxy_source", "TEXT"),
    ("liq_proxy_above_pct", "REAL"),
    ("liq_proxy_below_pct", "REAL"),
    ("liq_proxy_above_share", "REAL"),
    ("liq_proxy_below_share", "REAL"),
    # 2026-12-31 日線結構層（daily_structure.py）：日線 MACD
    # 水上/水下/翻轉、阻力/支撐距離、EMA50 趨勢。只記錄，
    # 不進評分/門檻/通知；資料不足存 NULL。
    ("daily_macd_state", "TEXT"),
    ("daily_macd_hist_pct", "REAL"),
    ("daily_resistance_pct", "REAL"),
    ("daily_support_pct", "REAL"),
    ("daily_trend", "TEXT"),
    # 2026-12-31 ADX＋布林寬度百分位（trend_volatility.py）：
    # 趨勢強度與波動擠壓。只記錄，不進評分/門檻/通知；
    # adx_1h 與既有 adx 同公式同值（兩表統一欄位）。
    ("adx_15m", "REAL"),
    ("adx_1h", "REAL"),
    ("bbw_pct_15m", "REAL"),
    ("bbw_percentile_15m", "REAL"),
    # 2027-01-02 底部箱體分形（bottom_box.py）：大週期底部
    # 箱體＋下降趨勢線＋突破觸發距離。只記錄，不進評分/門檻/
    # 通知；資料不足 source='unavailable'、其餘 NULL。
    ("bottom_box_source", "TEXT"),
    ("box_state", "TEXT"),
    ("box_top_pct", "REAL"),
    ("box_bottom_pct", "REAL"),
    ("box_width_pct", "REAL"),
    ("box_position_pct", "REAL"),
    ("box_days", "INTEGER"),
    ("desc_trendline_pct", "REAL"),
    ("breakout_trigger_pct", "REAL"),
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

    # --- 影子精進第一階段（2026-12-16）：全部只記錄 ---
    # 止損距離（ATR 倍數）與目標 R：查「止損距離分布吃優勢」用。
    stop_value = _finite_float(r.get("stop"))
    target_value = _finite_float(r.get("target"))
    stop_atr_mult = None
    target_r = None
    if price is not None and stop_value is not None:
        risk = abs(price - stop_value)
        if atr is not None and atr > 0:
            stop_atr_mult = risk / atr
            if not math.isfinite(stop_atr_mult):
                stop_atr_mult = None
        if target_value is not None and risk > 0:
            target_r = abs(target_value - price) / risk
            if not math.isfinite(target_r):
                target_r = None

    # 市場狀態標籤：BTC 趨勢 × ADX 區間 × ATR 百分位區間，只記錄不篩選。
    # atr_pctile 由 worker 以該標的近期 15m ATR 分布計算後放進 r；
    # 沒有就存 NULL、標籤段為 'na'。
    atr_pctile = _finite_float(r.get("atr_pctile"))
    label = regime_label(btc_direction, r.get("adx"), atr_pctile)

    # 影子預期 R：查分狀態校準表，只寫入本表，不發通知、不改判定。
    shadow_r, shadow_conf = shadow_expected_r(r.get("score"), regime)

    # 數據品質：缺值明確標記（值本身仍存 NULL，絕不存 0 假裝有資料）。
    feature_values = {
        "oi_change": _finite_float(r.get("oi")),
        "oi_change_24h": _finite_float(r.get("oi_change_24h")),
        "funding_rate": _finite_float(r.get("funding")),
        "funding_pctile_7d": _finite_float(r.get("funding_pctile_7d")),
        "cvd_proxy": _finite_float(r.get("cvd_proxy")),
        "macd_4h": macd_4h,
        "rvol": _finite_float(r.get("rvol")),
        "change_24h": _finite_float(r.get("change_24h")),
        "spread_bps": _finite_float(spread_bps),
        "btc_direction": _finite_int(btc_direction),
        "atr_pctile": atr_pctile,
    }
    missing = [name for name, value in feature_values.items() if value is None]

    # 數據新鮮度：各特徵的資料延遲秒數（有來源時間才記，缺就缺）。
    # candle_age_s 以訊號 K 線 close 時間 t 與寫入當下計算；
    # oi_age_s / funding_age_s 由 worker 的 derivatives() 提供。
    ages = {}
    candle_age_s = (time.time() * 1000 - t) / 1000.0
    if math.isfinite(candle_age_s) and candle_age_s >= 0:
        ages["candle_age_s"] = round(candle_age_s, 1)
    for key in ("oi_age_s", "funding_age_s", "oi_1h_baseline_age_s"):
        age = _finite_float(r.get(key))
        if age is not None and age >= 0:
            ages[key] = round(age, 1)
    # OI 抓取失敗改用 oi53 最新一筆時，worker 會標記 oi_stale=1，
    # 與 oi_age_s（該筆實際年齡）一起記錄，不假裝是即時資料。
    if r.get("oi_stale"):
        ages["oi_stale"] = 1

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
        "missing_features": json.dumps(missing, ensure_ascii=False),
        "feature_ages": json.dumps(ages, ensure_ascii=False),
        "regime_label": label,
        "adx_bucket": _adx_bucket(r.get("adx")),
        "atr_pctile": atr_pctile,
        "atr_bucket": _atr_bucket(atr_pctile),
        "stop_atr_mult": stop_atr_mult,
        "target_r": target_r,
        "shadow_expected_r": shadow_r,
        "shadow_confidence": shadow_conf,
        # 影子特徵（2026-12-31）：worker/actionable 以
        # shadow_features.py 算好放進 r；缺值存 NULL 不猜，
        # liq_proxy_source 缺值存 'unavailable' 明示無數據。
        "rsi_divergence": (r.get("rsi_divergence")
                           if r.get("rsi_divergence") in
                           ("bearish", "bullish", "none") else None),
        "rsi_div_strength": _finite_float(r.get("rsi_div_strength")),
        "rsi_div_extreme_pct": _finite_float(
            r.get("rsi_div_extreme_pct")),
        "liq_proxy_source": (r.get("liq_proxy_source")
                             or "unavailable"),
        "liq_proxy_above_pct": _finite_float(
            r.get("liq_proxy_above_pct")),
        "liq_proxy_below_pct": _finite_float(
            r.get("liq_proxy_below_pct")),
        "liq_proxy_above_share": _finite_float(
            r.get("liq_proxy_above_share")),
        "liq_proxy_below_share": _finite_float(
            r.get("liq_proxy_below_share")),
        # 日線結構（2026-12-31）：daily_structure.py 算好放進 r；
        # 缺值/非法枚舉存 NULL 不猜。
        "daily_macd_state": (r.get("daily_macd_state")
                             if r.get("daily_macd_state") in
                             ("above_zero", "below_zero",
                              "crossing_up", "crossing_down")
                             else None),
        "daily_macd_hist_pct": _finite_float(
            r.get("daily_macd_hist_pct")),
        "daily_resistance_pct": _finite_float(
            r.get("daily_resistance_pct")),
        "daily_support_pct": _finite_float(
            r.get("daily_support_pct")),
        "daily_trend": (r.get("daily_trend")
                        if r.get("daily_trend") in
                        ("above", "below") else None),
        # ADX＋布林寬度（2026-12-31）：trend_volatility.py
        # 算好放進 r；缺值存 NULL 不猜。
        "adx_15m": _finite_float(r.get("adx_15m")),
        "adx_1h": _finite_float(r.get("adx_1h")),
        "bbw_pct_15m": _finite_float(r.get("bbw_pct_15m")),
        "bbw_percentile_15m": _finite_float(
            r.get("bbw_percentile_15m")),
        # 底部箱體分形（2027-01-02）：bottom_box.py 算好放進 r；
        # 缺值/非法枚舉存 NULL，source 缺值存 'unavailable'。
        "bottom_box_source": (r.get("bottom_box_source")
                              or "unavailable"),
        "box_state": (r.get("box_state")
                      if r.get("box_state") in
                      ("in_box", "breakout", "below_box", "no_box")
                      else None),
        "box_top_pct": _finite_float(r.get("box_top_pct")),
        "box_bottom_pct": _finite_float(r.get("box_bottom_pct")),
        "box_width_pct": _finite_float(r.get("box_width_pct")),
        "box_position_pct": _finite_float(
            r.get("box_position_pct")),
        "box_days": (int(r["box_days"])
                     if isinstance(r.get("box_days"), (int, float))
                     and r["box_days"] == r["box_days"]
                     else None),
        "desc_trendline_pct": _finite_float(
            r.get("desc_trendline_pct")),
        "breakout_trigger_pct": _finite_float(
            r.get("breakout_trigger_pct")),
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


def health_check(conn, now_ms=None):
    """signal_features 累積健康檢查（重啟後驗證累積有恢復用）。

    回傳 dict：
        total            總筆數
        last_created_utc 最後寫入時間（created_utc 最大值，ISO 字串或 None）
        last_signal_t    最後一筆訊號 K 線時間 t（毫秒或 None）
        rows_last_hour   過去 1 小時寫入筆數（依 created_utc）
        rows_last_24h    過去 24 小時寫入筆數
        missing_oi       OI 缺資料筆數（oi_change IS NULL）
        missing_funding  資金費率缺資料筆數
        oi_complete_pct_last_hour    過去 1 小時新列中 oi_change
            非 NULL 的百分比（0~100；該小時無新列時 None）。
            2026-12-18 新增，讓 OI 管線修復的驗收標準
            （新列完整率 ≥95%）能直接由每小時 health log 量測，
            不必再用累計 missing_oi 差分推算。
        oi24h_complete_pct_last_hour 同上，oi_change_24h 版本。

    表不存在或查詢失敗時回傳全 0／None，不拋錯，健康檢查不能拖垮 worker。
    """
    result = {
        "total": 0,
        "last_created_utc": None,
        "last_signal_t": None,
        "rows_last_hour": 0,
        "rows_last_24h": 0,
        "missing_oi": 0,
        "missing_funding": 0,
        "oi_complete_pct_last_hour": None,
        "oi24h_complete_pct_last_hour": None,
    }
    try:
        row = conn.execute(
            "SELECT COUNT(*), MAX(created_utc), MAX(t) FROM signal_features"
        ).fetchone()
        result["total"] = int(row[0] or 0)
        result["last_created_utc"] = row[1]
        result["last_signal_t"] = row[2]
        if now_ms is None:
            now_ms = int(time.time() * 1000)
        hour_ago = time.strftime(
            "%Y-%m-%dT%H:%M:%S+00:00", time.gmtime((now_ms - 3600_000) / 1000))
        day_ago = time.strftime(
            "%Y-%m-%dT%H:%M:%S+00:00", time.gmtime((now_ms - 86_400_000) / 1000))
        result["rows_last_hour"] = int(conn.execute(
            "SELECT COUNT(*) FROM signal_features WHERE created_utc >= ?",
            (hour_ago,)).fetchone()[0] or 0)
        if result["rows_last_hour"]:
            oi_ok, oi24_ok = conn.execute(
                "SELECT SUM(oi_change IS NOT NULL), "
                "SUM(oi_change_24h IS NOT NULL) FROM signal_features "
                "WHERE created_utc >= ?", (hour_ago,)).fetchone()
            result["oi_complete_pct_last_hour"] = round(
                100.0 * int(oi_ok or 0) / result["rows_last_hour"], 1)
            result["oi24h_complete_pct_last_hour"] = round(
                100.0 * int(oi24_ok or 0) / result["rows_last_hour"], 1)
        result["rows_last_24h"] = int(conn.execute(
            "SELECT COUNT(*) FROM signal_features WHERE created_utc >= ?",
            (day_ago,)).fetchone()[0] or 0)
        result["missing_oi"] = int(conn.execute(
            "SELECT COUNT(*) FROM signal_features WHERE oi_change IS NULL"
        ).fetchone()[0] or 0)
        result["missing_funding"] = int(conn.execute(
            "SELECT COUNT(*) FROM signal_features WHERE funding_rate IS NULL"
        ).fetchone()[0] or 0)
    except sqlite3.OperationalError:
        return result
    return result
