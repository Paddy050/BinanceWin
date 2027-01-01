"""BinanceWin 可操作計畫層（影子驗證，2026-12-25 使用者批准）。

目的：把四條影子通道（早期突破／放量殺盤竭盡／加速異動／
蓄勢觀察）的原始觸發，升級成「確認後＋共振達門檻才即時
推播、且附完整交易計畫」的 A 級通知；單通道或未達門檻者
為 B 級，只記錄並在每小時狀態摘要一行，不新增即時推播。

硬性原則：
- 影子驗證中：A 級計畫只進紙上層獨立 tier
  （actionable_shadow）結算，推播文字明示非進場指令；
  不接交易所、不下真單、不影響既有通道觸發／門檻／通知。
- 本層以輪詢既有觸發表（early_breakout_log／
  velocity_triggers／accum_alerts）取得觸發，不改四通道的
  通知路徑；只攝取最近 RESONANCE_WINDOW_H 小時內的觸發，
  避免首次上線把歷史觸發整批灌入。
- 確認只用已收盤 15m K 線；未確認逾 CONFIRM_BARS 根作廢
  並記錄，失效（收盤跌破參考低點）立即作廢。
- 評分規則寫死（見 resonance_score），不憑感覺浮動。
- 預先登記評估：累積 40 筆紙上結算後，平均淨 R>0 且
  勝率>=40% 才討論升級；平均淨 R<-0.30 討論停用；
  未滿 40 筆不下結論、不改門檻。
- ACTIONABLE_PLAN_ENABLED=0 時 worker 不建表、不輪詢，
  行為與未加本層時一致。本層出錯只寫 warning。
"""
import json
import logging
import math
import os
import sqlite3
import time

LOG = logging.getLogger('binancewin')

# 影子特徵（2026-12-31）：RSI 背離＋清算代理，只記錄進
# actionable_plans，不進評分/分級/推播內容。
from shadow_features import (SHADOW_FEATURE_COLUMNS,
                             shadow_features_from_bars)
# 日線結構層（2026-12-31）：日線 MACD/阻力支撐/EMA50 趨勢，
# 只記錄進 actionable_plans，不進評分/分級/推播內容。
from daily_structure import (DAILY_STRUCTURE_COLUMNS,
                             daily_structure_from_bars)
from trend_volatility import (TREND_VOLATILITY_COLUMNS,
                              trend_volatility_from_bars)
# 底部箱體分形（2027-01-02）：底部箱體/下降線/觸發距離，
# 只記錄進 actionable_plans，不進評分/分級/推播內容。
from bottom_box import BOTTOM_BOX_COLUMNS, bottom_box_from_bars

CANDLE_MS = 15 * 60 * 1000


def _env_bool(name, default):
    raw = os.getenv(name)
    if raw is None:
        return bool(default)
    return raw.strip().lower() in ('1', 'true', 'yes', 'on')


def _env_float(name, default):
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return float(default)


def _env_int(name, default):
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return int(default)


ACTIONABLE_PLAN_ENABLED = _env_bool('ACTIONABLE_PLAN_ENABLED', True)
# 確認窗：觸發後至多幾根已收盤 15m K 線內確認，逾時作廢。
ACTIONABLE_CONFIRM_BARS = _env_int('ACTIONABLE_CONFIRM_BARS', 4)
# 共振窗：同一標的幾小時內多通道同方向觸發計共振。
ACTIONABLE_RESONANCE_WINDOW_H = _env_float(
    'ACTIONABLE_RESONANCE_WINDOW_H', 6.0)
# A 級門檻：確認通過且共振分數 >= 此值才即時推播。
ACTIONABLE_A_SCORE_MIN = _env_float('ACTIONABLE_A_SCORE_MIN', 4.0)
# A 級同標的冷卻（小時）。
ACTIONABLE_A_COOLDOWN_H = _env_float('ACTIONABLE_A_COOLDOWN_H', 12.0)
# 輪詢間隔（分鐘）。
ACTIONABLE_INTERVAL_MIN = _env_float('ACTIONABLE_INTERVAL_MIN', 5.0)
# 進場過期守門（2026-12-26 LIT 案例後預先登記）：A 級推播前
# 檢查確認新鮮度與現價偏離，不過即降 B 級、記 entry_stale，
# 不推播、不開紙上倉（保樣本乾淨，不重算進場區）。
# 確認年齡上限（分鐘）：確認 K 收盤＋輪詢 5 分鐘的正常延遲
# 內；超過代表至少多過一整根 15m 未處理，基準價已回溯。
ACTIONABLE_CONFIRM_MAX_AGE_MIN = _env_float(
    'ACTIONABLE_CONFIRM_MAX_AGE_MIN', 20.0)
# 現價偏離進場區邊緣上限（%）；實際門檻取此值與 0.5R
# （risk_pct/2）的較小者，漂移吃掉半個 R 即不可執行。
ACTIONABLE_STALE_MAX_DEV_PCT = _env_float(
    'ACTIONABLE_STALE_MAX_DEV_PCT', 1.5)
# 計畫倉位公式範例風險（USDT），與紙上層每筆風險對齊
# （紙上帳戶 10,000 × 0.25% = 25）。
ACTIONABLE_EXAMPLE_RISK_USDT = _env_float(
    'ACTIONABLE_EXAMPLE_RISK_USDT', 25.0)
# 預先登記評估門檻（寫死，env 僅供測試覆寫）。
ACTIONABLE_EVAL_SETTLED_MIN = _env_int('ACTIONABLE_EVAL_SETTLED_MIN', 40)
ACTIONABLE_EVAL_MEAN_R_MIN = _env_float('ACTIONABLE_EVAL_MEAN_R_MIN', 0.0)
ACTIONABLE_EVAL_WIN_RATE_MIN = _env_float(
    'ACTIONABLE_EVAL_WIN_RATE_MIN', 0.40)
ACTIONABLE_EVAL_DISABLE_MEAN_R = _env_float(
    'ACTIONABLE_EVAL_DISABLE_MEAN_R', -0.30)

CHANNEL_ZH = {
    'early_breakout': '早期突破',
    'capitulation': '放量殺盤竭盡',
    'velocity': '加速異動',
    'accumulation': '蓄勢觀察',
}
# 四通道目前皆為偏多型態（突破／竭盡反彈／上行加速／蓄勢
# 待突破）；方向欄位保留，計畫計算支援偏空供未來通道使用。
DIRECTION_LONG = '偏多'
DIRECTION_SHORT = '偏空'

