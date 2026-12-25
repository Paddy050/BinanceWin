"""BinanceWin 早期突破觀察通知（2026-12-19 使用者批准，影子量測）。

定位：主掃描的 15m 嚴格評分要多重確認同時成立才給分，築底
突破初期條件未湊齊、等湊齊時價格已噴出並觸發「避免追價」；
爆發通道（RADAR56）Stage 1 又要求 24h 漲幅 >= +20%，設計上
就是等噴完才確認。2026-12-19 WLD 事件即為例證：12/18 築底
0.2184-0.2296，12/19 02:00 收盤 0.2276 突破前 4h 高點且
RVOL 1.97（離底僅 +4.2%），雷達 15:00 才列為觀察候選，
當時約 0.265（+21%）。

本層只做「早期觀察通知＋量測」，不是進場訊號：
- 觸發（全部須成立，只用已收盤 15m K 線）：
  最新收盤 > 前 16 根（4h）最高價；RVOL >= 1.8（最新根
  quote_volume / 前 96 根中位數）；觸發時 24h 漲幅 < +15%
  （已噴出的不再重複提醒）。壓縮背景（ATR14 百分位、區間
  寬度）只記錄不設門檻，供日後分析壓縮是否預測成功。
- 觸發即發 Telegram 觀察通知（附 1h 圖，失敗退回純文字），
  並寫入 early_breakout_log；同標的 12 小時冷卻。
- 每輪掃描以同一份已收盤 K 線更新結果：觸發後 +4h/+12h/
  +24h 的最大有利／不利幅度（MFE/MAE），以及「+5% 是否先
  於 -3% 觸及」（逐根以高低價判先後，同根同時觸及標記
  ambiguous）。24h 窗口走完才定案（finalized）。
- 不開紙上倉、不影響 v2 強訊號／候選層／保底任何門檻。
  累積 100 次觸發後以命中率與 MFE/MAE 中位數評估，再與
  使用者討論是否升級；本模組不自動升級任何東西。

順勢／逆勢分組與逆勢通知過濾（2026-12-22 使用者定案）：
40 次評估結果整體命中 5/40、順勢 5/33（15.2%）、逆勢
0/7（24h 中位 MAE -20.44%），使用者定案「過濾逆勢通知
（繼續影子記錄），順勢延長到 100 次再判」。分組定義沿用
2026-12-20 預先登記：以觸發時刻之前最後一根已收盤 1h
K 線的 EMA50（SMA50 種子、k=2/51）為準，trigger_close
>= EMA50 為順勢、< EMA50 為逆勢，只用已收盤 K 線。
逆勢觸發照常寫入 early_breakout_log、照常追蹤 MFE/MAE
與命中旗標（完整樣本供後續評估）。2026-12-25 100 次
評估（整體命中 22/100、順勢 8/61、逆勢 14/39）後
使用者定案「恢復逆勢通知，關閉過濾」：過濾預設關閉，
逆勢觸發照常發 Telegram；env 重新開啟時逆勢不發通知、
notify_suppressed=1 標記之，worker log 印一行
「counter-trend filtered（逆勢過濾，通知已抑制）」含
標的、觸發價、EMA50 與距離 %，可由 log 證明過濾生效。
EMA50 資料不足（已收盤 1h 根數 < 60 或抓取失敗）時分組
為 unknown，視同順勢照常通知（fail-open，不靜默吞通知），
log 標記 ema50_missing。

環境變數：
- EARLY_BREAKOUT_ENABLED：1 啟用（預設），0 時 worker
  不建表、不評估、不通知，行為與本層上線前一致。
- EARLY_BREAKOUT_RVOL_MIN：RVOL 門檻（預設 1.8）。
- EARLY_BREAKOUT_MAX_24H_PCT：24h 漲幅上限 %（預設 15.0）。
- EARLY_BREAKOUT_COOLDOWN_HOURS：同標的冷卻小時（預設 12）。
- EARLY_BREAKOUT_FILTER_COUNTER_TREND：逆勢通知過濾，
  預設關閉（2026-12-25 定案恢復逆勢通知）；設
  1/true/yes/on 重新開啟過濾（分組仍照常計算與記錄）。

本模組只有標準函式庫，不做網路、不送 Telegram（worker
負責抓 1h K 線、發送時機與圖表）。
"""
import math
import os
import statistics
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

TZ_TW = ZoneInfo('Asia/Taipei')

