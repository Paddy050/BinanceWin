"""BinanceWin 影子特徵（2026-12-31 使用者批准新增記錄）。

只記錄、不進評分、不改門檻、不發通知。累積樣本後再依預先登記
規則評估預測力；未評估前不得當進場依據。

兩項特徵：
1. RSI 背離（rsi_divergence）：已收盤 15m K 線、RSI(14) Wilder
   平滑（與 worker.rsi 同公式）。定義（回望 48 根＝12 小時，
   不含最新根）：
   - bearish：最新收盤 > 前 48 根最高收盤，且最新 RSI <
     前 48 根最高 RSI。強度 = 前 48 根最高 RSI − 最新 RSI
     （RSI 點數，>0）。
   - bullish：最新收盤 < 前 48 根最低收盤，且最新 RSI >
     前 48 根最低 RSI。強度 = 最新 RSI − 前 48 根最低 RSI。
   - none：以上皆非，強度 0。
   rsi_div_extreme_pct = 最新收盤超出前 48 根極值的百分比
   （bearish 為正、bullish 為負、none 為 0）。
   資料不足（< 48+15 根）或非有限數：全部回傳 None，不猜。

2. 清算熱力圖代理（liq_proxy_*）：雷達沒有 Coinglass 等付費
   清算熱力圖 API（2026-12-31 查證：Coinglass API 無免費層，
   熱力圖端點需 Professional 方案；Binance 公開
   allForceOrders 已停維護）。因此**不記錄捏造的清算密集區**，
   改記錄誠實標明的成交量節點代理：
   - 最近 96 根已收盤 15m（24 小時），以典型價 (H+L+C)/3
     為位置、quote_volume 為權重，分 24 個等寬價格 bin。
   - liq_proxy_above_pct / below_pct：現價上方／下方成交量
     最大 bin 中心距現價的百分比（上方正、下方負）；
     *_share 為該 bin 佔 24h 總成交額比例。
   - liq_proxy_source 固定標 'volume_node_proxy_24h'；
     資料不足時 'unavailable' 且數值 None。
   這是「過去 24h 成交最密集的價格帶」代理，**不是**真實
   清算價分布：不知道槓桿倍數、保證金模式與持倉存續，
   不得解讀為清算磁吸位已證實。日後若接付費源，source
   欄位可區分新舊樣本，不混算。
"""
import math

__all__ = ["shadow_features_from_bars", "rsi_divergence", "liq_proxy",
           "SHADOW_FEATURE_COLUMNS"]

RSI_PERIOD = 14
RSI_DIVERGENCE_LOOKBACK = 48
LIQ_PROXY_BARS = 96
LIQ_PROXY_BINS = 24

# signal_features 與 actionable_plans 共用的欄位定義。
SHADOW_FEATURE_COLUMNS = (
    ("rsi_divergence", "TEXT"),
    ("rsi_div_strength", "REAL"),
    ("rsi_div_extreme_pct", "REAL"),
    ("liq_proxy_source", "TEXT"),
    ("liq_proxy_above_pct", "REAL"),
    ("liq_proxy_below_pct", "REAL"),
    ("liq_proxy_above_share", "REAL"),
    ("liq_proxy_below_share", "REAL"),
)

_EMPTY = {name: None for name, _ in SHADOW_FEATURE_COLUMNS}


def _finite_list(values):
    try:
        out = [float(v) for v in values]
    except (TypeError, ValueError):
        return None
    if not out or any(not math.isfinite(v) for v in out):
        return None
    return out


def _rsi_series(closes, period=RSI_PERIOD):
    """RSI(14) Wilder 平滑序列，與 worker.rsi 同公式。

    前 period 根為 None（暖機）；全漲回 100、漲跌皆 0 回 50。
    """
    out = [None] * len(closes)
    if len(closes) <= period:
        return out
    alpha = 1.0 / period
    up = down = None
    for i in range(1, len(closes)):
        delta = closes[i] - closes[i - 1]
        gain = max(delta, 0.0)
        loss = max(-delta, 0.0)
        if up is None:
            up, down = gain, loss
        else:
            up = up + alpha * (gain - up)
            down = down + alpha * (loss - down)
        if i < period:
            continue
        if down == 0:
            out[i] = 100.0 if up > 0 else 50.0
        else:
            out[i] = 100.0 - 100.0 / (1.0 + up / down)
    return out