_EVENTS_SQL = """
CREATE TABLE IF NOT EXISTS actionable_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    source_id INTEGER NOT NULL,
    channel TEXT NOT NULL,
    symbol TEXT NOT NULL,
    inst_id TEXT,
    direction TEXT NOT NULL DEFAULT '偏多',
    trigger_ts INTEGER NOT NULL,
    trigger_price REAL,
    ref_level REAL,
    ref_low REAL,
    ema50 REAL,
    quality_bonus REAL NOT NULL DEFAULT 0,
    detail TEXT,
    created_at INTEGER NOT NULL,
    UNIQUE(source, source_id)
)
"""
_PENDING_SQL = """
CREATE TABLE IF NOT EXISTS actionable_pending (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id INTEGER NOT NULL,
    channel TEXT NOT NULL,
    symbol TEXT NOT NULL,
    inst_id TEXT,
    direction TEXT NOT NULL DEFAULT '偏多',
    trigger_ts INTEGER NOT NULL,
    trigger_price REAL,
    ref_level REAL,
    ref_low REAL,
    ema50 REAL,
    status TEXT NOT NULL DEFAULT 'PENDING',
    grade TEXT,
    score REAL,
    confirm_ts INTEGER,
    confirm_close REAL,
    plan_id INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
)
"""
_PLANS_SQL = """
CREATE TABLE IF NOT EXISTS actionable_plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    inst_id TEXT,
    direction TEXT NOT NULL,
    grade TEXT NOT NULL,
    score REAL,
    channels TEXT,
    entry REAL NOT NULL,
    entry_zone_low REAL,
    entry_zone_high REAL,
    stop REAL NOT NULL,
    tp1 REAL,
    tp2 REAL,
    risk_pct REAL,
    confirm_ts INTEGER NOT NULL,
    notified INTEGER NOT NULL DEFAULT 0,
    paper_trade_id INTEGER,
    created_at INTEGER NOT NULL,
    reason_code TEXT,
    live_price REAL,
    deviation_pct REAL,
    trigger_ts INTEGER,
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
    breakout_trigger_pct REAL
)
"""
_PLANS_NEW_COLUMNS = (
    ('reason_code', 'TEXT'), ('live_price', 'REAL'),
    ('deviation_pct', 'REAL'), ('trigger_ts', 'INTEGER'),
) + SHADOW_FEATURE_COLUMNS + DAILY_STRUCTURE_COLUMNS \
    + TREND_VOLATILITY_COLUMNS + BOTTOM_BOX_COLUMNS


def init_actionable_plan(conn):
    conn.execute(_EVENTS_SQL)
    conn.execute(_PENDING_SQL)
    conn.execute(_PLANS_SQL)
    conn.execute('CREATE INDEX IF NOT EXISTS idx_actionable_events_sym '
                 'ON actionable_events(symbol, trigger_ts)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_actionable_pending_status '
                 'ON actionable_pending(status, symbol)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_actionable_plans_sym '
                 'ON actionable_plans(symbol, confirm_ts)')
    # 既有 DB 補欄（entry_stale 記錄），新 DB 已含、自動跳過。
    cols = {r[1] for r in conn.execute(
        'PRAGMA table_info(actionable_plans)')}
    for name, decl in _PLANS_NEW_COLUMNS:
        if name not in cols:
            conn.execute(
                f'ALTER TABLE actionable_plans ADD COLUMN {name} {decl}')
    conn.commit()


