"""BinanceWin 底部箱體分形影子記錄（2027-01-02 使用者批准）。

背景：J's Family 判讀法是大週期底部箱體＋下降趨勢線壓制＋
分形相似，突破觸發價（如 BAN 破 0.1）才啟動。本模組把這一
層量化成影子記錄欄位：只記錄、不進評分、不改門檻、不改計畫
數字、不發通知。累積樣本後再評估「底部箱體狀態＋15 分鐘計畫」
是否有預測力；未評估前不得當進場依據。

定義（全部只用已收盤日線，呼叫端負責過濾未收盤根；本模組另以
close_ms <= as_of_ms 二次過濾，防未來函數）：

箱體搜尋（bottom_box_v1）：
- 至少 60 根已收盤日線才算（與日線結構層同門檻；抓取端抓
  150 根）。不足或非有限數：source='unavailable'、其餘欄位
  全 None，不猜（比照清算代理的誠實標記）。
- 候選箱體為「最近一根已收盤日線之前」的連續區間，長度
  L 由 90 天往下試到 20 天，取最長且同時滿足：
  (a) 收盤區間寬度 (max_close-min_close)/median_close <= 45%
  (b) log 收盤線性回歸斜率絕對值 <= 0.3%/天（橫盤，非趨勢）
  (c) 箱體中軸 <= 全部日線最高價的 75%（底部：距前高至少
      -25%，排除高位整理冒充底部箱體）
  三者皆滿足才算底部箱體成立；無任一長度滿足時，以最近
  20 天區間照算各距離欄位、state='no_box'（量測照記，
  不把不合格的區間宣稱為箱體）。
- box_top = 區間內日線 high 的第 90 百分位（nearest-rank，
  避免單根長上影線定義箱頂）；box_bottom = low 的第 10
  百分位。box_width_pct = (box_top-box_bottom)/現價*100。
  box_top_pct / box_bottom_pct 為距現價的帶號百分比
  （(價位/現價-1)*100，上方正、下方負）。
  box_position_pct = 現價在箱體內的相對位置
  (現價-box_bottom)/(box_top-box_bottom)*100，可 <0 或 >100。
  box_days = 選中區間長度 L（no_box 時為 20）。

下降趨勢線：
- 全部日線內的 fractal 波段高點（high 嚴格大於左右各 2 根，
  與 daily_structure 同定義）。錨點取最高波段高點，其後取
  最近一個較低的波段高點，兩點連線外推到最近一根日線的
  位置（以根序號為 x 軸）。斜率非負、錨點後無較低波段高點、
  或外推值 <=0 時 desc_trendline_pct=None。
- desc_trendline_pct = (趨勢線在最近一根的值/現價-1)*100，
  帶號（現價在線下為正、已站上線為負）。

觸發價（J 式「破 X 才啟動」的機械版）：
- trigger = min(box_top, 趨勢線值)，兩者皆有時取近者（先碰到
  的那道壓力）；只有箱頂時用箱頂。breakout_trigger_pct 為
  帶號距現價 %：正值＝還差多少才觸發，負值＝已突破。

box_state：
- 'breakout'：箱體成立且現價 > trigger（已突破觸發價）
- 'in_box'：箱體成立且 box_bottom <= 現價 <= trigger
- 'below_box'：箱體成立且現價 < box_bottom（跌破箱底）
- 'no_box'：無合格底部箱體（距離欄位仍以 20 天區間量測）
- None：資料不足（source='unavailable'）

現價（current_price）由呼叫端傳訊號價／計畫進場價，距離以它
為基準；未傳時用最近日線收盤。

限制（評估時要記得）：
- 箱體門檻（45% 寬、0.3%/天斜率、距前高 -25%、20~90 天）
  是機械化取捨，未經樣本驗證；山寨幣底部箱體常寬於 45%，
  這類會被記成 no_box，樣本天然偏向收斂較完整的型態。
- fractal 波段高點需右側 2 根確認，趨勢線第二錨點落後最新
  結構 2 天；外推距離越長，趨勢線值越不可靠。
- 只量測形狀，不含成交量／OI／資金費；分形「相似度」未量化，
  先看箱體狀態與觸發距離本身有無預測力。
"""
import math

__all__ = ["bottom_box_from_bars", "BOTTOM_BOX_COLUMNS",
           "BOTTOM_BOX_MIN_BARS", "BOTTOM_BOX_SOURCE"]

BOTTOM_BOX_MIN_BARS = 60
BOTTOM_BOX_SOURCE = "daily_box_v1"
_BOX_MAX_DAYS = 90
_BOX_MIN_DAYS = 20
_BOX_MAX_WIDTH = 0.45        # 收盤區間寬度上限（相對中位數）
_BOX_MAX_SLOPE = 0.003       # log 收盤斜率上限（/天）
_BOX_BOTTOM_MAX_RATIO = 0.75  # 箱體中軸 <= 前高 75%
_SWING_SIDE = 2              # fractal 左右各 2 根

