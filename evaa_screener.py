"""BinanceWin EVAA 型軋空候選掃描（2026-12-22 使用者定案，影子量測）。

背景：EVAA 2026-11-27 低點約 $1.18，11/30 軋空至 $18.69、
12/02 高點 $20.26，12/05 跌回約 $0.40。機制簽名：幣安
未平倉量一度超過流通量、BSC DEX 流動性僅約 $1.05M、空單
帳戶占比 80.1%、有合約無大所現貨、解鎖前空單擁擠。
2026-12-22 首次全市場掃描（~/workspace/evaa-screener/，
281 個加密永續）最高分 5/10，今天沒有第二個 EVAA；使用者
定案「掃一次，同時做成雷達影子通道常駐掃描」。

本層只做「候選掃描＋通知＋量測」，不是進場訊號：
- 每 6 小時掃描 OKX USDT 永續加密宇宙（instCategory=1，
  排除代幣化股票/ETF 與穩定幣），以 EVAA 簽名評分（滿分
  10，解鎖項無免費數據源不評分）：OI／流通量比、空單
  帳戶占比、負資金費率、DEX 流動性／市值薄、無幣安
  現貨、低流通占比。評分函數與數據管道沿用首次掃描的
  screener.py，未重寫。
- 數據口徑限制（與首次掃描相同）：幣安 fapi 在 Railway
  同樣 geo-block，OI／多空比／資金費率為 OKX 單家口徑，
  系統性低估全市場 OI；只在幣安/Gate/KuCoin 有大 OI、
  OKX 未上合約的幣不在宇宙內（EVAA 本人即是）。幣安
  現貨有無用 data-api.binance.vision 鏡像；流通量用
  CoinGecko；DEX 流動性用 DexScreener（只查初步分數
  前 40 名，池子須符號相符、主流 quote、池價在 OKX 價
  0.5–2 倍內擋同名假幣池）；多空比只抓初步分數前 120
  名。缺數據項一律 0 分並在快照/log 標記，不造假。
- 雙層通知（照首次掃描報告的校準建議）：
  * 絕對警報（EVAA 級）：原門檻總分 >= 7，或 OI／流通量
    比 > 0.5，或空單帳戶占比 > 75%，任一即通知。預期
    極少觸發；同標的絕對警報冷卻 24 小時（避免條件
    持續成立時每 6 小時重複轟炸），相對觀察冷卻中的
    標的升級絕對警報不受相對冷卻阻擋。
  * 相對觀察（OKX 校準）：OI 比門檻改 >0.20→3、>0.10→2、
    >0.05→1（其餘項不變，滿分仍 10），校準總分 >= 6
    通知，同標的冷卻 7 天。
  通知標明影子量測、非進場訊號，附逐項得分、關鍵數字
  與由數字機械生成的一句判讀（不看圖說故事）。
- 每輪掃描全宇宙快照寫入 evaa_screener_snapshots；被
  通知候選寫入 evaa_screener_alerts 並追蹤通知後
  7d/14d MFE/MAE（以通知時價格為基準、4h 已收盤 K 線
  高低價計算）與 +50%/+100% 是否觸及。週檢討附本週
  前 10 名、通知次數與被通知候選後續摘要。累積觸發
  後表現再與使用者討論門檻是否有效；本模組不自動升級
  任何東西、不開紙上倉、不下單。
- 數據源失敗優雅降級：OKX 宇宙或 CoinGecko 抓取失敗
  時該輪掃描跳過並 log（不 crash、不發錯誤通知）；
  幣安現貨清單／資金費率／多空比／DexScreener 失敗時
  該項缺數據 0 分，log 標記 degraded 來源。

環境變數：
- EVAA_SCREENER_ENABLED：預設開啟（1/true/yes/on）；
  設 0/false/no/off 時 worker 不建表、不掃描、不通知，
  行為與本層上線前一致。
- EVAA_SCREENER_INTERVAL_HOURS：掃描間隔小時（預設 6）。
- EVAA_SCREENER_INITIAL_DELAY_SEC：啟動後首次掃描延遲
  秒（預設 60，讓啟動流程先安定）。
- EVAA_SCREENER_ABS_SCORE_MIN：絕對警報原門檻總分
  （預設 7）。
- EVAA_SCREENER_ABS_OI_RATIO：絕對警報 OI／流通量比
  （預設 0.5，嚴格大於）。
- EVAA_SCREENER_ABS_SHORT_PCT：絕對警報空單占比 %
  （預設 75，嚴格大於）。
- EVAA_SCREENER_REL_SCORE_MIN：相對觀察校準總分
  （預設 6）。
- EVAA_SCREENER_COOLDOWN_DAYS：相對觀察同標的冷卻天
  （預設 7）。
- EVAA_SCREENER_ABS_COOLDOWN_HOURS：絕對警報同標的
  冷卻小時（預設 24）。
- EVAA_SCREENER_LS_TOP_N：多空比抓取前 N 名（預設 120）。
- EVAA_SCREENER_DEX_TOP_N：DEX 流動性抓取前 N 名
  （預設 40）。

本模組只有標準函式庫。網路抓取走可注入的 http_get
（預設 urllib），Telegram 發送與 K 線抓取由 worker 以
callback 注入，方便單元測試不碰網路。
"""
import json
import math
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

TZ_TW = ZoneInfo('Asia/Taipei')