def _finite(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def base_symbol(symbol):
    """統一標的代號：'WLD-USDT-SWAP'/'WLD' → 'WLD'。"""
    return str(symbol or '').split('-')[0].upper()


def inst_id_for(symbol):
    return f'{base_symbol(symbol)}-USDT-SWAP'


def fmt_price(value):
    value = _finite(value)
    return '—' if value is None else f'{value:.6g}'


# --- 品質加分（寫死規則） ---------------------------------------------
def quality_bonus(channel, metrics):
    """單一觸發的品質加分（0~2），規則寫死：
    - 竭盡：RVOL>=10 +1；收盤反彈>=+1% +1。
    - 早期突破：RVOL>=3 +1；順勢（trend_class='trend'）+1。
    - 加速：RVOL(5m 或 15m 任一)>=5 +1；15m 漲幅>=4% +1。
    - 蓄勢：總分>=8 +1；總分>=9 再 +1。
    """
    m = metrics or {}
    bonus = 0.0
    if channel == 'capitulation':
        if (_finite(m.get('rvol_5m')) or 0) >= 10:
            bonus += 1
        if (_finite(m.get('rebound_pct')) or 0) >= 1.0:
            bonus += 1
    elif channel == 'early_breakout':
        if (_finite(m.get('rvol')) or 0) >= 3:
            bonus += 1
        if m.get('trend_class') == 'trend':
            bonus += 1
    elif channel == 'velocity':
        rvol = max(_finite(m.get('rvol_5m')) or 0,
                   _finite(m.get('rvol_15m')) or 0)
        if rvol >= 5:
            bonus += 1
        if (_finite(m.get('change_15m_pct')) or 0) >= 4.0:
            bonus += 1
    elif channel == 'accumulation':
        score = _finite(m.get('score')) or 0
        if score >= 8:
            bonus += 1
        if score >= 9:
            bonus += 1
    return bonus


def resonance_score(events):
    """共振分數（寫死）：同標的同方向、共振窗內的事件清單。

    通道分：1 通道=1、2 通道=3、3 通道=5、4 通道=7
    （每多一條獨立通道 +2）。品質分：各事件 quality_bonus
    總和，上限 +2。單通道最高 1+2=3 < A 門檻 4，保證
    單通道必為 B 級；兩通道起跳 3 分，加品質分達 4 才 A。
    回傳 (score, channels_sorted_list)。
    """
    channels = sorted({e['channel'] for e in events})
    if not channels:
        return 0.0, []
    channel_points = 1 + 2 * (len(channels) - 1)
    quality = min(2.0, sum(_finite(e.get('quality_bonus')) or 0
                           for e in events))
    return channel_points + quality, channels


def grade_for(score, confirmed):
    """A 級 = 已確認且分數達門檻；其餘（含未確認）皆 B 級。"""
    if confirmed and score >= ACTIONABLE_A_SCORE_MIN:
        return 'A'
    return 'B'


# --- 確認層（純函式） ---------------------------------------------------
def evaluate_confirmation(pending, bars, confirm_bars=None):
    """以觸發後已收盤 15m K 線判定確認／失效／逾時／等待。

    pending：channel/direction/trigger_ts/trigger_price/
    ref_level/ref_low/ema50。bars：dict 列表（open_ms/
    close_ms/open/high/low/close），只用 close_ms>trigger_ts
    的已收盤根，依時間排序，至多看 confirm_bars 根。

    確認條件（偏多；偏空鏡像）：
    - 竭盡：任一根收盤站上 EMA50（ema50 缺值時不適用），
      或回測參考低點不破（low>=ref_low*0.998 且收盤高於
      觸發價）形成更高低點。
    - 早期突破：回測突破位不破（low>=ref_level*0.998 且
      收盤>=ref_level），或收盤續創高（>觸發價）。
    - 加速：回踩不破觸發區（low>=ref_level 且收盤>=
      ref_level），ref_level 為觸發起漲點估計。
    - 蓄勢：收盤突破壓縮區間代理門檻 ref_level
      （觸發價+0.5%，快照未存區間高點，見 CHANGES 限制）。
    失效：收盤跌破 ref_low（各通道參考低點）立即作廢。
    回傳 dict：status ∈ CONFIRMED/INVALIDATED/EXPIRED/WAITING，
    附 confirm_ts/confirm_close/reason。
    """
    if confirm_bars is None:
        confirm_bars = ACTIONABLE_CONFIRM_BARS
    sign = 1 if pending.get('direction') != DIRECTION_SHORT else -1
    trigger_ts = int(pending['trigger_ts'])
    future = []
    for b in bars or []:
        try:
            close_ms = int(b['close_ms'])
            o, h, lo, c = (float(b['open']), float(b['high']),
                           float(b['low']), float(b['close']))
        except (KeyError, TypeError, ValueError):
            continue
        if close_ms <= trigger_ts or c <= 0 or h < lo:
            continue
        future.append({'close_ms': close_ms, 'open': o, 'high': h,
                       'low': lo, 'close': c})
    future.sort(key=lambda b: b['close_ms'])
    window = future[:confirm_bars]
    channel = pending.get('channel')
    trigger_price = _finite(pending.get('trigger_price'))
    ref_level = _finite(pending.get('ref_level'))
    ref_low = _finite(pending.get('ref_low'))
    ema50 = _finite(pending.get('ema50'))

    def confirmed(bar, reason):
        return {'status': 'CONFIRMED', 'confirm_ts': bar['close_ms'],
                'confirm_close': bar['close'], 'reason': reason}

    for bar in window:
        close = bar['close']
        # 失效優先於確認：同根收盤跌破參考低點即作廢。
        if ref_low is not None and sign * (close - ref_low) < 0:
            return {'status': 'INVALIDATED',
                    'confirm_ts': bar['close_ms'],
                    'confirm_close': close,
                    'reason': '收盤跌破參考低點，型態失效'}
        if channel == 'capitulation':
            if ema50 is not None and sign * (close - ema50) >= 0:
                return confirmed(bar, '收盤站上 EMA50')
            if (ref_low is not None and trigger_price is not None
                    and sign * (bar['low'] - ref_low * (1 - 0.002 * sign)) >= 0
                    and sign * (close - trigger_price) > 0):
                return confirmed(bar, '回測低點不破，形成更高低點')
        elif channel == 'early_breakout':
            if (ref_level is not None
                    and sign * (bar['low'] - ref_level * (1 - 0.002 * sign)) >= 0
                    and sign * (close - ref_level) >= 0):
                return confirmed(bar, '回測突破位不破')
            if trigger_price is not None and \
                    sign * (close - trigger_price) > 0:
                return confirmed(bar, '收盤續創高')
        elif channel == 'velocity':
            if (ref_level is not None
                    and sign * (bar['low'] - ref_level) >= 0
                    and sign * (close - ref_level) >= 0):
                return confirmed(bar, '回踩不破觸發區')
        elif channel == 'accumulation':
            if ref_level is not None and \
                    sign * (close - ref_level) >= 0:
                return confirmed(bar, '收盤突破壓縮區間')
    if len(future) >= confirm_bars:
        last = window[-1] if window else None
        return {'status': 'EXPIRED',
                'confirm_ts': last['close_ms'] if last else None,
                'confirm_close': last['close'] if last else None,
                'reason': f'{confirm_bars} 根 15m 內未確認，逾時作廢'}
    return {'status': 'WAITING', 'confirm_ts': None,
            'confirm_close': None, 'reason': '等待下一根已收盤 15m'}


# --- 計畫計算（純函式） ---------------------------------------------------
def build_plan(symbol, direction, entry, stop,
               example_risk_usdt=None):
    """交易計畫：進場區（進場價 ±0.3%）、止損、分段止盈
    1R/2R、風險距離 %、倉位公式（範例風險→名目倉位）。
    幾何無效（止損在獲利側、價格非正）回 None。"""
    entry = _finite(entry)
    stop = _finite(stop)
    if entry is None or stop is None or entry <= 0 or stop <= 0:
        return None
    sign = 1 if direction != DIRECTION_SHORT else -1
    risk = sign * (entry - stop)
    if risk <= 0:
        return None
    if example_risk_usdt is None:
        example_risk_usdt = ACTIONABLE_EXAMPLE_RISK_USDT
    risk_pct = risk / entry * 100.0
    notional = (example_risk_usdt / (risk_pct / 100.0)
                if risk_pct > 0 else None)
    return {
        'symbol': base_symbol(symbol), 'direction': direction,
        'entry': entry,
        'entry_zone_low': entry * (1 - 0.003 * sign) if sign > 0
        else entry,
        'entry_zone_high': entry if sign > 0
        else entry * (1 + 0.003),
        'stop': stop,
        'tp1': entry + sign * risk,
        'tp2': entry + sign * 2 * risk,
        'risk_pct': risk_pct,
        'example_risk_usdt': example_risk_usdt,
        'example_notional_usdt': notional,
    }


def plan_stop_for(pending, confirm_close):
    """依通道參考低點定止損：參考低點外 0.5% 緩衝；無參考
    低點時用確認收盤 -2%（偏多）代理。回傳 stop 或 None。"""
    sign = 1 if pending.get('direction') != DIRECTION_SHORT else -1
    ref_low = _finite(pending.get('ref_low'))
    if ref_low is not None and ref_low > 0:
        return ref_low * (1 - 0.005 * sign)
    close = _finite(confirm_close)
    if close is None or close <= 0:
        return None
    return close * (1 - 0.02 * sign)


def stale_guard(plan, live_price, confirm_ts, now_ms,
                max_age_min=None, max_dev_pct=None):
    """A 級推播前進場過期檢查（純函式，預先登記規則）。

    回傳 dict：ok／reason_code（entry_stale 或 None）／detail
    （confirm_age｜price_deviation｜price_unavailable）／
    deviation_pct（現價距基準 entry 的帶號 %，缺值 None）／
    beyond_zone_pct（超出進場區邊緣的 %，區內 0）／age_min。
    判定：確認年齡 > max_age_min，或現價超出進場區邊緣 >
    min(max_dev_pct, 0.5*risk_pct)，或現價不可得（無法驗證
    可執行性，fail-closed）→ 不 ok，呼叫端降 B 級不推播。
    """
    if max_age_min is None:
        max_age_min = ACTIONABLE_CONFIRM_MAX_AGE_MIN
    if max_dev_pct is None:
        max_dev_pct = ACTIONABLE_STALE_MAX_DEV_PCT
    age_min = (now_ms - int(confirm_ts)) / 60000.0
    price = _finite(live_price)
    entry = _finite(plan.get('entry'))
    deviation = None
    beyond = None
    if price is not None and price > 0 and entry:
        deviation = (price / entry - 1.0) * 100.0
        low = _finite(plan.get('entry_zone_low')) or entry
        high = _finite(plan.get('entry_zone_high')) or entry
        if price > high:
            beyond = (price / high - 1.0) * 100.0
        elif price < low:
            beyond = (1.0 - price / low) * 100.0
        else:
            beyond = 0.0
    risk_pct = _finite(plan.get('risk_pct')) or 0.0
    threshold = min(max_dev_pct, 0.5 * risk_pct) \
        if risk_pct > 0 else max_dev_pct
    detail = None
    if age_min > max_age_min:
        detail = 'confirm_age'
    elif price is None or price <= 0:
        detail = 'price_unavailable'
    elif beyond is not None and beyond > threshold:
        detail = 'price_deviation'
    return {'ok': detail is None,
            'reason_code': None if detail is None else 'entry_stale',
            'detail': detail, 'deviation_pct': deviation,
            'beyond_zone_pct': beyond, 'age_min': age_min,
            'threshold_pct': threshold, 'live_price': price}


def _fmt_ts_taipei(ts_ms):
    try:
        return time.strftime(
            '%m-%d %H:%M',
            time.gmtime(int(ts_ms) / 1000.0 + 8 * 3600))
    except (TypeError, ValueError, OverflowError):
        return '—'


def build_plan_message(plan, score, channels, confirm_reason):
    """A 級推播文字：附完整計畫，明示影子驗證非指令。"""
    chan_text = '＋'.join(CHANNEL_ZH.get(c, c) for c in channels)
    lines = [
        '🎯 可操作計畫 A 級（影子驗證，非進場指令）',
        f"{plan['symbol']}｜{plan['direction']}｜共振 {chan_text}"
        f"｜評分 {score:.0f}",
        f'確認：{confirm_reason}',
        f"觸發 {_fmt_ts_taipei(plan.get('trigger_ts'))}｜"
        f"確認 {_fmt_ts_taipei(plan.get('confirm_ts'))}｜"
        f"推播現價 {fmt_price(plan.get('live_price'))}"
        + (f"（距基準 {plan['deviation_pct']:+.2f}%）"
           if plan.get('deviation_pct') is not None else ''),
        f"進場區 {fmt_price(plan['entry_zone_low'])}–"
        f"{fmt_price(plan['entry_zone_high'])}"
        f"（基準 {fmt_price(plan['entry'])}）",
        f"止損 {fmt_price(plan['stop'])}"
        f"（風險距離 {plan['risk_pct']:.2f}%）",
        f"分段止盈 TP1 {fmt_price(plan['tp1'])}（+1R）｜"
        f"TP2 {fmt_price(plan['tp2'])}（+2R）",
        f"倉位公式：名目倉位 = 單筆風險 ÷ {plan['risk_pct']:.2f}%"
        f"；範例風險 {plan['example_risk_usdt']:.0f} USDT → "
        f"名目約 {plan['example_notional_usdt']:,.0f} USDT",
        '影子驗證中：本計畫只進紙上層（actionable_shadow）'
        '結算，不下真單；累積 40 筆結算後照預先登記規則'
        '評估（平均淨 R>0 且勝率>=40% 討論升級，'
        '平均淨 R<-0.30 討論停用）。',
        '僅供研究，不自動下單。',
    ]
    return '\n'.join(lines)


# --- 觸發攝取 -------------------------------------------------------------
def _table_exists(conn, name):
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,)).fetchone()
    return row is not None