# signal_features 與 actionable_plans 共用的欄位定義。
BOTTOM_BOX_COLUMNS = (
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

_EMPTY = {name: None for name, _ in BOTTOM_BOX_COLUMNS}
_EMPTY["bottom_box_source"] = "unavailable"


def _percentile_nearest_rank(values, pct):
    """nearest-rank 百分位（pct 0~100），values 非空。"""
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100.0 * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def _median(values):
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _log_slope(closes):
    """log 收盤對根序號的最小平方法斜率（/天）。"""
    n = len(closes)
    xs = list(range(n))
    ys = [math.log(c) for c in closes]
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    denom = sum((x - mean_x) ** 2 for x in xs)
    if denom == 0:
        return 0.0
    return (sum((x - mean_x) * (y - mean_y)
                for x, y in zip(xs, ys)) / denom)


def _segment_metrics(highs, lows, closes):
    top = _percentile_nearest_rank(highs, 90)
    bottom = _percentile_nearest_rank(lows, 10)
    return top, bottom


def _is_bottom_box(highs, lows, closes, all_time_high):
    median_close = _median(closes)
    width = (max(closes) - min(closes)) / median_close
    if width > _BOX_MAX_WIDTH:
        return False
    if abs(_log_slope(closes)) > _BOX_MAX_SLOPE:
        return False
    top, bottom = _segment_metrics(highs, lows, closes)
    if (top + bottom) / 2.0 > _BOX_BOTTOM_MAX_RATIO * all_time_high:
        return False
    return True


def _descending_trendline_value(highs):
    """下降趨勢線外推到最近一根的值；無合格線回傳 None。"""
    swings = []  # (index, high)
    for i in range(_SWING_SIDE, len(highs) - _SWING_SIDE):
        h = highs[i]
        if all(h > highs[j]
               for j in range(i - _SWING_SIDE, i + _SWING_SIDE + 1)
               if j != i):
            swings.append((i, h))
    if len(swings) < 2:
        return None
    anchor_idx, anchor_high = max(swings, key=lambda s: s[1])
    later = [(i, h) for i, h in swings
             if i > anchor_idx and h < anchor_high]
    if not later:
        return None
    second_idx, second_high = later[-1]
    slope = (second_high - anchor_high) / (second_idx - anchor_idx)
    if slope >= 0:
        return None
    value = anchor_high + slope * (len(highs) - 1 - anchor_idx)
    if not math.isfinite(value) or value <= 0:
        return None
    return value


def bottom_box_from_bars(bars, current_price=None, as_of_ms=None):
    """由已收盤日線 dict 列表算底部箱體九欄。

    bars: [{'close_ms','open','high','low','close'}, ...]，
    順序不限（依 close_ms 排序）。as_of_ms 給定時只用
    close_ms <= as_of_ms 的根（訊號／確認切面，防未來函數）。
    任一失敗只回傳 unavailable，不拋錯——影子記錄絕不能拖垮
    掃描／計畫流程。
    """
    try:
        rows = sorted(bars or [], key=lambda b: b.get("close_ms", 0))
        if as_of_ms is not None:
            rows = [b for b in rows
                    if int(b.get("close_ms", 0)) <= int(as_of_ms)]
        if len(rows) < BOTTOM_BOX_MIN_BARS:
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

        all_time_high = max(highs)
        # 箱體區間不含最近一根：最近一根是「現在」，用它之前的
        # 區間定義箱體，現價相對箱體的位置才有突破語意。
        prior_highs, prior_lows, prior_closes = \
            highs[:-1], lows[:-1], closes[:-1]
        chosen_days = None
        max_days = min(_BOX_MAX_DAYS, len(prior_closes))
        for days in range(max_days, _BOX_MIN_DAYS - 1, -1):
            seg_h = prior_highs[-days:]
            seg_l = prior_lows[-days:]
            seg_c = prior_closes[-days:]
            if _is_bottom_box(seg_h, seg_l, seg_c, all_time_high):
                chosen_days = days
                break
        box_found = chosen_days is not None
        days = chosen_days if box_found else _BOX_MIN_DAYS
        top, bottom = _segment_metrics(prior_highs[-days:],
                                       prior_lows[-days:],
                                       prior_closes[-days:])
        if top <= bottom:
            return dict(_EMPTY)

        trendline = _descending_trendline_value(highs)
        trigger = top if trendline is None else min(top, trendline)

        if not box_found:
            state = "no_box"
        elif price > trigger:
            state = "breakout"
        elif price < bottom:
            state = "below_box"
        else:
            state = "in_box"

        return {
            "bottom_box_source": BOTTOM_BOX_SOURCE,
            "box_state": state,
            "box_top_pct": 100.0 * (top / price - 1.0),
            "box_bottom_pct": 100.0 * (bottom / price - 1.0),
            "box_width_pct": 100.0 * (top - bottom) / price,
            "box_position_pct": 100.0 * (price - bottom) / (top - bottom),
            "box_days": days,
            "desc_trendline_pct": (
                100.0 * (trendline / price - 1.0)
                if trendline is not None else None),
            "breakout_trigger_pct": 100.0 * (trigger / price - 1.0),
        }
    except Exception:
        return dict(_EMPTY)