__all__ = [
    'EVAA_SCREENER_ENABLED', 'EVAA_SCREENER_INTERVAL_HOURS',
    'EVAA_SCREENER_INITIAL_DELAY_SEC',
    'EVAA_SCREENER_ABS_SCORE_MIN', 'EVAA_SCREENER_ABS_OI_RATIO',
    'EVAA_SCREENER_ABS_SHORT_PCT', 'EVAA_SCREENER_REL_SCORE_MIN',
    'EVAA_SCREENER_COOLDOWN_DAYS', 'EVAA_SCREENER_ABS_COOLDOWN_HOURS',
    'EVAA_SCREENER_LS_TOP_N', 'EVAA_SCREENER_DEX_TOP_N',
    'TIER_ABSOLUTE', 'TIER_RELATIVE',
    'ScreenerDataError', 'MemoryCache', 'score_candidate',
    'classify_alert',
    'init_evaa_screener', 'record_scan_snapshots',
    'alert_cooldown_ok', 'record_alert',
    'update_alert_outcomes', 'build_evaa_alert_message',
    'interpretation_line', 'build_evaa_review_section',
    'build_candidates', 'run_scan_cycle',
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


EVAA_SCREENER_ENABLED = _env_bool('EVAA_SCREENER_ENABLED', True)
EVAA_SCREENER_INTERVAL_HOURS = max(
    0.25, _env_float('EVAA_SCREENER_INTERVAL_HOURS', 6))
EVAA_SCREENER_INITIAL_DELAY_SEC = max(
    0, _env_int('EVAA_SCREENER_INITIAL_DELAY_SEC', 60))
EVAA_SCREENER_ABS_SCORE_MIN = _env_int('EVAA_SCREENER_ABS_SCORE_MIN', 7)
EVAA_SCREENER_ABS_OI_RATIO = _env_float('EVAA_SCREENER_ABS_OI_RATIO', 0.5)
EVAA_SCREENER_ABS_SHORT_PCT = _env_float('EVAA_SCREENER_ABS_SHORT_PCT', 75)
EVAA_SCREENER_REL_SCORE_MIN = _env_int('EVAA_SCREENER_REL_SCORE_MIN', 6)
EVAA_SCREENER_COOLDOWN_DAYS = max(
    0, _env_float('EVAA_SCREENER_COOLDOWN_DAYS', 7))
EVAA_SCREENER_ABS_COOLDOWN_HOURS = max(
    0, _env_float('EVAA_SCREENER_ABS_COOLDOWN_HOURS', 24))
EVAA_SCREENER_LS_TOP_N = max(0, _env_int('EVAA_SCREENER_LS_TOP_N', 120))
EVAA_SCREENER_DEX_TOP_N = max(0, _env_int('EVAA_SCREENER_DEX_TOP_N', 40))

TIER_ABSOLUTE = 'absolute'
TIER_RELATIVE = 'relative'
_TIER_LABELS = {TIER_ABSOLUTE: '絕對警報（EVAA 級）',
                TIER_RELATIVE: '相對觀察（OKX 校準）'}

# OI 比評分帶：絕對（原門檻，EVAA 幣安單家 >1.0 為基準）與
# 校準（OKX 單家口徑，2026-12-22 全市場最高僅 0.251）。
OI_BANDS_ABSOLUTE = (1.0, 0.5, 0.3)    # >t1→3, >t2→2, >t3→1
OI_BANDS_CALIBRATED = (0.20, 0.10, 0.05)

STABLECOINS = {
    'USDT', 'USDC', 'DAI', 'FDUSD', 'TUSD', 'USDE', 'USDS', 'PYUSD',
    'USD1', 'RLUSD', 'GUSD', 'FRAX', 'LUSD', 'USDD', 'BUSD', 'USDP',
    'USDX', 'EURC', 'EURS', 'XUSD', 'SUSD', 'CRVUSD', 'GHO', 'DOLA',
}
TRADFI = {
    'SOXL', 'SOXS', 'GOOGL', 'GOOG', 'NVDA', 'TSLA', 'AAPL', 'MSFT',
    'AMZN', 'META', 'SP500', 'NDX', 'NASDAQ', 'DJI', 'XAU',
    'XAG', 'GOLD', 'SILVER', 'WTI', 'BRENT', 'OIL', 'COPPER', 'NATGAS',
    'MSTR', 'COIN', 'HOOD', 'PLTR', 'AMD', 'INTC', 'MU', 'AVGO',
    'XYZ100', 'US500', 'US100',
}
MAJOR_QUOTES = {'USDT', 'USDC', 'WETH', 'ETH', 'WBNB', 'BNB', 'SOL',
                'WSOL', 'TON', 'DAI', 'USD', 'WBTC', 'BTC'}

_UA = {'User-Agent': 'BinanceWinResearch/5.6 evaa-screener'}


class ScreenerDataError(Exception):
    """核心數據源（OKX 宇宙／CoinGecko）失敗，該輪掃描跳過。"""


# ---------------------------------------------------------------- scoring

def score_candidate(f, oi_bands=OI_BANDS_ABSOLUTE):
    """純評分（沿用首次掃描 screener.py）。f 為特徵 dict；
    缺特徵該項 0 分且 breakdown 標 None。回傳 (total,
    breakdown)。滿分 10（解鎖項無免費數據源不評分）。

    oi_bands 為 OI／流通量比三級門檻：絕對 OI_BANDS_ABSOLUTE
    （>1.0→3、>0.5→2、>0.3→1）或校準 OI_BANDS_CALIBRATED
    （>0.20→3、>0.10→2、>0.05→1），其餘項兩口徑相同。"""
    b = {}
    r = f.get('oi_circ_ratio')
    b['oi_ratio'] = None if r is None else (
        3 if r > oi_bands[0] else
        2 if r > oi_bands[1] else
        1 if r > oi_bands[2] else 0)
    s = f.get('short_pct')
    b['short_crowd'] = None if s is None else (2 if s > 70 else
                                               1 if s > 65 else 0)
    fr = f.get('funding_rate')
    b['funding'] = None if fr is None else (1 if fr < -0.0005 else 0)
    dl = f.get('dex_liq_mcap_pct')
    b['dex_thin'] = None if dl is None else (2 if dl < 1 else
                                             1 if dl < 3 else 0)
    nb = f.get('no_binance_spot')
    b['no_binance_spot'] = None if nb is None else (1 if nb else 0)
    fl = f.get('float_pct')
    b['low_float'] = None if fl is None else (1 if fl < 20 else 0)
    b['unlock'] = None  # 無免費數據源（DefiLlama Pro only）
    total = sum(v for v in b.values() if v is not None)
    return total, b


def classify_alert(candidate, abs_score_min=None, abs_oi_ratio=None,
                   abs_short_pct=None, rel_score_min=None):
    """雙層門檻判定。回傳 TIER_ABSOLUTE／TIER_RELATIVE／None。

    絕對警報：原門檻總分 >= abs_score_min，或 OI／流通量比
    > abs_oi_ratio，或空單占比 > abs_short_pct（嚴格大於，
    與評分門檻一致）。相對觀察：校準總分 >= rel_score_min。
    絕對優先於相對。candidate 須含 score_abs／score_cal 與
    oi_circ_ratio／short_pct（缺值不觸發對應條件）。"""
    if abs_score_min is None:
        abs_score_min = EVAA_SCREENER_ABS_SCORE_MIN
    if abs_oi_ratio is None:
        abs_oi_ratio = EVAA_SCREENER_ABS_OI_RATIO
    if abs_short_pct is None:
        abs_short_pct = EVAA_SCREENER_ABS_SHORT_PCT
    if rel_score_min is None:
        rel_score_min = EVAA_SCREENER_REL_SCORE_MIN
    oi_ratio = candidate.get('oi_circ_ratio')
    short_pct = candidate.get('short_pct')
    if ((candidate.get('score_abs') or 0) >= abs_score_min
            or (oi_ratio is not None and oi_ratio > abs_oi_ratio)
            or (short_pct is not None and short_pct > abs_short_pct)):
        return TIER_ABSOLUTE
    if (candidate.get('score_cal') or 0) >= rel_score_min:
        return TIER_RELATIVE
    return None


# ---------------------------------------------------------------- fetchers

def _default_http_get(url, timeout=20, retries=3, backoff=2.0):
    """urllib JSON GET（沿用 screener.py）：429 與 5xx 退避重試，
    其餘 HTTP 錯誤直接拋出由呼叫端降級處理。"""
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=_UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode('utf-8'))
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 429:
                time.sleep(backoff * (i + 2))
                continue
            if e.code in (500, 502, 503, 504):
                time.sleep(backoff * (i + 1))
                continue
            raise
        except Exception as e:  # network hiccup
            last = e
            time.sleep(backoff * (i + 1))
    raise last


