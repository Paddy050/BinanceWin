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
  累積 20 次觸發後以命中率與 MFE/MAE 中位數評估，再與
  使用者討論是否升級；本模組不自動升級任何東西。

EARLY_BREAKOUT_ENABLED=0 時 worker 不建表、不評估、不通知，
行為與本層上線前一致。本模組只有標準函式庫，不做網路、
不送 Telegram（worker 負責發送時機與圖表）。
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
    'BREAKOUT_LOOKBACK', 'RVOL_LOOKBACK', 'MIN_CANDLES',
    'HIT_UP_PCT', 'HIT_DOWN_PCT', 'HORIZONS_H',
    'init_early_breakout', 'evaluate_early_breakout',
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


EARLY_BREAKOUT_ENABLED = os.getenv('EARLY_BREAKOUT_ENABLED', '1') == '1'
EARLY_BREAKOUT_RVOL_MIN = _env_float('EARLY_BREAKOUT_RVOL_MIN', 1.8)
EARLY_BREAKOUT_MAX_24H_PCT = _env_float('EARLY_BREAKOUT_MAX_24H_PCT', 15.0)
EARLY_BREAKOUT_COOLDOWN_HOURS = max(
    0, _env_int('EARLY_BREAKOUT_COOLDOWN_HOURS', 12))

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
    notified INTEGER NOT NULL DEFAULT 0,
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


def init_early_breakout(conn):
    conn.execute(_CREATE_SQL)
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
    （INSERT OR IGNORE，掃描重疊不重複記帳）。"""
    if created_at_ms is None:
        created_at_ms = int(time.time() * 1000)
    cur = conn.execute(
        'INSERT OR IGNORE INTO early_breakout_log '
        '(symbol, trigger_ts, trigger_close, breakout_level, base_low, '
        'rvol, change_24h_pct, atr_pctile, base_width_pct, notified, '
        'created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
        (symbol, int(metrics['trigger_ts']),
         float(metrics['trigger_close']),
         float(metrics['breakout_level']), float(metrics['base_low']),
         float(metrics['rvol']), float(metrics['change_24h_pct']),
         metrics.get('atr_pctile'), metrics.get('base_width_pct'),
         1 if notified else 0, int(created_at_ms)))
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
        '影子量測中：不開紙上倉、不作進場依據；累積 20 次觸發後'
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
        'mfe_24h_pct, mae_24h_pct, hit_5_before_3, ambiguous, finalized '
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
        lines.append(
            f'- {_tw_label(int(trigger_ts))} {symbol} '
            f'收盤 {fmt_price(trigger_close)} RVOL {float(rvol):.2f}×'
            f' → {outcome}{detail}')
    lines.append('影子量測：累積 20 次觸發後評估命中率，再討論是否升級。')
    return '\n'.join(lines)
