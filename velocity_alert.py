"""BinanceWin 加速異動影子通道（2026-12-23 使用者定案，影子量測）。

背景：ZEC 2026-12-23 03:45–04:00 單根 15m K 線 +9.2%，
早期突破（15m 收盤確認）04:01 通知時價格已拉完大半。
使用者定案同時建蓄勢觀察（事前埋伏）與本通道（拉升
初期早到）：以 5 分鐘尺度量價異動抓 +3% 附近的位置，
而不是等 15m 收盤確認後的 +10%。

本層只做「異動偵測＋通知＋量測」，不是進場訊號：
- 每 5 分鐘一輪（背景執行緒）：OKX tickers 全宇宙快篩
  （加密永續、排除穩定幣與代幣化股票、24h 成交額下限
  預設 $5M 擋小幣假異動、24h 漲幅 < +20% 已噴完不追
  報），依 24h 成交額取前 80 名逐檔抓 5m 已收盤 K 線
  確認。每輪請求數：instruments（快取 6h）＋tickers 1
  ＋5m K 線 <=80 ＋觸發檔 1h K 線（每觸發 1）＋結果
  追蹤 15m K 線（未定案標的數，通常個位數），合計
  約 85–95 次／5 分鐘，遠低於 OKX 公開限流；逐檔間隔
  0.15 秒攤平。覆蓋限制：成交額前 80 名以外的小幣
  異動不在偵測範圍（流動性門檻的取捨，寫明不假裝
  全市場）。
- 觸發（只用已收盤 5m K 線，最新根須在 12 分鐘內收盤，
  停機恢復後不補報舊異動）：
  * 5m 型：最新根漲幅（收／開－1）>= +2.5% 且 RVOL
    >= 3（該根成交額／前 48 根成交額中位數）。
  * 15m 型：最近 3 根累計漲幅（末根收／首根開－1）
    >= +4% 且 3 根成交額合計 RVOL >= 3（對前 48 根
    滾動 3 根合計中位數）。
  兩型並存：5m 型抓單根垂直啟動、15m 型抓連續加速
  （單根未達 2.5% 但三根累計已啟動）；同時成立標
  '5m+15m'。同標的冷卻 4 小時（兩型共用），通知失敗
  不消耗冷卻。
- 通知即時 Telegram：觸發型態、漲幅、RVOL、24h 漲幅、
  距 1h EMA50（觸發時才抓 1h K 線算，失敗標無數據）、
  影子量測聲明。
- 觸發全記錄 velocity_triggers（含冷卻抑制者，
  notified 區分）；被通知者追蹤 4h/12h/24h MFE/MAE
  （15m 已收盤 K 線）與 24h 內 +5% 先於 -3% 命中
  （同根雙觸 ambiguous）。週檢討附觸發次數、命中率、
  中位 MFE 與逐筆後續。
- 預先登記評估（2026-12-23 定案，不憑感覺調門檻）：
  累積 40 次已定案通知後評估。命中定義：24h 內 +5%
  先於 -3%（ambiguous 不計入分母）。命中率 >= 40% 且
  4h 中位 MFE >= +3% → 與使用者討論升級（例如與早期
  突破合併或紙上追蹤）；命中率 < 20% → 討論停用或
  收緊（提高漲幅／RVOL 門檻）；其間維持影子延長至
  80 次再判。另分 5m 型／15m 型看命中率差異，樣本
  不足不下結論。評估前不調整觸發門檻（env 人工調整
  不在此限，但須記錄）。
- 下行變體「放量殺盤竭盡」（2026-12-23 使用者追加：
  ZEC 拉升前 02:00 放量殺到低點附近、約 1.5 小時後
  垂直拉升）：同一輪 5m K 線另評估竭盡型態——RVOL
  >= 3（同前 48 根中位數）＋該根低點觸及近 24h 低點
  （距 ticker low24h < 1%）＋收盤自低點反彈（下影線
  佔振幅 >= 40%，或收盤高於該根低點 +1% 以上，賣壓
  被吸收的跡象）。24h 跌幅 <= -20% 排除：深跌中的
  放量殺低多為清算連鎖與下跌中繼，+5%/-3% 幾何也差，
  與上行 24h 上限對稱守門。上行觸發成立時同輪不另
  發竭盡通知（同一事件不重複）；冷卻與上行分開計
  （各 4 小時）。誠實標註：放量殺低可能是竭盡反轉、
  也可能是下跌中繼，命中率靠量測，預登記評估樣本
  與上行分開累積 40 次定案（命中定義相同：24h 內
  +5% 先於 -3%；命中率 >= 35% 討論升級、< 15% 討論
  停用或收緊，其間延長至 80 次）。
- 數據源失敗優雅降級：tickers 失敗該輪跳過並 log；
  單檔 K 線失敗該檔排除；不 crash、不發錯誤通知。

環境變數：
- VELOCITY_ALERT_ENABLED：預設開啟；設 0/false/no/off
  時 worker 不建表、不掃描、不通知。
- VELOCITY_ALERT_INTERVAL_MIN：掃描間隔分鐘（預設 5）。
- VELOCITY_ALERT_INITIAL_DELAY_SEC：首次掃描延遲秒
  （預設 90）。
- VELOCITY_ALERT_MIN_VOL_USD_24H：24h 成交額下限 USD
  （預設 5000000）。
- VELOCITY_ALERT_MAX_SYMBOLS：每輪抓 5m K 線上限檔數
  （預設 80，依 24h 成交額排序）。
- VELOCITY_ALERT_CHANGE_5M_MIN_PCT：5m 漲幅門檻 %
  （預設 2.5）。
- VELOCITY_ALERT_CHANGE_15M_MIN_PCT：15m 累計漲幅門檻 %
  （預設 4）。
- VELOCITY_ALERT_RVOL_MIN：RVOL 門檻（預設 3）。
- VELOCITY_ALERT_MAX_24H_PCT：24h 漲幅上限 %（預設 20，
  達此不追報）。
- VELOCITY_ALERT_COOLDOWN_HOURS：同標的冷卻小時（預設 4，
  上行與竭盡分開計）。
- VELOCITY_CAP_ENABLED：放量殺盤竭盡變體開關（預設開啟）。
- VELOCITY_CAP_RVOL_MIN：竭盡 RVOL 門檻（預設 3）。
- VELOCITY_CAP_MIN_24H_PCT：24h 跌幅下限 %（預設 -20，
  跌幅達此排除）。

本模組只有標準函式庫；宇宙排除清單與 http 管道沿用
evaa_screener。Telegram 與結果追蹤 K 線由 worker 以
callback 注入，單元測試不碰網路。
"""
import json
import math
import os
import statistics
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from evaa_screener import (MemoryCache, ScreenerDataError, STABLECOINS,
                           TRADFI, _default_http_get)

