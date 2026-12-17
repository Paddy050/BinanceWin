"""BinanceWin v2 主設定：強訊號再篩選（2026-12-16 使用者授權套用）。

定位：v2 是在既有強訊號判定（15 分鐘嚴格評分，門檻不放寬）之上
再加一道篩選。全部過關才是強訊號（發即時 Telegram）；未過關降級
為觀察訊號（照常記錄、進每小時 digest，不發即時強訊號）。因此 v2
只會讓強訊號變少、不會變多。爆發通道維持影子模式，不受本模組影響。

門檻（evaluate_v2_gate）：
0. 市場狀態門檻（2026-12-17 新增）：BTC 處於多頭（牛市）狀態時，
   強訊號一律降級為觀察。證據：離線驗證 10,632 筆已結算訊號
   的時間外測試集，牛市狀態平均 -0.256R、熊市 +0.264R，且校準
   表牛市分箱期望 R 全為負——這套評分在牛市追突破是負期望值。
   此門檻只收緊、不放寬；可用 V2_BULL_REGIME_DEMOTE=0 關閉。
1. 數據門檻：關鍵特徵（OI／資金費／CVD 相關欄位）缺失、
   candle_age_s > 120 秒、或價差超過既有門檻 → 不發強訊號。
   120 秒為 2026-12-16 定案值（原規劃 60 秒）：掃描在 K 線邊界
   +35 秒啟動且需逐標的取數，60 秒易誤殺正常管線延遲；120 秒
   仍遠小於 15 分鐘 K 線週期，不影響訊號時效性。
2. 預期 R 門檻：shadow_expected_r >= 0.0 且信心 ok（校準分箱
   樣本 >= 200）才可為強訊號。0.0 為 2026-12-16 定案值（原規劃
   +0.10）：現行校準表沒有任何信心 ok 的分箱能達到 +0.10，
   用 +0.10 會讓強訊號直接歸零、v2 變成全停發而非篩選。離線
   估算變體 B（>= 0.0 且信心 ok，再疊加其餘 v2 門檻）：105 筆
   強訊號存活 30 筆、平均 R +0.019——這是全樣本估算，不是
   樣本外證據。校準表沿用第一階段的查表與收縮法
   （signal_log._SHADOW_CALIBRATION），來源為離線驗證 10,632 筆
   已結算訊號的全樣本查表，**非樣本外證據**；離線驗證已證明
   單一切分數字不穩定（score 前 20% 在較早 fold 為 -0.311R）。
3. 衍生品確認：OI 24h 變化、資金費分位、CVD 代理三項與訊號
   方向一致者至少 2 項（定義見 derivative_confirmations）。
4. 風險幾何：room_r >= 2.0 才可為強訊號；room_r 為 None 代表
   回望窗內找不到前方支撐／壓力（價格已突破所有舊高低點，空間
   開放），視為通過——與既有 strict 的『盈虧空間』檢查語意一致。
   離線數據中 105 筆強訊號有 102 筆 room_r 為 None，若把 None
   當不通過會誤殺幾乎所有創新高／新低的突破訊號。止損維持既有
   結構止損邏輯（ATR_SL），本模組不改止損算法。
5. 冷卻與自動降級：同一標的強訊號發出後 4 小時內不再發強訊號
   （worker 沿用既有 state 冷卻機制，冷卻分鐘數改用本模組常數）；
   滾動最近 50 筆已結算強訊號平均 R < 0 時自動降級（見
   auto_demote_state），worker 每小時檢查一次並寫 log。

設定常數集中在本檔上方，全部可用環境變數覆寫，方便日後調整。
本模組只有標準函式庫與 signal_log 的查表函式，不做網路、不下單。
"""

import math
import os
import sqlite3

from signal_log import regime_label, shadow_expected_r

__all__ = [
    "V2_ENABLED",
    "V2_BULL_REGIME_DEMOTE",
    "V2_MIN_EXPECTED_R",
    "V2_REQUIRE_CONFIDENCE_OK",
    "V2_MAX_CANDLE_AGE_S",
    "V2_MAX_SPREAD_BPS",
    "V2_MIN_CONFIRMATIONS",
    "V2_FUNDING_LONG_MAX_PCTILE",
    "V2_FUNDING_SHORT_MIN_PCTILE",
    "V2_MIN_ROOM_R",
    "V2_STRONG_COOLDOWN_MIN",
    "V2_AUTO_DEMOTE_ENABLED",
    "V2_AUTO_DEMOTE_WINDOW",
    "V2_AUTO_DEMOTE_MIN_N",
    "derivative_confirmations",
    "evaluate_v2_gate",
    "apply_v2_gate",
    "demotion_reason_counts",
    "format_demotion_breakdown",
    "rolling_strong_r",
    "auto_demote_state",
]


