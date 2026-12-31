"""BinanceWin 日線結構層影子記錄（2026-12-31 使用者批准）。

背景：使用者看了 Telegram 頻道 J's Family 的 STRK 日線分析
（日線 MACD 水下翻上、阻力區、條件式加倉），要求雷達學這種
日線結構判讀。現行雷達全是 15 分鐘層，缺日線層。

只記錄、不進評分、不改門檻、不改計畫數字、不發通知。累積
樣本後再依預先登記規則評估「日線結構＋15 分鐘計畫」是否
優於單 15 分鐘；未評估前不得當進場依據。

定義（全部只用已收盤日線，呼叫端負責過濾未收盤根；本模組
另以 close_ms <= as_of_ms 二次過濾，防未來函數）：
- daily_macd_state：日線 MACD(12,26,9) histogram 狀態。
  EMA 以首根收盤播種、adjust=False 遞推（與 worker.macd_hist
  同公式）。最近一根已收盤 hist 與前一根比較：
  crossing_up（前 <=0、現 >0，水下翻上）、
  crossing_down（前 >=0、現 <0）、
  above_zero（現 >=0 且非剛翻上，含恰在零軸）、
  below_zero（現 <0 且非剛翻下）。
- daily_macd_hist_pct：hist / 最近收盤價 * 100（正規化，
  跨幣可比；正值水上、負值水下）。
- daily_resistance_pct：最近上方阻力距現價百分比（正值）。
  方法：過去 90 根日線內的波段高點（fractal：該根 high
  嚴格大於左右各 2 根 high），取高於現價者中最低的一個
  （最近的顯著高點，不做聚類平均，避免把兩個不同價位
  揉成不存在的價）。現價上方無波段高點（已突破全部前高）
  時為 None——這本身是資訊（上方空間開放），不是缺數據。
- daily_support_pct：最近下方支撐距現價百分比（負值）。
  波段低點（low 嚴格小於左右各 2 根）中低於現價者取
  最高的一個；無則 None。
- daily_trend：最近收盤 vs 日線 EMA50，'above' / 'below'
  （恰等於視為 above）。

現價（current_price）由呼叫端傳訊號價／計畫進場價，阻力／
支撐距離以它為基準；未傳時用最近日線收盤。

資料不足（已收盤日線 < 60 根）或非有限數：五欄全 None，
不猜。抓取端建議抓 150 根，讓 EMA26/訊號線與 EMA50 收斂、
且 90 根波段窗完整；60 根是最低門檻（MACD 暖機約 35 根）。
"""
import math

__all__ = ["daily_structure_from_bars", "DAILY_STRUCTURE_COLUMNS",
           "DAILY_MIN_BARS", "DAILY_SWING_WINDOW"]

DAILY_MIN_BARS = 60
DAILY_SWING_WINDOW = 90
_SWING_SIDE = 2  # fractal 左右各 2 根

# signal_features 與 actionable_plans 共用的欄位定義。
DAILY_STRUCTURE_COLUMNS = (
    ("daily_macd_state", "TEXT"),
    ("daily_macd_hist_pct", "REAL"),
    ("daily_resistance_pct", "REAL"),
    ("daily_support_pct", "REAL"),
    ("daily_trend", "TEXT"),
)

_EMPTY = {name: None for name, _ in DAILY_STRUCTURE_COLUMNS}


def _ema_series(values, span):
    """EMA 遞推（首值播種、adjust=False，與 pandas ewm 同式）。"""
    k = 2.0 / (span + 1)
    out = []
    ema = None
    for v in values:
        ema = v if ema is None else ema + k * (v - ema)
        out.append(ema)
    return out


def _macd_hist_series(closes):
    fast = _ema_series(closes, 12)
    slow = _ema_series(closes, 26)
    macd = [f - s for f, s in zip(fast, slow)]
    signal = _ema_series(macd, 9)
    return [m - s for m, s in zip(macd, signal)]


def _swing_levels(highs, lows, window=DAILY_SWING_WINDOW):
    """過去 window 根內的波段高／低點價位列表（fractal 5 根）。"""
    highs = highs[-window:]
    lows = lows[-window:]
    swing_highs, swing_lows = [], []
    for i in range(_SWING_SIDE, len(highs) - _SWING_SIDE):
        h, lo = highs[i], lows[i]
        if all(h > highs[j] for j in range(i - _SWING_SIDE,
                                           i + _SWING_SIDE + 1)
               if j != i):
            swing_highs.append(h)
        if all(lo < lows[j] for j in range(i - _SWING_SIDE,
                                           i + _SWING_SIDE + 1)
               if j != i):
            swing_lows.append(lo)
    return swing_highs, swing_lows


def daily_structure_from_bars(bars, current_price=None, as_of_ms=None):
    """由已收盤日線 dict 列表算日線結構五欄。

    bars: [{'close_ms','open','high','low','close'}, ...]，
    順序不限（依 close_ms 排序）。as_of_ms 給定時只用
    close_ms <= as_of_ms 的根（訊號／確認切面，防未來函數）。
    任一失敗只回傳全 None，不拋錯——影子記錄絕不能拖垮
    掃描／計畫流程。
    """
    try:
        rows = sorted(bars or [], key=lambda b: b.get("close_ms", 0))
        if as_of_ms is not None:
            rows = [b for b in rows
                    if int(b.get("close_ms", 0)) <= int(as_of_ms)]
        if len(rows) < DAILY_MIN_BARS:
            return dict(_EMPTY)
        highs = [float(b["high"]) for b in rows]
        lows = [float(b["low"]) for b in rows]
        closes = [float(b["close"]) for b in rows]
        if any(not math.isfinite(v) or v <= 0
               for v in highs + lows + closes):
            return dict(_EMPTY)
        if any(h < lo for h, lo in zip(highs, lows)):
            return dict(_EMPTY)
        price = closes[-1]
        if current_price is not None:
            cp = float(current_price)
            if math.isfinite(cp) and cp > 0:
                price = cp

        hist = _macd_hist_series(closes)
        now_hist, prev_hist = hist[-1], hist[-2]
        if prev_hist <= 0 < now_hist:
            state = "crossing_up"
        elif prev_hist >= 0 > now_hist:
            state = "crossing_down"
        elif now_hist >= 0:
            state = "above_zero"
        else:
            state = "below_zero"

        swing_highs, swing_lows = _swing_levels(highs, lows)
        above = [h for h in swing_highs if h > price]
        below = [lo for lo in swing_lows if lo < price]
        resistance_pct = (100.0 * (min(above) / price - 1.0)
                          if above else None)
        support_pct = (100.0 * (max(below) / price - 1.0)
                       if below else None)

        ema50 = _ema_series(closes, 50)[-1]
        return {
            "daily_macd_state": state,
            "daily_macd_hist_pct": 100.0 * now_hist / closes[-1],
            "daily_resistance_pct": resistance_pct,
            "daily_support_pct": support_pct,
            "daily_trend": "above" if closes[-1] >= ema50 else "below",
        }
    except Exception:
        return dict(_EMPTY)