TZ_TW = ZoneInfo('Asia/Taipei')

__all__ = [
    'VELOCITY_ALERT_ENABLED', 'VELOCITY_ALERT_INTERVAL_MIN',
    'VELOCITY_ALERT_INITIAL_DELAY_SEC',
    'VELOCITY_ALERT_MIN_VOL_USD_24H', 'VELOCITY_ALERT_MAX_SYMBOLS',
    'VELOCITY_ALERT_CHANGE_5M_MIN_PCT',
    'VELOCITY_ALERT_CHANGE_15M_MIN_PCT', 'VELOCITY_ALERT_RVOL_MIN',
    'VELOCITY_ALERT_MAX_24H_PCT', 'VELOCITY_ALERT_COOLDOWN_HOURS',
    'VELOCITY_CAP_ENABLED', 'VELOCITY_CAP_RVOL_MIN',
    'VELOCITY_CAP_MIN_24H_PCT', 'evaluate_velocity',
    'evaluate_capitulation', 'init_velocity_alert',
    'alert_cooldown_ok', 'record_trigger', 'update_trigger_outcomes',
    'build_velocity_alert_message',
    'build_capitulation_message', 'build_velocity_review_section',
    'build_candidates', 'run_velocity_cycle',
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


VELOCITY_ALERT_ENABLED = _env_bool('VELOCITY_ALERT_ENABLED', True)
VELOCITY_ALERT_INTERVAL_MIN = max(
    1, _env_float('VELOCITY_ALERT_INTERVAL_MIN', 5))
VELOCITY_ALERT_INITIAL_DELAY_SEC = max(
    0, _env_int('VELOCITY_ALERT_INITIAL_DELAY_SEC', 90))
VELOCITY_ALERT_MIN_VOL_USD_24H = max(
    0, _env_float('VELOCITY_ALERT_MIN_VOL_USD_24H', 5_000_000))
VELOCITY_ALERT_MAX_SYMBOLS = max(
    1, _env_int('VELOCITY_ALERT_MAX_SYMBOLS', 80))
VELOCITY_ALERT_CHANGE_5M_MIN_PCT = _env_float(
    'VELOCITY_ALERT_CHANGE_5M_MIN_PCT', 2.5)
VELOCITY_ALERT_CHANGE_15M_MIN_PCT = _env_float(
    'VELOCITY_ALERT_CHANGE_15M_MIN_PCT', 4)
VELOCITY_ALERT_RVOL_MIN = _env_float('VELOCITY_ALERT_RVOL_MIN', 3)
VELOCITY_ALERT_MAX_24H_PCT = _env_float('VELOCITY_ALERT_MAX_24H_PCT', 20)
VELOCITY_ALERT_COOLDOWN_HOURS = max(
    0, _env_float('VELOCITY_ALERT_COOLDOWN_HOURS', 4))
VELOCITY_CAP_ENABLED = _env_bool('VELOCITY_CAP_ENABLED', True)
VELOCITY_CAP_RVOL_MIN = _env_float('VELOCITY_CAP_RVOL_MIN', 3)
VELOCITY_CAP_MIN_24H_PCT = _env_float('VELOCITY_CAP_MIN_24H_PCT', -20)

RVOL_LOOKBACK = 48          # 前 48 根 5m（4 小時）量中位數
MIN_BARS = RVOL_LOOKBACK + 3
FRESH_MAX_AGE_MS = 12 * 60 * 1000
HORIZONS_H = (4, 12, 24)
HIT_UP_PCT = 5.0
HIT_DOWN_PCT = -3.0
HIT_WINDOW_H = 24


# ---------------------------------------------------------------- trigger

def evaluate_velocity(bars, change_24h_pct, now_ms=None,
                      change_5m_min=None, change_15m_min=None,
                      rvol_min=None, max_24h_pct=None):
    """評估最新已收盤 5m 根是否觸發加速異動（純函式）。

    bars：5m 已收盤 K 線 dicts（open_ms/close_ms/open/close/
    quote_volume），依 open_ms 升冪。觸發回傳 metrics dict，
    否則 None。新鮮度守門：最新根 close_ms 距 now 超過
    12 分鐘不觸發（停機恢復不補報舊異動）。"""
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    if change_5m_min is None:
        change_5m_min = VELOCITY_ALERT_CHANGE_5M_MIN_PCT
    if change_15m_min is None:
        change_15m_min = VELOCITY_ALERT_CHANGE_15M_MIN_PCT
    if rvol_min is None:
        rvol_min = VELOCITY_ALERT_RVOL_MIN
    if max_24h_pct is None:
        max_24h_pct = VELOCITY_ALERT_MAX_24H_PCT
    if change_24h_pct is None or change_24h_pct >= max_24h_pct:
        return None
    bars = [b for b in (bars or []) if b.get('close_ms', 0) < now_ms]
    bars.sort(key=lambda b: b['open_ms'])
    if len(bars) < MIN_BARS:
        return None
    latest = bars[-1]
    if now_ms - latest['close_ms'] > FRESH_MAX_AGE_MS:
        return None
    if latest['open'] <= 0 or latest['close'] <= 0:
        return None

    prior_vol = [b['quote_volume'] for b in bars[-RVOL_LOOKBACK - 1:-1]]
    median_vol = statistics.median(prior_vol)
    if median_vol <= 0:
        return None
    change_5m = (latest['close'] / latest['open'] - 1.0) * 100.0
    rvol_5m = latest['quote_volume'] / median_vol
    hit_5m = change_5m >= change_5m_min and rvol_5m >= rvol_min

    last3 = bars[-3:]
    change_15m = None
    rvol_15m = None
    hit_15m = False
    if last3[0]['open'] > 0:
        change_15m = (latest['close'] / last3[0]['open'] - 1.0) * 100.0
        prior = bars[-RVOL_LOOKBACK - 3:-3]
        rolling = [sum(b['quote_volume'] for b in prior[i:i + 3])
                   for i in range(len(prior) - 2)]
        if rolling:
            median_3 = statistics.median(rolling)
            if median_3 > 0:
                rvol_15m = (sum(b['quote_volume'] for b in last3)
                            / median_3)
                hit_15m = (change_15m >= change_15m_min
                           and rvol_15m >= rvol_min)

    if not hit_5m and not hit_15m:
        return None
    trigger_type = ('5m+15m' if hit_5m and hit_15m
                    else '5m' if hit_5m else '15m')
    return {
        'trigger_type': trigger_type,
        'trigger_ts': latest['close_ms'],
        'trigger_close': latest['close'],
        'change_5m_pct': change_5m,
        'rvol_5m': rvol_5m,
        'change_15m_pct': change_15m,
        'rvol_15m': rvol_15m,
        'change_24h_pct': change_24h_pct,
    }


def evaluate_capitulation(bars, change_24h_pct, low_24h, now_ms=None,
                          rvol_min=None, min_24h_pct=None):
    """評估最新已收盤 5m 根是否為放量殺盤竭盡（純函式）。

    條件：RVOL >= 門檻（前 48 根量中位數）＋該根低點距
    24h 低點 < 1%（low_24h 為 ticker low24h，含當根；
    低點創新低時距離約 0）＋收盤自低點反彈（下影線佔
    振幅 >= 40%，或收盤高於低點 +1% 以上）。24h 跌幅
    <= min_24h_pct（預設 -20%）排除：深跌放量多為清算
    連鎖。觸發回傳 metrics dict，否則 None。"""
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    if rvol_min is None:
        rvol_min = VELOCITY_CAP_RVOL_MIN
    if min_24h_pct is None:
        min_24h_pct = VELOCITY_CAP_MIN_24H_PCT
    if change_24h_pct is None or change_24h_pct <= min_24h_pct:
        return None
    if not low_24h or low_24h <= 0:
        return None
    bars = [b for b in (bars or []) if b.get('close_ms', 0) < now_ms]
    bars.sort(key=lambda b: b['open_ms'])
    if len(bars) < MIN_BARS:
        return None
    latest = bars[-1]
    if now_ms - latest['close_ms'] > FRESH_MAX_AGE_MS:
        return None
    if latest['open'] <= 0 or latest['close'] <= 0 or latest['low'] <= 0:
        return None
    prior_vol = [b['quote_volume'] for b in bars[-RVOL_LOOKBACK - 1:-1]]
    median_vol = statistics.median(prior_vol)
    if median_vol <= 0:
        return None
    rvol = latest['quote_volume'] / median_vol
    if rvol < rvol_min:
        return None
    dist_low_pct = (latest['low'] / low_24h - 1.0) * 100.0
    if dist_low_pct >= 1.0:
        return None
    bar_range = latest['high'] - latest['low']
    if bar_range <= 0:
        return None
    lower_wick_ratio = ((min(latest['open'], latest['close'])
                         - latest['low']) / bar_range)
    rebound_pct = (latest['close'] / latest['low'] - 1.0) * 100.0
    if lower_wick_ratio < 0.40 and rebound_pct < 1.0:
        return None
    return {
        'trigger_type': 'capitulation',
        'trigger_ts': latest['close_ms'],
        'trigger_close': latest['close'],
        'change_5m_pct': (latest['close'] / latest['open'] - 1.0) * 100.0,
        'rvol_5m': rvol,
        'change_15m_pct': None,
        'rvol_15m': None,
        'change_24h_pct': change_24h_pct,
        'low_24h': low_24h,
        'dist_24h_low_pct': dist_low_pct,
        'rebound_pct': rebound_pct,
        'lower_wick_ratio': lower_wick_ratio,
    }


def _ema_last(closes, period=50):
    if len(closes) < period:
        return None
    k = 2.0 / (period + 1)
    ema = sum(closes[:period]) / period
    for close in closes[period:]:
        ema = close * k + ema * (1.0 - k)
    return ema


# ---------------------------------------------------------------- fetch

def _fetch_instruments(http_get, cache):
    def _fetch():
        d = http_get(
            'https://www.okx.com/api/v5/public/instruments?instType=SWAP')
        return {i['instId']: i.get('instCategory')
                for i in d.get('data') or []
                if i.get('settleCcy') == 'USDT'
                and i.get('state') == 'live'}
    return cache.get('okx_swap_categories', 6 * 3600, _fetch)


def build_candidates(http_get=None, cache=None, min_vol_usd=None,
                     max_symbols=None, max_24h_pct=None):
    """tickers 快篩候選（依 24h 成交額降冪取前 max_symbols）。
    tickers 失敗拋 ScreenerDataError（呼叫端跳過該輪）。"""
    if http_get is None:
        http_get = _default_http_get
    if cache is None:
        cache = MemoryCache()
    if min_vol_usd is None:
        min_vol_usd = VELOCITY_ALERT_MIN_VOL_USD_24H
    if max_symbols is None:
        max_symbols = VELOCITY_ALERT_MAX_SYMBOLS
    if max_24h_pct is None:
        max_24h_pct = VELOCITY_ALERT_MAX_24H_PCT
    try:
        categories = _fetch_instruments(http_get, cache)
        tickers = http_get(
            'https://www.okx.com/api/v5/market/tickers?instType=SWAP')['data']
    except ScreenerDataError:
        raise
    except Exception as exc:
        raise ScreenerDataError(f'OKX tickers failed: {exc}') from exc
    out = []
    for t in tickers:
        inst_id = t.get('instId')
        if categories.get(inst_id) != '1':
            continue
        sym = inst_id.split('-')[0].upper()
        if sym in STABLECOINS or sym in TRADFI:
            continue
        try:
            last = float(t['last'])
            open24h = float(t['open24h'])
            vol_usd = float(t['volCcy24h']) * last
            low24h = float(t['low24h']) if t.get('low24h') else None
        except (KeyError, TypeError, ValueError):
            continue
        if last <= 0 or open24h <= 0 or vol_usd < min_vol_usd:
            continue
        change_24h = (last / open24h - 1.0) * 100.0
        if change_24h >= max_24h_pct:
            continue
        out.append({
            'symbol': sym, 'inst_id': inst_id, 'price': last,
            'vol_usd_24h': vol_usd, 'change_24h_pct': change_24h,
            'low_24h': low24h,
        })
    out.sort(key=lambda c: -c['vol_usd_24h'])
    return out[:max_symbols], {'screened': len(out)}


def _fetch_candles(http_get, inst_id, bar, limit, bar_ms):
    d = http_get(
        'https://www.okx.com/api/v5/market/candles'
        f'?instId={inst_id}&bar={bar}&limit={limit}',
        retries=3, backoff=3)
    bars = []
    for x in d.get('data') or []:
        if len(x) < 9 or str(x[8]) != '1':
            continue
        open_ms = int(x[0])
        bars.append({
            'open_ms': open_ms, 'close_ms': open_ms + bar_ms - 1,
            'open': float(x[1]), 'high': float(x[2]),
            'low': float(x[3]), 'close': float(x[4]),
            'quote_volume': float(x[7]),
        })
    bars.sort(key=lambda b: b['open_ms'])
    return bars


def _ema50_dist(http_get, inst_id, price):
    """觸發時抓 1h K 線算距 EMA50 %；失敗回 None。"""
    try:
        bars = _fetch_candles(http_get, inst_id, '1H', 100, 3600 * 1000)
    except Exception:
        return None
    ema50 = _ema_last([b['close'] for b in bars])
    if not ema50 or ema50 <= 0 or not price:
        return None
    return (price / ema50 - 1.0) * 100.0


# ---------------------------------------------------------------- storage

_TRIGGERS_SQL = """
CREATE TABLE IF NOT EXISTS velocity_triggers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    inst_id TEXT,
    trigger_type TEXT NOT NULL,
    trigger_ts INTEGER NOT NULL,
    trigger_close REAL,
    change_5m_pct REAL,
    rvol_5m REAL,
    change_15m_pct REAL,
    rvol_15m REAL,
    change_24h_pct REAL,
    ema50_dist_pct REAL,
    low_24h REAL,
    dist_24h_low_pct REAL,
    rebound_pct REAL,
    lower_wick_ratio REAL,
    vol_usd_24h REAL,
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
    outcome_updated_at INTEGER,
    created_at INTEGER NOT NULL,
    UNIQUE(symbol, trigger_ts)
)
"""


def init_velocity_alert(conn):
    conn.execute(_TRIGGERS_SQL)
    conn.execute(
        'CREATE INDEX IF NOT EXISTS idx_velocity_symbol '
        'ON velocity_triggers(symbol, trigger_ts)')
    conn.commit()


def alert_cooldown_ok(conn, symbol, now_ms, cooldown_hours=None,
                      capitulation=False):
    """同標的冷卻：上行（5m/15m）與放量殺盤竭盡分開計，
    互不阻擋。通知失敗不消耗冷卻。"""
    if cooldown_hours is None:
        cooldown_hours = VELOCITY_ALERT_COOLDOWN_HOURS
    row = conn.execute(
        'SELECT MAX(trigger_ts) FROM velocity_triggers '
        'WHERE symbol=? AND notified=1 '
        "AND (trigger_type='capitulation')=?",
        (symbol, 1 if capitulation else 0)).fetchone()
    last = row[0] if row else None
    if last is None:
        return True
    return now_ms - int(last) >= cooldown_hours * 3600 * 1000


def record_trigger(conn, candidate, metrics, notified):
    """寫入觸發紀錄（UNIQUE(symbol, trigger_ts) 去重，
    重複回傳 None）。"""
    cur = conn.execute(
        'INSERT OR IGNORE INTO velocity_triggers '
        '(symbol, inst_id, trigger_type, trigger_ts, trigger_close, '
        'change_5m_pct, rvol_5m, change_15m_pct, rvol_15m, '
        'change_24h_pct, ema50_dist_pct, low_24h, '
        'dist_24h_low_pct, rebound_pct, lower_wick_ratio, '
        'vol_usd_24h, notified, created_at) '
        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (candidate['symbol'], candidate.get('inst_id'),
         metrics['trigger_type'], int(metrics['trigger_ts']),
         metrics.get('trigger_close'), metrics.get('change_5m_pct'),
         metrics.get('rvol_5m'), metrics.get('change_15m_pct'),
         metrics.get('rvol_15m'), metrics.get('change_24h_pct'),
         metrics.get('ema50_dist_pct'), metrics.get('low_24h'),
         metrics.get('dist_24h_low_pct'), metrics.get('rebound_pct'),
         metrics.get('lower_wick_ratio'),
         candidate.get('vol_usd_24h'),
         1 if notified else 0, int(metrics['trigger_ts'])))
    conn.commit()
    return cur.lastrowid if cur.rowcount else None


def _horizon_outcome(subsequent, base_price, start_ms, hours):
    end_ms = start_ms + hours * 3600 * 1000
    window = [b for b in subsequent if b['close_ms'] <= end_ms]
    complete = bool(subsequent) and subsequent[-1]['close_ms'] >= end_ms - 1000
    if not complete or not window or not base_price:
        return None, None, False
    mfe = (max(b['high'] for b in window) / base_price - 1.0) * 100.0
    mae = (min(b['low'] for b in window) / base_price - 1.0) * 100.0
    return mfe, mae, True


def _hit_outcome(subsequent, base_price, start_ms):
    end_ms = start_ms + HIT_WINDOW_H * 3600 * 1000
    up_level = base_price * (1.0 + HIT_UP_PCT / 100.0)
    down_level = base_price * (1.0 + HIT_DOWN_PCT / 100.0)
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


def update_trigger_outcomes(conn, fetch_candles, now_ms=None):
    """更新被通知觸發的 4h/12h/24h MFE/MAE 與命中旗標。
    fetch_candles(inst_id) -> 15m 已收盤 K 線 dicts，
    worker 注入；同標的多筆只抓一次。回傳更新列數。"""
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    rows = conn.execute(
        'SELECT id, inst_id, trigger_ts, trigger_close '
        'FROM velocity_triggers '
        'WHERE notified=1 AND finalized=0 ORDER BY trigger_ts').fetchall()
    bars_by_inst = {}
    updated = 0
    for row_id, inst_id, trigger_ts, trigger_close in rows:
        if not inst_id or not trigger_close:
            continue
        if inst_id not in bars_by_inst:
            try:
                bars = fetch_candles(inst_id) or []
            except Exception:
                bars = []
            bars_by_inst[inst_id] = sorted(
                (b for b in bars if b.get('close_ms', 0) < now_ms),
                key=lambda b: b['open_ms'])
        bars = bars_by_inst[inst_id]
        if not bars:
            continue
        trigger_ts = int(trigger_ts)
        subsequent = [b for b in bars if b['open_ms'] >= trigger_ts]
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
                if hours == HIT_WINDOW_H:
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
            f'UPDATE velocity_triggers SET {assignments} WHERE id=?',
            (*fields.values(), row_id))
        updated += 1
    if updated:
        conn.commit()
    return updated