class MemoryCache:
    """程序內快取（掃描每 6 小時一輪，跨輪保留慢變數據：
    幣安現貨清單與 CoinGecko 6h、資金費率與多空比 1h）。"""

    def __init__(self):
        self._store = {}

    def get(self, name, ttl_sec, fetcher):
        now = time.time()
        hit = self._store.get(name)
        if hit is not None and now - hit[0] < ttl_sec:
            return hit[1]
        data = fetcher()
        self._store[name] = (now, data)
        return data

    def merge(self, name, ttl_sec, keys, fetch_missing):
        now = time.time()
        hit = self._store.get(name)
        out = dict(hit[1]) if hit is not None and now - hit[0] < ttl_sec else {}
        missing = [k for k in keys if k not in out]
        if missing:
            out.update(fetch_missing(missing))
            self._store[name] = (now, out)
        return {k: out[k] for k in keys if k in out}


def _fetch_okx_universe(http_get):
    """OKX USDT 永續加密宇宙（instCategory=1；3=代幣化股票/
    ETF、4=其他 TradFi，排除）含價格、24h 量、OI（顆）。
    回傳 (list, counts)。失敗拋出（核心數據源）。"""
    inst = http_get(
        'https://www.okx.com/api/v5/public/instruments?instType=SWAP')['data']
    tickers = {t['instId']: t for t in http_get(
        'https://www.okx.com/api/v5/market/tickers?instType=SWAP')['data']}
    oi = {o['instId']: o for o in http_get(
        'https://www.okx.com/api/v5/public/open-interest?instType=SWAP')['data']}
    counts = {}
    out = []
    for i in inst:
        if i.get('settleCcy') != 'USDT' or i.get('state') != 'live':
            continue
        counts[i.get('instCategory')] = counts.get(i.get('instCategory'), 0) + 1
        if i.get('instCategory') != '1':
            continue
        inst_id = i['instId']
        base = inst_id.split('-')[0]
        t = tickers.get(inst_id, {})
        o = oi.get(inst_id, {})
        out.append({
            'symbol': base,
            'inst_id': inst_id,
            'price': float(t['last']) if t.get('last') else None,
            'vol_usd_24h': (float(t['volCcy24h']) * float(t['last']))
                           if t.get('volCcy24h') and t.get('last') else None,
            'oi_coins': float(o['oiCcy']) if o.get('oiCcy') else None,
            'oi_usd': float(o['oiUsd']) if o.get('oiUsd') else None,
        })
    if not out:
        raise ScreenerDataError('OKX universe empty')
    return out, counts


def _fetch_binance_spot_bases(http_get, cache):
    def _fetch():
        d = http_get(
            'https://data-api.binance.vision/api/v3/exchangeInfo', timeout=30)
        return sorted({s['baseAsset'] for s in d['symbols']
                       if s['quoteAsset'] == 'USDT' and s['status'] == 'TRADING'})
    return set(cache.get('binance_spot_bases', 6 * 3600, _fetch))


def _fetch_coingecko(http_get, cache, pages=10, sleep=time.sleep):
    """CoinGecko 市值前 ~2500 名。免費層節流：逐頁間隔 6 秒，
    快取 6h。失敗拋出（核心數據源，該輪跳過）。"""
    def _fetch():
        rows = []
        for p in range(1, pages + 1):
            url = ('https://api.coingecko.com/api/v3/coins/markets'
                   f'?vs_currency=usd&order=market_cap_desc&per_page=250&page={p}'
                   '&sparkline=false')
            rows.extend(http_get(url, timeout=30, retries=5, backoff=8))
            if p < pages:
                sleep(6)
        if not rows:
            raise ScreenerDataError('CoinGecko returned no rows')
        return rows
    return cache.get('coingecko_markets', 6 * 3600, _fetch)


def _fetch_funding(http_get, cache, inst_ids, sleep=time.sleep):
    def _fetch(missing):
        out = {}
        for inst_id in missing:
            try:
                d = http_get(
                    'https://www.okx.com/api/v5/public/funding-rate'
                    f'?instId={inst_id}', retries=3, backoff=3)
                if d.get('data'):
                    out[inst_id] = float(d['data'][0]['fundingRate'])
            except Exception:
                pass  # 單檔失敗缺數據 0 分，不拖垮整輪
            sleep(0.12)
        return out
    return cache.merge('okx_funding', 3600, inst_ids, _fetch)


