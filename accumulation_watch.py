"""BinanceWin 蓄勢觀察影子通道（2026-12-23 使用者定案，影子量測）。

背景：ZEC 2026-12-23 03:45–04:00 單根 15m K 線 +9.2%
（602.6→658.07），早期突破 04:01 才通知。事前重建顯示
拉升前 6 小時無埋伏前兆（OI 微降、費率微負不擁擠、空單
僅約 30%、量能尖峰都在下跌根）。使用者問「有什麼辦法讓
我在之前埋伏」，定案同時建蓄勢觀察與加速異動兩條影子
通道。本通道抓的是「有前兆的蓄勢型」：價格壓縮＋OI
堆積＋空單擁擠＋費率偏負＋位置不逆勢，提前給觀察名單；
ZEC 那種無前兆的單根垂直拉升本通道抓不到，不宣稱能抓。

本層只做「掃描＋通知＋量測」，不是進場訊號：
- 每 1 小時掃描 OKX USDT 永續加密宇宙（instCategory=1，
  排除代幣化股票/ETF 與穩定幣，沿用 EVAA 掃描宇宙邏輯），
  24h 成交額下限過濾死幣後逐檔抓 1h 已收盤 K 線算壓縮
  與位置，資金費率全抓、多空比只抓初步分數前 60 名
  （比照 EVAA 通道覆蓋策略，避免 API 爆量）。
- 蓄勢評分滿分 10（缺數據項 0 分並標記，不造假）：
  * 價格壓縮 0–3：近 24h 區間寬度（高低差／現價）
    <=4% 給 2、<=7% 給 1；1h ATR14 百分位 <=0.25 再給 1。
    理由：蓄勢的本質是波動收縮，寬度看絕對幅度、
    ATR 百分位看相對自身歷史，兩者互補。
  * OI 堆積 0–3：OI 24h 變化 >=+25% 給 3、>=+15% 給 2、
    >=+8% 給 1，且須 24h 漲幅 < +5%（價平量增倉才算
    堆積；已漲上去的 OI 增加是追漲不是埋伏）。OI 變化
    以本通道自己的每小時快照對照 24 小時前（±2 小時窗
    取最接近者），不依賴第三方歷史端點語意；上線後
    首日無對照快照，該項缺數據 0 分（暖機，log 與訊息
    標明）。
  * 空單擁擠 0–2：空單帳戶占比 >70% 給 2、>60% 給 1
    （OKX rubik 多空帳戶比）。空單是軋空燃料。
  * 資金費率偏負 0–1：< -0.03%/8h 給 1（空頭付費，
    與空單擁擠互相印證）。
  * 位置 0–1：價格距 1h EMA50 在 -3%～+5% 給 1。
    深在 EMA50 下方是逆勢蓄勢，早期突破 40 次評估
    逆勢 0/7、中位 MAE -20.44%，品質差不給分；
    高出 +5% 已脫離蓄勢區也不給分。
- 通知：總分 >= 7（預設）推 Telegram，同標的冷卻
  24 小時，通知失敗不消耗冷卻。門檻寧嚴勿濫：壓縮 3
  ＋位置 1 在安靜盤面常見（4 分），還須 OI／空單／
  費率合計至少 3 分才達標，預估每天個位數。
- 每輪掃描快照（流動性過濾後全體）寫入 accum_snapshots
  （同時是 OI 24h 對照來源）；被通知者寫入 accum_alerts
  並追蹤通知後 24h/72h MFE/MAE（1h 已收盤 K 線）與
  72h 內 +5% 先於 -3% 命中（同根雙觸 ambiguous）。
  週檢討附掃描輪數、通知次數、最新前 10 名與後續。
- 預先登記評估（2026-12-23 定案，不憑感覺調門檻）：
  累積 40 次已定案通知後評估。命中定義：72h 內 +5%
  先於 -3%（ambiguous 不計入分母）。命中率 >= 35% 且
  72h 中位 MFE >= +5% → 與使用者討論升級（例如紙上
  埋伏層）；命中率 < 15% → 討論停用或收緊門檻；
  其間維持影子延長至 80 次再判。評估前不調整評分
  權重與通知門檻（env 人工調整不在此限，但須記錄）。
- 數據源失敗優雅降級：OKX 宇宙失敗該輪跳過並 log；
  單檔 K 線失敗該檔本輪排除；資金費率／多空比失敗
  缺項 0 分，log 標記 degraded。不 crash、不發錯誤通知。

環境變數：
- ACCUM_WATCH_ENABLED：預設開啟；設 0/false/no/off 時
  worker 不建表、不掃描、不通知。
- ACCUM_WATCH_INTERVAL_HOURS：掃描間隔小時（預設 1）。
- ACCUM_WATCH_INITIAL_DELAY_SEC：首次掃描延遲秒（預設 120）。
- ACCUM_WATCH_SCORE_MIN：通知門檻總分（預設 7）。
- ACCUM_WATCH_COOLDOWN_HOURS：同標的冷卻小時（預設 24）。
- ACCUM_WATCH_MIN_VOL_USD_24H：24h 成交額下限 USD
  （預設 1000000）。
- ACCUM_WATCH_LS_TOP_N：多空比抓取前 N 名（預設 60）。

本模組只有標準函式庫；宇宙／資金費率／多空比抓取沿用
evaa_screener 的已驗證管道。Telegram 與結果追蹤 K 線由
worker 以 callback 注入，單元測試不碰網路。
"""
import json
import math
import os
import statistics
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from evaa_screener import (MemoryCache, ScreenerDataError, STABLECOINS,
                           TRADFI, _default_http_get, _fetch_funding,
                           _fetch_long_short, _fetch_okx_universe)