# ---------------------------------------------------------------- message

def _fmt(value, spec, suffix=''):
    return (format(value, spec) + suffix) if value is not None else '無數據'


def _fmt_price(value):
    return '—' if value is None else f'{value:.6g}'


def build_velocity_alert_message(candidate, metrics):
    lines = [
        '⚡ 加速異動（影子量測，非進場訊號）',
        f"{candidate['symbol']}｜觸發型態 {metrics['trigger_type']}"
        f"｜價格 {_fmt_price(metrics.get('trigger_close'))}",
        f"5m {_fmt(metrics.get('change_5m_pct'), '+.2f', '%')}"
        f"（RVOL {_fmt(metrics.get('rvol_5m'), '.2f')}×）"
        f"｜15m {_fmt(metrics.get('change_15m_pct'), '+.2f', '%')}"
        f"（RVOL {_fmt(metrics.get('rvol_15m'), '.2f')}×）",
        f"24h {_fmt(metrics.get('change_24h_pct'), '+.2f', '%')}"
        f"｜距 1h EMA50 {_fmt(metrics.get('ema50_dist_pct'), '+.2f', '%')}",
        '影子量測中：不開紙上倉、不作進場依據；通知後追蹤 '
        '4h/12h/24h MFE/MAE 與 +5% 先於 -3% 命中，累積 40 次'
        '定案後照預先登記規則評估。',
        '僅供研究，不自動下單。',
    ]
    return '\n'.join(lines)


