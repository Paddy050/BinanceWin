"""BinanceWin 趨勢強度＋波動擠壓影子記錄（2026-12-31 使用者批准）。

只記錄、不進評分、不改門檻、不發通知。累積樣本後再依預先登記
規則評估預測力；未評估前不得當進場依據。

四欄（signal_features 與 actionable_plans 共用）：
- adx_15m / adx_1h：已收盤 15m / 1h ADX(14)，0~100。
  公式與 strategy53.adx 完全一致（+DM/-DM/TR 以
  ewm(alpha=1/14, adjust=False, min_periods=14) 平滑，
  DX 再同法平滑），確保與既有 signal_features.adx
  （1h ADX，已用於 strict 檢查）同口徑可比；adx_1h 在
  signal_features 與既有 adx 同值，價值在 actionable_plans
  補齊與兩表統一欄位。至少 50 根才算，否則 NULL。
- bbw_pct_15m：布林帶寬 (上軌-下軌)/中軌×100，Bollinger(20,2)，
  中軌 20 根 SMA、標準差用母體標準差（ddof=0，TA-Lib 口徑），
  已收盤 15m。至少 20 根，否則 NULL。
- bbw_percentile_15m：當前帶寬在過去帶寬值中的百分位 0~100
  （過去值 ≤ 當前值的比例×100，擠壓時接近 0）。
  回望窗：過去最多 200 個帶寬值（約 50 小時），至少 100 個
  才算，否則 NULL。
  窗口取捨：原建議 480 根（5 天），但訊號路徑 15m 固定抓
  220 根、OKX 單次請求上限 300 根，480 需分頁多抓且會改變
  evaluate 輸入長度（RSI/EMA 遞推值微變、可能翻轉邊界訊號），
  故兩條路徑統一以最近 220 根 15m 計算、百分位回望 200 個
  帶寬值，定義一致可比；限制是擠壓基準只有約 2 天，
  長期低波動環境下百分位會偏高，評估時須記得。
"""
import math

__all__ = ["trend_volatility_from_bars", "adx_from_bars",
           "bbw_series", "TREND_VOLATILITY_COLUMNS"]

ADX_PERIOD = 14
ADX_MIN_BARS = 50
BB_PERIOD = 20
BB_MULT = 2.0
BBW_PERCENTILE_WINDOW = 200
BBW_PERCENTILE_MIN = 100
BARS_15M_WINDOW = 220

TREND_VOLATILITY_COLUMNS = (
    ("adx_15m", "REAL"),
    ("adx_1h", "REAL"),
    ("bbw_pct_15m", "REAL"),
    ("bbw_percentile_15m", "REAL"),
)

_EMPTY = {name: None for name, _ in TREND_VOLATILITY_COLUMNS}


def _clean_bars(bars):
    """dict 列表 → [(high, low, close)]，任一非有限/不合法回 None。"""
    try:
        out = []
        for b in bars or []:
            h = float(b["high"]); lo = float(b["low"])
            c = float(b["close"])
            if not all(math.isfinite(x) for x in (h, lo, c)):
                return None
            if c <= 0 or h < lo:
                return None
            out.append((h, lo, c))
        return out
    except (KeyError, TypeError, ValueError):
        return None


def _ewm_mean(xs, alpha, min_periods):
    """pandas ewm(alpha, adjust=False, min_periods).mean() 等價遞推。

    xs 元素可為 None（NaN）：pandas 對 NaN 跳過更新、輸出 NaN，
    min_periods 計非 NaN 觀測數。回傳同長列表（None 表 NaN）。
    """
    out = []
    y = None
    count = 0
    for x in xs:
        if x is None:
            out.append(None)
            continue
        count += 1
        y = x if y is None else (1.0 - alpha) * y + alpha * x
        out.append(y if count >= min_periods else None)
    return out


def adx_from_bars(bars, period=ADX_PERIOD):
    """ADX(period)，公式同 strategy53.adx；不足/不合法回 None。"""
    rows = _clean_bars(bars)
    if rows is None or len(rows) < ADX_MIN_BARS:
        return None
    plus_dm, minus_dm, tr = [], [], []
    for i, (h, lo, c) in enumerate(rows):
        if i == 0:
            # pandas diff 首根 NaN，where 條件不成立 → DM 0；
            # TR max(high-low, NaN, NaN) = high-low。
            plus_dm.append(0.0); minus_dm.append(0.0)
            tr.append(h - lo)
            continue
        ph, plo, pc = rows[i - 1]
        up = h - ph
        down = plo - lo
        plus_dm.append(up if (up > down and up > 0) else 0.0)
        minus_dm.append(down if (down > up and down > 0) else 0.0)
        tr.append(max(h - lo, abs(h - pc), abs(lo - pc)))
    alpha = 1.0 / period
    s_plus = _ewm_mean(plus_dm, alpha, period)
    s_minus = _ewm_mean(minus_dm, alpha, period)
    s_tr = _ewm_mean(tr, alpha, period)
    dx = []
    for sp, sm, st in zip(s_plus, s_minus, s_tr):
        if sp is None or sm is None or st is None or st == 0:
            dx.append(None)
            continue
        p = 100.0 * sp / st
        m = 100.0 * sm / st
        dx.append(None if p + m == 0
                  else 100.0 * abs(p - m) / (p + m))
    adx = _ewm_mean(dx, alpha, period)[-1]
    if adx is None or not math.isfinite(adx):
        return None
    return min(100.0, max(0.0, adx))


def bbw_series(closes, period=BB_PERIOD, mult=BB_MULT):
    """每根的布林帶寬 %（前 period-1 根為 None）。"""
    out = []
    for i in range(len(closes)):
        if i + 1 < period:
            out.append(None)
            continue
        window = closes[i + 1 - period:i + 1]
        mean = sum(window) / period
        if mean <= 0:
            out.append(None)
            continue
        var = sum((x - mean) ** 2 for x in window) / period
        out.append(2.0 * mult * math.sqrt(var) / mean * 100.0)
    return out


def trend_volatility_from_bars(bars_15m, bars_1h=None):
    """已收盤 15m（＋可選 1h）K 線 → 四欄 dict，缺值 None 不猜。

    15m 只取最近 BARS_15M_WINDOW 根，訊號與計畫兩路徑同定義。
    任一計算失敗只讓該欄 None，不拋錯拖垮呼叫端。
    """
    result = dict(_EMPTY)
    try:
        rows = _clean_bars(bars_15m)
        if rows:
            rows = rows[-BARS_15M_WINDOW:]
            trimmed = [{"high": h, "low": lo, "close": c}
                       for h, lo, c in rows]
            result["adx_15m"] = adx_from_bars(trimmed)
            bbw = bbw_series([c for _, _, c in rows])
            current = bbw[-1] if bbw else None
            if current is not None and math.isfinite(current):
                result["bbw_pct_15m"] = current
                prior = [x for x in bbw[:-1] if x is not None]
                prior = prior[-BBW_PERCENTILE_WINDOW:]
                if len(prior) >= BBW_PERCENTILE_MIN:
                    result["bbw_percentile_15m"] = (
                        100.0 * sum(1 for x in prior if x <= current)
                        / len(prior))
    except Exception:
        pass
    try:
        if bars_1h:
            result["adx_1h"] = adx_from_bars(bars_1h)
    except Exception:
        pass
    return result
