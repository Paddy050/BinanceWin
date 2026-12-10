"""BinanceWin 爆發型異動通道（explosive lane）—— clean-room 實作。

與 15 分鐘強訊號邏輯完全分開的獨立通道，專門處理 IOTX 這類
「一分鐘內暴漲、RSI 衝到 80、傳統嚴格條件會直接擋掉」的標的。

設計原則
--------
1. 絕不追第一根噴發的高點：Stage 1 只發「異動觀察」，不發進場訊號。
2. 只有回踩後再突破，才有進場（Stage 2）。
3. RSI > 72 在這條通道是預期現象，不是阻擋條件；但回踩段出現
   RSI 看跌背離時，否決進場。
4. 停損用「回踩低點結構」而不是固定 2 ATR——回測證明，爆發前
   ATR 太小（會被雜訊掃掉）、爆發後 ATR 太大（停損寬到 2R 目標
   摸不到）。ATR 停損仍會在回測中同時計算、對照。

本模組只有純函式：輸入已收盤的 K 線 dict 列表，回傳 dict 或 None。
不連網、不發 Telegram、不下單、不 import 專案任何檔案。

K 線 dict 格式：
    {"t": 開盤時間 ms, "o": 開, "h": 高, "l": 低, "c": 收,
     "q": 當根成交額 USDT}
"""

import math
import statistics

# ---------------------------------------------------------------------------
# 預設參數（理由見 explosive_spec.md；全部可在呼叫端覆寫）
# ---------------------------------------------------------------------------
DEFAULTS = {
    "lookback_break_min": 30,    # Stage 1：突破前 N 分鐘高／低點
    "lookback_vol_min": 60,      # Stage 1：成交額中位數的取樣窗
    "min_quote": 30_000.0,       # Stage 1：當根 1m 成交額下限（USDT）
    "rvol": 3.0,                 # Stage 1：成交額 / 前 60 分中位數
    "min_24h_change": 0.20,      # Stage 1：觸發收盤價 vs 24h 前收盤價
    "max_spread_bps": 30.0,      # Stage 1：實盤檢查，K 線回測無此資料
    "pullback_window_min": 360,  # Stage 2：觸發後等回踩的最長等待（6h）
    "retrace": 0.382,            # Stage 2：自波段高點向突破位回吐比例
    "rebreak_bars": 5,           # Stage 2：回踩低點後，看最近 N 根高點
    "min_quote_pullback": 10_000.0,  # Stage 2：再突破當根成交額下限
    "stop_buffer": 0.005,        # Stage 2：停損放在回踩低點再往下 0.5%
    "min_risk_pct": 0.05,        # Stage 2：風險 < 進場價 5% 時跳過（停損在雜訊內）
    "target_r": 2.0,             # Stage 3：目標 2R
    "expiry_min": 1440,          # Stage 3：進場後 24h 未觸及則 TIME 出場
    "cooldown_min": 60,          # 同幣 Stage 1 觸發冷卻
    "max_alerts_per_day": 2,     # 同幣每日 Stage 1 上限
}


def _finite(x):
    return isinstance(x, (int, float)) and math.isfinite(x)


def _valid_bar(b):
    try:
        return all(_finite(b[k]) and b[k] > 0 for k in ("o", "h", "l", "c")) \
            and _finite(b.get("q", 0)) and b["q"] >= 0 \
            and b["h"] >= max(b["o"], b["c"]) and b["l"] <= min(b["o"], b["c"])
    except (KeyError, TypeError):
        return False


# ---------------------------------------------------------------------------
# 技術指標（純函式）
# ---------------------------------------------------------------------------
def atr(candles, period=14):
    """Wilder ATR。回傳最後一根的 ATR；資料不足回傳 None。

    注意：爆發前 ATR 極小、爆發後 ATR 極大，本通道不直接用它定停損，
    只在回測／記錄時當作對照。"""
    if len(candles) < period + 1:
        return None
    trs = []
    for i in range(1, len(candles)):
        prev_c = candles[i - 1]["c"]
        trs.append(max(candles[i]["h"] - candles[i]["l"],
                       abs(candles[i]["h"] - prev_c),
                       abs(candles[i]["l"] - prev_c)))
    if len(trs) < period or any(not _finite(x) for x in trs):
        return None
    value = sum(trs[:period]) / period
    for tr in trs[period:]:
        value = (value * (period - 1) + tr) / period
    return value if _finite(value) and value > 0 else None