def _record_event(conn, source, source_id, channel, symbol, inst_id,
                  trigger_ts, trigger_price, ref_level, ref_low,
                  ema50, metrics, now_ms):
    cur = conn.execute(
        'INSERT OR IGNORE INTO actionable_events '
        '(source,source_id,channel,symbol,inst_id,direction,'
        'trigger_ts,trigger_price,ref_level,ref_low,ema50,'
        'quality_bonus,detail,created_at) '
        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (source, int(source_id), channel, base_symbol(symbol),
         inst_id or inst_id_for(symbol), DIRECTION_LONG,
         int(trigger_ts), trigger_price, ref_level, ref_low, ema50,
         quality_bonus(channel, metrics),
         json.dumps(metrics or {}, ensure_ascii=False, default=str),
         int(now_ms)))
    if not cur.rowcount:
        return None
    event_id = cur.lastrowid
    # 同標的同通道已有待確認者不重複建 pending（事件照記，
    # 供共振評分）；避免同一波觸發灌爆待確認池。
    dup = conn.execute(
        "SELECT 1 FROM actionable_pending WHERE symbol=? AND "
        "channel=? AND status='PENDING'",
        (base_symbol(symbol), channel)).fetchone()
    if dup is None:
        conn.execute(
            'INSERT INTO actionable_pending '
            '(event_id,channel,symbol,inst_id,direction,trigger_ts,'
            'trigger_price,ref_level,ref_low,ema50,status,'
            'created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,'
            "'PENDING',?,?)",
            (event_id, channel, base_symbol(symbol),
             inst_id or inst_id_for(symbol), DIRECTION_LONG,
             int(trigger_ts), trigger_price, ref_level, ref_low,
             ema50, int(now_ms), int(now_ms)))
    return event_id