def rsi_divergence(closes, lookback=RSI_DIVERGENCE_LOOKBACK):
    """RSI 背離判定。回傳 dict；資料不足時三欄皆 None。"""
    result = {"rsi_divergence": None, "rsi_div_strength": None,
              "rsi_div_extreme_pct": None}
    closes = _finite_list(closes)
    if closes is None or len(closes) < lookback + RSI_PERIOD + 1:
        return result
    if any(c <= 0 for c in closes):
        return result
    rsi = _rsi_series(closes)
    prior_closes = closes[-lookback - 1:-1]
    prior_rsi = [v for v in rsi[-lookback - 1:-1] if v is not None]
    now_close, now_rsi = closes[-1], rsi[-1]
    if now_rsi is None or len(prior_rsi) < lookback:
        return result
    prior_high, prior_low = max(prior_closes), min(prior_closes)
    if now_close > prior_high and now_rsi < max(prior_rsi):
        return {"rsi_divergence": "bearish",
                "rsi_div_strength": max(prior_rsi) - now_rsi,
                "rsi_div_extreme_pct": 100.0 * (now_close / prior_high - 1.0)}
    if now_close < prior_low and now_rsi > min(prior_rsi):
        return {"rsi_divergence": "bullish",
                "rsi_div_strength": now_rsi - min(prior_rsi),
                "rsi_div_extreme_pct": 100.0 * (now_close / prior_low - 1.0)}
    return {"rsi_divergence": "none", "rsi_div_strength": 0.0,
            "rsi_div_extreme_pct": 0.0}


def liq_proxy(highs, lows, closes, quote_volumes,
              bars=LIQ_PROXY_BARS, bins=LIQ_PROXY_BINS):
    """成交量節點代理（非真實清算數據，見模組說明）。

    回傳 dict；資料不足時 source='unavailable'、數值 None。
    """
    result = {"liq_proxy_source": "unavailable",
              "liq_proxy_above_pct": None, "liq_proxy_below_pct": None,
              "liq_proxy_above_share": None, "liq_proxy_below_share": None}
    highs = _finite_list(highs)
    lows = _finite_list(lows)
    closes = _finite_list(closes)
    volumes = _finite_list(quote_volumes)
    if None in (highs, lows, closes, volumes):
        return result
    n = min(len(highs), len(lows), len(closes), len(volumes))
    if n < bars:
        return result
    highs, lows = highs[-bars:], lows[-bars:]
    closes, volumes = closes[-bars:], volumes[-bars:]
    if any(v < 0 for v in volumes) or sum(volumes) <= 0:
        return result
    if any(h < lo or lo <= 0 for h, lo in zip(highs, lows)):
        return result
    price_lo, price_hi = min(lows), max(highs)
    current = closes[-1]
    if price_hi <= price_lo or current <= 0:
        return result
    width = (price_hi - price_lo) / bins
    bin_volume = [0.0] * bins
    for h, lo, c, v in zip(highs, lows, closes, volumes):
        typical = (h + lo + c) / 3.0
        idx = min(bins - 1, max(0, int((typical - price_lo) / width)))
        bin_volume[idx] += v
    total = sum(bin_volume)
    result["liq_proxy_source"] = "volume_node_proxy_24h"
    for side in ("above", "below"):
        candidates = []
        for idx, vol in enumerate(bin_volume):
            center = price_lo + (idx + 0.5) * width
            if side == "above" and center > current:
                candidates.append((vol, center))
            elif side == "below" and center < current:
                candidates.append((vol, center))
        if not candidates:
            continue
        vol, center = max(candidates)
        result[f"liq_proxy_{side}_pct"] = 100.0 * (center / current - 1.0)
        result[f"liq_proxy_{side}_share"] = vol / total
    return result


def shadow_features_from_bars(bars):
    """由已收盤 K 線 dict 列表（open/high/low/close/quote_volume）
    算全部影子特徵。任一項失敗只讓該項為 None，不拋錯。"""
    out = dict(_EMPTY)
    try:
        bars = sorted(bars or [], key=lambda b: b.get("close_ms", 0))
        closes = [b["close"] for b in bars]
        out.update(rsi_divergence(closes))
        out.update(liq_proxy(
            [b["high"] for b in bars], [b["low"] for b in bars],
            closes, [b.get("quote_volume") for b in bars]))
    except Exception:
        # 影子記錄絕不能拖垮掃描／計畫流程。
        return dict(_EMPTY, liq_proxy_source="unavailable")
    return out