def rsi_series(closes, period=14):
    """Wilder RSI 列表；暖機期為 None。輸入收盤價列表。"""
    out = [None] * len(closes)
    if len(closes) < period + 1:
        return out
    gains, losses = [], []
    for i in range(1, period + 1):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    avg_g = sum(gains) / period
    avg_l = sum(losses) / period
    for i in range(period, len(closes)):
        if i > period:
            d = closes[i] - closes[i - 1]
            avg_g = (avg_g * (period - 1) + max(d, 0.0)) / period
            avg_l = (avg_l * (period - 1) + max(-d, 0.0)) / period
        if avg_l == 0:
            out[i] = 100.0 if avg_g > 0 else 50.0
        else:
            rs = avg_g / avg_l
            out[i] = 100.0 - 100.0 / (1.0 + rs)
    return out


def bearish_divergence(swing_highs):
    """看跌背離檢查。

    swing_highs：依時間排序的 (價格高點, RSI) 兩點以上。
    若最新價格高點高於前一個，但 RSI 低於前一個，回傳 True。
    點數不足或資料缺失時回傳 False（不否決）。"""
    pts = [(p, r) for p, r in swing_highs if _finite(p) and _finite(r)]
    if len(pts) < 2:
        return False
    (p0, r0), (p1, r1) = pts[-2], pts[-1]
    return p1 > p0 and r1 < r0


# ---------------------------------------------------------------------------
# Stage 1：爆發觸發（只觀察，不進場）
# ---------------------------------------------------------------------------
def detect_stage1(bars, idx, *, direction="long", ref_close=None,
                  spread_bps=None, **overrides):
    """檢查 bars[idx]（須為已收盤的 1m K 線）是否為爆發觸發。

    條件（全部滿足才觸發）：
      - 收盤價突破前 lookback_break_min 分鐘最高價（long）／最低價（short）
      - 當根成交額 >= min_quote
      - 當根成交額 >= rvol × 前 lookback_vol_min 分鐘成交額中位數
      - ref_close 有給時：24h 漲幅 >= min_24h_change（long）／跌幅（short）
      - spread_bps 有給時：<= max_spread_bps
    回傳觸發 dict 或 None。RSI 不在此檢查——高 RSI 是爆發的常態。"""
    p = {**DEFAULTS, **overrides}
    need = max(p["lookback_break_min"], p["lookback_vol_min"])
    if idx < need or idx >= len(bars) or not _valid_bar(bars[idx]):
        return None
    bar = bars[idx]
    prev = bars[idx - need:idx]
    if len(prev) < need or any(not _valid_bar(b) for b in prev):
        return None
    sign = 1 if direction == "long" else -1
    level_bars = bars[idx - p["lookback_break_min"]:idx]
    level = max(b["h"] for b in level_bars) if sign > 0 else min(b["l"] for b in level_bars)
    broke = bar["c"] > level if sign > 0 else bar["c"] < level
    if not broke:
        return None
    vol_bars = bars[idx - p["lookback_vol_min"]:idx]
    # 成交額基線：取前 60 根「非零成交額」的中位數。薄市場常有零成交
    # 的 1m K 線，若含零取中位數會得到 0，導致爆發當下反而判讀失敗
    # （IOTX 2026-12-09 11:40 UTC 第一根噴發就是因此被漏掉）。
    # 非零樣本 < 10 根時改用非零均值；仍為 0 則無可信基線，不觸發。
    nonzero = [b["q"] for b in vol_bars if b["q"] > 0]
    if len(nonzero) >= 10:
        med = statistics.median(nonzero)
    elif nonzero:
        med = sum(nonzero) / len(nonzero)
    else:
        return None
    if med <= 0 or bar["q"] < p["min_quote"] or bar["q"] < p["rvol"] * med:
        return None
    change_24h = None
    if ref_close is not None and _finite(ref_close) and ref_close > 0:
        change_24h = bar["c"] / ref_close - 1.0
        if sign > 0 and change_24h < p["min_24h_change"]:
            return None
        if sign < 0 and change_24h > -p["min_24h_change"]:
            return None
    if spread_bps is not None and _finite(spread_bps) and spread_bps > p["max_spread_bps"]:
        return None
    return {
        "direction": direction,
        "t": bar["t"],
        "price": bar["c"],
        "breakout_level": level,
        "base": level,  # 回踩目標的起點：被突破的前高／前低
        "quote": bar["q"],
        "rvol": bar["q"] / med,
        "median_quote": med,
        "baseline_nonzero": len(nonzero),
        "change_24h": change_24h,
        "spread_bps": spread_bps,
    }


