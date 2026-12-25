"""訊號圖表與結構敘述（2026-12-18 使用者授權）。

強訊號與每日候選訊息附一張自動生成的 1h K 線圖（趨勢線、壓力／
支撐區、EMA20/50、進場／止損／分段止盈標線），文字改以結構
敘述開頭。敘述由本模組以確定性規則從 K 線計算（波段高低點
序列＋EMA 排列），不是看圖說故事；止損、倉位、強平距離、預期
R 等風險欄位全部保留。

本模組分工：
- analyze_structure：波段偵測＋結構分類（純函式，可單元測試）。
- staged_targets：1R／1.5R／2R 分段止盈，前方有結構壓力／支撐
  時 TP3 以結構位封頂（分段止盈為參考分批點；紙上結算仍以原
  2R 目標為準，本模組不改結算）。
- narrative_line／build_*_caption：zh-TW 敘述與完整訊息文字。
- render_chart_png：matplotlib 繪圖回傳 PNG bytes。圖內標籤用
  英文（Entry／SL／TP／LONG／STRONG…）：Railway 執行環境不保證
  有 CJK 字型，中文只放在 Telegram 文字（caption）裡，避免圖內
  出現豆腐字。matplotlib 延遲 import，停用圖表時不載入。

設定（環境變數）：SIGNAL_CHART_ENABLED（預設開，"0" 停用）、
CHART_TIMEFRAME（預設 1h）、CHART_CANDLES（預設 120）、
FIBONACCI_CHART_ENABLED（預設開，"0" 只關斐波那契層）。

斐波那契層（2026-12-26 使用者要求）：以圖表可見區間（預設
120 根 1h）的波段極值計算回撤 0.382/0.5/0.618 與延伸
1.272，畫在強訊號／候選／A 級計畫圖並附一行事實敘述。
機械定義見 fibonacci_levels；純呈現與判讀輔助，不改變任何
訊號門檻／進場／止損／止盈計算，未驗證預測力。
停用時 worker 走原訊息路徑，文字逐字不變。

方向詞彙：worker 的 r['direction'] 為「偏多／偏空」，本模組
以 is_long() 正規化（做多／偏多／long 皆為多），所有方向
判斷（趨勢線、結構位、分段止盈、區間帶、圖表標題）都經
is_long，呼叫端傳任一詞彙結果一致。
"""
import io
import logging
import math
import os

from early_breakout import trend_line

LOG = logging.getLogger('binancewin')

SIGNAL_CHART_ENABLED = os.getenv('SIGNAL_CHART_ENABLED', '1') != '0'
CHART_TIMEFRAME = os.getenv('CHART_TIMEFRAME', '1h')
CHART_CANDLES = max(60, int(os.getenv('CHART_CANDLES', '120')))

# 波段偵測：左右各 SWING_WINDOW 根皆嚴格高（低）於鄰居才算波段
# 高（低）點；最後 SWING_WINDOW 根未確認，不取（避免用未確認
# 轉折畫趨勢線）。結構分類只看最近 STRUCTURE_LOOKBACK 根。
SWING_WINDOW = 3
STRUCTURE_LOOKBACK = 30
# 壓力／支撐區半寬：max(價格的 0.3%, 0.25×ATR14)。
ZONE_MIN_PCT = 0.003
ZONE_ATR_MULT = 0.25
TP_R_MULTIPLES = (1.0, 1.5, 2.0)
FIBONACCI_CHART_ENABLED = os.getenv('FIBONACCI_CHART_ENABLED', '1') != '0'
# 回撤位全畫；延伸只畫 1.272（1.618 多半遠在圖表 Y 軸外，
# 畫了只會壓扁 K 線或與倉位框標籤打架，取捨見 CHANGES）。
FIB_RETRACEMENTS = (0.382, 0.5, 0.618)
FIB_EXTENSIONS = (1.272,)


_LONG_DIRECTIONS = {'做多', '偏多', 'long'}


def is_long(direction):
    """方向正規化：worker 的 r['direction'] 用「偏多／偏空」、
    本模組原用「做多／做空」，兩種詞彙（及 long／short）皆
    接受，呼叫端傳哪一種都正確。未知值回 False（沿用原
    「非做多即做空」的 else 語意，不改變既有行為）。"""
    if not isinstance(direction, str):
        return False
    return direction.strip().lower() in _LONG_DIRECTIONS