def ingest_triggers(conn, now_ms=None):
    """從既有觸發表攝取共振窗內的觸發進事件池＋待確認池。
    回傳新攝取事件數。來源表不存在（通道停用）自動跳過。"""
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    since = int(now_ms - ACTIONABLE_RESONANCE_WINDOW_H * 3600 * 1000)
    new_events = 0
    if _table_exists(conn, 'early_breakout_log'):
        rows = conn.execute(
            'SELECT id,symbol,trigger_ts,trigger_close,'
            'breakout_level,base_low,rvol,trend_class,ema50_1h '
            'FROM early_breakout_log WHERE trigger_ts>=?',
            (since,)).fetchall()
        for (rid, symbol, ts, close, level, base_low, rvol,
             trend_class, ema50) in rows:
            eid = _record_event(
                conn, 'early_breakout_log', rid, 'early_breakout',
                symbol, inst_id_for(symbol), ts, close, level,
                base_low, ema50,
                {'rvol': rvol, 'trend_class': trend_class}, now_ms)
            new_events += 1 if eid else 0
    if _table_exists(conn, 'velocity_triggers'):
        rows = conn.execute(
            'SELECT id,symbol,inst_id,trigger_type,trigger_ts,'
            'trigger_close,change_5m_pct,rvol_5m,change_15m_pct,'
            'rvol_15m,ema50_dist_pct,low_24h,rebound_pct '
            'FROM velocity_triggers WHERE trigger_ts>=?',
            (since,)).fetchall()
        for (rid, symbol, inst_id, ttype, ts, close, chg5, rvol5,
             chg15, rvol15, ema_dist, low24h, rebound) in rows:
            ema50 = None
            if close and ema_dist is not None:
                ema50 = close / (1 + ema_dist / 100.0)
            if ttype == 'capitulation':
                eid = _record_event(
                    conn, 'velocity_triggers', rid, 'capitulation',
                    symbol, inst_id, ts, close, low24h, low24h, ema50,
                    {'rvol_5m': rvol5, 'rebound_pct': rebound}, now_ms)
            else:
                # 觸發區下緣估計：觸發收盤回推 15m（或 5m）漲幅
                # 起點；參考低點再下 1% 緩衝。
                chg = chg15 if chg15 is not None else chg5
                zone = (close / (1 + chg / 100.0)
                        if close and chg is not None else close)
                eid = _record_event(
                    conn, 'velocity_triggers', rid, 'velocity',
                    symbol, inst_id, ts, close, zone,
                    zone * 0.99 if zone else None, ema50,
                    {'rvol_5m': rvol5, 'rvol_15m': rvol15,
                     'change_15m_pct': chg15}, now_ms)
            new_events += 1 if eid else 0
    if _table_exists(conn, 'accum_alerts'):
        rows = conn.execute(
            'SELECT id,symbol,inst_id,alert_ts,price,score,'
            'range_width_24h_pct,ema50_dist_pct '
            'FROM accum_alerts WHERE alert_ts>=? AND notified=1',
            (since,)).fetchall()
        for (rid, symbol, inst_id, ts, price, score, range_w,
             ema_dist) in rows:
            ema50 = None
            if price and ema_dist is not None:
                ema50 = price / (1 + ema_dist / 100.0)
            # 快照未存壓縮區間高低點：突破門檻用觸發價+0.5%
            # 代理，參考低點用觸發價-(區間寬度/2) 代理，
            # 區間寬度缺值時 -3%。限制寫入 CHANGES.md。
            ref_level = price * 1.005 if price else None
            half = (range_w / 2.0 / 100.0) if range_w else 0.03
            ref_low = price * (1 - half) if price else None
            eid = _record_event(
                conn, 'accum_alerts', rid, 'accumulation',
                symbol, inst_id, ts, price, ref_level, ref_low,
                ema50, {'score': score}, now_ms)
            new_events += 1 if eid else 0
    conn.commit()
    return new_events


# --- 共振查詢與冷卻 ---------------------------------------------------------
def resonance_events(conn, symbol, direction, now_ms):
    since = int(now_ms - ACTIONABLE_RESONANCE_WINDOW_H * 3600 * 1000)
    rows = conn.execute(
        'SELECT channel,quality_bonus,trigger_ts FROM '
        'actionable_events WHERE symbol=? AND direction=? AND '
        'trigger_ts>=? ORDER BY trigger_ts',
        (base_symbol(symbol), direction, since)).fetchall()
    return [{'channel': c, 'quality_bonus': q, 'trigger_ts': t}
            for c, q, t in rows]


def a_cooldown_ok(conn, symbol, now_ms):
    row = conn.execute(
        "SELECT MAX(confirm_ts) FROM actionable_plans "
        "WHERE symbol=? AND grade='A' AND notified=1",
        (base_symbol(symbol),)).fetchone()
    last = row[0] if row else None
    if last is None:
        return True
    return now_ms - int(last) >= ACTIONABLE_A_COOLDOWN_H * 3600 * 1000