def _fetch_long_short(http_get, cache, ccys, sleep=time.sleep):
    def _fetch(missing):
        out = {}
        for ccy in missing:
            try:
                d = http_get(
                    'https://www.okx.com/api/v5/rubik/stat/contracts/'
                    f'long-short-account-ratio?ccy={ccy}&period=1H',
                    retries=3, backoff=3)
                if d.get('data'):
                    ratio = float(d['data'][0][1])
                    out[ccy] = {'ls_ratio': ratio,
                                'short_pct': 100.0 / (1.0 + ratio)}
            except Exception:
                pass
            sleep(0.3)
        return out
    return cache.merge('okx_long_short', 3600, ccys, _fetch)


def _fetch_dex_liquidity(http_get, symbol, ref_price=None):
    """前 5 大可信 DEX 池流動性合計（USD）。池子須 base 符號
    相符、quote 為主流資產、池價在參考價 0.5–2 倍內（擋同名
    假幣池）。查無可信池回 None（無數據 != 零流動性）。"""
    try:
        d = http_get(
            f'https://api.dexscreener.com/latest/dex/search?q={symbol}',
            retries=3, backoff=3)
    except Exception:
        return None
    pools = []
    for p in d.get('pairs') or []:
        base = (p.get('baseToken') or {}).get('symbol', '')
        quote = (p.get('quoteToken') or {}).get('symbol', '')
        liq = (p.get('liquidity') or {}).get('usd')
        px = p.get('priceUsd')
        if base.upper() != symbol.upper() \
                or quote.upper() not in MAJOR_QUOTES or not liq:
            continue
        if ref_price and px:
            r = float(px) / ref_price
            if r < 0.5 or r > 2.0:
                continue
        pools.append(float(liq))
    if not pools:
        return None
    pools.sort(reverse=True)
    return sum(pools[:5])


def build_candidates(http_get=None, cache=None, ls_top_n=None,
                     dex_top_n=None, sleep=time.sleep):
    """完整掃描管線（沿用 screener.py build_candidates）。

    回傳 (candidates, meta)。candidates 每筆含 score_abs／
    breakdown_abs（原門檻）與 score_cal／breakdown_cal
    （OKX 校準），依校準分數排序。meta['degraded'] 列出
    本輪降級的數據源（缺項 0 分）。
    核心數據源（OKX 宇宙／CoinGecko）失敗拋 ScreenerDataError，
    呼叫端跳過該輪。初步分數排名（決定多空比／DEX 抓取
    名單）用校準分數：相對觀察層需要多空比覆蓋到校準
    高分者，絕對警報的 OI／空單條件不依賴排名覆蓋
    （OI 全宇宙、空單 >75% 者初步分數必然靠前）。
    """
    if http_get is None:
        http_get = _default_http_get
    if cache is None:
        cache = MemoryCache()
    if ls_top_n is None:
        ls_top_n = EVAA_SCREENER_LS_TOP_N
    if dex_top_n is None:
        dex_top_n = EVAA_SCREENER_DEX_TOP_N
    degraded = []

    try:
        universe, cat_counts = _fetch_okx_universe(http_get)
    except ScreenerDataError:
        raise
    except Exception as exc:
        raise ScreenerDataError(f'OKX universe failed: {exc}') from exc

    try:
        bn_spot = _fetch_binance_spot_bases(http_get, cache)
    except Exception:
        bn_spot = None
        degraded.append('binance_spot')

    try:
        cg = _fetch_coingecko(http_get, cache, sleep=sleep)
    except ScreenerDataError:
        raise
    except Exception as exc:
        raise ScreenerDataError(f'CoinGecko failed: {exc}') from exc
    cg_by_symbol = {}
    for row in cg:  # 市值降冪，同 symbol 取第一筆
        sym = (row.get('symbol') or '').upper()
        if sym and sym not in cg_by_symbol:
            cg_by_symbol[sym] = row

    excluded, unmatched, cands = [], [], []
    for u in universe:
        sym = u['symbol'].upper()
        if sym in STABLECOINS:
            excluded.append((sym, 'stablecoin'))
            continue
        if sym in TRADFI:
            excluded.append((sym, 'tradfi'))
            continue
        row = cg_by_symbol.get(sym)
        if not row or not row.get('circulating_supply'):
            unmatched.append(sym)
            continue
        cg_price, okx_price = row.get('current_price'), u['price']
        if cg_price and okx_price:
            ratio = okx_price / cg_price
            if ratio < 0.5 or ratio > 2.0:
                unmatched.append(f'{sym}(price mismatch x{ratio:.2f})')
                continue
        circ = float(row['circulating_supply'])
        total_supply = row.get('total_supply') or row.get('max_supply')
        float_pct = (100.0 * circ / float(total_supply)) if total_supply else None
        cands.append({
            'symbol': sym,
            'name': row.get('name'),
            'coingecko_id': row.get('id'),
            'inst_id': u['inst_id'],
            'price': okx_price,
            'market_cap': row.get('market_cap'),
            'fdv': row.get('fully_diluted_valuation'),
            'circulating': circ,
            'float_pct': float_pct,
            'oi_coins': u['oi_coins'],
            'oi_usd': u['oi_usd'],
            'oi_circ_ratio': (u['oi_coins'] / circ) if u['oi_coins'] else None,
            'vol_usd_24h': u['vol_usd_24h'],
            'no_binance_spot': (None if bn_spot is None
                                else sym not in bn_spot),
            'short_pct': None, 'funding_rate': None,
            'dex_liquidity_usd': None, 'dex_liq_mcap_pct': None,
        })

    try:
        funding = _fetch_funding(
            http_get, cache, [c['inst_id'] for c in cands], sleep=sleep)
    except Exception:
        funding = {}
        degraded.append('funding')
    for c in cands:
        c['funding_rate'] = funding.get(c['inst_id'])
    if cands and all(c['funding_rate'] is None for c in cands) \
            and 'funding' not in degraded:
        degraded.append('funding')

    for c in cands:
        c['partial_score'], _ = score_candidate(c, OI_BANDS_CALIBRATED)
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
            c['ls_ratio'] = ls[c['symbol']]['ls_ratio']
    if ls_top_n and cands and all(
            c['short_pct'] is None for c in cands[:ls_top_n]) \
            and 'long_short' not in degraded:
        degraded.append('long_short')

    for c in cands:
        c['score_pre_dex'], _ = score_candidate(c, OI_BANDS_CALIBRATED)
    cands.sort(key=lambda c: -c['score_pre_dex'])

    dex_failures = 0
    for c in cands[:dex_top_n]:
        liq = _fetch_dex_liquidity(http_get, c['symbol'],
                                   ref_price=c['price'])
        if liq is None:
            dex_failures += 1
        # 池流動性 > 市值疑假池或市值過期，標無數據不給分
        if liq is not None and c['market_cap'] and liq > c['market_cap']:
            liq = None
        c['dex_liquidity_usd'] = liq
        if liq is not None and c['market_cap']:
            c['dex_liq_mcap_pct'] = 100.0 * liq / c['market_cap']
        sleep(0.25)
    if dex_top_n and cands and dex_failures >= min(dex_top_n, len(cands)):
        degraded.append('dexscreener')

    for c in cands:
        c['score_abs'], c['breakdown_abs'] = score_candidate(
            c, OI_BANDS_ABSOLUTE)
        c['score_cal'], c['breakdown_cal'] = score_candidate(
            c, OI_BANDS_CALIBRATED)
    cands.sort(key=lambda c: (-c['score_cal'], -c['score_abs'],
                              -(c['oi_circ_ratio'] or 0)))

    meta = {
        'okx_usdt_swaps_by_inst_category': cat_counts,
        'okx_crypto_usdt_swaps': len(universe),
        'matched': len(cands),
        'excluded': excluded,
        'unmatched_count': len(unmatched),
        'unmatched_sample': unmatched[:30],
        'ls_enriched_top_n': ls_top_n,
        'dex_enriched_top_n': dex_top_n,
        'degraded': degraded,
    }
    return cands, meta