def _finite(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def fmt_price(v):
    v = _finite(v)
    if v is None:
        return '—'
    return f'{v:,.2f}' if abs(v) >= 10 else f'{v:,.5f}'.rstrip('0').rstrip('.')


def ema_series(values, period):
    """EMA 序列（前 period-1 個為 None，種子用前 period 個 SMA）。"""
    out = [None] * len(values)
    if len(values) < period:
        return out
    k = 2.0 / (period + 1)
    seed = sum(values[:period]) / period
    out[period - 1] = seed
    prev = seed
    for i in range(period, len(values)):
        prev = values[i] * k + prev * (1 - k)
        out[i] = prev
    return out


def find_swings(highs, lows, window=SWING_WINDOW):
    """回傳 (swing_highs, swing_lows)，各為 [(index, price), ...]。

    波段高點：high[i] 嚴格大於左右各 window 根的 high；低點鏡像。
    索引 i 須滿足 window <= i < n-window（右側未確認的不取）。
    """
    n = len(highs)
    sh, sl = [], []
    for i in range(window, n - window):
        h = highs[i]
        if all(h > highs[j] for j in range(i - window, i + window + 1)
               if j != i):
            sh.append((i, h))
        lo = lows[i]
        if all(lo < lows[j] for j in range(i - window, i + window + 1)
               if j != i):
            sl.append((i, lo))
    return sh, sl


def _atr14(highs, lows, closes):
    if len(closes) < 15:
        return None
    trs = []
    for i in range(1, len(closes)):
        trs.append(max(highs[i] - lows[i],
                       abs(highs[i] - closes[i - 1]),
                       abs(lows[i] - closes[i - 1])))
    return sum(trs[-14:]) / 14.0


def _seq_rising(points):
    """點列價格是否逐步抬高（至少 2 點且最後 > 第一個、且多數步進向上）。"""
    if len(points) < 2:
        return False
    prices = [p for _, p in points]
    ups = sum(1 for a, b in zip(prices, prices[1:]) if b > a)
    return prices[-1] > prices[0] and ups >= (len(prices) - 1) / 2


def _seq_falling(points):
    if len(points) < 2:
        return False
    prices = [p for _, p in points]
    downs = sum(1 for a, b in zip(prices, prices[1:]) if b < a)
    return prices[-1] < prices[0] and downs >= (len(prices) - 1) / 2


def analyze_structure(candles):
    """從 K 線計算結構分類。candles：含 open/high/low/close 的
    DataFrame 或 dict 列表（需有 high/low/close 鍵或欄位）。

    回傳 dict：
      label：趨勢上行／震盪上行／趨勢下行／震盪下行／區間震盪
      higher_lows / lower_highs / higher_highs / lower_lows：bool
      ema_state：'strong'（EMA20>EMA50 且價格在 EMA20 上）／
        'weak'（鏡像）／'mixed'
      ema_text：短期均線逐漸轉強／逐漸轉弱／糾結未明
      swing_highs / swing_lows：全段波段點（畫圖用）
      resistance / support：{'center','low','high'} 或 None
        （最近的波段高點群／低點群，區間半寬見 ZONE_*）
      atr14、last_close

    分類規則（確定性）：
      高低點皆抬高且 EMA 強 → 趨勢上行；低點抬高（高點未同步
      降低）→ 震盪上行；下行鏡像；其餘 → 區間震盪。
    """
    if hasattr(candles, 'to_dict'):
        rows = candles.to_dict('records')
    else:
        rows = list(candles)
    highs = [float(r['high']) for r in rows]
    lows = [float(r['low']) for r in rows]
    closes = [float(r['close']) for r in rows]
    n = len(closes)
    sh, sl = find_swings(highs, lows)
    start = max(0, n - STRUCTURE_LOOKBACK)
    sh_r = [(i, p) for i, p in sh if i >= start]
    sl_r = [(i, p) for i, p in sl if i >= start]
    higher_lows = _seq_rising(sl_r)
    lower_lows = _seq_falling(sl_r)
    higher_highs = _seq_rising(sh_r)
    lower_highs = _seq_falling(sh_r)

    ema20 = ema_series(closes, 20)
    ema50 = ema_series(closes, 50)
    e20 = ema20[-1] if ema20 else None
    e50 = ema50[-1] if ema50 else None
    last = closes[-1] if closes else None
    if e20 is not None and e50 is not None and last is not None:
        if e20 > e50 and last >= e20:
            ema_state = 'strong'
        elif e20 < e50 and last <= e20:
            ema_state = 'weak'
        else:
            ema_state = 'mixed'
    else:
        ema_state = 'mixed'
    ema_text = {'strong': '短期均線逐漸轉強',
                'weak': '短期均線逐漸轉弱',
                'mixed': '短期均線糾結未明'}[ema_state]

    if higher_lows and higher_highs and ema_state == 'strong':
        label = '趨勢上行'
    elif higher_lows and not lower_highs:
        label = '震盪上行'
    elif lower_highs and lower_lows and ema_state == 'weak':
        label = '趨勢下行'
    elif lower_highs and not higher_lows:
        label = '震盪下行'
    else:
        label = '區間震盪'

    atr = _atr14(highs, lows, closes)
    fib = fibonacci_levels(highs, lows)
    resistance = _zone(sh, last, atr, above=True)
    support = _zone(sl, last, atr, above=False)
    return {
        'label': label,
        'higher_lows': higher_lows, 'lower_lows': lower_lows,
        'higher_highs': higher_highs, 'lower_highs': lower_highs,
        'ema_state': ema_state, 'ema_text': ema_text,
        'swing_highs': sh, 'swing_lows': sl,
        'resistance': resistance, 'support': support,
        'atr14': atr, 'last_close': last, 'fibonacci': fib,
        'ema20': ema20, 'ema50': ema50,
    }


def _zone(swings, price, atr, above):
    """最近的波段壓力（above）／支撐區：取價格上方最近的波段高點
    為中心（下方鏡像）；區間半寬 max(0.3% 價格, 0.25×ATR14)。"""
    if price is None or not swings:
        return None
    if above:
        cands = [p for _, p in swings if p > price]
        if not cands:
            return None
        center = min(cands)
    else:
        cands = [p for _, p in swings if p < price]
        if not cands:
            return None
        center = max(cands)
    half = max(price * ZONE_MIN_PCT, (atr or 0) * ZONE_ATR_MULT)
    return {'center': center, 'low': center - half, 'high': center + half}


def trendline_points(structure, direction):
    """趨勢線兩點：多單取最後兩個波段低點，空單取最後兩個波段
    高點；不足兩點回 None。回傳 [(i1,p1),(i2,p2)]。"""
    pts = (structure.get('swing_lows') if is_long(direction)
           else structure.get('swing_highs')) or []
    if len(pts) < 2:
        return None
    return [pts[-2], pts[-1]]


def structure_level(structure, direction):
    """分段止盈封頂用的結構位：多單取壓力區下緣，空單取支撐區
    上緣；無區間回 None。"""
    if is_long(direction):
        z = structure.get('resistance')
        return z['low'] if z else None
    z = structure.get('support')
    return z['high'] if z else None


def staged_targets(entry, stop, direction, struct_level=None):
    """分段止盈：1R／1.5R／2R；結構位在獲利方向且比某段更近時
    該段以結構位封頂，封頂後去重（可能剩 1–2 段）。

    回傳 [(label, price, r_multiple), ...]，r_multiple 為封頂後
    實際距離換算的 R（顯示用）。進場／止損無效回 []。
    """
    entry = _finite(entry)
    stop = _finite(stop)
    if entry is None or stop is None or entry == stop:
        return []
    risk = abs(entry - stop)
    sign = 1.0 if is_long(direction) else -1.0
    struct_r = None
    sl = _finite(struct_level)
    if sl is not None and (sl - entry) * sign > 0:
        struct_r = abs(sl - entry) / risk
    out = []
    seen = set()
    for idx, mult in enumerate(TP_R_MULTIPLES, start=1):
        eff = mult if struct_r is None else min(mult, struct_r)
        price = entry + sign * risk * eff
        key = round(price, 10)
        if key in seen:
            continue
        seen.add(key)
        out.append((f'TP{idx}', price, eff))
    return out


def fibonacci_levels(highs, lows):
    """斐波那契回撤／延伸位（機械定義，2026-12-26）。

    波段極值：圖表可見區間內最高 high（影線）與最低 low
    （影線），同價取首次出現的索引。波段方向由極值先後決定：
    低點在前、高點在後為上行波段（leg low→high），回撤位在
    高點下方 high - ratio×range、延伸位在高點上方
    low + ratio×range；高點在前為下行波段，鏡像計算。
    range = high - low；高低點相同或資料不足回 None。

    回傳 {'swing_high','swing_low','high_idx','low_idx',
    'direction'（'up'/'down'）,'retracements': [(ratio, price)],
    'extensions': [(ratio, price)]}。純計算，不參與任何訊號
    判定；斐波那契位階未經本系統驗證預測力。
    """
    if not highs or not lows or len(highs) != len(lows):
        return None
    hs = [_finite(v) for v in highs]
    ls = [_finite(v) for v in lows]
    if any(v is None for v in hs + ls):
        return None
    high = max(hs)
    low = min(ls)
    if high <= low:
        return None
    high_idx = hs.index(high)
    low_idx = ls.index(low)
    rng = high - low
    if low_idx <= high_idx:
        direction = 'up'
        retracements = [(r, high - r * rng) for r in FIB_RETRACEMENTS]
        extensions = [(r, low + r * rng) for r in FIB_EXTENSIONS]
    else:
        direction = 'down'
        retracements = [(r, low + r * rng) for r in FIB_RETRACEMENTS]
        extensions = [(r, high - r * rng) for r in FIB_EXTENSIONS]
    return {'swing_high': high, 'swing_low': low,
            'high_idx': high_idx, 'low_idx': low_idx,
            'direction': direction,
            'retracements': retracements, 'extensions': extensions}


def fibonacci_line(structure, entry, targets=None):
    """斐波那契事實敘述一行（caption 用）；無資料回 ''。

    只寫可計算事實：進場價最接近的回撤位與距離、末段 TP 與
    1.272 延伸位的先後。不寫支撐／壓力有效性等未驗證判斷。
    """
    if not FIBONACCI_CHART_ENABLED:
        return ''
    fib = (structure or {}).get('fibonacci')
    e = _finite(entry)
    if not fib or e is None or e <= 0:
        return ''
    leg = '上行' if fib['direction'] == 'up' else '下行'
    ratio, price = min(fib['retracements'],
                       key=lambda rp: abs(rp[1] - e))
    dist_pct = (e - price) / e * 100.0
    parts = [f"斐波那契（可見區間{leg}波段 "
             f"{fmt_price(fib['swing_low'])}→{fmt_price(fib['swing_high'])}"
             f"）：進場距 {ratio:.3f} 回撤位 {fmt_price(price)}"
             f"（{dist_pct:+.2f}%）"]
    if targets and fib['extensions']:
        tp = _finite(targets[-1][1])
        ext_ratio, ext_price = fib['extensions'][0]
        if tp is not None:
            rel = '前' if abs(tp - e) < abs(ext_price - e) else '後'
            parts.append(f"末段 TP 落在 {ext_ratio:.3f} 延伸位 "
                         f"{fmt_price(ext_price)} 之{rel}")
    parts.append('判讀輔助，未驗證預測力，不影響計畫數字')
    return '；'.join(parts)



def narrative_line(symbol, direction, structure):
    """結構敘述首句（確定性生成）。

    例：「#CKB-USDT-SWAP 小時級別呈現震盪上行結構，低點持續
    抬高，短期均線逐漸轉強」。波段序列與標籤矛盾時不硬湊：
    低點抬高只在 higher_lows 時寫、高點降低只在 lower_highs
    時寫；兩者皆無時只寫標籤與均線狀態。
    """
    label = structure.get('label', '區間震盪')
    parts = [f'#{symbol} 小時級別呈現{label}結構']
    if structure.get('higher_lows'):
        parts.append('低點持續抬高')
    elif structure.get('lower_highs'):
        parts.append('高點持續降低')
    parts.append(structure.get('ema_text', '短期均線糾結未明'))
    return '，'.join(parts)


def _tp_text(targets):
    if not targets:
        return '—'
    return '｜'.join(f'{lbl} {fmt_price(p)}（{r:.1f}R）'
                     for lbl, p, r in targets)


def build_strong_caption(symbol, r, structure, targets, paper_block=''):
    """強訊號圖表 caption：敘述開頭，風險欄位全保留。

    欄位與 strong_alert_message 對齊（評分、進場區間、SL、ADX、
    放量、OI、費率、v2 明細、回踩、紙上區塊、免責行），TP 改
    分段顯示並註明紙上結算仍以原 2R 目標為準。
    """
    entry = _finite(r.get('price'))
    stop = _finite(r.get('stop'))
    stop_pct = (abs(entry - stop) / entry * 100.0
                if entry and stop else None)
    lines = [
        f"🎯 BinanceWin V5.6｜{symbol} {r['direction']} {r['score']}分"
        '｜強訊號層',
        narrative_line(symbol, r['direction'], structure),
        f"進場 {r['lo']:.6g}～{r['hi']:.6g}（參考 {fmt_price(entry)}）"
        f"｜止損 {fmt_price(stop)}"
        + (f'（{stop_pct:.2f}%）' if stop_pct is not None else ''),
        f"分段止盈參考：{_tp_text(targets)}",
        f"ADX {r['adx']:.1f}｜放量 {r['volume']:.2f}×｜OI {r['oi']:+.1%}"
        f"｜費率 {r['funding']:.4%}",
    ]
    v2 = r.get('v2') or {}
    if v2:
        expected = v2.get('expected_r')
        expected_text = f"{expected:+.2f}" if expected is not None else '—'
        room = v2.get('room_r')
        room_text = f"{room:.1f}R" if room is not None else '開放'
        lines.append(
            f"市場狀態 {v2.get('regime_label', '—')}｜預期R {expected_text}"
            f"｜衍生品確認 {v2.get('confirmations', 0)}/3｜空間 {room_text}")
    lines.append(f"狀態：等待進場｜回踩 {'是' if r['retest'] else '否'}")
    if paper_block:
        lines.append(paper_block)
    fib_line = fibonacci_line(structure, entry, targets)
    if fib_line:
        lines.append(fib_line)
    lines.append('圖中綠框為 Entry→TP 末段、紅框為 Entry→SL；'
                 '分段止盈為參考分批點，紙上結算以原 2R 目標為準')
    lines.append('僅供研究，不自動下單')
    return '\n'.join(lines)


def build_candidate_caption(record, structure, targets):
    """每日候選單筆圖表 caption：敘述＋計畫，欄位與
    daily_candidates.build_daily_message 的單筆資訊對齊。"""
    entry = record['entry']
    r = entry.get('r') or {}
    info = entry.get('info') or {}
    symbol = entry.get('symbol')
    direction = r.get('direction')
    entry_price = _finite(r.get('price'))
    stop = _finite(r.get('stop'))
    stop_pct = (abs(entry_price - stop) / entry_price * 100.0
                if entry_price and stop else None)
    expected_r = _finite(info.get('expected_r'))
    expected_text = f'{expected_r:+.4f}' if expected_r is not None else '—'
    lines = [
        f"📋 今日可操作候選（候選層）｜{entry.get('rank')}. {symbol} "
        f'{direction}',
        narrative_line(symbol, direction, structure),
        f'進場 {fmt_price(entry_price)}｜止損 {fmt_price(stop)}'
        + (f'（{stop_pct:.2f}%）' if stop_pct is not None else ''),
        f'分段止盈參考：{_tp_text(targets)}',
    ]
    plan = record.get('plan')
    if plan is not None and plan.get('executable'):
        pos = plan['position']
        lines.append(
            f"紙上倉位 {pos['notional_usdt']:,.0f} USDT｜風險 "
            f"{pos['risk_usdt']:.1f} USDT｜強平距離 "
            f"{pos['liq_mult']:.1f}×止損")
    elif plan is not None:
        lines.append('紙上未開倉（風控擋下，詳見每日名單）')
    else:
        lines.append('紙上層停用，未開倉')
    lines.append(
        f"預期R {expected_text}（信心 {info.get('confidence', '—')}）"
        f"｜衍生品確認 {info.get('confirmations', 0)}/3"
        f"｜市場狀態 {info.get('regime_label', '—')}")
    if entry.get('guarantee'):
        lines.append('⚠️ 保底標的（低信心，預期R 未達門檻）：'
                     '今日無標的通過預期R 門檻，此為最佳排名保底，'
                     '紙上風險已減半，與一般候選分開追蹤。')
    if info.get('bull_regime'):
        lines.append('⚠️ 牛市狀態：候選照列，紙上風險已減半')
    fib_line = fibonacci_line(structure, entry_price, targets)
    if fib_line:
        lines.append(fib_line)
    lines.append('候選層歷史期望值低於強訊號層，紙上分開追蹤')
    lines.append('圖中綠框為 Entry→TP 末段、紅框為 Entry→SL；'
                 '分段止盈為參考分批點，紙上結算以原 2R 目標為準')
    lines.append('僅供研究，不自動下單')
    return '\n'.join(lines)


def build_early_breakout_caption(symbol, metrics, structure):
    """早期突破觀察圖表 caption：敘述開頭，突破量測欄位齊全。

    與 early_breakout.build_early_breakout_message 欄位對齊；
    明確標示影子量測、非進場訊號，不附止損／止盈（本層不
    產生交易計畫）。metrics 為 early_breakout.evaluate_early_
    breakout 的回傳 dict。
    """
    dist = metrics.get('dist_above_base_low_pct')
    dist_text = f'+{dist:.2f}%' if dist is not None else '—'
    atr_pctile = metrics.get('atr_pctile')
    atr_text = f'{atr_pctile:.2f}' if atr_pctile is not None else '—'
    width = metrics.get('base_width_pct')
    width_text = f'{width:.2f}%' if width is not None else '—'
    lines = [
        f'🔭 早期突破觀察（影子量測，非進場訊號）｜{symbol}',
        narrative_line(symbol, '偏多', structure),
        f"15m 收盤 {fmt_price(metrics['trigger_close'])} 突破前 4 小時"
        f"區間高點 {fmt_price(metrics['breakout_level'])}"
        f"｜距區間低點 {dist_text}",
        f"RVOL {metrics['rvol']:.2f}×（前 96 根中位數）"
        f"｜24h 漲跌 {metrics['change_24h_pct']:+.2f}%",
        f'壓縮背景：ATR14 百分位 {atr_text}｜區間寬度 {width_text}',
    ]
    line = trend_line(metrics)
    if line:
        lines.append(line)
    lines.append('圖中綠／紅區為量測參考區（+5% 命中線／-3% 失效線，'
                 '標示 REF），非止盈／止損指令。')
    lines += [
        '影子量測中：不開紙上倉、不作進場依據；累積 100 次觸發後'
        '以命中率與 MFE/MAE 評估是否升級。',
        '僅供研究，不自動下單。',
    ]
    return '\n'.join(lines)


def measure_ref_zones(entry, breakout_level=None, ema50=None,
                      target_pct=5.0, invalid_pct=3.0):
    """影子量測參考區（2026-12-25 使用者要求圖示更完善）。

    早期突破量測定義：觸發後先到 +5% 為命中、先到 -3% 為
    失效。回傳 target／invalidation 價位與 breakout／ema50
    標線值；entry 無效回 None。僅供圖表標示（REF），不是
    止盈／止損指令，本層不開倉。
    """
    e = _finite(entry)
    if e is None or e <= 0:
        return None
    return {
        'target': e * (1.0 + target_pct / 100.0),
        'target_pct': target_pct,
        'invalidation': e * (1.0 - invalid_pct / 100.0),
        'invalid_pct': invalid_pct,
        'breakout': _finite(breakout_level),
        'ema50': _finite(ema50),
    }


def position_boxes(entry, stop, targets, direction):
    """倉位框座標（2026-12-25 使用者批准 TradingView 倉位工具
    樣式）：獲利框 Entry→分段止盈末段（通常 TP3=2R，結構封頂
    時為封頂後末段）、虧損框 Entry→SL。

    回傳 {'profit': {...}, 'loss': {...}}，各含 y0/y1（下/上緣）、
    r（帶號 R 倍數）、pct（帶號漲跌幅 %，獲利為正）。目標價
    一律用本模組 staged_targets 的數字，不外推。entry/stop/
    targets 無效回 None。
    """
    e = _finite(entry)
    s = _finite(stop)
    if e is None or s is None or e <= 0 or e == s or not targets:
        return None
    lbl, tp, r_mult = targets[-1]
    tp = _finite(tp)
    if tp is None or tp == e:
        return None
    sign = 1.0 if is_long(direction) else -1.0
    return {
        'profit': {'y0': min(e, tp), 'y1': max(e, tp),
                   'price': tp, 'label': lbl, 'entry': e,
                   'r': abs(_finite(r_mult) or 0.0),
                   'pct': sign * (tp - e) / e * 100.0},
        'loss': {'y0': min(e, s), 'y1': max(e, s),
                 'price': s, 'label': 'SL', 'entry': e, 'r': -1.0,
                 'pct': sign * (s - e) / e * 100.0},
    }


def ref_position_boxes(entry, ref_zones):
    """早期突破 REF 倉位框：綠框 Entry→+5% 命中線、紅框
    -3% 失效線→Entry。pct 為量測門檻本身；不標 R（非交易
    計畫，避免誤讀為盈虧比）。無效回 None。"""
    e = _finite(entry)
    if e is None or e <= 0 or not ref_zones:
        return None
    t = _finite(ref_zones.get('target'))
    inv = _finite(ref_zones.get('invalidation'))
    if t is None or inv is None:
        return None
    return {
        'profit': {'y0': e, 'y1': t, 'price': t, 'entry': e,
                   'pct': _finite(ref_zones.get('target_pct')) or 5.0},
        'loss': {'y0': inv, 'y1': e, 'price': inv, 'entry': e,
                 'pct': -(_finite(ref_zones.get('invalid_pct')) or 3.0)},
    }


def render_chart_png(candles, symbol, direction, entry, stop, targets,
                     structure, tier_label, ref_zones=None):
    """繪製 1h K 線圖回傳 PNG bytes（1200×675）。

    元素：K 線、EMA20/50、趨勢線（最後兩波段低／高點連線並
    延長）、壓力／支撐區帶、進場／止損／TP 水平線與右軸標籤、
    現價標籤。圖內文字全英文（字型風險見模組 docstring）。
    失敗拋例外，由呼叫端 fallback 純文字。
    """
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib.patches import Rectangle

    if hasattr(candles, 'to_dict'):
        rows = candles.to_dict('records')
    else:
        rows = list(candles)
    opens = [float(r['open']) for r in rows]
    highs = [float(r['high']) for r in rows]
    lows = [float(r['low']) for r in rows]
    closes = [float(r['close']) for r in rows]
    n = len(closes)
    if n < 10:
        raise ValueError('not enough candles for chart')
    xs = list(range(n))
    ema20 = structure.get('ema20') or ema_series(closes, 20)
    ema50 = structure.get('ema50') or ema_series(closes, 50)

    fig, ax = plt.subplots(figsize=(12, 6.75), dpi=100)
    fig.patch.set_facecolor('white')
    ax.set_facecolor('white')
    width = 0.6
    for i in xs:
        up = closes[i] >= opens[i]
        color = '#26a69a' if up else '#ef5350'
        ax.plot([i, i], [lows[i], highs[i]], color=color, linewidth=0.8,
                zorder=2)
        lo = min(opens[i], closes[i])
        h = max(abs(closes[i] - opens[i]), (highs[i] - lows[i]) * 0.01)
        ax.add_patch(Rectangle((i - width / 2, lo), width, h,
                               facecolor=color, edgecolor=color, zorder=3))
    for series, color, lbl in ((ema20, '#f5a623', 'EMA20'),
                               (ema50, '#7e57c2', 'EMA50')):
        pts = [(i, v) for i, v in enumerate(series) if v is not None]
        if pts:
            ax.plot([p[0] for p in pts], [p[1] for p in pts],
                    color=color, linewidth=1.1, label=lbl, zorder=4)

    tl = trendline_points(structure, direction)
    if tl:
        (x1, y1), (x2, y2) = tl
        if x2 > x1:
            slope = (y2 - y1) / (x2 - x1)
            xe = n - 1
            ye = y2 + slope * (xe - x2)
            ax.plot([x1, xe], [y1, ye], color='#1e88e5', linewidth=1.4,
                    zorder=4)

    zone = (structure.get('resistance') if is_long(direction)
            else structure.get('support'))
    if zone:
        ax.axhspan(zone['low'], zone['high'], color='#ef5350',
                   alpha=0.13, zorder=1)

    # 斐波那契層（2026-12-26）：細點線＋左側小標籤，避開右側
    # Entry/SL/TP 標籤叢；只畫落在 K 線價格範圍內的位階
    # （延伸位常在範圍外，不為它擴張 Y 軸壓扁 K 線，caption
    # 仍會提及）。早期突破 REF 圖不畫（量測圖保持乾淨）。
    fib = structure.get('fibonacci') or fibonacci_levels(highs, lows)
    if FIBONACCI_CHART_ENABLED and fib and not ref_zones:
        candle_lo_f, candle_hi_f = min(lows), max(highs)
        for ratio, price in (fib['retracements'] + fib['extensions']):
            if not (candle_lo_f <= price <= candle_hi_f):
                continue
            ax.axhline(price, color='#8e24aa', linewidth=0.8,
                       linestyle=(0, (2, 3)), alpha=0.65, zorder=1.2)
            ax.text(0.2, price, f'Fib {ratio:.3f} {fmt_price(price)} ',
                    color='#8e24aa', fontsize=7.5, va='bottom',
                    ha='left', zorder=6,
                    bbox=dict(boxstyle='round,pad=0.15',
                              facecolor='white', alpha=0.7,
                              edgecolor='none'))

    # 倉位框（2026-12-25 TradingView 倉位工具樣式）：框體在
    # 最後一根 K 線右側的留白區（x: n-1 → n+13.5，右緣對齊
    # 圖表右側），半透明不遮 K 線。強訊號/候選：綠框
    # Entry→TP 末段、紅框 Entry→SL，框內標 R 與 %；早期突破：
    # REF 綠/紅框（+5%/-3% 量測門檻，只標 % 不標 R）。
    # Y 軸涵蓋框體但擴張上限為 K 線範圍 35%/側（REF）或
    # 60%/側（交易計畫），避免 K 線被壓扁；超出軸範圍的框
    # 在軸內截斷，右軸標籤貼軸緣並標示實際數值。
    ref_label_ys = {}
    entry_v0 = _finite(entry)
    boxes = (ref_position_boxes(entry, ref_zones) if ref_zones
             else position_boxes(entry, stop, targets, direction))
    if boxes and entry_v0:
        candle_lo, candle_hi = min(lows), max(highs)
        span = max(candle_hi - candle_lo, entry_v0 * 0.01)
        cap = 0.35 if ref_zones else 0.60
        box_lo = min(boxes['profit']['y0'], boxes['loss']['y0'])
        box_hi = max(boxes['profit']['y1'], boxes['loss']['y1'])
        y_lo = min(candle_lo, max(box_lo, candle_lo - cap * span))
        y_hi = max(candle_hi, min(box_hi, candle_hi + cap * span))
        pad = 0.03 * (y_hi - y_lo)
        ax.set_ylim(y_lo - pad, y_hi + pad)
        for key, color in (('profit', '#2e7d32'), ('loss', '#c62828')):
            b = boxes[key]
            ax.add_patch(Rectangle(
                (n - 1, b['y0']), 14.5, b['y1'] - b['y0'],
                facecolor=color, alpha=0.18, edgecolor=color,
                linewidth=1.0, zorder=1.5))
            if 'r' in b:
                txt = f"{b['r']:+.1f}R ({b['pct']:+.1f}%)"
            else:
                txt = f"{b['pct']:+.1f}%"
            # 文字靠 Entry 側 30% 處：框中央正好是 TP1(1R)/
            # 中段標籤位置，會被右軸標籤遮住。
            ty = b['entry'] + 0.30 * (b['price'] - b['entry'])
            ax.text(n + 6.25, ty, txt,
                    color=color, fontsize=9, fontweight='bold',
                    va='center', ha='center', zorder=6,
                    bbox=dict(boxstyle='round,pad=0.2',
                              facecolor='white', alpha=0.75,
                              edgecolor='none'))
        if ref_zones:
            ref_label_ys['target'] = min(ref_zones['target'],
                                         y_hi + pad * 0.4)
            ref_label_ys['invalidation'] = max(
                ref_zones['invalidation'], y_lo - pad * 0.4)

    def hline(price, color, text, style='--'):
        if price is None:
            return
        ax.axhline(price, color=color, linewidth=1.0, linestyle=style,
                   zorder=5)
        ax.text(n - 0.5, price, f' {text} {fmt_price(price)}',
                color='white', fontsize=8, va='center', ha='left',
                bbox=dict(boxstyle='round,pad=0.25', facecolor=color,
                          edgecolor='none'), zorder=6)

    hline(_finite(entry), '#37474f', 'Entry')
    hline(_finite(stop), '#c62828', 'SL')
    for lbl, price, _r in targets or []:
        hline(price, '#2e7d32', lbl)
    if ref_zones and entry_v0:
        def ref_label(price, y, color, text, style='--'):
            ax.axhline(price, color=color, linewidth=1.0,
                       linestyle=style, zorder=5)
            ax.text(n - 0.5, y, f' {text} {fmt_price(price)}',
                    color='white', fontsize=8, va='center', ha='left',
                    bbox=dict(boxstyle='round,pad=0.25',
                              facecolor=color, edgecolor='none'),
                    zorder=6)
        ref_label(ref_zones['target'], ref_label_ys['target'],
                  '#2e7d32',
                  f"REF target +{ref_zones['target_pct']:.0f}%")
        ref_label(ref_zones['invalidation'],
                  ref_label_ys['invalidation'], '#c62828',
                  f"REF invalid -{ref_zones['invalid_pct']:.0f}%")
        if ref_zones.get('breakout'):
            # 標籤下移避開 Entry 標籤（突破位與觸發收盤通常很近）。
            ref_label(ref_zones['breakout'],
                      ref_zones['breakout'] - entry_v0 * 0.006,
                      '#6a1b9a', 'Breakout', style=':')
        ema50_v = ref_zones.get('ema50')
        if ema50_v is None:
            tail = [v for v in ema50 if v is not None]
            ema50_v = tail[-1] if tail else None
        if ema50_v:
            ax.text(n - 0.5, ema50_v, f' EMA50 {fmt_price(ema50_v)}',
                    color='white', fontsize=8, va='center', ha='left',
                    bbox=dict(boxstyle='round,pad=0.25',
                              facecolor='#7e57c2', edgecolor='none'),
                    zorder=6)
    last = closes[-1]
    entry_v = _finite(entry)
    # 現價與進場價幾乎重合時只留 Entry 標籤，避免兩標籤疊字。
    if entry_v is None or abs(last - entry_v) > abs(last) * 0.0015:
        ax.text(n - 0.5, last, f' {fmt_price(last)}', color='white',
                fontsize=8, va='center', ha='left',
                bbox=dict(boxstyle='round,pad=0.25', facecolor='#26a69a',
                          edgecolor='none'), zorder=6)

    dir_en = 'LONG' if is_long(direction) else 'SHORT'
    ax.set_title(f'{symbol} · 1h · {dir_en} · {tier_label}',
                 fontsize=13, loc='left')
    ax.set_xlim(-1, n + 14)
    ax.yaxis.tick_right()
    ax.grid(True, axis='y', alpha=0.25)
    ax.set_xticks([])
    handles, labels = ax.get_legend_handles_labels()
    if handles:
        ax.legend(loc='upper left', fontsize=8, framealpha=0.9)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format='png')
    plt.close(fig)
    return buf.getvalue()