def build_capitulation_message(candidate, metrics):
    wick = metrics.get('lower_wick_ratio')
    wick_text = f'{wick:.0%}' if wick is not None else '無數據'
    lines = [
        '🩸 放量殺盤竭盡（影子量測，非進場訊號）',
        f"{candidate['symbol']}｜價格 "
        f"{_fmt_price(metrics.get('trigger_close'))}"
        f"｜24h低點 {_fmt_price(metrics.get('low_24h'))}",
        f"5m RVOL {_fmt(metrics.get('rvol_5m'), '.2f')}×"
        f"｜距24h低點 {_fmt(metrics.get('dist_24h_low_pct'), '+.2f', '%')}"
        f"｜收盤自低點反彈 {_fmt(metrics.get('rebound_pct'), '+.2f', '%')}"
        f"｜下影線佔振幅 {wick_text}",
        f"24h {_fmt(metrics.get('change_24h_pct'), '+.2f', '%')}"
        f"｜距 1h EMA50 {_fmt(metrics.get('ema50_dist_pct'), '+.2f', '%')}",
        '判讀：放量殺到 24h 低點且收盤被拉回，賣壓有被吸收'
        '跡象；但也可能是下跌中繼，命中率靠影子量測。',
        '影子量測中：不開紙上倉、不作進場依據；通知後追蹤 '
        '4h/12h/24h MFE/MAE 與 +5% 先於 -3% 命中，累積 40 次'
        '定案後照預先登記規則評估。',
        '僅供研究，不自動下單。',
    ]
    return '\n'.join(lines)