# ---------------------------------------------------------------- storage

_SNAPSHOTS_SQL = """
CREATE TABLE IF NOT EXISTS evaa_screener_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_ts INTEGER NOT NULL,
    symbol TEXT NOT NULL,
    inst_id TEXT,
    name TEXT,
    price REAL,
    market_cap REAL,
    fdv REAL,
    float_pct REAL,
    oi_coins REAL,
    oi_usd REAL,
    oi_circ_ratio REAL,
    short_pct REAL,
    funding_rate REAL,
    dex_liquidity_usd REAL,
    dex_liq_mcap_pct REAL,
    no_binance_spot INTEGER,
    vol_usd_24h REAL,
    score_abs INTEGER NOT NULL,
    score_cal INTEGER NOT NULL,
    breakdown_abs TEXT,
    breakdown_cal TEXT,
    alert_tier TEXT,
    notified INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
)
"""

_ALERTS_SQL = """
CREATE TABLE IF NOT EXISTS evaa_screener_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    inst_id TEXT,
    tier TEXT NOT NULL,
    alert_ts INTEGER NOT NULL,
    price REAL,
    score_abs INTEGER,
    score_cal INTEGER,
    breakdown_abs TEXT,
    breakdown_cal TEXT,
    oi_circ_ratio REAL,
    short_pct REAL,
    funding_rate REAL,
    dex_liq_mcap_pct REAL,
    float_pct REAL,
    no_binance_spot INTEGER,
    notified INTEGER NOT NULL DEFAULT 0,
    mfe_7d_pct REAL,
    mae_7d_pct REAL,
    mfe_14d_pct REAL,
    mae_14d_pct REAL,
    hit_50 INTEGER,
    hit_100 INTEGER,
    finalized_7d INTEGER NOT NULL DEFAULT 0,
    finalized_14d INTEGER NOT NULL DEFAULT 0,
    outcome_updated_at INTEGER,
    created_at INTEGER NOT NULL
)
"""


def init_evaa_screener(conn):
    """建表（IF NOT EXISTS，舊 DB 直接沿用；新表無遷移需求，
    日後加欄比照 early_breakout 的 ALTER TABLE 模式）。"""
    conn.execute(_SNAPSHOTS_SQL)
    conn.execute(_ALERTS_SQL)
    conn.execute(
        'CREATE INDEX IF NOT EXISTS idx_evaa_snap_scan '
        'ON evaa_screener_snapshots(scan_ts)')
    conn.execute(
        'CREATE INDEX IF NOT EXISTS idx_evaa_snap_symbol '
        'ON evaa_screener_snapshots(symbol, scan_ts)')
    conn.execute(
        'CREATE INDEX IF NOT EXISTS idx_evaa_alert_symbol '
        'ON evaa_screener_alerts(symbol, tier, alert_ts)')
    conn.commit()


def _bool_int(value):
    return None if value is None else (1 if value else 0)