def _env_float(name, default):
    try:
        value = float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return float(default)
    return value if math.isfinite(value) else float(default)


def _env_int(name, default):
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return int(default)


def _env_bool(name, default):
    raw = os.getenv(name)
    if raw is None:
        return bool(default)
    return raw.strip() not in ("0", "false", "False", "")


# ---------------------------------------------------------------------------
# v2 設定常數（集中管理；環境變數可覆寫）
# ---------------------------------------------------------------------------
# 總開關：關閉時 apply_v2_gate 不降級任何訊號（回到第一階段行為）。
V2_ENABLED = _env_bool("V2_ENABLED", True)
# 市場狀態門檻（2026-12-17）：BTC 多頭（牛市）狀態時強訊號降級為
# 觀察。證據：離線驗證時間外測試集牛市 -0.256R／熊市 +0.264R，
# 校準表牛市分箱期望 R 全為負。設 V2_BULL_REGIME_DEMOTE=0 可關閉
# （關閉後回到只看其餘門檻的行為；其餘門檻不變、不放寬）。
V2_BULL_REGIME_DEMOTE = _env_bool("V2_BULL_REGIME_DEMOTE", True)
# 預期 R 門檻：校準表收縮估計 >= 此值才可為強訊號。
# 定案 0.0（原規劃 +0.10）：校準表無任何信心 ok 分箱可達 +0.10，
# 會讓強訊號歸零；離線估算變體 B（>= 0.0 且信心 ok）105 筆強訊號
# 存活 30 筆、平均 R +0.019（全樣本估算，非樣本外證據）。
V2_MIN_EXPECTED_R = _env_float("V2_MIN_EXPECTED_R", 0.0)
# 是否要求校準分箱信心 ok（樣本 >= 200）；關閉時低信心分箱也可通過。
V2_REQUIRE_CONFIDENCE_OK = _env_bool("V2_REQUIRE_CONFIDENCE_OK", True)
# K 線資料新鮮度上限（秒）：candle_age_s 超過就降級。
# 定案 120 秒（原規劃 60 秒）：掃描在邊界 +35 秒啟動且逐標的取數，
# 60 秒易誤殺正常管線延遲；120 秒仍遠小於 15 分鐘 K 線週期。
V2_MAX_CANDLE_AGE_S = _env_float("V2_MAX_CANDLE_AGE_S", 120)
# 價差上限（bps）：沿用 worker 既有 MAX_SPREAD_PCT（0.15% = 15 bps）。
V2_MAX_SPREAD_BPS = _env_float(
    "V2_MAX_SPREAD_BPS", _env_float("MAX_SPREAD_PCT", 0.15) * 100)
# 衍生品確認至少要中幾項（共 3 項）。
V2_MIN_CONFIRMATIONS = _env_int("V2_MIN_CONFIRMATIONS", 2)
# 資金費分位（0~1）：做多時分位須低於此值（多頭未過熱）；
# 做空時分位須高於此值（空頭未過熱）。
V2_FUNDING_LONG_MAX_PCTILE = _env_float("V2_FUNDING_LONG_MAX_PCTILE", 0.80)
V2_FUNDING_SHORT_MIN_PCTILE = _env_float("V2_FUNDING_SHORT_MIN_PCTILE", 0.20)
# 風險幾何：前方空間至少幾 R。
V2_MIN_ROOM_R = _env_float("V2_MIN_ROOM_R", 2.0)
# 強訊號冷卻（分鐘）：同一標的＋方向發出強訊號後多久內不再發。
V2_STRONG_COOLDOWN_MIN = _env_int("V2_STRONG_COOLDOWN_MIN", 240)
# 自動降級：滾動視窗筆數、觸發所需最少已結算筆數、總開關。
# 最少筆數是安全設計：樣本太少時平均 R 噪音大，不因幾筆虧損就停發。
V2_AUTO_DEMOTE_ENABLED = _env_bool("V2_AUTO_DEMOTE_ENABLED", True)
V2_AUTO_DEMOTE_WINDOW = _env_int("V2_AUTO_DEMOTE_WINDOW", 50)
V2_AUTO_DEMOTE_MIN_N = _env_int("V2_AUTO_DEMOTE_MIN_N", 20)