TZ_TW = ZoneInfo('Asia/Taipei')

__all__ = [
    'ACCUM_WATCH_ENABLED', 'ACCUM_WATCH_INTERVAL_HOURS',
    'ACCUM_WATCH_INITIAL_DELAY_SEC', 'ACCUM_WATCH_SCORE_MIN',
    'ACCUM_WATCH_COOLDOWN_HOURS', 'ACCUM_WATCH_MIN_VOL_USD_24H',
    'ACCUM_WATCH_LS_TOP_N',
    'score_accumulation', 'candle_features',
    'init_accum_watch', 'record_snapshots', 'alert_cooldown_ok',
    'record_alert', 'update_alert_outcomes',
    'build_accum_alert_message', 'interpretation_line',
    'build_accum_review_section', 'build_candidates',
    'run_accum_cycle',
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


ACCUM_WATCH_ENABLED = _env_bool('ACCUM_WATCH_ENABLED', True)
ACCUM_WATCH_INTERVAL_HOURS = max(
    0.25, _env_float('ACCUM_WATCH_INTERVAL_HOURS', 1))
ACCUM_WATCH_INITIAL_DELAY_SEC = max(
    0, _env_int('ACCUM_WATCH_INITIAL_DELAY_SEC', 120))
ACCUM_WATCH_SCORE_MIN = _env_int('ACCUM_WATCH_SCORE_MIN', 7)
ACCUM_WATCH_COOLDOWN_HOURS = max(
    0, _env_float('ACCUM_WATCH_COOLDOWN_HOURS', 24))
ACCUM_WATCH_MIN_VOL_USD_24H = max(
    0, _env_float('ACCUM_WATCH_MIN_VOL_USD_24H', 1_000_000))
ACCUM_WATCH_LS_TOP_N = max(0, _env_int('ACCUM_WATCH_LS_TOP_N', 60))

HORIZONS_H = (24, 72)
HIT_UP_PCT = 5.0
HIT_DOWN_PCT = -3.0
HIT_WINDOW_H = 72


# ---------------------------------------------------------------- scoring

def score_accumulation(f):
    """純評分（滿分 10）。f 為特徵 dict；缺特徵該項 0 分
    且 breakdown 標 None。回傳 (total, breakdown)。"""
    b = {}
    width = f.get('range_width_24h_pct')
    atr_pctile = f.get('atr_pctile')
    if width is None and atr_pctile is None:
        b['compression'] = None
    else:
        pts = 0
        if width is not None:
            pts += 2 if width <= 4 else 1 if width <= 7 else 0
        if atr_pctile is not None and atr_pctile <= 0.25:
            pts += 1
        b['compression'] = pts
    oi_chg = f.get('oi_change_24h_pct')
    chg24 = f.get('change_24h_pct')
    if oi_chg is None or chg24 is None:
        b['oi_buildup'] = None
    elif chg24 >= 5:
        b['oi_buildup'] = 0  # 已漲上去，OI 增加是追漲不是堆積
    else:
        b['oi_buildup'] = (3 if oi_chg >= 25 else
                           2 if oi_chg >= 15 else
                           1 if oi_chg >= 8 else 0)
    short_pct = f.get('short_pct')
    b['short_crowd'] = None if short_pct is None else (
        2 if short_pct > 70 else 1 if short_pct > 60 else 0)
    funding = f.get('funding_rate')
    b['funding'] = None if funding is None else (
        1 if funding < -0.0003 else 0)
    dist = f.get('ema50_dist_pct')
    b['position'] = None if dist is None else (
        1 if -3 <= dist <= 5 else 0)
    total = sum(v for v in b.values() if v is not None)
    return total, b


def _ema_last(closes, period=50):
    """EMA 最後一值：前 period 根簡單平均為種子、k=2/(period+1)
    （與 early_breakout 分組定義同算法）。"""
    if len(closes) < period:
        return None
    k = 2.0 / (period + 1)
    ema = sum(closes[:period]) / period
    for close in closes[period:]:
        ema = close * k + ema * (1.0 - k)
    return ema


def _atr_pctile(bars, period=14, lookback=96):
    """最新 ATR14 在前 lookback 個 ATR14 值中的百分位
    （與 early_breakout._atr_pctile 同算法，1h 根）。"""
    trs = []
    for i, bar in enumerate(bars):
        if i == 0:
            trs.append(bar['high'] - bar['low'])
        else:
            prev_close = bars[i - 1]['close']
            trs.append(max(bar['high'] - bar['low'],
                           abs(bar['high'] - prev_close),
                           abs(bar['low'] - prev_close)))
    atrs = [sum(trs[i - period + 1:i + 1]) / period
            for i in range(period - 1, len(trs))]
    if len(atrs) < lookback + 1:
        return None
    latest = atrs[-1]
    prior = atrs[-lookback - 1:-1]
    return sum(1 for v in prior if v <= latest) / len(prior)


def candle_features(bars):
    """由 1h 已收盤 K 線（依 open_ms 升冪）算蓄勢特徵。
    根數不足的欄位回 None，不猜測。"""
    out = {'price': None, 'change_24h_pct': None,
           'range_width_24h_pct': None, 'atr_pctile': None,
           'ema50_1h': None, 'ema50_dist_pct': None}
    if not bars:
        return out
    price = bars[-1]['close']
    out['price'] = price
    if len(bars) >= 25 and bars[-25]['close'] > 0:
        out['change_24h_pct'] = (price / bars[-25]['close'] - 1.0) * 100.0
    if len(bars) >= 24 and price > 0:
        window = bars[-24:]
        out['range_width_24h_pct'] = (
            (max(b['high'] for b in window)
             - min(b['low'] for b in window)) / price * 100.0)
    out['atr_pctile'] = _atr_pctile(bars)
    ema50 = _ema_last([b['close'] for b in bars])
    if ema50 and ema50 > 0 and price > 0:
        out['ema50_1h'] = ema50
        out['ema50_dist_pct'] = (price / ema50 - 1.0) * 100.0
    return out


# ---------------------------------------------------------------- fetch

def _fetch_1h_candles(http_get, inst_id, limit=160):
    """OKX 1h 已收盤 K 線（confirm=1），依 open_ms 升冪。
    失敗拋出由呼叫端處理（單檔排除）。"""
    d = http_get(
        'https://www.okx.com/api/v5/market/candles'
        f'?instId={inst_id}&bar=1H&limit={limit}',
        retries=3, backoff=3)
    bars = []
    for x in d.get('data') or []:
        if len(x) < 9 or str(x[8]) != '1':
            continue
        open_ms = int(x[0])
        bars.append({
            'open_ms': open_ms, 'close_ms': open_ms + 3600 * 1000 - 1,
            'open': float(x[1]), 'high': float(x[2]),
            'low': float(x[3]), 'close': float(x[4]),
            'quote_volume': float(x[7]),
        })
    bars.sort(key=lambda b: b['open_ms'])
    return bars


def _oi_change_24h(conn, symbol, oi_usd, now_ms):
    """以本通道快照對照 24 小時前 OI（USD）：取 scan_ts 在
    now-24h ±2h 窗內最接近者。無對照（暖機首日）回 None。"""
    if not oi_usd:
        return None
    target = now_ms - 24 * 3600 * 1000
    row = conn.execute(
        'SELECT oi_usd FROM accum_snapshots '
        'WHERE symbol=? AND oi_usd IS NOT NULL AND oi_usd>0 '
        'AND scan_ts BETWEEN ? AND ? '
        'ORDER BY ABS(scan_ts-?) LIMIT 1',
        (symbol, target - 2 * 3600 * 1000,
         target + 2 * 3600 * 1000, target)).fetchone()
    if not row or not row[0]:
        return None
    return (oi_usd / float(row[0]) - 1.0) * 100.0


def build_candidates(conn, http_get=None, cache=None, now_ms=None,
                     ls_top_n=None, min_vol_usd=None, sleep=time.sleep):
    """完整掃描管線。回傳 (candidates, meta)，candidates 依
    總分排序。OKX 宇宙失敗拋 ScreenerDataError（呼叫端跳過
    該輪）；其餘來源失敗降級標記 meta['degraded']。"""
    if http_get is None:
        http_get = _default_http_get
    if cache is None:
        cache = MemoryCache()
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    if ls_top_n is None:
        ls_top_n = ACCUM_WATCH_LS_TOP_N
    if min_vol_usd is None:
        min_vol_usd = ACCUM_WATCH_MIN_VOL_USD_24H
    degraded = []

    try:
        universe, cat_counts = _fetch_okx_universe(http_get)
    except ScreenerDataError:
        raise
    except Exception as exc:
        raise ScreenerDataError(f'OKX universe failed: {exc}') from exc

    pool = []
    for u in universe:
        sym = u['symbol'].upper()
        if sym in STABLECOINS or sym in TRADFI:
            continue
        if not u.get('price'):
            continue
        if (u.get('vol_usd_24h') or 0) < min_vol_usd:
            continue
        pool.append({
            'symbol': sym, 'inst_id': u['inst_id'],
            'price': u['price'], 'vol_usd_24h': u['vol_usd_24h'],
            'oi_usd': u['oi_usd'], 'oi_coins': u['oi_coins'],
            'funding_rate': None, 'short_pct': None,
            'oi_change_24h_pct': None,
        })

    cands = []
    candle_failures = 0
    for c in pool:
        try:
            bars = _fetch_1h_candles(http_get, c['inst_id'])
        except Exception:
            candle_failures += 1
            sleep(0.1)
            continue
        if len(bars) < 25:
            candle_failures += 1
            sleep(0.1)
            continue
        c.update(candle_features(bars))
        c['oi_change_24h_pct'] = _oi_change_24h(
            conn, c['symbol'], c['oi_usd'], now_ms)
        cands.append(c)
        sleep(0.1)
    if pool and candle_failures > len(pool) // 2:
        degraded.append('candles')

    for c in cands:
        c['partial_score'], _ = score_accumulation(c)
    cands.sort(key=lambda c: -c['partial_score'])

    # 資金費率只抓初步分數前 80 名（費率僅 1 分，排名
    # 80 名以外者即使補上也到不了通知門檻；省每輪約
    # 一半請求，2026-12-23 smoke 首輪 370 秒後優化）。
    funding_top = cands[:80]
    try:
        funding = _fetch_funding(
            http_get, cache, [c['inst_id'] for c in funding_top],
            sleep=sleep)
    except Exception:
        funding = {}
        degraded.append('funding')
    for c in funding_top:
        c['funding_rate'] = funding.get(c['inst_id'])
    if funding_top and all(c['funding_rate'] is None
                           for c in funding_top) \
            and 'funding' not in degraded:
        degraded.append('funding')
    for c in cands:
        c['partial_score'], _ = score_accumulation(c)
    cands.sort(key=lambda c: -c['partial_score'])

    try:
        ls = _fetch_long_short(
            http_get, cache, [c['symbol'] for c in cands[:ls_top_n]],
            sleep=sleep)
    except Exception:
        ls = {}
        degraded.append('long_short')
    for c in cands[:ls_top_n]:
        if c['symbol'] in ls:
            c['short_pct'] = ls[c['symbol']]['short_pct']
    if ls_top_n and cands and all(
            c['short_pct'] is None for c in cands[:ls_top_n]) \
            and 'long_short' not in degraded:
        degraded.append('long_short')

    for c in cands:
        c['score'], c['breakdown'] = score_accumulation(c)
    cands.sort(key=lambda c: (-c['score'],
                              -(c['oi_change_24h_pct'] or 0)))

    meta = {
        'okx_crypto_usdt_swaps': len(universe),
        'pool': len(pool),
        'matched': len(cands),
        'candle_failures': candle_failures,
        'oi_warmup': bool(cands) and all(
            c['oi_change_24h_pct'] is None for c in cands),
        'degraded': degraded,
    }
    return cands, meta


# ---------------------------------------------------------------- storage

_SNAPSHOTS_SQL = """
CREATE TABLE IF NOT EXISTS accum_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_ts INTEGER NOT NULL,
    symbol TEXT NOT NULL,
    inst_id TEXT,
    price REAL,
    vol_usd_24h REAL,
    oi_usd REAL,
    oi_change_24h_pct REAL,
    change_24h_pct REAL,
    range_width_24h_pct REAL,
    atr_pctile REAL,
    ema50_dist_pct REAL,
    short_pct REAL,
    funding_rate REAL,
    score INTEGER NOT NULL,
    breakdown TEXT,
    notified INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
)
"""

_ALERTS_SQL = """
CREATE TABLE IF NOT EXISTS accum_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    inst_id TEXT,
    alert_ts INTEGER NOT NULL,
    price REAL,
    score INTEGER,
    breakdown TEXT,
    oi_change_24h_pct REAL,
    change_24h_pct REAL,
    range_width_24h_pct REAL,
    atr_pctile REAL,
    ema50_dist_pct REAL,
    short_pct REAL,
    funding_rate REAL,
    notified INTEGER NOT NULL DEFAULT 0,
    mfe_24h_pct REAL,
    mae_24h_pct REAL,
    mfe_72h_pct REAL,
    mae_72h_pct REAL,
    hit_5_before_3 INTEGER,
    ambiguous INTEGER NOT NULL DEFAULT 0,
    finalized INTEGER NOT NULL DEFAULT 0,
    outcome_updated_at INTEGER,
    created_at INTEGER NOT NULL
)
"""


def init_accum_watch(conn):
    conn.execute(_SNAPSHOTS_SQL)
    conn.execute(_ALERTS_SQL)
    conn.execute(
        'CREATE INDEX IF NOT EXISTS idx_accum_snap_scan '
        'ON accum_snapshots(scan_ts)')
    conn.execute(
        'CREATE INDEX IF NOT EXISTS idx_accum_snap_symbol '
        'ON accum_snapshots(symbol, scan_ts)')
    conn.execute(
        'CREATE INDEX IF NOT EXISTS idx_accum_alert_symbol '
        'ON accum_alerts(symbol, alert_ts)')
    conn.commit()


def record_snapshots(conn, scan_ts, candidates, notified_symbols=None):
    notified_symbols = notified_symbols or set()
    rows = [(
        int(scan_ts), c['symbol'], c.get('inst_id'), c.get('price'),
        c.get('vol_usd_24h'), c.get('oi_usd'),
        c.get('oi_change_24h_pct'), c.get('change_24h_pct'),
        c.get('range_width_24h_pct'), c.get('atr_pctile'),
        c.get('ema50_dist_pct'), c.get('short_pct'),
        c.get('funding_rate'), int(c.get('score') or 0),
        json.dumps(c.get('breakdown') or {}),
        1 if c['symbol'] in notified_symbols else 0, int(scan_ts))
        for c in candidates]
    conn.executemany(
        'INSERT INTO accum_snapshots '
        '(scan_ts, symbol, inst_id, price, vol_usd_24h, oi_usd, '
        'oi_change_24h_pct, change_24h_pct, range_width_24h_pct, '
        'atr_pctile, ema50_dist_pct, short_pct, funding_rate, '
        'score, breakdown, notified, created_at) '
        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', rows)
    conn.commit()
    return len(rows)


def alert_cooldown_ok(conn, symbol, now_ms, cooldown_hours=None):
    """同標的冷卻：距上次成功通知須達冷卻期。通知失敗
    （notified=0）不消耗冷卻，下一輪重試。"""
    if cooldown_hours is None:
        cooldown_hours = ACCUM_WATCH_COOLDOWN_HOURS
    row = conn.execute(
        'SELECT MAX(alert_ts) FROM accum_alerts '
        'WHERE symbol=? AND notified=1', (symbol,)).fetchone()
    last = row[0] if row else None
    if last is None:
        return True
    return now_ms - int(last) >= cooldown_hours * 3600 * 1000


def record_alert(conn, candidate, alert_ts, notified):
    cur = conn.execute(
        'INSERT INTO accum_alerts '
        '(symbol, inst_id, alert_ts, price, score, breakdown, '
        'oi_change_24h_pct, change_24h_pct, range_width_24h_pct, '
        'atr_pctile, ema50_dist_pct, short_pct, funding_rate, '
        'notified, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (candidate['symbol'], candidate.get('inst_id'), int(alert_ts),
         candidate.get('price'), candidate.get('score'),
         json.dumps(candidate.get('breakdown') or {}),
         candidate.get('oi_change_24h_pct'),
         candidate.get('change_24h_pct'),
         candidate.get('range_width_24h_pct'),
         candidate.get('atr_pctile'),
         candidate.get('ema50_dist_pct'), candidate.get('short_pct'),
         candidate.get('funding_rate'),
         1 if notified else 0, int(alert_ts)))
    conn.commit()
    return cur.lastrowid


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
    """72h 內 +5% 先於 -3%（1h 粒度逐根判；同根雙觸
    ambiguous，不猜）。回傳 (hit, ambiguous, decided)。"""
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


def update_alert_outcomes(conn, fetch_candles, now_ms=None):
    """更新被通知者 24h/72h MFE/MAE 與命中旗標。
    fetch_candles(inst_id) -> 1h 已收盤 K 線 dicts
    （open_ms/high/low/close_ms），worker 注入；抓取失敗
    該筆跳過。72h 窗口完整才 finalized=1。回傳更新列數。"""
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    rows = conn.execute(
        'SELECT id, inst_id, alert_ts, price FROM accum_alerts '
        'WHERE notified=1 AND finalized=0 ORDER BY alert_ts').fetchall()
    updated = 0
    for row_id, inst_id, alert_ts, price in rows:
        if not inst_id or not price:
            continue
        try:
            bars = fetch_candles(inst_id) or []
        except Exception:
            continue
        bars = sorted(
            (b for b in bars if b.get('close_ms', 0) < now_ms),
            key=lambda b: b['open_ms'])
        if not bars:
            continue
        alert_ts = int(alert_ts)
        subsequent = [b for b in bars if b['open_ms'] >= alert_ts]
        if not subsequent:
            continue
        fields = {}
        finalized = 0
        for hours in HORIZONS_H:
            mfe, mae, complete = _horizon_outcome(
                subsequent, price, alert_ts, hours)
            if complete:
                fields[f'mfe_{hours}h_pct'] = mfe
                fields[f'mae_{hours}h_pct'] = mae
                if hours == HIT_WINDOW_H:
                    finalized = 1
        hit, ambiguous, decided = _hit_outcome(subsequent, price, alert_ts)
        if decided:
            fields['hit_5_before_3'] = hit
            fields['ambiguous'] = ambiguous
        if not fields and not finalized:
            continue
        fields['finalized'] = finalized
        fields['outcome_updated_at'] = now_ms
        assignments = ', '.join(f'{k}=?' for k in fields)
        conn.execute(
            f'UPDATE accum_alerts SET {assignments} WHERE id=?',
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


def interpretation_line(candidate):
    """由數字機械生成的一句判讀：列成立因子、點名缺口。"""
    factors = []
    width = candidate.get('range_width_24h_pct')
    oi_chg = candidate.get('oi_change_24h_pct')
    short_pct = candidate.get('short_pct')
    funding = candidate.get('funding_rate')
    dist = candidate.get('ema50_dist_pct')
    if width is not None and width <= 4:
        factors.append('區間高度壓縮')
    elif width is not None and width <= 7:
        factors.append('區間壓縮')
    if oi_chg is not None and oi_chg >= 15:
        factors.append('OI 明顯堆積')
    elif oi_chg is not None and oi_chg >= 8:
        factors.append('OI 堆積中')
    if short_pct is not None and short_pct > 70:
        factors.append('空單擁擠')
    elif short_pct is not None and short_pct > 60:
        factors.append('空單偏擠')
    if funding is not None and funding < -0.0003:
        factors.append('空頭付費')
    if dist is not None and -3 <= dist <= 5:
        factors.append('位置貼近 EMA50')
    head = '＋'.join(factors) if factors else '蓄勢因子未明顯成立'
    if oi_chg is None:
        tail = 'OI 對照暖機中，堆積量級待明日驗證'
    elif oi_chg < 8:
        tail = 'OI 尚未堆積，燃料未裝填'
    elif short_pct is not None and short_pct <= 60:
        tail = '空單未擠，軋空燃料有限'
    else:
        tail = '蓄勢結構成立，啟動時機仍不可測'
    return f'判讀：{head}；{tail}。'


def build_accum_alert_message(candidate):
    b = candidate.get('breakdown') or {}

    def pts(key):
        v = b.get(key)
        return '–' if v is None else str(v)

    funding_pct = (candidate['funding_rate'] * 100
                   if candidate.get('funding_rate') is not None else None)
    lines = [
        '🧲 蓄勢觀察（影子量測，非進場訊號）',
        f"{candidate['symbol']}｜價格 {_fmt_price(candidate.get('price'))}"
        f"｜24h {_fmt(candidate.get('change_24h_pct'), '+.2f', '%')}",
        f"蓄勢總分 {candidate.get('score')}/10",
        f"逐項：壓縮 {pts('compression')}/3｜OI堆積 "
        f"{pts('oi_buildup')}/3｜空單 {pts('short_crowd')}/2｜"
        f"費率 {pts('funding')}/1｜位置 {pts('position')}/1",
        f"關鍵數字：24h區間寬度 "
        f"{_fmt(candidate.get('range_width_24h_pct'), '.2f', '%')}"
        f"｜ATR百分位 {_fmt(candidate.get('atr_pctile'), '.2f')}"
        f"｜OI 24h {_fmt(candidate.get('oi_change_24h_pct'), '+.1f', '%')}"
        f"｜空單 {_fmt(candidate.get('short_pct'), '.1f', '%')}"
        f"｜費率 {_fmt(funding_pct, '+.4f', '%/8h')}"
        f"｜距EMA50 {_fmt(candidate.get('ema50_dist_pct'), '+.2f', '%')}",
        interpretation_line(candidate),
        '影子量測中：不開紙上倉、不作進場依據；通知後追蹤 '
        '24h/72h MFE/MAE 與 +5% 先於 -3% 命中，累積 40 次'
        '定案後照預先登記規則評估。',
        '僅供研究，不自動下單。',
    ]
    return '\n'.join(lines)


# ---------------------------------------------------------------- review

def _tw_label(ts_ms):
    return datetime.fromtimestamp(
        ts_ms / 1000, tz=timezone.utc).astimezone(TZ_TW).strftime(
            '%m-%d %H:%M')


def build_accum_review_section(conn, now_ms=None, days=7):
    """週檢討附加段「蓄勢觀察（影子）」。近 days 天無掃描
    快照時回空字串，週檢討逐字不變。"""
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    since_ms = now_ms - days * 24 * 3600 * 1000
    scans = conn.execute(
        'SELECT COUNT(DISTINCT scan_ts), MAX(scan_ts) '
        'FROM accum_snapshots WHERE scan_ts>=?', (since_ms,)).fetchone()
    if not scans or not scans[0]:
        return ''
    scan_rounds, latest_scan = scans[0], scans[1]
    alerts = conn.execute(
        'SELECT symbol, alert_ts, price, score, mfe_24h_pct, '
        'mae_24h_pct, mfe_72h_pct, mae_72h_pct, hit_5_before_3, '
        'ambiguous, finalized FROM accum_alerts '
        'WHERE notified=1 AND alert_ts>=? ORDER BY alert_ts',
        (since_ms,)).fetchall()
    finalized = [a for a in alerts if a[10]]
    resolved = [a for a in finalized if not a[9]]
    hits = sum(1 for a in resolved if a[8] == 1)
    lines = ['🧲 蓄勢觀察（影子量測）']
    if resolved:
        lines.append(
            f'本週掃描 {scan_rounds} 輪｜通知 {len(alerts)} 次'
            f'｜已定案 {len(finalized)} 次｜72h +5% 先於 -3% '
            f'命中 {hits}/{len(resolved)}（{hits / len(resolved):.0%}）')
    else:
        lines.append(
            f'本週掃描 {scan_rounds} 輪｜通知 {len(alerts)} 次'
            f'｜已定案 {len(finalized)} 次｜尚無可判命中率的定案通知')
    if finalized:
        mfes = [a[6] for a in finalized if a[6] is not None]
        maes = [a[7] for a in finalized if a[7] is not None]
        if mfes and maes:
            lines.append(
                f'72h 中位 MFE {statistics.median(mfes):+.2f}%｜'
                f'中位 MAE {statistics.median(maes):+.2f}%（已定案）')
    top = conn.execute(
        'SELECT symbol, score, oi_change_24h_pct, short_pct '
        'FROM accum_snapshots WHERE scan_ts=? '
        'ORDER BY score DESC, COALESCE(oi_change_24h_pct, 0) DESC '
        'LIMIT 10', (latest_scan,)).fetchall()
    if top:
        lines.append(f'最新一輪（{_tw_label(int(latest_scan))}）前 10 名：')
        for symbol, score, oi_chg, short_pct in top:
            lines.append(
                f'- {symbol} {score}/10 分'
                f'｜OI 24h {_fmt(oi_chg, "+.1f", "%")}'
                f'｜空單 {_fmt(short_pct, ".1f", "%")}')
    if alerts:
        lines.append('本週通知後續：')
        for a in alerts:
            (symbol, alert_ts, price, score, mfe24, mae24,
             mfe72, mae72, hit, ambiguous, fin) = a
            if ambiguous:
                outcome = '同根模糊（先後不可判）'
            elif hit == 1:
                outcome = '命中（+5% 先）' + ('' if fin else '，72h 追蹤中')
            elif hit == 0 and fin:
                outcome = '未命中'
            elif hit == 0:
                outcome = '未命中（-3% 先，72h 追蹤中）'
            else:
                outcome = '追蹤中'
            detail = ''
            if fin and mfe72 is not None and mae72 is not None:
                detail = f'｜MFE72 {mfe72:+.2f}% MAE72 {mae72:+.2f}%'
            lines.append(
                f'- {_tw_label(int(alert_ts))} {symbol}（{score}/10 分，'
                f'通知價 {_fmt_price(price)}） → {outcome}{detail}')
    else:
        lines.append('本週無通知（無候選達門檻，或皆在冷卻中）。')
    lines.append(
        '影子量測：累積 40 次定案後照預先登記規則評估'
        '（命中率 >=35% 且 72h 中位 MFE >=+5% 討論升級；'
        '<15% 討論停用或收緊）。')
    return '\n'.join(lines)


# ---------------------------------------------------------------- cycle

def run_accum_cycle(conn, notify, fetch_candles=None, http_get=None,
                    cache=None, now_ms=None, logger=None,
                    sleep=time.sleep):
    """一輪掃描：抓數據→評分→門檻→冷卻→通知→快照與
    通知記帳→更新既有通知結果。核心數據源失敗拋
    ScreenerDataError，呼叫端 log 後跳過該輪。"""
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    started = time.time()
    candidates, meta = build_candidates(
        conn, http_get=http_get, cache=cache, now_ms=now_ms, sleep=sleep)
    notified_alerts = []
    suppressed = []
    for c in candidates:
        if c['score'] < ACCUM_WATCH_SCORE_MIN:
            continue
        if not alert_cooldown_ok(conn, c['symbol'], now_ms):
            suppressed.append(c['symbol'])
            if logger:
                logger.info(
                    'accum watch alert suppressed by cooldown: '
                    '%s score=%s', c['symbol'], c['score'])
            continue
        delivered = False
        try:
            delivered = bool(notify(build_accum_alert_message(c)))
        except Exception:
            delivered = False
        record_alert(conn, c, now_ms, delivered)
        if delivered:
            notified_alerts.append(c['symbol'])
            if logger:
                logger.info(
                    'accum watch alert notified: %s score=%s '
                    'oi_change_24h=%s short_pct=%s',
                    c['symbol'], c['score'],
                    _fmt(c.get('oi_change_24h_pct'), '+.1f'),
                    _fmt(c.get('short_pct'), '.1f'))
        elif logger:
            logger.warning(
                'accum watch alert delivery failed: %s '
                '(recorded notified=0, cooldown not consumed)',
                c['symbol'])
    record_snapshots(conn, now_ms, candidates, set(notified_alerts))
    outcomes_updated = 0
    if fetch_candles is not None:
        try:
            outcomes_updated = update_alert_outcomes(
                conn, fetch_candles, now_ms=now_ms)
        except Exception:
            if logger:
                logger.warning('accum watch outcome update failed')
    top = candidates[0] if candidates else None
    summary = {
        'scan_ts': now_ms,
        'universe': meta['okx_crypto_usdt_swaps'],
        'pool': meta['pool'],
        'matched': meta['matched'],
        'top_symbol': top['symbol'] if top else None,
        'top_score': top['score'] if top else None,
        'alerts_notified': notified_alerts,
        'alerts_suppressed': suppressed,
        'oi_warmup': meta['oi_warmup'],
        'degraded': meta['degraded'],
        'outcomes_updated': outcomes_updated,
        'duration_sec': round(time.time() - started, 1),
    }
    if logger:
        logger.info(
            'accum watch scan complete: universe=%s pool=%s matched=%s '
            'top=%s score=%s alerts=%s suppressed=%s oi_warmup=%s '
            'degraded=%s duration=%ss',
            summary['universe'], summary['pool'], summary['matched'],
            summary['top_symbol'], summary['top_score'],
            len(notified_alerts), len(suppressed),
            'yes' if meta['oi_warmup'] else 'no',
            ','.join(meta['degraded']) if meta['degraded'] else 'none',
            summary['duration_sec'])
    return summary