def record_scan_snapshots(conn, scan_ts, candidates, alert_outcomes=None):
    """寫入整輪掃描快照（全宇宙）。alert_outcomes 為
    {symbol: (tier, notified)}，未達門檻者 tier=None。
    回傳寫入列數。"""
    alert_outcomes = alert_outcomes or {}
    rows = []
    for c in candidates:
        tier, notified = alert_outcomes.get(c['symbol'], (None, 0))
        rows.append((
            int(scan_ts), c['symbol'], c.get('inst_id'), c.get('name'),
            c.get('price'), c.get('market_cap'), c.get('fdv'),
            c.get('float_pct'), c.get('oi_coins'), c.get('oi_usd'),
            c.get('oi_circ_ratio'), c.get('short_pct'),
            c.get('funding_rate'), c.get('dex_liquidity_usd'),
            c.get('dex_liq_mcap_pct'), _bool_int(c.get('no_binance_spot')),
            c.get('vol_usd_24h'), int(c.get('score_abs') or 0),
            int(c.get('score_cal') or 0),
            json.dumps(c.get('breakdown_abs') or {}),
            json.dumps(c.get('breakdown_cal') or {}),
            tier, 1 if notified else 0, int(scan_ts)))
    conn.executemany(
        'INSERT INTO evaa_screener_snapshots '
        '(scan_ts, symbol, inst_id, name, price, market_cap, fdv, '
        'float_pct, oi_coins, oi_usd, oi_circ_ratio, short_pct, '
        'funding_rate, dex_liquidity_usd, dex_liq_mcap_pct, '
        'no_binance_spot, vol_usd_24h, score_abs, score_cal, '
        'breakdown_abs, breakdown_cal, alert_tier, notified, '
        'created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        rows)
    conn.commit()
    return len(rows)


def alert_cooldown_ok(conn, symbol, tier, now_ms, cooldown_days=None,
                      abs_cooldown_hours=None):
    """同標的同層級冷卻：距上次成功通知須達冷卻期。
    相對觀察預設 7 天、絕對警報預設 24 小時；兩層分開計，
    相對冷卻中升級絕對警報不受阻擋。通知失敗（notified=0）
    不消耗冷卻，下一輪重試。"""
    if cooldown_days is None:
        cooldown_days = EVAA_SCREENER_COOLDOWN_DAYS
    if abs_cooldown_hours is None:
        abs_cooldown_hours = EVAA_SCREENER_ABS_COOLDOWN_HOURS
    row = conn.execute(
        'SELECT MAX(alert_ts) FROM evaa_screener_alerts '
        'WHERE symbol=? AND tier=? AND notified=1',
        (symbol, tier)).fetchone()
    last = row[0] if row else None
    if last is None:
        return True
    if tier == TIER_ABSOLUTE:
        cooldown_ms = abs_cooldown_hours * 3600 * 1000
    else:
        cooldown_ms = cooldown_days * 24 * 3600 * 1000
    return now_ms - int(last) >= cooldown_ms


def record_alert(conn, candidate, tier, alert_ts, notified):
    """寫入通知紀錄（成功或失敗都記，notified 區分）。
    回傳新列 id。MFE/MAE 追蹤只看 notified=1 者。"""
    cur = conn.execute(
        'INSERT INTO evaa_screener_alerts '
        '(symbol, inst_id, tier, alert_ts, price, score_abs, score_cal, '
        'breakdown_abs, breakdown_cal, oi_circ_ratio, short_pct, '
        'funding_rate, dex_liq_mcap_pct, float_pct, no_binance_spot, '
        'notified, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (candidate['symbol'], candidate.get('inst_id'), tier,
         int(alert_ts), candidate.get('price'),
         candidate.get('score_abs'), candidate.get('score_cal'),
         json.dumps(candidate.get('breakdown_abs') or {}),
         json.dumps(candidate.get('breakdown_cal') or {}),
         candidate.get('oi_circ_ratio'), candidate.get('short_pct'),
         candidate.get('funding_rate'),
         candidate.get('dex_liq_mcap_pct'), candidate.get('float_pct'),
         _bool_int(candidate.get('no_binance_spot')),
         1 if notified else 0, int(alert_ts)))
    conn.commit()
    return cur.lastrowid


def _window_mfe_mae(bars, base_price, start_ms, days):
    """(mfe_pct, mae_pct, complete)：通知後 days 天窗口內
    4h 已收盤 K 線高低價對通知價。窗口完整定義：已有根
    close_ms 達到 start+days（4h 對齊容許 1 秒誤差）。
    未完整回 (None, None, False)，不定案不猜測。"""
    end_ms = start_ms + days * 24 * 3600 * 1000
    window = [b for b in bars
              if start_ms <= b['open_ms'] and b['close_ms'] <= end_ms]
    complete = bool(bars) and bars[-1]['close_ms'] >= end_ms - 1000
    if not complete or not window or not base_price:
        return None, None, False
    mfe = (max(b['high'] for b in window) / base_price - 1.0) * 100.0
    mae = (min(b['low'] for b in window) / base_price - 1.0) * 100.0
    return mfe, mae, True


def update_alert_outcomes(conn, fetch_candles, now_ms=None):
    """更新被通知候選的 7d/14d MFE/MAE 與 +50%/+100% 觸及。

    fetch_candles(inst_id) -> 已收盤 K 線 dicts（open_ms、
    high、low、close_ms），worker 以 OKX 4h 注入；抓取
    失敗該筆跳過下輪再試。hit_50/hit_100 在 14d 窗口內
    觀察到即填 1，窗口走完未觸及填 0。回傳更新列數。"""
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    rows = conn.execute(
        'SELECT id, inst_id, alert_ts, price FROM evaa_screener_alerts '
        'WHERE notified=1 AND finalized_14d=0 ORDER BY alert_ts').fetchall()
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
        fields = {}
        mfe7, mae7, done7 = _window_mfe_mae(bars, price, alert_ts, 7)
        if done7:
            fields['mfe_7d_pct'] = mfe7
            fields['mae_7d_pct'] = mae7
            fields['finalized_7d'] = 1
        mfe14, mae14, done14 = _window_mfe_mae(bars, price, alert_ts, 14)
        window14 = [b for b in bars
                    if alert_ts <= b['open_ms']
                    and b['close_ms'] <= alert_ts + 14 * 24 * 3600 * 1000]
        if window14:
            peak = max(b['high'] for b in window14)
            if peak >= price * 1.5:
                fields['hit_50'] = 1
            if peak >= price * 2.0:
                fields['hit_100'] = 1
        if done14:
            fields['mfe_14d_pct'] = mfe14
            fields['mae_14d_pct'] = mae14
            fields['finalized_14d'] = 1
            fields.setdefault('hit_50', 0)
            fields.setdefault('hit_100', 0)
        if not fields:
            continue
        fields['outcome_updated_at'] = now_ms
        assignments = ', '.join(f'{k}=?' for k in fields)
        conn.execute(
            f'UPDATE evaa_screener_alerts SET {assignments} WHERE id=?',
            (*fields.values(), row_id))
        updated += 1
    if updated:
        conn.commit()
    return updated


# ---------------------------------------------------------------- message

def _fmt(value, spec, suffix=''):
    return (format(value, spec) + suffix) if value is not None else '無數據'


def _fmt_price(value):
    if value is None:
        return '—'
    return f'{value:.6g}'


def _fmt_usd(value):
    if value is None:
        return '無數據'
    if abs(value) >= 1e9:
        return f'${value / 1e9:.2f}B'
    if abs(value) >= 1e6:
        return f'${value / 1e6:.1f}M'
    if abs(value) >= 1e3:
        return f'${value / 1e3:.0f}K'
    return f'${value:.0f}'