# ---------------------------------------------------------------------------
# Stage 2：回踩確認（回踩後再突破，才有進場）
# ---------------------------------------------------------------------------
def detect_pullback(bars, trigger, start_idx, *, atr_value=None,
                    swing_highs=None, **overrides):
    """在觸發後尋找回踩＋再突破。

    流程：
      A. 自觸發起追蹤波段高點 spike_top；當某根收盤價自 spike_top
         向 base 回吐 >= retrace（預設 38.2%），宣告回踩開始。
         回踩宣告後 spike_top 即凍結，不再隨新高上移。
      B. 回踩開始後記錄 pullback_low；之後若某根收盤價突破
         「低點後最近 rebreak_bars 根的最高價」，且當根成交額
         >= min_quote_pullback，即為再突破，進場價 = 該根收盤價。
      C. 進場前若收盤價跌破 base（long）／升破 base（short），
         視為突破失敗，直接放棄本次觸發——健康的回踩必須守住
         突破位（舊壓力變支撐）。IOTX 12:05 觸發就是少了這關，
         才會在跌破位後還進場。
      D. swing_highs 有給且出現看跌背離時，否決（回傳 None 並註明）。
    停損 = pullback_low × (1 - stop_buffer)；
    目標 = 進場價 + target_r × (進場價 - 停損)。
    風險 < min_risk_pct（預設進場價 5%）時跳過不進場——停損落在
    1m 雜訊內，幾乎必被掃掉（回傳 skipped，原因 risk_too_small）。
    atr_value 有給時，同時回傳 2×ATR 停損價位供對照（不採用）。
    超過 pullback_window_min 仍未完成，回傳 None。"""
    p = {**DEFAULTS, **overrides}
    sign = 1 if trigger["direction"] == "long" else -1
    base = trigger["base"]
    window_end = trigger["t"] + p["pullback_window_min"] * 60_000
    pullback_low = None
    pullback_t = None
    low_idx = None
    spike_top = trigger["price"]
    spike_top_t = trigger["t"]
    i = start_idx
    while i < len(bars) and bars[i]["t"] <= window_end:
        b = bars[i]
        if not _valid_bar(b):
            i += 1
            continue
        # 進場前收盤價跌破突破位＝突破失敗，放棄本次觸發。
        if (sign > 0 and b["c"] < base) or (sign < 0 and b["c"] > base):
            return {"aborted": True, "reason": "breakout_failed",
                    "t": b["t"], "price": b["c"],
                    "spike_top": spike_top, "spike_top_t": spike_top_t}
        # 回踩宣告前才追蹤新高；宣告後凍結。
        if pullback_low is None:
            if sign > 0 and b["h"] > spike_top:
                spike_top, spike_top_t = b["h"], b["t"]
            if sign < 0 and b["l"] < spike_top:
                spike_top, spike_top_t = b["l"], b["t"]
        if pullback_low is None:
            # Phase A：等回吐達到 retrace。波段高點用觸發後最高價。
            span = abs(spike_top - base)
            if span <= 0:
                i += 1
                continue
            retraced = (spike_top - b["c"]) / span if sign > 0 else (b["c"] - spike_top) / span
            if retraced >= p["retrace"]:
                pullback_low = b["l"] if sign > 0 else b["h"]
                pullback_t = b["t"]
                low_idx = i
        else:
            # Phase B：更新低點，找再突破（以最新低點後最近 N 根為準）。
            new_low = b["l"] if sign > 0 else b["h"]
            if (sign > 0 and new_low < pullback_low) or (sign < 0 and new_low > pullback_low):
                pullback_low = new_low
                low_idx = i
            recent = bars[max(low_idx, i - p["rebreak_bars"]):i]
            if len(recent) >= 1:
                ref = max(x["h"] for x in recent) if sign > 0 else min(x["l"] for x in recent)
                broke_back = b["c"] > ref if sign > 0 else b["c"] < ref
                if broke_back and b["q"] >= p["min_quote_pullback"]:
                    if swing_highs is not None and bearish_divergence(swing_highs):
                        return {"vetoed": True, "reason": "rsi_bearish_divergence",
                                "t": b["t"], "price": b["c"],
                                "spike_top": spike_top, "spike_top_t": spike_top_t,
                                "pullback_low": pullback_low, "pullback_t": pullback_t}
                    entry = b["c"]
                    stop = pullback_low * (1 - p["stop_buffer"]) if sign > 0 \
                        else pullback_low * (1 + p["stop_buffer"])
                    risk = abs(entry - stop)
                    if risk <= 0:
                        return None
                    # 停損太貼近場價＝停損落在 1m 雜訊內，幾乎必被掃掉。
                    # IOTX 第二次警示（14:25）風險只有 3.6%，4 分鐘就止損；
                    # 這是結構性問題（爆發幣 1m 波動常 > 5%），不是單一事件。
                    if risk / entry < p["min_risk_pct"]:
                        return {"skipped": True, "reason": "risk_too_small",
                                "t": b["t"], "price": entry, "risk_pct": risk / entry,
                                "spike_top": spike_top, "spike_top_t": spike_top_t,
                                "pullback_low": pullback_low, "pullback_t": pullback_t}
                    atr_stop = entry - sign * 2 * atr_value if atr_value else None
                    return {
                        "direction": trigger["direction"],
                        "entry_t": b["t"], "entry": entry,
                        "stop": stop, "target": entry + sign * p["target_r"] * risk,
                        "risk": risk, "risk_pct": risk / entry,
                        "atr_stop": atr_stop,
                        "spike_top": spike_top, "spike_top_t": spike_top_t,
                        "pullback_low": pullback_low, "pullback_t": pullback_t,
                        "retrace_pct": abs(spike_top - pullback_low) / abs(spike_top - base)
                        if spike_top != base else None,
                    }
        i += 1
    return None