# ---------------------------------------------------------------- review

def _tw_label(ts_ms):
    return datetime.fromtimestamp(
        ts_ms / 1000, tz=timezone.utc).astimezone(TZ_TW).strftime(
            '%m-%d %H:%M')


def build_velocity_review_section(conn, now_ms=None, days=7):
    """週檢討附加段「加速異動（影子）」。近 days 天無觸發
    時回空字串，週檢討逐字不變。"""
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    since_ms = now_ms - days * 24 * 3600 * 1000
    rows = conn.execute(
        'SELECT symbol, trigger_type, trigger_ts, trigger_close, '
        'change_5m_pct, rvol_5m, notified, mfe_4h_pct, mae_4h_pct, '
        'mfe_24h_pct, mae_24h_pct, hit_5_before_3, ambiguous, '
        'finalized FROM velocity_triggers WHERE trigger_ts>=? '
        'ORDER BY trigger_ts', (since_ms,)).fetchall()
    if not rows:
        return ''
    notified = [r for r in rows if r[6]]
    finalized = [r for r in notified if r[13]]
    resolved = [r for r in finalized if not r[12]]
    hits = sum(1 for r in resolved if r[11] == 1)
    lines = ['⚡ 加速異動（影子量測）']
    if resolved:
        lines.append(
            f'本週觸發 {len(rows)} 次｜通知 {len(notified)} 次'
            f'｜已定案 {len(finalized)} 次｜24h +5% 先於 -3% '
            f'命中 {hits}/{len(resolved)}（{hits / len(resolved):.0%}）')
    else:
        lines.append(
            f'本週觸發 {len(rows)} 次｜通知 {len(notified)} 次'
            f'｜已定案 {len(finalized)} 次｜尚無可判命中率的定案通知')
    if finalized:
        mfes = [r[7] for r in finalized if r[7] is not None]
        maes = [r[10] for r in finalized if r[10] is not None]
        if mfes and maes:
            lines.append(
                f'4h 中位 MFE {statistics.median(mfes):+.2f}%｜'
                f'24h 中位 MAE {statistics.median(maes):+.2f}%（已定案）')
    for r in notified:
        (symbol, trigger_type, trigger_ts, trigger_close, chg5,
         rvol5, _notified, mfe4, mae4, mfe24, mae24, hit,
         ambiguous, fin) = r
        if ambiguous:
            outcome = '同根模糊（先後不可判）'
        elif hit == 1:
            outcome = '命中（+5% 先）' + ('' if fin else '，24h 追蹤中')
        elif hit == 0 and fin:
            outcome = '未命中'
        elif hit == 0:
            outcome = '未命中（-3% 先，24h 追蹤中）'
        else:
            outcome = '追蹤中'
        detail = ''
        if fin and mfe24 is not None and mae24 is not None:
            detail = f'｜MFE24 {mfe24:+.2f}% MAE24 {mae24:+.2f}%'
        type_label = ('放量殺盤竭盡' if trigger_type == 'capitulation'
                      else trigger_type)
        lines.append(
            f'- {_tw_label(int(trigger_ts))} {symbol}（{type_label}，'
            f'5m {_fmt(chg5, "+.2f", "%")} RVOL {_fmt(rvol5, ".2f")}×，'
            f'觸發價 {_fmt_price(trigger_close)}） → {outcome}{detail}')
    cap_n = sum(1 for r in notified if r[1] == 'capitulation')
    if cap_n:
        lines.append(
            f'其中放量殺盤竭盡通知 {cap_n} 次（評估樣本與上行'
            '分開累積 40 次定案）。')
    lines.append(
        '影子量測：累積 40 次定案後照預先登記規則評估'
        '（上行命中率 >=40% 且 4h 中位 MFE >=+3% 討論升級、'
        '<20% 討論停用或收緊；竭盡 >=35% 討論升級、'
        '<15% 討論停用或收緊）。')
    return '\n'.join(lines)