# --- 待確認處理 -------------------------------------------------------------
def process_pending(conn, fetch_bars, notify_plan=None, now_ms=None,
                    paper_open=None, logger=None, fetch_price=None,
                    fetch_daily_bars=None, fetch_hourly_bars=None,
                    record_trend_volatility=True,
                    record_bottom_box=True):
    """處理待確認池：抓 15m K 線→確認判定→共振評分→分級。

    fetch_bars(inst_id) 回傳已收盤 15m K 線 dict 列表。
    fetch_price(inst_id) 回傳推播前即時價（A 級守門用；
    未提供時以最新一根已收盤 15m 收盤價代理）。
    fetch_daily_bars(inst_id) 回傳已收盤日線 dict 列表（日線
    結構影子記錄用；未提供或失敗時五欄存 NULL，不影響流程）。
    notify_plan(text, plan, pending) 回傳是否送達（A 級才呼叫；
    worker 負責附倉位框圖與 fallback）。
    paper_open(conn, plan, pending) 回傳 paper_trade_id 或 None
    （A 級且送達後呼叫；預設用 paper_exec 獨立 tier）。
    回傳 summary dict。
    """
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    summary = {'confirmed_a': [], 'confirmed_b': [], 'expired': [],
               'invalidated': [], 'waiting': 0, 'suppressed_cooldown': [],
               'suppressed_stale': []}
    rows = conn.execute(
        "SELECT id,event_id,channel,symbol,inst_id,direction,"
        "trigger_ts,trigger_price,ref_level,ref_low,ema50 "
        "FROM actionable_pending WHERE status='PENDING' "
        "ORDER BY trigger_ts").fetchall()
    bars_cache = {}
    for row in rows:
        (pid, _eid, channel, symbol, inst_id, direction, trigger_ts,
         trigger_price, ref_level, ref_low, ema50) = row
        pending = {'id': pid, 'channel': channel, 'symbol': symbol,
                   'inst_id': inst_id, 'direction': direction,
                   'trigger_ts': trigger_ts,
                   'trigger_price': trigger_price,
                   'ref_level': ref_level, 'ref_low': ref_low,
                   'ema50': ema50}
        # 逾確認窗且 K 線抓不到時也要作廢，避免 pending 永久堆積：
        # 以時間判定（觸發後 > CONFIRM_BARS 根 + 1 根緩衝）。
        hard_deadline = (int(trigger_ts)
                         + (ACTIONABLE_CONFIRM_BARS + 1) * CANDLE_MS)
        try:
            if inst_id not in bars_cache:
                bars_cache[inst_id] = fetch_bars(inst_id) or []
            bars = bars_cache[inst_id]
        except Exception:
            bars = []
            if logger:
                logger.warning('actionable fetch bars failed %s', symbol)
        result = evaluate_confirmation(pending, bars)
        if result['status'] == 'WAITING' and now_ms > hard_deadline:
            result = {'status': 'EXPIRED', 'confirm_ts': now_ms,
                      'confirm_close': None,
                      'reason': '逾確認窗且 K 線不足，作廢'}
        if result['status'] == 'WAITING':
            summary['waiting'] += 1
            continue
        if result['status'] in ('EXPIRED', 'INVALIDATED'):
            conn.execute(
                'UPDATE actionable_pending SET status=?,grade=?,'
                'confirm_ts=?,confirm_close=?,updated_at=? WHERE id=?',
                (result['status'], 'B', result['confirm_ts'],
                 result['confirm_close'], int(now_ms), pid))
            conn.commit()
            key = ('expired' if result['status'] == 'EXPIRED'
                   else 'invalidated')
            summary[key].append(symbol)
            if logger:
                logger.info('actionable %s %s channel=%s reason=%s',
                            result['status'].lower(), symbol, channel,
                            result['reason'])
            continue
        # CONFIRMED：共振評分與分級。
        events = resonance_events(conn, symbol, direction, now_ms)
        score, channels = resonance_score(events)
        grade = grade_for(score, confirmed=True)
        if grade == 'A' and not a_cooldown_ok(conn, symbol, now_ms):
            grade = 'B'
            summary['suppressed_cooldown'].append(symbol)
            if logger:
                logger.info('actionable A suppressed by cooldown %s '
                            'score=%.0f', symbol, score)
        entry = result['confirm_close']
        stop = plan_stop_for(pending, entry)
        plan = build_plan(symbol, direction, entry, stop)
        if plan is None:
            conn.execute(
                'UPDATE actionable_pending SET status=?,grade=?,'
                'score=?,confirm_ts=?,confirm_close=?,updated_at=? '
                'WHERE id=?',
                ('INVALIDATED', 'B', score, result['confirm_ts'],
                 entry, int(now_ms), pid))
            conn.commit()
            summary['invalidated'].append(symbol)
            continue
        # 影子特徵：只用確認根（含）以前的已收盤 K 線，
        # 與計畫基準同一切面；只記錄，不影響分級與推播。
        _shadow = shadow_features_from_bars(
            [b for b in bars
             if int(b.get('close_ms', 0)) <= int(result['confirm_ts'])])
        plan.update(_shadow)
        # ADX＋布林寬度（2026-12-31）：15m 用確認根（含）以前
        # 已收盤 K 線（同一切面），1h 由 fetch_hourly_bars 注入
        # 並以 confirm_ts 切面過濾；只記錄，不影響分級與推播。
        if record_trend_volatility:
            try:
                _hourly = None
                if fetch_hourly_bars is not None:
                    _hourly = [b for b in
                               (fetch_hourly_bars(inst_id) or [])
                               if int(b.get('close_ms', 0))
                               <= int(result['confirm_ts'])]
                plan.update(trend_volatility_from_bars(
                    [b for b in bars
                     if int(b.get('close_ms', 0))
                     <= int(result['confirm_ts'])], _hourly))
            except Exception:
                if logger:
                    logger.warning(
                        'actionable trend volatility failed %s', symbol)
        # 日線結構（2026-12-31）：只用確認時點前已收盤的日線
        # （as_of_ms=confirm_ts，防未來函數），阻力/支撐距離
        # 以計畫進場價為基準；只記錄，不影響分級與推播。
        if fetch_daily_bars is not None:
            _daily_bars = None
            try:
                _daily_bars = fetch_daily_bars(inst_id) or []
                plan.update(daily_structure_from_bars(
                    _daily_bars,
                    current_price=entry,
                    as_of_ms=int(result['confirm_ts'])))
            except Exception:
                if logger:
                    logger.warning(
                        'actionable daily structure failed %s', symbol)
            # 底部箱體分形（2027-01-02）：同一份已收盤日線、
            # 同一切面（as_of_ms=confirm_ts），觸發距離以計畫
            # 進場價為基準；只記錄，不影響分級與推播。
            if record_bottom_box and _daily_bars is not None:
                try:
                    plan.update(bottom_box_from_bars(
                        _daily_bars,
                        current_price=entry,
                        as_of_ms=int(result['confirm_ts'])))
                except Exception:
                    if logger:
                        logger.warning(
                            'actionable bottom box failed %s', symbol)
        plan.update({'grade': grade, 'score': score,
                     'channels': channels, 'inst_id': inst_id,
                     'confirm_ts': result['confirm_ts'],
                     'trigger_ts': int(trigger_ts),
                     'confirm_reason': result['reason']})
        # 進場過期守門：A 級候選推播前驗證確認新鮮度與現價
        # 偏離；不過降 B 級記 entry_stale，不推播、不開紙上
        # 倉、不消耗冷卻（notified=0）。不重算進場區，保紙上
        # 結算與推播計畫一致、樣本乾淨。
        guard = None
        if grade == 'A':
            live_price = None
            if fetch_price is not None:
                try:
                    live_price = fetch_price(inst_id)
                except Exception:
                    live_price = None
                    if logger:
                        logger.warning(
                            'actionable fetch price failed %s', symbol)
            elif bars:
                live_price = max(bars, key=lambda b: b['close_ms'])['close']
            guard = stale_guard(plan, live_price,
                                result['confirm_ts'], now_ms)
            plan.update({'live_price': guard['live_price'],
                         'deviation_pct': guard['deviation_pct'],
                         'reason_code': guard['reason_code']})
            if not guard['ok']:
                grade = 'B'
                plan['grade'] = 'B'
                summary['suppressed_stale'].append(symbol)
                if logger:
                    logger.info(
                        'actionable A suppressed entry_stale %s '
                        'detail=%s age_min=%.1f deviation_pct=%s '
                        'beyond_zone_pct=%s threshold_pct=%.2f',
                        symbol, guard['detail'], guard['age_min'],
                        guard['deviation_pct'],
                        guard['beyond_zone_pct'],
                        guard['threshold_pct'])
        cur = conn.execute(
            'INSERT INTO actionable_plans '
            '(symbol,inst_id,direction,grade,score,channels,entry,'
            'entry_zone_low,entry_zone_high,stop,tp1,tp2,risk_pct,'
            'confirm_ts,notified,paper_trade_id,created_at,'
            'reason_code,live_price,deviation_pct,trigger_ts,'
            'rsi_divergence,rsi_div_strength,rsi_div_extreme_pct,'
            'liq_proxy_source,liq_proxy_above_pct,'
            'liq_proxy_below_pct,liq_proxy_above_share,'
            'liq_proxy_below_share,'
            'daily_macd_state,daily_macd_hist_pct,'
            'daily_resistance_pct,daily_support_pct,daily_trend,'
            'adx_15m,adx_1h,bbw_pct_15m,bbw_percentile_15m,'
            'bottom_box_source,box_state,box_top_pct,'
            'box_bottom_pct,box_width_pct,box_position_pct,'
            'box_days,desc_trendline_pct,breakout_trigger_pct) '
            'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (symbol, inst_id, direction, grade, score,
             ','.join(channels), plan['entry'],
             plan['entry_zone_low'], plan['entry_zone_high'],
             plan['stop'], plan['tp1'], plan['tp2'],
             plan['risk_pct'], int(result['confirm_ts']), 0, None,
             int(now_ms), plan.get('reason_code'),
             plan.get('live_price'), plan.get('deviation_pct'),
             int(trigger_ts),
             plan.get('rsi_divergence'),
             plan.get('rsi_div_strength'),
             plan.get('rsi_div_extreme_pct'),
             plan.get('liq_proxy_source') or 'unavailable',
             plan.get('liq_proxy_above_pct'),
             plan.get('liq_proxy_below_pct'),
             plan.get('liq_proxy_above_share'),
             plan.get('liq_proxy_below_share'),
             plan.get('daily_macd_state'),
             plan.get('daily_macd_hist_pct'),
             plan.get('daily_resistance_pct'),
             plan.get('daily_support_pct'),
             plan.get('daily_trend'),
             plan.get('adx_15m'), plan.get('adx_1h'),
             plan.get('bbw_pct_15m'),
             plan.get('bbw_percentile_15m'),
             plan.get('bottom_box_source') or 'unavailable',
             plan.get('box_state'),
             plan.get('box_top_pct'),
             plan.get('box_bottom_pct'),
             plan.get('box_width_pct'),
             plan.get('box_position_pct'),
             plan.get('box_days'),
             plan.get('desc_trendline_pct'),
             plan.get('breakout_trigger_pct')))
        plan_id = cur.lastrowid
        plan['id'] = plan_id
        conn.execute(
            'UPDATE actionable_pending SET status=?,grade=?,score=?,'
            'confirm_ts=?,confirm_close=?,plan_id=?,updated_at=? '
            'WHERE id=?',
            ('CONFIRMED', grade, score, result['confirm_ts'], entry,
             plan_id, int(now_ms), pid))
        conn.commit()
        if grade != 'A':
            summary['confirmed_b'].append(symbol)
            if logger:
                logger.info('actionable confirmed B %s channel=%s '
                            'score=%.0f channels=%s', symbol, channel,
                            score, ','.join(channels))
            continue
        # A 級：即時推播（附圖由 worker callback 處理），送達後
        # 才開紙上倉並消耗冷卻（notified=1）。
        text = build_plan_message(plan, score, channels,
                                  result['reason'])
        delivered = False
        if notify_plan is not None:
            try:
                delivered = bool(notify_plan(text, plan, pending))
            except Exception:
                delivered = False
                if logger:
                    logger.warning('actionable A notify failed %s',
                                   symbol)
        paper_trade_id = None
        if delivered:
            opener = paper_open or _default_paper_open
            try:
                paper_trade_id = opener(conn, plan, pending)
            except Exception:
                paper_trade_id = None
                if logger:
                    logger.warning('actionable paper open failed %s',
                                   symbol)
        conn.execute(
            'UPDATE actionable_plans SET notified=?,paper_trade_id=? '
            'WHERE id=?',
            (1 if delivered else 0, paper_trade_id, plan_id))
        conn.commit()
        summary['confirmed_a'].append(symbol)
        if logger:
            logger.info('actionable confirmed A %s score=%.0f '
                        'channels=%s notified=%s paper_trade=%s',
                        symbol, score, ','.join(channels), delivered,
                        paper_trade_id)
    return summary