# 關鍵特徵：signal_features 的 missing_features 名稱 → assess() row 的鍵。
# 任一缺失（值為 None 或非有限數）就視為關鍵特徵缺失。
_KEY_FEATURE_KEYS = {
    "oi_change": "oi",
    "oi_change_24h": "oi_change_24h",
    "funding_rate": "funding",
    "funding_pctile_7d": "funding_pctile_7d",
    "cvd_proxy": "cvd_proxy",
}

# 終端結算結果（與 signal_log.TERMINAL_OUTCOMES 一致）。
_TERMINAL_OUTCOMES = ("TP", "SL", "TIME", "24H")


def _finite(value):
    """有限浮點數才回傳，否則 None（0.0 是合法值，原樣回傳）。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def derivative_confirmations(direction, oi_change_24h, funding_pctile_7d,
                             cvd_proxy):
    """衍生品三項確認（純函式）。回傳 (確認項數, 明細 dict)。

    定義（缺值或非有限數該項算不確認）：
    - OI：24h OI 變化 > 0 視為確認（新資金進場，與訊號方向的
      價格移動同向累積倉位；做多做空皆同）。<= 0 不確認。
    - 資金費分位（0~1，過去 7 天）：做多須 < 0.80（多頭未過熱、
      未擁擠）；做空須 > 0.20（空頭未過熱、資金費未深負）。
    - CVD 代理（-1~1，K 線量價代理非 taker CVD）：做多須 > 0；
      做空須 < 0。恰好 0 不確認。
    """
    sign = 1 if direction == "偏多" else -1
    oi = _finite(oi_change_24h)
    pctile = _finite(funding_pctile_7d)
    cvd = _finite(cvd_proxy)
    detail = {
        "oi": bool(oi is not None and oi > 0),
        "funding": bool(
            pctile is not None
            and (pctile < V2_FUNDING_LONG_MAX_PCTILE if sign == 1
                 else pctile > V2_FUNDING_SHORT_MIN_PCTILE)),
        "cvd": bool(
            cvd is not None and (cvd > 0 if sign == 1 else cvd < 0)),
    }
    return sum(detail.values()), detail


def evaluate_v2_gate(r, regime, btc_direction, candle_age_s,
                     spread_bps=None, auto_demoted=False):
    """評估一筆既有強訊號是否通過 v2 全部門檻（純函式）。

    參數：
        r: assess() 的單筆訊號 dict（需含 direction、score、room_r、
           oi、oi_change_24h、funding、funding_pctile_7d、cvd_proxy、
           adx、atr_pctile；缺鍵視為缺資料）。
        regime: 市場狀態字串（多頭／空頭／震盪／未知），供校準查表。
        btc_direction: 1／-1／0／None，供 regime_label 組裝。
        candle_age_s: 訊號 K 線距今秒數（與 signal_log 的
           candle_age_s 同定義：寫入當下減 K 線 close 時間）。
        spread_bps: 買賣價差（bps）。目前 scan 流程未逐筆提供，
           傳 None 時不以價差降級（OKX universe 已用既有
           spread_ok 過濾）；有值時超過 V2_MAX_SPREAD_BPS 降級。
        auto_demoted: 自動降級是否啟動中（worker 每小時檢查的結果）。

    回傳 (passed, reasons, info)：
        passed: True 才可維持強訊號。
        reasons: 未通過的原因清單（中文短語，供 digest 與 log 使用）。
        info: 供 Telegram 訊息與記錄用的明細（regime_label、
              expected_r、confidence、confirmations、confirmation_detail、
              room_r、missing_features、candle_age_s、reason_codes、
              bull_regime）。reason_codes 是與 reasons 對應的機器可讀
              原因碼（regime_bull、data_missing:<特徵>、candle_age、
              spread、expected_r、confidence、derivatives、room、
              auto_demote），供 Scan complete 的降級原因統計使用；
              中文 reasons 維持給人看的 digest「未通過」。
    """
    if not isinstance(r, dict):
        r = {}
    reasons = []
    reason_codes = []

    # 0) 市場狀態門檻（2026-12-17）：BTC 多頭（牛市）狀態一律降級。
    # 判定以 btc_direction 為準（1=多頭），regime 字串為輔，兩者
    # 任一指向多頭即視為牛市狀態；未知／震盪／空頭不觸發。此門檻
    # 與其他門檻獨立：其他門檻全過也照樣降級，照常記錄與結算，
    # 只是不發即時強訊號、不進追蹤佇列（與其他 v2 降級同待遇）。
    bull_regime = (btc_direction == 1) or (regime == "多頭")
    if V2_BULL_REGIME_DEMOTE and bull_regime:
        reasons.append("牛市狀態降級")
        reason_codes.append("regime_bull")

    # 1) 數據門檻：關鍵特徵缺失（原因碼逐特徵記錄，方便看出
    # 到底缺哪一項，例如 data_missing:oi_change_24h）。
    missing = [name for name, key in _KEY_FEATURE_KEYS.items()
               if _finite(r.get(key)) is None]
    if missing:
        reasons.append("關鍵特徵缺失")
        reason_codes.extend(f"data_missing:{name}" for name in missing)

    # 1b) 數據門檻：K 線新鮮度。
    age = _finite(candle_age_s)
    if age is None or age > V2_MAX_CANDLE_AGE_S:
        reasons.append("K線資料過舊")
        reason_codes.append("candle_age")

    # 1c) 數據門檻：價差（有資料才判；universe 層已先過濾）。
    spread = _finite(spread_bps)
    if spread is not None and spread > V2_MAX_SPREAD_BPS:
        reasons.append("價差過大")
        reason_codes.append("spread")

    # 2) 預期 R 門檻：查第一階段校準表（全樣本查表，非樣本外證據）。
    expected_r, confidence = shadow_expected_r(r.get("score"), regime)
    if expected_r is None or expected_r < V2_MIN_EXPECTED_R:
        reasons.append("預期R未達門檻")
        reason_codes.append("expected_r")
    elif V2_REQUIRE_CONFIDENCE_OK and confidence != "ok":
        reasons.append("預期R低信心")
        reason_codes.append("confidence")

    # 3) 衍生品確認：三項至少中 V2_MIN_CONFIRMATIONS 項。
    confirmations, confirmation_detail = derivative_confirmations(
        r.get("direction"), r.get("oi_change_24h"),
        r.get("funding_pctile_7d"), r.get("cvd_proxy"))
    if confirmations < V2_MIN_CONFIRMATIONS:
        reasons.append("衍生品確認不足")
        reason_codes.append("derivatives")

    # 4) 風險幾何：前方空間。room_r 為 None 代表回望窗內找不到
    # 前方支撐／壓力（突破所有舊高低點，空間開放），視為通過，
    # 與既有 strict『盈虧空間』檢查語意一致；有值時須 >= 2.0。
    room_r = _finite(r.get("room_r"))
    if room_r is not None and room_r < V2_MIN_ROOM_R:
        reasons.append("盈虧空間不足")
        reason_codes.append("room")

    # 5) 自動降級啟動中：全部強訊號降級為觀察。
    if auto_demoted:
        reasons.append("自動降級中")
        reason_codes.append("auto_demote")

    info = {
        "regime_label": regime_label(btc_direction, r.get("adx"),
                                     r.get("atr_pctile")),
        "expected_r": expected_r,
        "confidence": confidence,
        "confirmations": confirmations,
        "confirmation_detail": confirmation_detail,
        "room_r": room_r,
        "missing_features": missing,
        "candle_age_s": age,
        "reason_codes": reason_codes,
        "bull_regime": bull_regime,
    }
    return (not reasons), reasons, info


def apply_v2_gate(rows, regime, btc_direction, candle_age_s,
                  spread_bps=None, auto_demoted=False):
    """對 rows 中所有強訊號套用 v2 門檻（原地修改 dict）。

    未通過者 grade 改為 '觀察訊號'，並標記 v2_demoted=True、
    v2_reasons=[...]（中文）與 v2_reason_codes=[...]（機器可讀
    原因碼）；通過者標記 v2_passed=True。所有被評估的
    強訊號都附上 v2 明細 dict（供 Telegram 訊息使用）。
    非強訊號列完全不動。V2_ENABLED 關閉時直接回傳 0。

    回傳被降級的筆數。
    """
    if not V2_ENABLED:
        return 0
    demoted = 0
    for r in rows or []:
        if not isinstance(r, dict) or r.get("grade") != "強訊號":
            continue
        passed, reasons, info = evaluate_v2_gate(
            r, regime, btc_direction, candle_age_s,
            spread_bps=spread_bps, auto_demoted=auto_demoted)
        r["v2"] = info
        r["v2_passed"] = passed
        if not passed:
            r["grade"] = "觀察訊號"
            r["v2_demoted"] = True
            r["v2_reasons"] = reasons
            r["v2_reason_codes"] = info["reason_codes"]
            demoted += 1
    return demoted


def demotion_reason_counts(rows):
    """統計 rows 中被 v2 降級訊號的原因碼分布（純函式）。

    每筆降級訊號的每個原因碼各計一次；data_missing:<特徵> 在
    統計時歸併為 data_missing（特徵明細仍保留在該列的
    v2_reason_codes 與 missing_features）。回傳 dict，例如
    {'data_missing': 2, 'regime_bull': 1}；無降級時回傳 {}。
    """
    counts = {}
    for r in rows or []:
        if not isinstance(r, dict) or not r.get("v2_demoted"):
            continue
        for code in r.get("v2_reason_codes") or []:
            base = str(code).split(":", 1)[0]
            counts[base] = counts.get(base, 0) + 1
    return counts


def format_demotion_breakdown(counts):
    """把原因碼分布格式化成緊湊字串，例如 'data_missing:2,regime_bull:1'。

    依次數由多到少、同次數依碼名字母序排列，確保 log 可解析
    且順序穩定；空分布回傳空字串。
    """
    if not counts:
        return ""
    items = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return ",".join(f"{code}:{n}" for code, n in items)


def rolling_strong_r(conn, window=None):
    """最近 window 筆已結算強訊號的 R 清單（新到舊）。

    來源：signal_features 中 grade='強訊號'、已終端結算且
    r_multiple 非 NULL 的列，依 exit_ms（再依 t）由新到舊。
    表不存在或查詢失敗回傳空清單，不拋錯。
    """
    if window is None:
        window = V2_AUTO_DEMOTE_WINDOW
    try:
        placeholders = ",".join("?" * len(_TERMINAL_OUTCOMES))
        rows = conn.execute(
            "SELECT r_multiple FROM signal_features "
            "WHERE grade='強訊號' AND r_multiple IS NOT NULL "
            f"AND outcome IN ({placeholders}) "
            "ORDER BY exit_ms DESC, t DESC LIMIT ?",
            (*_TERMINAL_OUTCOMES, int(window)),
        ).fetchall()
    except (sqlite3.OperationalError, TypeError, ValueError):
        return []
    values = []
    for row in rows:
        value = _finite(row[0])
        if value is not None:
            values.append(value)
    return values


def auto_demote_state(conn):
    """自動降級狀態：滾動強訊號平均 R < 0 時啟動降級。

    回傳 (demoted, info)：
        demoted: True 表示目前應把強訊號全部降級為觀察。
        info: {'n': 視窗內筆數, 'avg_r': 平均 R 或 None,
               'window': 視窗大小, 'min_n': 觸發所需最少筆數}
    樣本 < V2_AUTO_DEMOTE_MIN_N 時不觸發（平均噪音太大）；
    平均回到 >= 0 時自動解除。V2_AUTO_DEMOTE_ENABLED 關閉
    （環境變數 V2_AUTO_DEMOTE_ENABLED=0）時永遠不觸發，
    即人工關閉自動降級的開關。
    """
    info = {"n": 0, "avg_r": None,
            "window": V2_AUTO_DEMOTE_WINDOW, "min_n": V2_AUTO_DEMOTE_MIN_N}
    if not V2_AUTO_DEMOTE_ENABLED:
        return False, info
    values = rolling_strong_r(conn)
    info["n"] = len(values)
    if not values:
        return False, info
    avg_r = sum(values) / len(values)
    info["avg_r"] = avg_r
    if len(values) < V2_AUTO_DEMOTE_MIN_N:
        return False, info
    return avg_r < 0, info