# ---------------------------------------------------------------- cycle

def run_velocity_cycle(conn, notify, fetch_candles=None, http_get=None,
                       cache=None, now_ms=None, logger=None,
                       sleep=time.sleep):
    """一輪掃描：快篩→5m K 線確認→冷卻→通知→記帳→
    更新既有觸發結果。tickers 失敗拋 ScreenerDataError，
    呼叫端 log 後跳過該輪。"""
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    if http_get is None:
        http_get = _default_http_get
    if cache is None:
        cache = MemoryCache()
    started = time.time()
    candidates, meta = build_candidates(http_get=http_get, cache=cache)
    notified_alerts = []
    suppressed = []
    candle_failures = 0
    for c in candidates:
        try:
            bars = _fetch_candles(http_get, c['inst_id'], '5m', 60,
                                  5 * 60 * 1000)
        except Exception:
            candle_failures += 1
            sleep(0.15)
            continue
        metrics = evaluate_velocity(bars, c['change_24h_pct'],
                                    now_ms=now_ms)
        if metrics is None and VELOCITY_CAP_ENABLED:
            # 上行未觸發才評估放量殺盤竭盡，同一事件不重複通知
            metrics = evaluate_capitulation(
                bars, c['change_24h_pct'], c.get('low_24h'),
                now_ms=now_ms)
        sleep(0.15)
        if metrics is None:
            continue
        is_cap = metrics['trigger_type'] == 'capitulation'
        if not alert_cooldown_ok(conn, c['symbol'], now_ms,
                                 capitulation=is_cap):
            record_trigger(conn, c, metrics, notified=False)
            suppressed.append(c['symbol'])
            if logger:
                logger.info(
                    'velocity alert suppressed by cooldown: %s type=%s '
                    'change_5m=%s', c['symbol'], metrics['trigger_type'],
                    _fmt(metrics.get('change_5m_pct'), '+.2f'))
            continue
        metrics['ema50_dist_pct'] = _ema50_dist(
            http_get, c['inst_id'], metrics['trigger_close'])
        delivered = False
        try:
            message = (build_capitulation_message(c, metrics) if is_cap
                       else build_velocity_alert_message(c, metrics))
            delivered = bool(notify(message))
        except Exception:
            delivered = False
        record_trigger(conn, c, metrics, notified=delivered)
        if delivered:
            notified_alerts.append(c['symbol'])
            if logger:
                logger.info(
                    'velocity alert notified: %s type=%s change_5m=%s '
                    'rvol_5m=%s change_24h=%s',
                    c['symbol'], metrics['trigger_type'],
                    _fmt(metrics.get('change_5m_pct'), '+.2f'),
                    _fmt(metrics.get('rvol_5m'), '.2f'),
                    _fmt(metrics.get('change_24h_pct'), '+.2f'))
        elif logger:
            logger.warning(
                'velocity alert delivery failed: %s '
                '(recorded notified=0, cooldown not consumed)',
                c['symbol'])
    outcomes_updated = 0
    if fetch_candles is not None:
        try:
            outcomes_updated = update_trigger_outcomes(
                conn, fetch_candles, now_ms=now_ms)
        except Exception:
            if logger:
                logger.warning('velocity alert outcome update failed')
    summary = {
        'scan_ts': now_ms,
        'screened': meta['screened'],
        'checked': len(candidates),
        'candle_failures': candle_failures,
        'alerts_notified': notified_alerts,
        'alerts_suppressed': suppressed,
        'outcomes_updated': outcomes_updated,
        'duration_sec': round(time.time() - started, 1),
    }
    if logger:
        logger.info(
            'velocity alert scan complete: screened=%s checked=%s '
            'alerts=%s suppressed=%s candle_failures=%s duration=%ss',
            summary['screened'], summary['checked'],
            len(notified_alerts), len(suppressed), candle_failures,
            summary['duration_sec'])
    return summary