def _default_paper_open(conn, plan, pending):
    """A 級計畫進紙上層獨立 tier（actionable_shadow）。
    風控阻擋（單日停手／同方向上限等）回 None 並由 paper_exec
    記 attempt；不影響推播本身。"""
    import paper_exec
    r = {'direction': plan['direction'], 'price': plan['entry'],
         'stop': plan['stop'], 'target': plan['tp2'],
         't': int(plan['confirm_ts']), 'candle': None,
         'funding': None}
    paper_plan = paper_exec.plan_paper_trade(
        conn, 'OKX', plan['inst_id'], r,
        tier=paper_exec.TIER_ACTIONABLE)
    if not paper_plan.get('executable'):
        return None
    return paper_exec.open_paper_trade(
        conn, 'OKX', plan['inst_id'], r, paper_plan,
        tier=paper_exec.TIER_ACTIONABLE)


def run_actionable_cycle(conn, fetch_bars, notify_plan=None,
                         now_ms=None, logger=None, fetch_price=None,
                         fetch_daily_bars=None, fetch_hourly_bars=None,
                         record_trend_volatility=True,
                         record_bottom_box=True):
    """一輪：攝取觸發→處理待確認。回傳 summary。"""
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    ingested = ingest_triggers(conn, now_ms=now_ms)
    summary = process_pending(conn, fetch_bars,
                              notify_plan=notify_plan,
                              now_ms=now_ms, logger=logger,
                              fetch_price=fetch_price,
                              fetch_daily_bars=fetch_daily_bars,
                              fetch_hourly_bars=fetch_hourly_bars,
                              record_trend_volatility=
                              record_trend_volatility,
                              record_bottom_box=record_bottom_box)
    summary['ingested'] = ingested
    if logger and (ingested or summary['confirmed_a']
                   or summary['confirmed_b'] or summary['expired']
                   or summary['invalidated']):
        logger.info('actionable cycle ingested=%s A=%s B=%s '
                    'expired=%s invalidated=%s waiting=%s',
                    ingested, summary['confirmed_a'],
                    summary['confirmed_b'], summary['expired'],
                    summary['invalidated'], summary['waiting'])
    return summary