__all__ = [
    'EARLY_BREAKOUT_ENABLED', 'EARLY_BREAKOUT_RVOL_MIN',
    'EARLY_BREAKOUT_MAX_24H_PCT', 'EARLY_BREAKOUT_COOLDOWN_HOURS',
    'EARLY_BREAKOUT_FILTER_COUNTER_TREND',
    'BREAKOUT_LOOKBACK', 'RVOL_LOOKBACK', 'MIN_CANDLES',
    'HIT_UP_PCT', 'HIT_DOWN_PCT', 'HORIZONS_H',
    'EMA50_PERIOD', 'EMA50_MIN_BARS',
    'TREND', 'COUNTER_TREND', 'TREND_UNKNOWN',
    'init_early_breakout', 'evaluate_early_breakout',
    'classify_trend', 'should_notify_early_breakout',
    'trend_label', 'trend_line',
    'early_breakout_cooldown_ok', 'record_early_breakout_trigger',
    'update_early_breakout_outcomes', 'open_early_breakout_symbols',
    'build_early_breakout_message', 'build_early_breakout_review_section',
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
    value = raw.strip().lower()
    if value in ('1', 'true', 'yes', 'on'):
        return True
    if value in ('0', 'false', 'no', 'off'):
        return False
    return bool(default)


EARLY_BREAKOUT_ENABLED = os.getenv('EARLY_BREAKOUT_ENABLED', '1') == '1'
EARLY_BREAKOUT_RVOL_MIN = _env_float('EARLY_BREAKOUT_RVOL_MIN', 1.8)
EARLY_BREAKOUT_MAX_24H_PCT = _env_float('EARLY_BREAKOUT_MAX_24H_PCT', 15.0)
EARLY_BREAKOUT_COOLDOWN_HOURS = max(
    0, _env_int('EARLY_BREAKOUT_COOLDOWN_HOURS', 12))
# 逆勢通知過濾：2026-12-22 定案預設開啟，2026-12-25
# 100 次評估（逆勢 14/39 優於順勢 8/61）後使用者定案
# 「恢復逆勢通知，關閉過濾」，預設改關閉；env 設
# 1/true/yes/on 可重新開啟（逆勢只影子記錄不發 Telegram）。
EARLY_BREAKOUT_FILTER_COUNTER_TREND = _env_bool(
    'EARLY_BREAKOUT_FILTER_COUNTER_TREND', False)

# 順勢／逆勢分組（2026-12-20 預先登記定義）：1h EMA50，
# SMA50 種子、k=2/51；已收盤 1h 根數至少 60 才分組
# （與 20/40 次評估重建腳本的門檻一致），不足為 unknown。
EMA50_PERIOD = 50
EMA50_MIN_BARS = 60
TREND = 'trend'
COUNTER_TREND = 'counter_trend'
TREND_UNKNOWN = 'unknown'
_TREND_LABELS = {TREND: '順勢', COUNTER_TREND: '逆勢',
                 TREND_UNKNOWN: '未分類'}


def trend_label(trend_class):
    """分組代碼 → 中文標籤（未知代碼與 None 一律未分類）。"""
    return _TREND_LABELS.get(trend_class, '未分類')

BREAKOUT_LOOKBACK = 16          # 前 16 根 15m = 4h 區間
RVOL_LOOKBACK = 96              # 前 96 根 15m = 24h 量能基準
MIN_CANDLES = RVOL_LOOKBACK + 1  # 觸發根 + 前 96 根 = 97
ATR_PERIOD = 14
HIT_UP_PCT = 5.0                # 命中定義：先觸及 +5%
HIT_DOWN_PCT = -3.0             # 命中定義：先觸及 -3% 為未命中
HORIZONS_H = (4, 12, 24)
CANDLE_MS = 15 * 60 * 1000

_CREATE_SQL = """
CREATE TABLE IF NOT EXISTS early_breakout_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    trigger_ts INTEGER NOT NULL,
    trigger_close REAL NOT NULL,
    breakout_level REAL NOT NULL,
    base_low REAL NOT NULL,
    rvol REAL NOT NULL,
    change_24h_pct REAL NOT NULL,
    atr_pctile REAL,
    base_width_pct REAL,
    trend_class TEXT,
    ema50_1h REAL,
    ema50_dist_pct REAL,
    notified INTEGER NOT NULL DEFAULT 0,
    notify_suppressed INTEGER NOT NULL DEFAULT 0,
    mfe_4h_pct REAL,
    mae_4h_pct REAL,
    mfe_12h_pct REAL,
    mae_12h_pct REAL,
    mfe_24h_pct REAL,
    mae_24h_pct REAL,
    hit_5_before_3 INTEGER,
    ambiguous INTEGER NOT NULL DEFAULT 0,
    finalized INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    outcome_updated_at INTEGER,
    UNIQUE(symbol, trigger_ts)
)
"""


def _finite(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def fmt_price(value):
    value = _finite(value)
    if value is None:
        return '—'
    return f'{value:.6g}'


def _closed_candles(candles, now_ms):
    """正規化 K 線輸入：只留已收盤根（close_ms < now），依
    open_ms 排序去重。進行中的 K 線永遠不進評估。欄位缺失
    或非有限數的根直接丟棄（不造假）。"""
    by_open = {}
    for row in candles or []:
        try:
            open_ms = int(row['open_ms'])
            close_ms = int(row['close_ms'])
            o = _finite(row['open'])
            h = _finite(row['high'])
            lo = _finite(row['low'])
            c = _finite(row['close'])
            qv = _finite(row['quote_volume'])
        except (KeyError, TypeError, ValueError):
            continue
        if None in (o, h, lo, c, qv) or c <= 0 or h < lo:
            continue
        if close_ms >= now_ms:
            continue
        by_open[open_ms] = {
            'open_ms': open_ms, 'close_ms': close_ms, 'open': o,
            'high': h, 'low': lo, 'close': c, 'quote_volume': qv,
        }
    return [by_open[k] for k in sorted(by_open)]


def _atr_pctile(closed):
    """最新 ATR14 在前 96 個 ATR14 值中的百分位（0~1）。

    ATR14 為 TR 的 14 根簡單平均（與 worker 影子精進的算法
    一致）。歷史不足（ATR 值 < 97 個）回傳 None，只記錄
    不設門檻，缺值不擋觸發。
    """
    trs = []
    for i, bar in enumerate(closed):
        if i == 0:
            trs.append(bar['high'] - bar['low'])
        else:
            prev_close = closed[i - 1]['close']
            trs.append(max(bar['high'] - bar['low'],
                           abs(bar['high'] - prev_close),
                           abs(bar['low'] - prev_close)))
    atrs = []
    for i in range(ATR_PERIOD - 1, len(trs)):
        atrs.append(sum(trs[i - ATR_PERIOD + 1:i + 1]) / ATR_PERIOD)
    if len(atrs) < RVOL_LOOKBACK + 1:
        return None
    latest = atrs[-1]
    prior = atrs[-RVOL_LOOKBACK - 1:-1]
    return sum(1 for v in prior if v <= latest) / len(prior)


def evaluate_early_breakout(candles, now_ms=None, rvol_min=None,
                            max_24h_pct=None):
    """評估最新已收盤根是否觸發早期突破；觸發回傳 metrics
    dict，否則 None。純函式，不寫 DB、不發通知。

    candles：mappings 序列，須含 open_ms/close_ms/open/high/
    low/close/quote_volume。now_ms 預設為現在；close_ms >=
    now_ms 的根視為進行中，一律排除。
    """
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    if rvol_min is None:
        rvol_min = EARLY_BREAKOUT_RVOL_MIN
    if max_24h_pct is None:
        max_24h_pct = EARLY_BREAKOUT_MAX_24H_PCT
    closed = _closed_candles(candles, now_ms)
    if len(closed) < MIN_CANDLES:
        return None
    latest = closed[-1]
    prior_range = closed[-BREAKOUT_LOOKBACK - 1:-1]
    breakout_level = max(b['high'] for b in prior_range)
    if latest['close'] <= breakout_level:
        return None
    prior_vol = [b['quote_volume'] for b in closed[-RVOL_LOOKBACK - 1:-1]]
    median_vol = statistics.median(prior_vol)
    if median_vol <= 0:
        return None
    rvol = latest['quote_volume'] / median_vol
    if rvol < rvol_min:
        return None
    ref_close = closed[-RVOL_LOOKBACK - 1]['close']
    if ref_close <= 0:
        return None
    change_24h_pct = (latest['close'] / ref_close - 1.0) * 100.0
    if change_24h_pct >= max_24h_pct:
        return None
    base_low = min(b['low'] for b in prior_range)
    return {
        'trigger_ts': latest['close_ms'],
        'trigger_open_ms': latest['open_ms'],
        'trigger_close': latest['close'],
        'breakout_level': breakout_level,
        'base_low': base_low,
        'rvol': rvol,
        'change_24h_pct': change_24h_pct,
        'atr_pctile': _atr_pctile(closed),
        'base_width_pct': (breakout_level - base_low)
        / latest['close'] * 100.0,
        'dist_above_base_low_pct': (latest['close'] - base_low)
        / base_low * 100.0 if base_low > 0 else None,
    }


def _ema_last(closes, period=EMA50_PERIOD):
    """EMA 最後一值：前 period 根簡單平均為種子，k=2/(period+1)
    （與 20/40 次評估重建腳本 ema_series 同算法）。"""
    if len(closes) < period:
        return None
    k = 2.0 / (period + 1)
    ema = sum(closes[:period]) / period
    for close in closes[period:]:
        ema = close * k + ema * (1.0 - k)
    return ema


def classify_trend(trigger_close, trigger_ts, hourly_candles):
    """順勢／逆勢分組（預先登記定義，純函式）。

    hourly_candles：1h K 線 mappings（須含 close_ms/close）。
    只取 close_ms <= trigger_ts 的已收盤根（觸發時刻之前
    最後一根已收盤 1h 為 EMA50 的最後一根；進行中的 1h
    永遠不進計算），依 close_ms 排序去重後算 EMA50。
    trigger_close >= EMA50 為順勢、< EMA50 為逆勢。

    已收盤根數 < EMA50_MIN_BARS（60，與評估重建一致）或
    輸入不可用時回傳 unknown、ema50_1h=None——呼叫端視同
    順勢照常通知（fail-open），不靜默吞掉通知。
    """
    unknown = {'trend_class': TREND_UNKNOWN, 'ema50_1h': None,
               'ema50_dist_pct': None, 'ema50_bars': 0}
    trigger_close = _finite(trigger_close)
    if trigger_close is None or trigger_close <= 0:
        return unknown
    by_close = {}
    for row in hourly_candles or []:
        try:
            close_ms = int(row['close_ms'])
            close = _finite(row['close'])
        except (KeyError, TypeError, ValueError):
            continue
        if close is None or close <= 0 or close_ms > int(trigger_ts):
            continue
        by_close[close_ms] = close
    closes = [by_close[k] for k in sorted(by_close)]
    if len(closes) < EMA50_MIN_BARS:
        unknown['ema50_bars'] = len(closes)
        return unknown
    ema50 = _ema_last(closes)
    if ema50 is None or ema50 <= 0:
        unknown['ema50_bars'] = len(closes)
        return unknown
    return {
        'trend_class': TREND if trigger_close >= ema50
        else COUNTER_TREND,
        'ema50_1h': ema50,
        'ema50_dist_pct': (trigger_close / ema50 - 1.0) * 100.0,
        'ema50_bars': len(closes),
    }


def should_notify_early_breakout(trend_class, filter_enabled=None):
    """是否發 Telegram 通知：逆勢且過濾開啟時抑制（只影子
    記錄）；順勢、unknown（EMA50 資料不足）一律照常通知。"""
    if filter_enabled is None:
        filter_enabled = EARLY_BREAKOUT_FILTER_COUNTER_TREND
    return not (filter_enabled and trend_class == COUNTER_TREND)


# 2026-12-22 逆勢過濾新增欄位；既有 DB 以 ALTER TABLE 補上，
# 舊列 trend_class 為 NULL（未分類）、notify_suppressed 為 0，
# 不回填、不造假（舊觸發的分組以評估重建為準）。
_MIGRATION_COLUMNS = {
    'trend_class': 'TEXT',
    'ema50_1h': 'REAL',
    'ema50_dist_pct': 'REAL',
    'notify_suppressed': 'INTEGER NOT NULL DEFAULT 0',
}


def init_early_breakout(conn):
    conn.execute(_CREATE_SQL)
    existing = {r[1] for r in conn.execute(
        'PRAGMA table_info(early_breakout_log)')}
    for column, decl in _MIGRATION_COLUMNS.items():
        if column not in existing:
            conn.execute(
                f'ALTER TABLE early_breakout_log '
                f'ADD COLUMN {column} {decl}')
    conn.execute(
        'CREATE INDEX IF NOT EXISTS idx_early_breakout_symbol '
        'ON early_breakout_log(symbol, trigger_ts)')
    conn.commit()


def early_breakout_cooldown_ok(conn, symbol, trigger_ts,
                               cooldown_hours=None):
    """同標的冷卻：距上次觸發（以觸發根收盤時間計）須達
    cooldown 小時。無歷史觸發回傳 True。"""
    if cooldown_hours is None:
        cooldown_hours = EARLY_BREAKOUT_COOLDOWN_HOURS
    row = conn.execute(
        'SELECT MAX(trigger_ts) FROM early_breakout_log WHERE symbol=?',
        (symbol,)).fetchone()
    last = row[0] if row else None
    if last is None:
        return True
    return trigger_ts - int(last) >= cooldown_hours * 3600 * 1000


def record_early_breakout_trigger(conn, symbol, metrics, notified,
                                  created_at_ms=None):
    """寫入觸發紀錄；同 (symbol, trigger_ts) 重複回傳 None
    （INSERT OR IGNORE，掃描重疊不重複記帳）。

    metrics 可帶 classify_trend 的分組欄位（trend_class、
    ema50_1h、ema50_dist_pct）與 notify_suppressed（逆勢
    過濾抑制通知時為 1，與「通知送達失敗 notified=0」
    區分）；缺欄位時存 NULL/0，不造假。"""
    if created_at_ms is None:
        created_at_ms = int(time.time() * 1000)
    cur = conn.execute(
        'INSERT OR IGNORE INTO early_breakout_log '
        '(symbol, trigger_ts, trigger_close, breakout_level, base_low, '
        'rvol, change_24h_pct, atr_pctile, base_width_pct, '
        'trend_class, ema50_1h, ema50_dist_pct, notified, '
        'notify_suppressed, created_at) '
        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (symbol, int(metrics['trigger_ts']),
         float(metrics['trigger_close']),
         float(metrics['breakout_level']), float(metrics['base_low']),
         float(metrics['rvol']), float(metrics['change_24h_pct']),
         metrics.get('atr_pctile'), metrics.get('base_width_pct'),
         metrics.get('trend_class'), metrics.get('ema50_1h'),
         metrics.get('ema50_dist_pct'),
         1 if notified else 0,
         1 if metrics.get('notify_suppressed') else 0,
         int(created_at_ms)))
    conn.commit()
    return cur.lastrowid if cur.rowcount else None


def open_early_breakout_symbols(conn):
    """尚有未定案觸發的標的（worker 據此補抓 K 線更新結果，
    即使標的已不在本輪熱門名單）。"""
    return [r[0] for r in conn.execute(
        'SELECT DISTINCT symbol FROM early_breakout_log '
        'WHERE finalized=0')]


def _horizon_outcome(subsequent, trigger_close, trigger_ts, hours):
    """單一 horizon 的 (mfe_pct, mae_pct, complete)。

    subsequent：觸發根之後的已收盤根（依時間排序）。窗口
    完整定義：已有根的 close_ms 達到 trigger_ts + hours
    （15m 對齊下即該 horizon 的最後一根已收盤）。窗口未
    完整時 mfe/mae 回傳 None（不定案、不猜測）。
    """
    end_ms = trigger_ts + hours * 3600 * 1000
    window = [b for b in subsequent if b['close_ms'] <= end_ms]
    complete = bool(subsequent) and subsequent[-1]['close_ms'] >= end_ms - 1000
    if not complete or not window:
        return None, None, False
    mfe = (max(b['high'] for b in window) / trigger_close - 1.0) * 100.0
    mae = (min(b['low'] for b in window) / trigger_close - 1.0) * 100.0
    return mfe, mae, True


def _hit_outcome(subsequent, trigger_close, trigger_ts):
    """+5% 是否先於 -3% 觸及（24h 窗口，逐根判先後）。

    回傳 (hit, ambiguous, decided)：同根高低同時觸及兩邊
    → ambiguous=1、hit=None（15m 粒度無法判先後，不猜）。
    窗口走完未觸及任一邊 → hit=0。尚未觸及且窗口未走完
    → decided=False。
    """
    end_ms = trigger_ts + 24 * 3600 * 1000
    up_level = trigger_close * (1.0 + HIT_UP_PCT / 100.0)
    down_level = trigger_close * (1.0 + HIT_DOWN_PCT / 100.0)
    for bar in subsequent:
        if bar['close_ms'] > end_ms:
            break
        up = bar['high'] >= up_level
        down = bar['low'] <= down_level
        if up and down:
            return None, 1, True
        if up:
            return 1, 0, True
        if down:
            return 0, 0, True
    complete = bool(subsequent) and subsequent[-1]['close_ms'] >= end_ms - 1000
    if complete:
        return 0, 0, True
    return None, 0, False


def update_early_breakout_outcomes(conn, symbol, candles, now_ms=None):
    """以本輪已收盤 K 線更新該標的未定案觸發的結果欄位。

    回傳有更新的列數。24h 窗口完整才 finalized=1；4h/12h
    在各自窗口完整時先填。命中判定在觸及當下即可定案
    （不必等 24h 走完），但 finalized 仍以 24h 完整為準。
    """
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    closed = _closed_candles(candles, now_ms)
    if not closed:
        return 0
    rows = conn.execute(
        'SELECT id, trigger_ts, trigger_close FROM early_breakout_log '
        'WHERE symbol=? AND finalized=0 ORDER BY trigger_ts',
        (symbol,)).fetchall()
    updated = 0
    for row_id, trigger_ts, trigger_close in rows:
        trigger_ts = int(trigger_ts)
        trigger_close = float(trigger_close)
        subsequent = [b for b in closed if b['open_ms'] >= trigger_ts]
        if not subsequent:
            continue
        fields = {}
        finalized = 0
        for hours in HORIZONS_H:
            mfe, mae, complete = _horizon_outcome(
                subsequent, trigger_close, trigger_ts, hours)
            if complete:
                fields[f'mfe_{hours}h_pct'] = mfe
                fields[f'mae_{hours}h_pct'] = mae
                if hours == 24:
                    finalized = 1
        hit, ambiguous, decided = _hit_outcome(
            subsequent, trigger_close, trigger_ts)
        if decided:
            fields['hit_5_before_3'] = hit
            fields['ambiguous'] = ambiguous
        if not fields and not finalized:
            continue
        fields['finalized'] = finalized
        fields['outcome_updated_at'] = now_ms
        assignments = ', '.join(f'{k}=?' for k in fields)
        conn.execute(
            f'UPDATE early_breakout_log SET {assignments} WHERE id=?',
            (*fields.values(), row_id))
        updated += 1
    if updated:
        conn.commit()
    return updated


def trend_line(metrics):
    """通知用趨勢分組一行；metrics 無分組欄位（舊呼叫端）
    時回傳 None，訊息維持原格式。"""
    trend_class = metrics.get('trend_class')
    if trend_class is None:
        return None
    dist = metrics.get('ema50_dist_pct')
    if trend_class == TREND_UNKNOWN or dist is None:
        return '趨勢分組：EMA50 資料不足（照常通知）'
    side = '上方' if trend_class == TREND else '下方'
    return (f'趨勢分組：{trend_label(trend_class)}'
            f'（觸發收盤在 1h EMA50 {side} {dist:+.2f}%）')


def build_early_breakout_message(symbol, metrics):
    """早期突破觀察通知（純文字版；附圖 caption 見
    signal_chart.build_early_breakout_caption）。"""
    dist = metrics.get('dist_above_base_low_pct')
    dist_text = f'+{dist:.2f}%' if dist is not None else '—'
    atr_pctile = metrics.get('atr_pctile')
    atr_text = f'{atr_pctile:.2f}' if atr_pctile is not None else '—'
    width = metrics.get('base_width_pct')
    width_text = f'{width:.2f}%' if width is not None else '—'
    lines = [
        '🔭 早期突破觀察（影子量測，非進場訊號）',
        f"{symbol}｜15m 收盤突破前 4 小時區間高點",
        f"觸發收盤 {fmt_price(metrics['trigger_close'])}"
        f"｜突破位 {fmt_price(metrics['breakout_level'])}"
        f"｜距區間低點 {dist_text}",
        f"RVOL {metrics['rvol']:.2f}×（前 96 根中位數）"
        f"｜24h 漲跌 {metrics['change_24h_pct']:+.2f}%",
        f'壓縮背景：ATR14 百分位 {atr_text}｜區間寬度 {width_text}',
    ]
    line = trend_line(metrics)
    if line:
        lines.append(line)
    lines += [
        '影子量測中：不開紙上倉、不作進場依據；累積 100 次觸發後'
        '以命中率與 MFE/MAE 評估是否升級。',
        '僅供研究，不自動下單。',
    ]
    return '\n'.join(lines)


def _tw_label(ts_ms):
    return datetime.fromtimestamp(
        ts_ms / 1000, tz=timezone.utc).astimezone(TZ_TW).strftime(
            '%m-%d %H:%M')


def build_early_breakout_review_section(conn, now_ms=None, days=7):
    """週檢討附加段「早期突破觀察（影子）」。

    本週（近 days 天）無觸發時回傳空字串，週檢討輸出與
    本層上線前逐字一致。命中率以已定案且非 ambiguous 的
    觸發為分母；MFE/MAE 中位數以已定案者計。
    """
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    since_ms = now_ms - days * 24 * 3600 * 1000
    rows = conn.execute(
        'SELECT symbol, trigger_ts, trigger_close, rvol, notified, '
        'mfe_24h_pct, mae_24h_pct, hit_5_before_3, ambiguous, finalized, '
        'trend_class, notify_suppressed '
        'FROM early_breakout_log WHERE trigger_ts>=? '
        'ORDER BY trigger_ts', (since_ms,)).fetchall()
    if not rows:
        return ''
    finalized = [r for r in rows if r[9]]
    resolved = [r for r in finalized if not r[8]]
    hits = sum(1 for r in resolved if r[7] == 1)
    ambiguous_n = sum(1 for r in rows if r[8])
    lines = ['🔭 早期突破觀察（影子量測）']
    if resolved:
        lines.append(
            f'本週觸發 {len(rows)} 次｜已定案 {len(finalized)} 次｜'
            f'+5% 先於 -3% 命中 {hits}/{len(resolved)}'
            f'（{hits / len(resolved):.0%}）｜同根模糊 {ambiguous_n} 次')
    else:
        lines.append(
            f'本週觸發 {len(rows)} 次｜已定案 {len(finalized)} 次｜'
            f'尚無可判命中率的定案觸發｜同根模糊 {ambiguous_n} 次')
    if finalized:
        mfes = [r[5] for r in finalized if r[5] is not None]
        maes = [r[6] for r in finalized if r[6] is not None]
        if mfes and maes:
            lines.append(
                f'24h 中位 MFE {statistics.median(mfes):+.2f}%｜'
                f'中位 MAE {statistics.median(maes):+.2f}%（已定案）')
    # 趨勢分組計數（2026-12-22 起記錄；更早觸發 trend_class
    # 為 NULL，計入未分類）。逆勢被過濾筆數以
    # notify_suppressed 計，與通知送達失敗區分。
    trend_n = sum(1 for r in rows if r[10] == TREND)
    counter_n = sum(1 for r in rows if r[10] == COUNTER_TREND)
    suppressed_n = sum(1 for r in rows if r[11])
    unclassified_n = len(rows) - trend_n - counter_n
    lines.append(
        f'趨勢分組：順勢 {trend_n} 次｜逆勢 {counter_n} 次'
        f'（通知已過濾 {suppressed_n} 次）｜未分類 {unclassified_n} 次')
    for r in rows:
        symbol, trigger_ts, trigger_close, rvol = r[0], r[1], r[2], r[3]
        if r[8]:
            outcome = '同根模糊（先後不可判）'
        elif r[7] == 1:
            outcome = '命中（+5% 先）' if r[9] else '命中（+5% 先，24h 追蹤中）'
        elif r[7] == 0 and r[9]:
            outcome = '未命中'
        elif r[7] == 0:
            outcome = '未命中（-3% 先，24h 追蹤中）'
        else:
            outcome = '追蹤中'
        detail = ''
        if r[9] and r[5] is not None and r[6] is not None:
            detail = f'｜MFE24 {r[5]:+.2f}% MAE24 {r[6]:+.2f}%'
        tag = ''
        if r[10] in (TREND, COUNTER_TREND):
            tag = f'｜{trend_label(r[10])}'
            if r[11]:
                tag += '（通知已過濾）'
        lines.append(
            f'- {_tw_label(int(trigger_ts))} {symbol} '
            f'收盤 {fmt_price(trigger_close)} RVOL {float(rvol):.2f}×'
            f'{tag} → {outcome}{detail}')
    lines.append('影子量測：累積 100 次觸發後評估命中率，再討論是否升級。')
    return '\n'.join(lines)