# ---------------------------------------------------------------------------
# Stage 3：出場模擬（收盤價觸及停損／目標；同根先觸停損）
# ---------------------------------------------------------------------------
def simulate_outcome(bars, entry_idx, entry, stop, target, *, direction="long",
                     expiry_min=1440):
    """用 entry_idx 之後的已收盤 K 線模擬出場。

    規則：每根先看停損（低點 <= 停損，long）再看目標；同根兩者都碰到
    算停損（與 tracking54 的 stop-first 一致）。超過 expiry_min 仍未
    出場，回傳 TIME。回傳 outcome / exit 價／時間／R 倍數／MFE／MAE。"""
    sign = 1 if direction == "long" else -1
    risk = abs(entry - stop)
    if risk <= 0:
        return None
    deadline = bars[entry_idx]["t"] + expiry_min * 60_000 if entry_idx < len(bars) else None
    mfe = mae = 0.0
    for j in range(entry_idx + 1, len(bars)):
        b = bars[j]
        if deadline is not None and b["t"] > deadline:
            return {"outcome": "TIME", "exit_t": bars[j - 1]["t"],
                    "exit_price": bars[j - 1]["c"], "r": 0.0,
                    "mfe_r": mfe, "mae_r": mae, "bars_held": j - entry_idx}
        hit_stop = b["l"] <= stop if sign > 0 else b["h"] >= stop
        hit_target = b["h"] >= target if sign > 0 else b["l"] <= target
        excursion = sign * (b["h"] - entry) / risk if sign > 0 else sign * (entry - b["l"]) / risk
        adverse = sign * (entry - b["l"]) / risk if sign > 0 else sign * (b["h"] - entry) / risk
        mfe = max(mfe, excursion)
        mae = max(mae, adverse)
        if hit_stop:
            return {"outcome": "SL", "exit_t": b["t"], "exit_price": stop,
                    "r": -1.0, "mfe_r": mfe, "mae_r": mae, "bars_held": j - entry_idx}
        if hit_target:
            return {"outcome": "TP", "exit_t": b["t"], "exit_price": target,
                    "r": 2.0, "mfe_r": mfe, "mae_r": mae, "bars_held": j - entry_idx}
    last = bars[-1]
    return {"outcome": "TIME", "exit_t": last["t"], "exit_price": last["c"],
            "r": sign * (last["c"] - entry) / risk,
            "mfe_r": mfe, "mae_r": mae, "bars_held": len(bars) - 1 - entry_idx}


# ---------------------------------------------------------------------------
# 冷卻／每日上限（呼叫端用 DB 或記憶體保存狀態；此為純邏輯）
# ---------------------------------------------------------------------------
def cooldown_ok(last_trigger_ms, now_ms, cooldown_min=60):
    """距離上次同幣觸發未滿冷卻期，回傳 False。無上次紀錄回傳 True。"""
    if last_trigger_ms is None:
        return True
    return now_ms - last_trigger_ms >= cooldown_min * 60_000


def daily_count_ok(trigger_times_ms, now_ms, max_per_day=2):
    """同幣當日（UTC 日）觸發次數未達上限，回傳 True。"""
    day_start = (now_ms // 86_400_000) * 86_400_000
    count = sum(1 for t in trigger_times_ms if t >= day_start)
    return count < max_per_day


def to_signal_features_row(symbol, trigger, entry_info, outcome=None):
    """把一次爆發訊號對映到 signal_features 記錄格式（見升級案）。

    mode='explosive'，grade 在 Stage 1 為 '觀察訊號'，Stage 2 完成後
    為 '候選訊號'（影子模式期間不升為強訊號）。"""
    row = {
        "symbol": symbol,
        "mode": "explosive",
        "grade": "候選訊號" if entry_info else "觀察訊號",
        "direction": trigger["direction"],
        "t": trigger["t"],
        "breakout_level": trigger["breakout_level"],
        "rvol": trigger["rvol"],
        "change_24h": trigger["change_24h"],
    }
    if entry_info:
        row.update({
            "entry": entry_info["entry"],
            "stop": entry_info["stop"],
            "target": entry_info["target"],
            "entry_t": entry_info["entry_t"],
            "spike_top": entry_info["spike_top"],
            "pullback_low": entry_info["pullback_low"],
        })
    if outcome:
        row.update({"outcome": outcome["outcome"], "r_multiple": outcome["r"]})
    return row