# --- B 級摘要與評估 ---------------------------------------------------------
def b_digest_line(conn, now_ms=None, hours=1):
    """每小時狀態摘要一行：近 hours 小時 B 級確認與待確認數。
    無資料回空字串，狀態訊息逐字不變。"""
    try:
        if now_ms is None:
            now_ms = int(time.time() * 1000)
        since = int(now_ms - hours * 3600 * 1000)
        rows = conn.execute(
            "SELECT symbol,score,reason_code FROM actionable_plans "
            "WHERE grade='B' AND confirm_ts>=? ORDER BY confirm_ts",
            (since,)).fetchall()
        pending = conn.execute(
            "SELECT COUNT(*) FROM actionable_pending "
            "WHERE status='PENDING'").fetchone()[0]
        if not rows and not pending:
            return ''
        parts = [(f'{s}({score:.0f}分'
                  + (',entry_stale' if rc == 'entry_stale' else '')
                  + ')') if score is not None else s
                 for s, score, rc in rows]
        line = '🎯 可操作計畫（影子）：'
        line += ('近1h B級確認 ' + ('、'.join(parts) if parts else '無'))
        line += f'｜待確認 {pending}'
        return line
    except Exception:
        return ''


def evaluation_status(conn):
    """預先登記評估狀態：讀紙上 actionable_shadow 已結算筆數、
    平均淨 R、勝率，依寫死門檻給判定（未滿 40 筆不下結論）。"""
    try:
        rows = conn.execute(
            "SELECT net_r FROM paper_trades WHERE tier='actionable_shadow' "
            "AND status='CLOSED'").fetchall()
    except sqlite3.Error:
        rows = []
    rs = [r[0] or 0.0 for r in rows]
    n = len(rs)
    mean_r = sum(rs) / n if n else None
    win_rate = (sum(1 for r in rs if r > 0) / n) if n else None
    if n < ACTIONABLE_EVAL_SETTLED_MIN:
        verdict = (f'樣本累積中（{n}/{ACTIONABLE_EVAL_SETTLED_MIN}），'
                   '未滿不下結論')
    elif mean_r is not None and mean_r < ACTIONABLE_EVAL_DISABLE_MEAN_R:
        verdict = '平均淨 R 低於停用門檻，討論停用'
    elif (mean_r is not None and mean_r > ACTIONABLE_EVAL_MEAN_R_MIN
          and win_rate is not None
          and win_rate >= ACTIONABLE_EVAL_WIN_RATE_MIN):
        verdict = '達升級討論門檻（仍須全成本回測與使用者定案）'
    else:
        verdict = '未達升級門檻，維持影子或討論收緊'
    return {'settled': n, 'mean_r': mean_r, 'win_rate': win_rate,
            'verdict': verdict}


def build_actionable_review_section(conn, now_ms=None, days=7):
    """週檢討附加段。無任何計畫紀錄時回空字串。"""
    try:
        total = conn.execute(
            'SELECT COUNT(*) FROM actionable_plans').fetchone()[0]
        if not total:
            return ''
        if now_ms is None:
            now_ms = int(time.time() * 1000)
        since = int(now_ms - days * 24 * 3600 * 1000)
        grades = dict(conn.execute(
            'SELECT grade,COUNT(*) FROM actionable_plans '
            'WHERE confirm_ts>=? GROUP BY grade', (since,)).fetchall())
        expired = conn.execute(
            "SELECT COUNT(*) FROM actionable_pending "
            "WHERE status IN ('EXPIRED','INVALIDATED') AND "
            "updated_at>=?", (since,)).fetchone()[0]
        ev = evaluation_status(conn)
        lines = ['🎯 可操作計畫層（影子驗證）',
                 f"本週確認 A 級 {grades.get('A', 0)} 筆｜"
                 f"B 級 {grades.get('B', 0)} 筆｜"
                 f'逾時/失效作廢 {expired} 筆']
        if ev['settled']:
            lines.append(
                f"紙上 actionable_shadow 累計結算 {ev['settled']} 筆｜"
                f"平均淨 {ev['mean_r']:+.2f}R｜"
                f"勝率 {ev['win_rate']:.0%}")
        lines.append(f"預先登記評估：{ev['verdict']}"
                     '（40 筆結算後判定；平均淨 R>0 且勝率>=40% '
                     '討論升級，平均淨 R<-0.30 討論停用）。')
        return '\n'.join(lines)
    except Exception:
        return ''