def interpretation_line(candidate):
    """由數字機械生成的一句判讀：列出成立的結構因子，
    並點名最關鍵的缺口（OI 燃料量級／空單未擠）。"""
    factors = []
    oi_ratio = candidate.get('oi_circ_ratio')
    short_pct = candidate.get('short_pct')
    funding = candidate.get('funding_rate')
    dex_pct = candidate.get('dex_liq_mcap_pct')
    float_pct = candidate.get('float_pct')
    if oi_ratio is not None and oi_ratio > 0.5:
        factors.append('OI 超過流通量一半')
    elif oi_ratio is not None and oi_ratio > 0.10:
        factors.append('OI 燃料偏高（OKX 口徑）')
    if short_pct is not None and short_pct > 70:
        factors.append('空單擁擠')
    elif short_pct is not None and short_pct > 65:
        factors.append('空單偏擠')
    if funding is not None and funding < -0.0005:
        factors.append('空頭付費')
    if dex_pct is not None and dex_pct < 1:
        factors.append('DEX 流動性極薄')
    elif dex_pct is not None and dex_pct < 3:
        factors.append('DEX 流動性薄')
    if candidate.get('no_binance_spot'):
        factors.append('無幣安現貨')
    if float_pct is not None and float_pct < 20:
        factors.append('低流通')
    head = '＋'.join(factors) if factors else '結構因子未明顯成立'
    if oi_ratio is None:
        tail = 'OI 數據缺失，燃料量級無法判讀'
    elif oi_ratio <= 0.05:
        tail = 'OI 燃料量級遠低於 EVAA，比較像脆弱而非已裝填'
    elif short_pct is not None and short_pct <= 65:
        tail = '空單尚未擠，軋空燃料未裝填'
    else:
        tail = '結構接近軋空易感型態，時機仍不可測'
    return f'判讀：{head}；{tail}。'


def build_evaa_alert_message(candidate, tier):
    """EVAA 型候選通知（純文字，影子量測標明）。"""
    b_abs = candidate.get('breakdown_abs') or {}
    b_cal = candidate.get('breakdown_cal') or {}

    def pts(b, key):
        v = b.get(key)
        return '–' if v is None else str(v)

    name = candidate.get('name') or ''
    funding_pct = (candidate['funding_rate'] * 100
                   if candidate.get('funding_rate') is not None else None)
    nb = candidate.get('no_binance_spot')
    nb_text = '無數據' if nb is None else ('無' if nb else '有')
    icon = '🚨' if tier == TIER_ABSOLUTE else '🔭'
    lines = [
        f'{icon} EVAA 型軋空候選（影子量測，非進場訊號）',
        f"層級：{_TIER_LABELS.get(tier, tier)}",
        f"{candidate['symbol']} {name}｜價格 "
        f"{_fmt_price(candidate.get('price'))}｜市值 "
        f"{_fmt_usd(candidate.get('market_cap'))}",
        f"總分：絕對 {candidate.get('score_abs')}/10｜"
        f"校準 {candidate.get('score_cal')}/10",
        # 逐項一律「絕對得分/校準得分」；2026-12-23 修復：
        # 舊版 OI 比以外各項校準欄誤印該項滿分（2/1/2/1/1）
        # 而非校準得分，總分本身正確。
        f"逐項（絕對/校準）：OI比 {pts(b_abs, 'oi_ratio')}/"
        f"{pts(b_cal, 'oi_ratio')}（滿分3）｜空單 "
        f"{pts(b_abs, 'short_crowd')}/{pts(b_cal, 'short_crowd')}｜費率 "
        f"{pts(b_abs, 'funding')}/{pts(b_cal, 'funding')}｜"
        f"DEX薄 {pts(b_abs, 'dex_thin')}/{pts(b_cal, 'dex_thin')}｜"
        f"無幣安現貨 {pts(b_abs, 'no_binance_spot')}/"
        f"{pts(b_cal, 'no_binance_spot')}｜低流通 "
        f"{pts(b_abs, 'low_float')}/{pts(b_cal, 'low_float')}｜"
        f"解鎖 無數據",
        f"關鍵數字：OI/流通 {_fmt(candidate.get('oi_circ_ratio'), '.3f')}"
        f"｜空單 {_fmt(candidate.get('short_pct'), '.1f', '%')}"
        f"｜費率 {_fmt(funding_pct, '+.4f', '%/8h')}"
        f"｜DEX/市值 {_fmt(candidate.get('dex_liq_mcap_pct'), '.2f', '%')}"
        f"｜流通占比 {_fmt(candidate.get('float_pct'), '.1f', '%')}"
        f"｜幣安現貨：{nb_text}",
        interpretation_line(candidate),
        '影子量測中：不開紙上倉、不作進場依據；通知後追蹤 '
        '7d/14d MFE/MAE，累積觸發後評估門檻是否有效。',
        '僅供研究，不自動下單。',
    ]
    return '\n'.join(lines)


# ---------------------------------------------------------------- review

def _tw_label(ts_ms):
    return datetime.fromtimestamp(
        ts_ms / 1000, tz=timezone.utc).astimezone(TZ_TW).strftime(
            '%m-%d %H:%M')


def build_evaa_review_section(conn, now_ms=None, days=7):
    """週檢討附加段「EVAA 型軋空候選（影子）」。

    近 days 天無掃描快照時回傳空字串，週檢討輸出與本層
    上線前逐字一致。內容：掃描輪數、通知次數（分層）、
    最新一輪前 10 名、本週被通知候選的後續 MFE/MAE。"""
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    since_ms = now_ms - days * 24 * 3600 * 1000
    scans = conn.execute(
        'SELECT COUNT(DISTINCT scan_ts), MAX(scan_ts) '
        'FROM evaa_screener_snapshots WHERE scan_ts>=?',
        (since_ms,)).fetchone()
    if not scans or not scans[0]:
        return ''
    scan_rounds, latest_scan = scans[0], scans[1]
    alerts = conn.execute(
        'SELECT symbol, tier, alert_ts, price, score_abs, score_cal, '
        'mfe_7d_pct, mae_7d_pct, mfe_14d_pct, mae_14d_pct, '
        'hit_50, hit_100, finalized_7d, finalized_14d '
        'FROM evaa_screener_alerts '
        'WHERE notified=1 AND alert_ts>=? ORDER BY alert_ts',
        (since_ms,)).fetchall()
    abs_n = sum(1 for a in alerts if a[1] == TIER_ABSOLUTE)
    rel_n = sum(1 for a in alerts if a[1] == TIER_RELATIVE)
    lines = ['🔭 EVAA 型軋空候選（影子量測）']
    lines.append(
        f'本週掃描 {scan_rounds} 輪｜通知 {len(alerts)} 次'
        f'（絕對警報 {abs_n}／相對觀察 {rel_n}）')
    top = conn.execute(
        'SELECT symbol, score_abs, score_cal, oi_circ_ratio, short_pct '
        'FROM evaa_screener_snapshots WHERE scan_ts=? '
        'ORDER BY score_cal DESC, score_abs DESC, '
        'COALESCE(oi_circ_ratio, 0) DESC LIMIT 10',
        (latest_scan,)).fetchall()
    if top:
        lines.append(f'最新一輪（{_tw_label(int(latest_scan))}）前 10 名'
                     '（校準/絕對分）：')
        for symbol, score_abs, score_cal, oi_ratio, short_pct in top:
            lines.append(
                f'- {symbol} {score_cal}/{score_abs} 分'
                f'｜OI/流通 {_fmt(oi_ratio, ".3f")}'
                f'｜空單 {_fmt(short_pct, ".1f", "%")}')
    if alerts:
        lines.append('本週被通知候選後續：')
        for a in alerts:
            (symbol, tier, alert_ts, price, score_abs, score_cal,
             mfe7, mae7, mfe14, mae14, hit50, hit100,
             fin7, fin14) = a
            if fin14 and mfe14 is not None:
                outcome = f'14d MFE {mfe14:+.1f}% MAE {mae14:+.1f}%（定案）'
            elif fin7 and mfe7 is not None:
                outcome = f'7d MFE {mfe7:+.1f}% MAE {mae7:+.1f}%（14d 追蹤中）'
            else:
                outcome = '追蹤中（7d 未走完）'
            hits = []
            if hit50:
                hits.append('+50% 已觸及')
            if hit100:
                hits.append('+100% 已觸及')
            hit_text = f"｜{'、'.join(hits)}" if hits else ''
            lines.append(
                f'- {_tw_label(int(alert_ts))} {symbol}'
                f'（{_TIER_LABELS.get(tier, tier)}，校準 {score_cal}/'
                f'絕對 {score_abs} 分，通知價 {_fmt_price(price)}）'
                f' → {outcome}{hit_text}')
    else:
        lines.append('本週無通知（無候選跨過雙層門檻，或皆在冷卻中）。')
    lines.append(
        '影子量測：滿 20 次觸發或 8 週後評估門檻是否有效，'
        '再討論調整。')
    return '\n'.join(lines)


# ---------------------------------------------------------------- cycle

def run_scan_cycle(conn, notify, fetch_candles=None, http_get=None,
                   cache=None, now_ms=None, logger=None,
                   sleep=time.sleep):
    """一輪完整掃描：抓數據→評分→雙層判定→冷卻去重→
    通知→快照與通知記帳→更新既有通知的 MFE/MAE。

    notify(text) 成功回傳 True、失敗回 False 或拋例外
    （worker 注入 telegram 包裝）。fetch_candles(inst_id)
    供 MFE/MAE 更新（None 時跳過結果更新）。
    核心數據源失敗拋 ScreenerDataError，呼叫端 log 後
    跳過該輪（不 crash、不發錯誤通知）。
    回傳 summary dict 供 worker log。"""
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    started = time.time()
    candidates, meta = build_candidates(
        http_get=http_get, cache=cache, sleep=sleep)
    outcomes = {}
    notified_alerts = []
    suppressed = []
    for c in candidates:
        tier = classify_alert(c)
        if tier is None:
            continue
        if not alert_cooldown_ok(conn, c['symbol'], tier, now_ms):
            outcomes[c['symbol']] = (tier, 0)
            suppressed.append((c['symbol'], tier))
            if logger:
                logger.info(
                    'evaa screener alert suppressed by cooldown: '
                    '%s tier=%s score_cal=%s score_abs=%s',
                    c['symbol'], tier, c.get('score_cal'),
                    c.get('score_abs'))
            continue
        delivered = False
        try:
            delivered = bool(notify(build_evaa_alert_message(c, tier)))
        except Exception:
            delivered = False
        record_alert(conn, c, tier, now_ms, delivered)
        outcomes[c['symbol']] = (tier, 1 if delivered else 0)
        if delivered:
            notified_alerts.append((c['symbol'], tier))
            if logger:
                logger.info(
                    'evaa screener alert notified: %s tier=%s '
                    'score_cal=%s score_abs=%s oi_ratio=%s short_pct=%s',
                    c['symbol'], tier, c.get('score_cal'),
                    c.get('score_abs'),
                    _fmt(c.get('oi_circ_ratio'), '.3f'),
                    _fmt(c.get('short_pct'), '.1f'))
        elif logger:
            logger.warning(
                'evaa screener alert delivery failed: %s tier=%s '
                '(recorded notified=0, cooldown not consumed)',
                c['symbol'], tier)
    record_scan_snapshots(conn, now_ms, candidates, outcomes)
    outcomes_updated = 0
    if fetch_candles is not None:
        try:
            outcomes_updated = update_alert_outcomes(
                conn, fetch_candles, now_ms=now_ms)
        except Exception:
            if logger:
                logger.warning('evaa screener outcome update failed')
    top = candidates[0] if candidates else None
    summary = {
        'scan_ts': now_ms,
        'universe': meta['okx_crypto_usdt_swaps'],
        'matched': meta['matched'],
        'top_symbol': top['symbol'] if top else None,
        'top_score_cal': top['score_cal'] if top else None,
        'top_score_abs': top['score_abs'] if top else None,
        'alerts_notified': notified_alerts,
        'alerts_suppressed': suppressed,
        'degraded': meta['degraded'],
        'outcomes_updated': outcomes_updated,
        'duration_sec': round(time.time() - started, 1),
    }
    if logger:
        logger.info(
            'evaa screener scan complete: universe=%s matched=%s '
            'top=%s cal=%s abs=%s alerts=%s suppressed=%s '
            'degraded=%s duration=%ss',
            summary['universe'], summary['matched'],
            summary['top_symbol'], summary['top_score_cal'],
            summary['top_score_abs'], len(notified_alerts),
            len(suppressed),
            ','.join(meta['degraded']) if meta['degraded'] else 'none',
            summary['duration_sec'])
    return summary
