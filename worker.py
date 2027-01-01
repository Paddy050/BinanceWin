"""BinanceWin V5.6 - public futures market research alerts; never places orders."""
import os
import time
import json
import random
import sqlite3
import logging
import threading
from pathlib import Path
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import shutil
from collections import Counter
from digest55 import build_digest, failed_extended, tally, watch_entry, STATS_KEY
from signal_log import health_check, init_signal_log, log_signal, update_outcome
# 影子特徵（2026-12-31）：RSI 背離＋清算代理，只記錄不進評分。
from shadow_features import shadow_features_from_bars
# 日線結構層（2026-12-31）：日線 MACD/阻力支撐/EMA50 趨勢，
# 只隨訊號與計畫記錄，不進評分/門檻/推播。見 daily_structure.py。
from daily_structure import daily_structure_from_bars
# ADX＋布林寬度百分位（2026-12-31）：趨勢強度/波動擠壓影子
# 記錄，只隨訊號與計畫記錄，不進評分/門檻/推播。
# 見 trend_volatility.py。ADX_BBW_ENABLED=0 停用（欄位存 NULL）。
from trend_volatility import trend_volatility_from_bars
# 底部箱體分形（2027-01-02）：大週期底部箱體＋下降趨勢線＋
# 突破觸發距離影子記錄，只隨訊號與計畫記錄，不進評分/門檻/
# 推播。見 bottom_box.py。BOTTOM_BOX_ENABLED=0 停用。
from bottom_box import bottom_box_from_bars
BOTTOM_BOX_ENABLED = os.getenv(
    'BOTTOM_BOX_ENABLED', '1').strip().lower() not in (
        '0', 'false', 'no', 'off')
ADX_BBW_ENABLED = os.getenv(
    'ADX_BBW_ENABLED', '1').strip().lower() not in (
        '0', 'false', 'no', 'off')
from db_path import backup_dir_for, ensure_db_ready, resolve_db_path
# v2 主設定（2026-12-16 使用者授權）：既有強訊號之上再加五道門檻，
# 未過關降級為觀察（記錄＋digest，不發即時強訊號）。設定與門檻
# 定義集中在 v2_gate.py；既有評分門檻不放寬，強訊號只會變少。
from v2_gate import (V2_STRONG_COOLDOWN_MIN, apply_v2_gate,
                     auto_demote_state, demotion_reason_counts,
                     evaluate_v2_gate)
# 一次性合併（2026-12-16）：把備份的 6 筆 signal_features 併入
# Volume DB，旗標檔存在即跳過；見 merge_backup_once.py。
from merge_backup_once import merge_backup_once
# Telegram 發送（2026-12-16）：長逾時＋重試＋單行失敗 log，
# 修整點 ReadTimeoutError 與 traceback 噪音；見 telegram_send.py。
from telegram_send import (TelegramDeliveryError, send_telegram_message,
                           send_telegram_photo)
# 紙上執行層（2026-12-18 使用者授權 Phase 1）：強訊號自動算紙上
# 倉位與風控、實際行情結算、週檢討；不接交易所 API、不下真單。
# PAPER_EXEC_ENABLED=0 時本層完全不介入，訊號流程與原版一致；
# 紙上出錯只寫 warning，絕不拖垮掃描與通知。見 paper_exec.py。
from paper_exec import (PAPER_EXEC_ENABLED, PAPER_REVIEW_WEEKDAY,
                        TIER_CANDIDATE, build_weekly_review, init_paper,
                        open_paper_symbols, open_paper_trade,
                        paper_plan_block, paper_status_line,
                        plan_paper_trade, settle_paper)
# 每日候選層（2026-12-18 使用者授權）：每天固定時間從最近一輪
# 掃描的候選池挑排名前 N 名可操作標的，紙上以候選層分開追蹤。
# DAILY_CANDIDATE_ENABLED=0 時完全不介入；候選層出錯只寫
# warning，絕不拖垮掃描與強訊號通知。見 daily_candidates.py。
from daily_candidates import (CANDIDATE_GUARANTEE_ENABLED,
                              DAILY_CANDIDATE_ENABLED,
                              DAILY_CANDIDATE_HOUR_TPE,
                              DAILY_CANDIDATE_TOP_N, build_daily_message,
                              guarantee_auto_off_status,
                              init_daily_candidates, record_daily_picks,
                              select_daily_candidates)
# 訊號圖表與結構敘述（2026-12-18 使用者授權）：強訊號與每日
# 候選附 1h K 線圖（趨勢線／壓力區／分段止盈）與結構敘述；
# 圖表失敗 fallback 原純文字訊息，絕不擋強訊號。停用
# （SIGNAL_CHART_ENABLED=0）時訊息逐字與原版一致。見
# signal_chart.py。
from signal_chart import (CHART_CANDLES, CHART_TIMEFRAME,
                          SIGNAL_CHART_ENABLED, analyze_structure,
                          build_candidate_caption,
                          build_early_breakout_caption,
                          build_strong_caption, fibonacci_line, measure_ref_zones,
                          narrative_line, render_chart_png,
                          staged_targets,
                          structure_level)
# 早期突破觀察（2026-12-19 使用者批准，影子量測）：築底突破
# 初期（4h 區間突破＋RVOL>=1.8＋24h 漲幅<15%）即時發觀察
# 通知並記錄 4h/12h/24h 結果，累積 100 次觸發後評估。不是
# 進場訊號、不開紙上倉、不影響 v2／候選層門檻。
# EARLY_BREAKOUT_ENABLED=0 時不建表、不評估、不通知。
# 觸發時以 1h EMA50 分組（預先登記定義）。2026-12-25
# 使用者定案恢復逆勢通知：EARLY_BREAKOUT_FILTER_COUNTER_TREND
# 預設關閉，順勢／逆勢都發 Telegram（分組照常記錄）；
# env 設 1/true 可重新開啟過濾。EMA50 資料不足視同順勢
# 照常通知（fail-open）。
# 見 early_breakout.py。
from early_breakout import (EARLY_BREAKOUT_COOLDOWN_HOURS,
                            EARLY_BREAKOUT_ENABLED,
                            EARLY_BREAKOUT_FILTER_COUNTER_TREND,
                            EARLY_BREAKOUT_RVOL_MIN,
                            TREND_UNKNOWN,
                            build_early_breakout_message,
                            build_early_breakout_review_section,
                            classify_trend,
                            early_breakout_cooldown_ok,
                            evaluate_early_breakout,
                            init_early_breakout,
                            open_early_breakout_symbols,
                            record_early_breakout_trigger,
                            should_notify_early_breakout,
                            update_early_breakout_outcomes)
# EVAA 型軋空候選掃描（2026-12-22 使用者定案，影子量測）：
# 每 6 小時掃描 OKX 加密永續宇宙，以 EVAA 簽名（OI／流通
# 量比、空單擁擠、負費率、DEX 薄、無幣安現貨、低流通）
# 評分，雙層通知（絕對警報原門檻／相對觀察 OKX 校準），
# 快照與被通知候選 7d/14d MFE/MAE 全記錄。不是進場訊號、
# 不開紙上倉、不影響 v2／候選層／早期突破門檻。
# EVAA_SCREENER_ENABLED=0 時不建表、不掃描、不通知。
# 見 evaa_screener.py。
from evaa_screener import (EVAA_SCREENER_ABS_COOLDOWN_HOURS,
                           EVAA_SCREENER_ABS_OI_RATIO,
                           EVAA_SCREENER_ABS_SCORE_MIN,
                           EVAA_SCREENER_ABS_SHORT_PCT,
                           EVAA_SCREENER_COOLDOWN_DAYS,
                           EVAA_SCREENER_ENABLED,
                           EVAA_SCREENER_INITIAL_DELAY_SEC,
                           EVAA_SCREENER_INTERVAL_HOURS,
                           EVAA_SCREENER_REL_SCORE_MIN,
                           MemoryCache, ScreenerDataError,
                           build_evaa_review_section,
                           init_evaa_screener, run_scan_cycle)
# 蓄勢觀察＋加速異動影子通道（2026-12-23 使用者定案，
# 影子量測）：ZEC 單根 15m +9.2% 無前兆拉升後，使用者
# 定案兩條都建——蓄勢觀察每小時給壓縮＋OI 堆積＋空單
# 擁擠的埋伏觀察名單（抓有前兆的蓄勢型），加速異動每
# 5 分鐘以 5m/15m 量價異動抓拉升初期。皆非進場訊號、
# 不開紙上倉、不影響 v2／候選層／早期突破／EVAA 門檻；
# 各累積 40 次定案後照預先登記規則評估。
# ACCUM_WATCH_ENABLED=0 / VELOCITY_ALERT_ENABLED=0 時
# 各自不建表、不掃描、不通知。
# 見 accumulation_watch.py、velocity_alert.py。
from accumulation_watch import (ACCUM_WATCH_COOLDOWN_HOURS,
                                ACCUM_WATCH_ENABLED,
                                ACCUM_WATCH_INITIAL_DELAY_SEC,
                                ACCUM_WATCH_INTERVAL_HOURS,
                                ACCUM_WATCH_SCORE_MIN,
                                build_accum_review_section,
                                init_accum_watch, run_accum_cycle)
# 可操作計畫層（2026-12-25 使用者批准，影子驗證）：輪詢四條
# 影子通道觸發表，確認（下一根已收盤 15m）＋共振達門檻才
# A 級即時推播附完整計畫與倉位框圖，計畫進紙上獨立 tier
# 結算；B 級只記錄＋每小時摘要一行。不改既有通道通知。
# ACTIONABLE_PLAN_ENABLED=0 時不建表、不輪詢。見
# actionable_plan.py。
from actionable_plan import (ACTIONABLE_A_COOLDOWN_H,
                             ACTIONABLE_A_SCORE_MIN,
                             ACTIONABLE_CONFIRM_BARS,
                             ACTIONABLE_INTERVAL_MIN,
                             ACTIONABLE_PLAN_ENABLED,
                             b_digest_line,
                             build_actionable_review_section,
                             init_actionable_plan,
                             run_actionable_cycle)
# 影子通道降噪（2026-12-25 使用者定案）：五條影子通道觸發
# 照常記錄／量測／冷卻，預設不即時推播；即時推播只保留
# v2 強訊號與可操作計畫 A 級。env SHADOW_NOTIFY_<通道>=1
# 逐通道恢復（SHADOW_NOTIFY_ALL=1 全恢復）。見 shadow_notify.py。
from shadow_notify import (gate_shadow_notify, shadow_digest_line,
                           shadow_notify_enabled, shadow_notify_status)
from velocity_alert import (VELOCITY_ALERT_CHANGE_15M_MIN_PCT,
                            VELOCITY_ALERT_CHANGE_5M_MIN_PCT,
                            VELOCITY_ALERT_COOLDOWN_HOURS,
                            VELOCITY_ALERT_ENABLED,
                            VELOCITY_ALERT_INITIAL_DELAY_SEC,
                            VELOCITY_ALERT_INTERVAL_MIN,
                            VELOCITY_ALERT_RVOL_MIN,
                            VELOCITY_CAP_ENABLED,
                            build_velocity_review_section,
                            init_velocity_alert, run_velocity_cycle)

import requests
import numpy as np
import pandas as pd

LOG = logging.getLogger('binancewin')
HTTP = requests.Session()
HTTP.headers.update({'User-Agent': 'BinanceWinResearch/5.6'})
# DB 路徑解析：DB_PATH env > /app/data（Railway Volume）> /app/scanner.sqlite3（暫存）。
# 詳見 db_path.py；啟動遷移在 main() 的 ensure_db_ready。
DB, DB_SOURCE = resolve_db_path()
TIMEOUT = float(os.getenv('HTTP_TIMEOUT', '12'))
TOP_N = max(1, min(100, int(os.getenv('TOP_N', '30'))))
RETRIES = max(0, min(5, int(os.getenv('API_RETRIES', '2'))))
OKX = 'https://www.okx.com'
BINGX = 'https://open-api.bingx.com'
SCAN_OFFSET = 35
CANDIDATE_DIGEST_ENABLED = os.getenv('CANDIDATE_DIGEST_ENABLED', '1') == '1'
CANDIDATE_DIGEST_MAX = max(1,min(3,int(os.getenv('CANDIDATE_DIGEST_MAX','3'))))
CANDIDATE_DIGEST_COOLDOWN_MIN = max(60,min(1440,int(os.getenv('CANDIDATE_DIGEST_COOLDOWN_MIN','120'))))
CANDIDATE_DIGEST_MAX_AGE = 30*60
# Optional explicitly configured exchange-listed equity-linked swaps.
# Exact symbols must be confirmed from live exchange instrument listings.
EQUITY_SYMBOLS = list(dict.fromkeys(x.strip().upper() for x in os.getenv('EQUITY_SYMBOLS', 'RKLB,TSLA,SNXX,SNDK,SPCX,MU,MUU,NVDA,NVDL').split(',') if x.strip()))
# Explicit exchange instrument mapping. These are symbol IDs, NOT proof of the underlying asset.
OKX_EQUITY_INST_IDS = {
    'RKLB': 'RKLB-USDT-SWAP', 'TSLA': 'TSLA-USDT-SWAP',
    'SNXX': 'SNXX-USDT-SWAP', 'SNDK': 'SNDK-USDT-SWAP',
    'SPCX': 'SPCX-USDT-SWAP', 'MU': 'MU-USDT-SWAP',
    'MUU': 'MUU-USDT-SWAP', 'NVDA': 'NVDA-USDT-SWAP',
    'NVDL': 'NVDL-USDT-SWAP',
}

WATCH_ALERTS = os.getenv('WATCH_ALERTS', '0') == '1'
WATCH_MIN_VOLUME = float(os.getenv('WATCH_MIN_VOLUME', '1.2'))
WATCH_MAX_PER_SCAN = max(0, min(10, int(os.getenv('WATCH_MAX_PER_SCAN', '3'))))
FEE_BPS = float(os.getenv('ROUND_TRIP_FEE_BPS', '10'))
SLIPPAGE_BPS = float(os.getenv('ROUND_TRIP_SLIPPAGE_BPS', '6'))
ATR_SL = float(os.getenv('ATR_STOP_MULTIPLE', '1.5'))
RISK_REWARD = float(os.getenv('TAKE_PROFIT_R', '2.0'))
SCORE_STRONG = int(os.getenv('SCORE_STRONG', '90'))
SCORE_CANDIDATE = int(os.getenv('SCORE_CANDIDATE', '80'))
SCORE_WATCH = int(os.getenv('SCORE_WATCH', '70'))
# Conservative: matching a ticker does NOT verify the tracked equity.
# Unverified equity-like ticker contracts are always suppressed unless explicitly allowlisted.
MAX_CANDLE_AGE_MIN = int(os.getenv('MAX_CANDLE_AGE_MIN', '50'))
TZ = ZoneInfo('Asia/Taipei')
ALERT_COOLDOWN_MIN = max(0, int(os.getenv('ALERT_COOLDOWN_MIN', '120')))
SCORE_CHANGE_ALERT = max(1, int(os.getenv('SCORE_CHANGE_ALERT', '15')))
DAILY_REPORT_HOUR = max(0, min(23, int(os.getenv('DAILY_REPORT_HOUR_TW', '21'))))
BACKUP_DIR = backup_dir_for(DB)
BACKUP_KEEP_DAYS = max(1, int(os.getenv('BACKUP_KEEP_DAYS', '14')))
MAX_STOP_PCT = float(os.getenv('MAX_STOP_PCT', '5'))
MAX_RISK_PER_TRADE_PCT = float(os.getenv('MAX_RISK_PER_TRADE_PCT', '1'))
MAX_NOTIONAL_PCT = float(os.getenv('MAX_NOTIONAL_PCT', '100'))
SIM_CAPITAL_USDT = float(os.getenv('SIM_CAPITAL_USDT', '150'))
# Explicit allowlist of independently confirmed instrument IDs; symbol matching alone is NOT verification.
VERIFIED_EQUITY_CONTRACTS = set(x.strip().upper() for x in os.getenv('VERIFIED_EQUITY_CONTRACTS', '').split(',') if x.strip())



# Strict filters; all are research heuristics, not validated profit probabilities.
BREAKOUT_BUFFER_ATR = float(os.getenv('BREAKOUT_BUFFER_ATR', '0.10'))
MIN_BODY_RATIO = float(os.getenv('MIN_BODY_RATIO', '0.55'))
STRICT_MIN_VOLUME = float(os.getenv('STRICT_MIN_VOLUME', '1.8'))
MAX_EXTENSION_ATR = float(os.getenv('MAX_EXTENSION_ATR', '1.8'))
MAX_ENTRY_DRIFT_ATR = float(os.getenv('MAX_ENTRY_DRIFT_ATR', '0.5'))
MIN_ROOM_R = float(os.getenv('MIN_ROOM_R', '1.5'))
MAX_RSI_LONG = float(os.getenv('MAX_RSI_LONG', '72'))
MIN_RSI_SHORT = float(os.getenv('MIN_RSI_SHORT', '28'))
# Manual UTC time windows: YYYY-MM-DDTHH:MM/YYYY-MM-DDTHH:MM separated by commas.
# Keep empty if no independently verified calendar is maintained.
EVENT_BLACKOUT_UTC = os.getenv('EVENT_BLACKOUT_UTC', '')
EVENT_WINDOWS = []
for _window in EVENT_BLACKOUT_UTC.split(','):
    if not _window.strip(): continue
    try:
        _a, _b = _window.strip().split('/')
        _start = datetime.fromisoformat(_a.replace('Z','+00:00'))
        _end = datetime.fromisoformat(_b.replace('Z','+00:00'))
        if _start.tzinfo is None: _start = _start.replace(tzinfo=timezone.utc)
        if _end.tzinfo is None: _end = _end.replace(tzinfo=timezone.utc)
        if _end <= _start: raise ValueError('end before start')
        EVENT_WINDOWS.append((_start.astimezone(timezone.utc),_end.astimezone(timezone.utc)))
    except Exception as exc:
        raise ValueError(f'Invalid EVENT_BLACKOUT_UTC window: {_window!r}') from exc

def in_event_blackout(when):
    when=when.astimezone(timezone.utc)
    return any(a<=when<=b for a,b in EVENT_WINDOWS)

def strict_conditions(d15, d1h, d4h, d5m, row, past, direction, volatility, volume, rv, trend4, trend1, trend5):
    sign=1 if direction=='偏多' else -1
    candle_range=max(float(row.high-row.low),1e-12)
    body=abs(float(row.close-row.open))/candle_range
    boundary=float(past.high.max() if sign==1 else past.low.min())
    breakout=sign*(float(row.close)-boundary)>=BREAKOUT_BUFFER_ATR*volatility
    candle_color=sign*(float(row.close-row.open))>0
    ema20=float(d15.close.ewm(span=20,adjust=False).mean().iloc[-1])
    extension=sign*(float(row.close)-ema20)/volatility
    # Nearest previous swing resistance/support, excluding the 20-bar breakout window.
    older=d15.iloc[-81:-21]
    room_r=None
    if len(older)>=20:
        levels=older.high if sign==1 else older.low
        candidates=levels[levels>float(row.close)] if sign==1 else levels[levels<float(row.close)]
        if not candidates.empty:
            nearest=float(candidates.min() if sign==1 else candidates.max())
            room_r=sign*(nearest-float(row.close))/(ATR_SL*volatility)
    checks={
      '4H趨勢':bool(trend4), '1H動能':bool(trend1),'5M確認':bool(trend5),
      '有效突破':bool(breakout and candle_color and body>=MIN_BODY_RATIO),
      '放量':bool(volume>=STRICT_MIN_VOLUME),
      '避免追價':bool(-0.5<=extension<=MAX_EXTENSION_ATR),
      'RSI不極端':bool(rv<=MAX_RSI_LONG if sign==1 else rv>=MIN_RSI_SHORT),
      '前方空間':bool(room_r is None or room_r>=MIN_ROOM_R),
    }
    return checks,room_r,extension

class MarketError(Exception):
    pass

def request_json(base, path, params=None):
    last = None
    for attempt in range(RETRIES + 1):
        try:
            r = HTTP.get(base + path, params=params, timeout=TIMEOUT)
            if r.status_code in (408, 429, 500, 502, 503, 504):
                raise MarketError(f'HTTP {r.status_code}')
            r.raise_for_status()
            data = r.json()
            code = str(data.get('code', '0')) if isinstance(data, dict) else '0'
            if code not in ('0', '200', ''):
                raise MarketError(f'API code={code} msg={data.get("msg", "")}')
            return data
        except (requests.RequestException, ValueError, MarketError) as exc:
            last = exc
            if attempt == RETRIES:
                break
            time.sleep(min(12, 1.5 ** attempt + random.uniform(.2, .8)))
    raise MarketError(f'{base}{path}: {last}')

def okx_get(path, params=None):
    data = request_json(OKX, path, params)
    if not isinstance(data, dict) or str(data.get('code')) != '0' or not isinstance(data.get('data'), list):
        raise MarketError('Unexpected OKX response')
    return data['data']

def bingx_get(path, params=None):
    data = request_json(BINGX, path, params)
    if not isinstance(data, dict):
        raise MarketError('Unexpected BingX response')
    return data.get('data')

def spread_ok(bid, ask):
    if bid <= 0 or ask <= 0 or ask < bid:
        return False
    return 100 * (ask - bid) / ((ask + bid) / 2) <= float(os.getenv('MAX_SPREAD_PCT', '.15'))

def okx_universe():
    instruments = okx_get('/api/v5/public/instruments', {'instType': 'SWAP'})
    allowed = {x['instId'] for x in instruments if x.get('state') == 'live' and x.get('settleCcy') == 'USDT' and x.get('instId', '').endswith('-USDT-SWAP')}
    tickers = okx_get('/api/v5/market/tickers', {'instType': 'SWAP'})
    ranked = []
    for t in tickers:
        if t.get('instId') not in allowed:
            continue
        try:
            turnover = float(t.get('volCcy24h') or 0) * float(t.get('last') or 0)
            bid, ask = float(t.get('bidPx') or 0), float(t.get('askPx') or 0)
            if turnover > 0 and spread_ok(bid, ask):
                ranked.append((turnover, t['instId']))
        except (ValueError, TypeError):
            continue
    ranked.sort(reverse=True)
    if not ranked:
        raise MarketError('OKX returned no eligible swaps')
    return [s for _, s in ranked[:TOP_N]]

def bingx_universe():
    contracts = bingx_get('/openApi/swap/v2/quote/contracts')
    tickers = bingx_get('/openApi/swap/v2/quote/ticker')
    if isinstance(contracts, dict):
        contracts = [contracts]
    if isinstance(tickers, dict):
        tickers = [tickers]
    if not isinstance(contracts, list) or not isinstance(tickers, list):
        raise MarketError('Unexpected BingX universe')
    allowed = {x['symbol'] for x in contracts if x.get('symbol', '').endswith('-USDT') and str(x.get('status', '1')) in ('1', 'TRADING')}
    ranked = []
    for t in tickers:
        symbol = t.get('symbol')
        if symbol not in allowed:
            continue
        try:
            turnover = float(t.get('quoteVolume') or 0)
            if turnover > 0:
                ranked.append((turnover, symbol))
        except (ValueError, TypeError):
            continue
    ranked.sort(reverse=True)
    if not ranked:
        raise MarketError('BingX returned no eligible swaps')
    return [s for _, s in ranked[:TOP_N]]

def candles(venue, symbol, interval, limit=220):
    duration = {'1m':60000,'5m':300000, '15m':900000, '1h':3600000, '4h':14400000, '1d':86400000}[interval]
    rows = []
    if venue == 'OKX':
        data = okx_get('/api/v5/market/history-candles', {'instId': symbol, 'bar': {'1m':'1m','5m':'5m','15m':'15m','1h':'1H','4h':'4H','1d':'1D'}[interval], 'limit': min(limit, 300)})
        for x in data:
            if len(x) < 9 or str(x[8]) != '1':
                continue
            start = int(x[0])
            rows.append([start, float(x[1]), float(x[2]), float(x[3]), float(x[4]), float(x[5]), float(x[7]), start + duration - 1])
    else:
        data = bingx_get('/openApi/swap/v3/quote/klines', {'symbol': symbol, 'interval': interval, 'limit': limit})
        if not isinstance(data, list):
            raise MarketError('Unexpected BingX candles')
        for x in data:
            start = int(x['time'])
            close = float(x['close'])
            base_volume = float(x.get('volume') or 0)
            quote_volume = float(x.get('quoteVolume') or base_volume * close)
            rows.append([start, float(x['open']), float(x['high']), float(x['low']), close, base_volume, quote_volume, start + duration - 1])
    df = pd.DataFrame(rows, columns=['open_ms', 'open', 'high', 'low', 'close', 'volume', 'quote_volume', 'close_ms'])
    if df.empty:
        raise MarketError(f'No closed candles: {venue} {symbol}')
    df = df.drop_duplicates('open_ms').sort_values('open_ms').reset_index(drop=True)
    return df[df.close_ms < int(time.time() * 1000)].reset_index(drop=True)

# 日線結構影子記錄（2026-12-31）：已收盤日線一天只變一次，
# 以 (venue, symbol, UTC 日期) 快取，同標的當日只抓一次；
# 只在有訊號／計畫時才抓，不增加全宇宙掃描請求。
# DAILY_STRUCTURE_ENABLED=0 停用（欄位存 NULL，行為回到舊版）。
DAILY_STRUCTURE_ENABLED = os.getenv(
    'DAILY_STRUCTURE_ENABLED', '1').strip().lower() not in (
        '0', 'false', 'no', 'off')
_DAILY_BARS_CACHE = {}


def fetch_daily_bars(venue, symbol):
    """已收盤日線 dict 列表（150 根）；停用或失敗回傳 []。

    candles() 已過濾未收盤根（OKX confirm 旗標＋close_ms<now），
    不會用到未收盤日線。失敗不進快取，下一筆訊號再重試。
    """
    if not DAILY_STRUCTURE_ENABLED and not BOTTOM_BOX_ENABLED:
        return []
    day = datetime.now(timezone.utc).date().isoformat()
    key = (venue, symbol, day)
    cached = _DAILY_BARS_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        df = candles(venue, symbol, '1d', 150)
        bars = [{'open_ms': int(r.open_ms), 'close_ms': int(r.close_ms),
                 'open': float(r.open), 'high': float(r.high),
                 'low': float(r.low), 'close': float(r.close),
                 'quote_volume': float(r.quote_volume)}
                for r in df.itertuples()]
    except Exception:
        LOG.warning('daily bars fetch failed %s %s', venue, symbol)
        return []
    # 清掉舊日期，避免快取無限長大。
    for stale in [k for k in _DAILY_BARS_CACHE if k[2] != day]:
        del _DAILY_BARS_CACHE[stale]
    _DAILY_BARS_CACHE[key] = bars
    return bars


def cvd_proxy_from_bars(closes, opens, quote_volumes):
    """K 線量價代理（CVD proxy），純函式，方便單元測試。

    以收盤漲跌方向為符號、quote_volume 為權重加總，再除以總成交額，
    值域 -1~1。輸入長度不一致、總成交額 <= 0、或有非有限數時回傳 None。
    這不是真正的 taker CVD：公開 K 線沒有 taker 買賣拆分。
    """
    try:
        if not (len(closes) == len(opens) == len(quote_volumes)) or not closes:
            return None
        total = 0.0
        signed = 0.0
        for close, open_, qvol in zip(closes, opens, quote_volumes):
            close, open_, qvol = float(close), float(open_), float(qvol)
            if not all(np.isfinite(x) for x in (close, open_, qvol)) or qvol < 0:
                return None
            total += qvol
            signed += (1.0 if close > open_ else -1.0 if close < open_ else 0.0) * qvol
        return signed / total if total > 0 else None
    except (TypeError, ValueError):
        return None


def funding_percentile(history, current):
    """當前資金費率在 history 裡的分位（0~1），純函式。

    history 樣本 < 10 筆回傳 None（分位不可信）；current 非有限數
    回傳 None。
    """
    try:
        if current is None or not np.isfinite(float(current)):
            return None
        rates = [float(x) for x in history]
    except (TypeError, ValueError):
        return None
    if len(rates) < 10 or any(not np.isfinite(x) for x in rates):
        return None
    return sum(1 for x in rates if x <= float(current)) / len(rates)


def macd_hist(close):
    m = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
    return m - m.ewm(span=9, adjust=False).mean()

def rsi(close, period=14):
    delta = close.diff()
    up = delta.clip(lower=0).ewm(alpha=1/period, adjust=False, min_periods=period).mean()
    down = (-delta.clip(upper=0)).ewm(alpha=1/period, adjust=False, min_periods=period).mean()
    ratio = up / down.replace(0, np.nan)
    return (100 - 100/(1 + ratio)).where(down != 0, 100).where(~((up == 0) & (down == 0)), 50)

def kdj(df):
    low, high = df.low.rolling(9).min(), df.high.rolling(9).max()
    rsv = (100 * (df.close - low) / (high - low).replace(0, np.nan)).fillna(50)
    k = rsv.ewm(alpha=1/3, adjust=False).mean()
    d = k.ewm(alpha=1/3, adjust=False).mean()
    return k, d, 3*k-2*d

def signal(d15, d1h):
    result = evaluate(d15, d1h)
    return result if result and result['grade'] == '強訊號' else None

def equity_universe(venue):
    """Match requested tickers to exact live USDT swaps; never invent contracts.

    Some tickers may represent ETFs, leveraged products or unrelated crypto tokens.
    A symbol match alone does NOT prove a contract tracks a US equity.
    """
    if not EQUITY_SYMBOLS:
        return [], list(EQUITY_SYMBOLS)
    if venue == 'OKX':
        instruments = okx_get('/api/v5/public/instruments', {'instType': 'SWAP'})
        live = [x['instId'] for x in instruments
                if x.get('state') == 'live' and x.get('settleCcy') == 'USDT'
                and x.get('instId', '').endswith('-USDT-SWAP')]
        for inst in instruments:
            if inst.get('instId') in OKX_EQUITY_INST_IDS.values():
                LOG.info('OKX CONTRACT METADATA (not equity verification): %s',
                         json.dumps({k:inst.get(k) for k in ('instId','instType','state','settleCcy','ctValCcy','ctVal','uly','instFamily')},ensure_ascii=False))
        template = lambda ticker: OKX_EQUITY_INST_IDS.get(ticker, ticker + '-USDT-SWAP')
    else:
        contracts = bingx_get('/openApi/swap/v2/quote/contracts')
        if isinstance(contracts, dict):
            contracts = [contracts]
        live = [x['symbol'] for x in contracts
                if x.get('symbol', '').endswith('-USDT')
                and str(x.get('status', '1')) in ('1', 'TRADING')]
        template = lambda ticker: ticker + '-USDT'
    live = set(live)
    found = [(ticker, template(ticker)) for ticker in EQUITY_SYMBOLS if template(ticker) in live]
    missing = [ticker for ticker in EQUITY_SYMBOLS if template(ticker) not in live]
    for ticker in missing:
        LOG.info('WATCHLIST NOT LISTED on %s: %s', venue, ticker)
    for ticker, symbol in found:
        LOG.info('WATCHLIST SYMBOL FOUND on %s: %s -> %s (underlying unverified)', venue, ticker, symbol)
    return [symbol for _, symbol in found], missing

def atr(df, period=14):
    prev = df.close.shift(1)
    true_range = pd.concat([(df.high-df.low).abs(), (df.high-prev).abs(), (df.low-prev).abs()], axis=1).max(axis=1)
    return true_range.ewm(alpha=1/period, adjust=False, min_periods=period).mean()

def evaluate(d15, d1h, d4h=None, d5m=None, historical=False, diagnostics=None):
    """Closed-candle-only research score. No score is a probability of profit."""
    if d4h is None or d5m is None or min(len(d15),len(d1h),len(d4h),len(d5m)) < 40:
        return None
    row = d15.iloc[-1]
    now_ms = int(time.time()*1000)
    if not historical and now_ms - int(row.close_ms) > MAX_CANDLE_AGE_MIN*60000:
        raise MarketError('Stale 15m candle')
    past = d15.iloc[-21:-1]
    h = d1h[d1h.close_ms <= row.close_ms]
    four = d4h[d4h.close_ms <= row.close_ms]
    five = d5m[d5m.close_ms <= row.close_ms]
    if min(len(h),len(four),len(five)) < 35:
        return None
    base = float(past.quote_volume.median())
    volume = float(row.quote_volume/base) if base > 0 else 0
    rv = float(rsi(d15.close).iloc[-1]); k,d,j=kdj(d15)
    kval,dval,jval=map(float,(k.iloc[-1],d.iloc[-1],j.iloc[-1]))
    macd1 = float(macd_hist(h.close).iloc[-1])
    macd4 = float(macd_hist(four.close).iloc[-1])
    ma4 = float(four.close.ewm(span=20,adjust=False).mean().iloc[-1])
    ma5 = float(five.close.ewm(span=12,adjust=False).mean().iloc[-1])
    volatility = float(atr(d15).iloc[-1])
    if not all(np.isfinite(x) for x in (volume,rv,kval,dval,jval,macd1,macd4,ma4,ma5,volatility)) or volatility<=0:
        return None
    # 影子特徵（2026-12-31）：RSI 背離＋清算成交量節點代理，
    # 已收盤 15m 計算，只隨訊號記錄，不進評分/門檻/通知。
    _bars15 = [
        {'close_ms': int(b.close_ms), 'open': float(b.open),
         'high': float(b.high), 'low': float(b.low),
         'close': float(b.close),
         'quote_volume': float(b.quote_volume)}
        for b in d15.itertuples()]
    _shadow = shadow_features_from_bars(_bars15)
    # ADX＋布林寬度（2026-12-31）：已收盤 15m＋1h（h 已以
    # 訊號 K 線收盤切面），只隨訊號記錄，不進評分/門檻/通知。
    _tv = trend_volatility_from_bars(_bars15, [
        {'close_ms': int(b.close_ms), 'high': float(b.high),
         'low': float(b.low), 'close': float(b.close)}
        for b in h.itertuples()]) if ADX_BBW_ENABLED else {}
    results=[]; compared=[]
    if in_event_blackout(datetime.fromtimestamp(int(row.close_ms)/1000,timezone.utc)):
        if diagnostics is not None: diagnostics['reasons']={'事件封鎖'}
        return None
    for direction, sign in [('偏多',1),('偏空',-1)]:
        breakout = row.close > past.high.max() if sign==1 else row.close < past.low.min()
        near = row.close >= past.high.max()-0.5*volatility if sign==1 else row.close <= past.low.min()+0.5*volatility
        trend4 = sign*(float(four.close.iloc[-1])-ma4)>0 and sign*macd4>0
        trend1 = sign*macd1>0
        trend5 = sign*(float(five.close.iloc[-1])-ma5)>0
        momentum = sign*(kval-dval)>0
        rsi_ok = rv>=52 if sign==1 else rv<=48
        volume_ok = volume>=1.5
        checks,room_r,extension = strict_conditions(d15,h,four,five,row,past,direction,volatility,volume,rv,trend4,trend1,trend5)
        # 25 trend + 25 breakout/volume + 20 MACD + 15 RSI + 10 KDJ + 5 liquidity proxy
        score = (15*trend4 + 10*trend5 + 15*breakout + 10*volume_ok + 20*trend1 + 15*rsi_ok + 10*momentum + 5*(base>0))
        if diagnostics is not None:
            missing_strict = {name for name,passed in checks.items() if not passed}
            if not momentum: missing_strict.add('KDJ未同向')
            if not rsi_ok: missing_strict.add('RSI未同向')
            if score<SCORE_STRONG: missing_strict.add('基礎評分未達')
            compared.append((int(score), direction, missing_strict))
        # Strict mode: a high numerical score cannot override mandatory safety filters.
        mandatory=all(checks.values()) and momentum and rsi_ok
        if score>=SCORE_STRONG and mandatory:
            grade='強訊號'
        elif score>=SCORE_CANDIDATE and trend4 and trend1 and near:
            grade='候選訊號'
        elif score>=SCORE_WATCH and near:
            grade='觀察訊號'
        else:
            continue
        stop_distance=ATR_SL*volatility
        entry=float(row.close); stop=entry-sign*stop_distance
        if stop<=0 or 100*stop_distance/entry>MAX_STOP_PCT:
            if diagnostics is not None: missing_strict.add('停損距離超限')
            continue
        target=entry+sign*stop_distance*RISK_REWARD
        missing=[name for name,passed in [('4H趨勢',trend4),('1H動能',trend1),('5M確認',trend5),('突破',breakout),('放量',volume_ok),('RSI',rsi_ok),('KDJ',momentum)] if not passed]
        # cvd_proxy：K 線量價代理（不是真正的 taker CVD）。
        # 最近 20 根已收盤 15m K 線，記錄用，不進評分、不改門檻。
        _recent = d15.iloc[-20:]
        cvd_proxy = cvd_proxy_from_bars(
            list(_recent.close), list(_recent.open), list(_recent.quote_volume))
        results.append({'direction':direction,'grade':grade,'score':int(score),'missing':missing,'price':entry,
                        'stop':stop,'target':target,'atr':volatility,'volume':volume,'rsi':rv,'k':kval,'d':dval,
                        'j':jval,'macd':macd1,'macd_4h':macd4,'cvd_proxy':cvd_proxy,**_shadow,**_tv,'checks':checks,'room_r':room_r,'extension_atr':extension,'candle':datetime.fromtimestamp(int(row.close_ms)/1000,timezone.utc).isoformat()})
    chosen=max(results,key=lambda r:r['score']) if results else None
    if diagnostics is not None and compared:
        best=next(item for item in compared if item[1]==chosen['direction']) if chosen else max(compared,key=lambda x:x[0])
        diagnostics['reasons']=best[2] or (set() if chosen else {'未達分級'})
    return chosen

def save_observation(venue, symbol, result):
    with sqlite3.connect(DB, timeout=30) as c:
        cur = c.execute('INSERT OR IGNORE INTO observations VALUES (?,?,?,?,?,?,?)',
                        (venue, symbol, result['direction'], result['grade'], result['candle'], result['price'], datetime.now(timezone.utc).isoformat()))
        return cur.rowcount > 0

def track_performance(venue, symbol, d15):
    """Retrospective close-to-close movement; not executable PnL or backtest win rate."""
    now_ms = int(time.time() * 1000)
    with sqlite3.connect(DB, timeout=30) as c:
        pending = c.execute('SELECT o.direction,o.grade,o.candle,o.price,p.hours FROM observations o CROSS JOIN (SELECT 1 hours UNION ALL SELECT 4 UNION ALL SELECT 24) p LEFT JOIN performance f ON f.venue=o.venue AND f.symbol=o.symbol AND f.direction=o.direction AND f.grade=o.grade AND f.candle=o.candle AND f.hours=p.hours WHERE o.venue=? AND o.symbol=? AND f.hours IS NULL AND o.recorded_utc>=?',
                            (venue, symbol, datetime.fromtimestamp(time.time()-7*86400, timezone.utc).isoformat())).fetchall()
        for direction, grade, candle, price, hours_ in pending:
            target_ms = int(datetime.fromisoformat(candle).timestamp()*1000) + hours_*3600000
            if target_ms > now_ms or price <= 0:
                continue
            later = d15[d15.close_ms >= target_ms]
            if later.empty:
                continue
            observed = float(later.iloc[0].close)
            signed_return = 100 * (observed/price-1) * (1 if direction == '偏多' else -1)
            c.execute('INSERT OR IGNORE INTO performance VALUES (?,?,?,?,?,?,?,?)',
                      (venue, symbol, direction, grade, candle, hours_, signed_return, datetime.now(timezone.utc).isoformat()))

def performance_summary():
    with sqlite3.connect(DB, timeout=30) as c:
        rows = c.execute('SELECT hours,COUNT(*),AVG(return_pct),SUM(CASE WHEN return_pct>0 THEN 1 ELSE 0 END) FROM performance WHERE grade=? GROUP BY hours ORDER BY hours', ('強訊號',)).fetchall()
    return '｜'.join(f'{h}h {n}筆/方向正確{wins/n:.0%}/均變動{avg:+.2f}%' for h,n,avg,wins in rows if n) or '尚無成熟樣本'

def init_db():
    DB.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB, timeout=30) as c:
        c.execute('CREATE TABLE IF NOT EXISTS alerts (venue TEXT, symbol TEXT, direction TEXT, candle TEXT, sent_utc TEXT, PRIMARY KEY(venue,symbol,direction,candle))')
        c.execute('CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        c.execute('CREATE TABLE IF NOT EXISTS observations (venue TEXT, symbol TEXT, direction TEXT, grade TEXT, candle TEXT, price REAL, recorded_utc TEXT, PRIMARY KEY(venue,symbol,direction,grade,candle))')
        c.execute('CREATE TABLE IF NOT EXISTS performance (venue TEXT, symbol TEXT, direction TEXT, grade TEXT, candle TEXT, hours INTEGER, return_pct REAL, checked_utc TEXT, PRIMARY KEY(venue,symbol,direction,grade,candle,hours))')
        c.execute('CREATE TABLE IF NOT EXISTS alert_state (venue TEXT,symbol TEXT,direction TEXT,grade TEXT,score INTEGER,active INTEGER,last_sent_utc TEXT,updated_utc TEXT,PRIMARY KEY(venue,symbol,direction))')
        c.execute('CREATE TABLE IF NOT EXISTS v5_signals (venue TEXT,symbol TEXT,direction TEXT,grade TEXT,candle TEXT,entry REAL,stop REAL,target REAL,score INTEGER,created_utc TEXT,outcome TEXT,net_pct REAL,settled_utc TEXT,PRIMARY KEY(venue,symbol,direction,grade,candle))')

def get_state(key):
    with sqlite3.connect(DB, timeout=30) as c:
        row = c.execute('SELECT value FROM state WHERE key=?', (key,)).fetchone()
    return row[0] if row else None

def set_state(key, value):
    with sqlite3.connect(DB, timeout=30) as c:
        c.execute('INSERT OR REPLACE INTO state (key,value) VALUES (?,?)', (key, str(value)))

def telegram(message, kind='notice', retry_ambiguous=True):
    # 發送走 telegram_send：(connect 5s, read 30s)＋timeout/連線/5xx
    # 重試（2s、5s、10s），最終失敗寫單行 warning 後拋
    # TelegramDeliveryError。成功才回傳，呼叫端「成功才寫冷卻／
    # 狀態」的既有語意不變。kind 只供 log 分類，不改訊息內容。
    # retry_ambiguous=False（紙上結算通知）：read timeout 等可能
    # 已送達的模糊失敗不再重試，改拋 uncertain=True 的錯誤，
    # 避免重試送出第二份（2026-12-20 結算通知重複修復）。
    token, chat = os.getenv('TELEGRAM_BOT_TOKEN'), os.getenv('TELEGRAM_CHAT_ID')
    return send_telegram_message(token, chat, message, kind=kind,
                                 post=HTTP.post,
                                 retry_ambiguous=retry_ambiguous)

def telegram_photo(photo_bytes, caption, kind='notice'):
    # sendPhoto 版 telegram()：重試政策相同，caption 超限由
    # telegram_send 截斷，完整文字由呼叫端補發。
    token, chat = os.getenv('TELEGRAM_BOT_TOKEN'), os.getenv('TELEGRAM_CHAT_ID')
    return send_telegram_photo(token, chat, photo_bytes, caption,
                               kind=kind, post=HTTP.post)

def _chart_caption_split(caption, short_caption):
    """caption 超過 1024 字時回 (短 caption, 完整文字)，否則
    (caption, None)。短 caption 由呼叫端給（敘述＋關鍵行）。"""
    if len(caption) <= 1024:
        return caption, None
    return short_caption[:1024], caption

def send_signal_with_chart(venue, symbol, r, caption_builder,
                           tier_label, kind, fallback_text):
    """附圖送出訊號；圖表任何一步失敗都 fallback 純文字。

    caption_builder(structure, targets) -> (caption, short_caption)，
    在結構分析後呼叫，讓敘述與分段止盈用同一份計算結果。
    流程：抓 1h K 線（沿用 candles()）→ 結構分析 → 繪圖 →
    sendPhoto。caption 超限時照片帶短 caption、完整文字補發
    一則；補發失敗只寫 warning（照片已帶敘述與關鍵計畫，
    視為送達，避免重試造成重複照片）。sendPhoto 最終失敗
    （重試耗盡）或抓圖／繪圖失敗 → 改送 fallback_text（原
    純文字訊息）。回傳 True 表示已送達（照片或文字）；文字
    也失敗時拋 TelegramDeliveryError，呼叫端維持原語意
    （不寫冷卻、不開紙上倉）。
    """
    try:
        df = candles(venue, symbol, CHART_TIMEFRAME, CHART_CANDLES)
        structure = analyze_structure(df)
        targets = staged_targets(r.get('price'), r.get('stop'),
                                 r.get('direction'),
                                 structure_level(structure,
                                                 r.get('direction')))
        caption, short_caption = caption_builder(structure, targets)
        photo = render_chart_png(df, symbol, r.get('direction'),
                                 r.get('price'), r.get('stop'), targets,
                                 structure, tier_label)
        cap, followup = _chart_caption_split(caption, short_caption)
        telegram_photo(photo, cap, kind=kind)
        if followup:
            try:
                telegram(followup, kind=kind)
            except Exception:
                LOG.warning('chart caption followup failed %s', symbol)
        return True
    except Exception:
        LOG.warning('signal chart failed, fallback to text %s', symbol)
    telegram(fallback_text() if callable(fallback_text) else fallback_text,
             kind=kind)
    return True

def send_early_breakout_alert(venue, symbol, metrics):
    """送出早期突破觀察通知；回傳是否送達。

    附圖路徑沿用強訊號的 fallback 紀律：抓 1h K 線→結構
    分析→繪圖→sendPhoto，任一步失敗改送純文字；caption
    超限時照片帶短 caption、完整文字補發。圖表方向傳
    '做多'（signal_chart 的方向詞彙；本層觸發為上行突破）。
    純文字也失敗（Telegram 重試耗盡）回傳 False，呼叫端
    照常記帳並標記 notified=0，冷卻照常消耗（量測紀錄
    以觸發為準，不因通知失敗重複觸發）。
    """
    text = build_early_breakout_message(symbol, metrics)
    if SIGNAL_CHART_ENABLED:
        try:
            df = candles(venue, symbol, CHART_TIMEFRAME, CHART_CANDLES)
            structure = analyze_structure(df)
            caption = build_early_breakout_caption(symbol, metrics,
                                                   structure)
            photo = render_chart_png(
                df, symbol, '做多', metrics['trigger_close'], None, [],
                structure, 'EARLY BREAKOUT',
                ref_zones=measure_ref_zones(
                    metrics['trigger_close'],
                    breakout_level=metrics.get('breakout_level'),
                    ema50=metrics.get('ema50_1h')))
            short = '\n'.join(caption.split('\n')[:2])
            cap, followup = _chart_caption_split(caption, short)
            telegram_photo(photo, cap, kind='early_breakout')
            if followup:
                try:
                    telegram(followup, kind='early_breakout')
                except Exception:
                    LOG.warning('early breakout caption followup '
                                'failed %s', symbol)
            return True
        except Exception:
            LOG.warning('early breakout chart failed, fallback to '
                        'text %s', symbol)
    try:
        telegram(text, kind='early_breakout')
        return True
    except Exception:
        LOG.warning('early breakout alert delivery failed %s', symbol)
        return False

# EVAA 型軋空掃描在自己的背景執行緒跑（每輪抓取約 9 分鐘（smoke 實測），
# 不阻塞 15 分鐘主掃描與整點心跳），沿用獨立 Session；
# 發送邏輯（逾時／重試／log）與主路徑一致。掃描失敗只寫
# log 跳過該輪，不發錯誤通知、不拖垮 worker。
_EVAA_HTTP = requests.Session()
_EVAA_HTTP.headers.update({'User-Agent': 'BinanceWinResearch/5.6'})

def _evaa_notify(text):
    def _send(t):
        token, chat = os.getenv('TELEGRAM_BOT_TOKEN'), os.getenv('TELEGRAM_CHAT_ID')
        send_telegram_message(token, chat, t, kind='evaa_screener',
                              post=_EVAA_HTTP.post)
        return True
    return gate_shadow_notify('evaa', _send, text, logger=LOG)

def _evaa_fetch_candles(inst_id):
    """被通知候選 MFE/MAE 追蹤用 4h 已收盤 K 線（14d=84 根，
    一次抓滿）。回傳 dicts 供 evaa_screener.update_alert_outcomes。"""
    df = candles('OKX', inst_id, '4h', 100)
    return [{'open_ms': int(r.open_ms), 'high': float(r.high),
             'low': float(r.low), 'close_ms': int(r.close_ms)}
            for r in df.itertuples()]

def _evaa_screener_loop():
    # 首次掃描延遲讓啟動流程安定；之後每 INTERVAL 小時一輪。
    # 每輪自開 DB 連線（sqlite 連線不跨執行緒共用）。
    time.sleep(EVAA_SCREENER_INITIAL_DELAY_SEC)
    cache = MemoryCache()
    while True:
        try:
            with sqlite3.connect(DB, timeout=30) as _sc:
                run_scan_cycle(_sc, _evaa_notify,
                               fetch_candles=_evaa_fetch_candles,
                               cache=cache, logger=LOG)
        except ScreenerDataError as exc:
            LOG.warning('evaa screener scan skipped: %s', exc)
        except Exception:
            LOG.exception('evaa screener scan failed; will retry next cycle')
        time.sleep(EVAA_SCREENER_INTERVAL_HOURS * 3600)

# 蓄勢觀察與加速異動同樣在背景執行緒跑，沿用 EVAA 通道
# 的獨立 Session 與發送邏輯；掃描失敗只寫 log 跳過該輪。
def _accum_notify(text):
    def _send(t):
        token, chat = os.getenv('TELEGRAM_BOT_TOKEN'), os.getenv('TELEGRAM_CHAT_ID')
        send_telegram_message(token, chat, t, kind='accum_watch',
                              post=_EVAA_HTTP.post)
        return True
    return gate_shadow_notify('accum', _send, text, logger=LOG)

def _accum_fetch_candles(inst_id):
    """被通知者 24h/72h MFE/MAE 追蹤用 1h 已收盤 K 線
    （72h=72 根，抓 100 根一次到位）。"""
    df = candles('OKX', inst_id, '1h', 100)
    return [{'open_ms': int(r.open_ms), 'high': float(r.high),
             'low': float(r.low), 'close_ms': int(r.close_ms)}
            for r in df.itertuples()]

def _accum_watch_loop():
    time.sleep(ACCUM_WATCH_INITIAL_DELAY_SEC)
    cache = MemoryCache()
    while True:
        try:
            with sqlite3.connect(DB, timeout=30) as _ac:
                run_accum_cycle(_ac, _accum_notify,
                                fetch_candles=_accum_fetch_candles,
                                cache=cache, logger=LOG)
        except ScreenerDataError as exc:
            LOG.warning('accum watch scan skipped: %s', exc)
        except Exception:
            LOG.exception('accum watch scan failed; will retry next cycle')
        time.sleep(ACCUM_WATCH_INTERVAL_HOURS * 3600)

def _velocity_notify(text):
    # 加速異動與放量殺盤竭盡共用本回呼，以訊息標題分通道
    # （竭盡訊息以 🩸 開頭，見 velocity_alert 訊息建構）。
    channel = 'capitulation' if text.startswith('🩸') else 'velocity'
    def _send(t):
        token, chat = os.getenv('TELEGRAM_BOT_TOKEN'), os.getenv('TELEGRAM_CHAT_ID')
        send_telegram_message(token, chat, t, kind='velocity_alert',
                              post=_EVAA_HTTP.post)
        return True
    return gate_shadow_notify(channel, _send, text, logger=LOG)

def _velocity_fetch_candles(inst_id):
    """被通知觸發 4h/12h/24h MFE/MAE 追蹤用 15m 已收盤
    K 線（24h=96 根，抓 120 根一次到位）。"""
    df = candles('OKX', inst_id, '15m', 120)
    return [{'open_ms': int(r.open_ms), 'high': float(r.high),
             'low': float(r.low), 'close_ms': int(r.close_ms)}
            for r in df.itertuples()]

def _velocity_alert_loop():
    time.sleep(VELOCITY_ALERT_INITIAL_DELAY_SEC)
    cache = MemoryCache()
    while True:
        started = time.time()
        try:
            with sqlite3.connect(DB, timeout=30) as _vc:
                run_velocity_cycle(_vc, _velocity_notify,
                                   fetch_candles=_velocity_fetch_candles,
                                   cache=cache, logger=LOG)
        except ScreenerDataError as exc:
            LOG.warning('velocity alert scan skipped: %s', exc)
        except Exception:
            LOG.exception('velocity alert scan failed; will retry next cycle')
        # 間隔以輪次開始起算，掃描耗時不累積漂移。
        time.sleep(max(5, VELOCITY_ALERT_INTERVAL_MIN * 60
                       - (time.time() - started)))

def _actionable_fetch_bars(inst_id):
    """待確認判定用已收盤 15m K 線（OKX，抓 300 根涵蓋確認窗＋影子回望）。"""
    # 300 根（OKX 單次上限）：確認判定只看觸發後至多 4 根，
    # 多抓的歷史供影子特徵（RSI 背離 48 根、清算代理 96 根、
    # ADX/布林寬度最近 220 根）計算，同一次請求不增加請求數。
    df = candles('OKX', inst_id, '15m', 300)
    return [{'open_ms': int(r.open_ms), 'close_ms': int(r.close_ms),
             'open': float(r.open), 'high': float(r.high),
             'low': float(r.low), 'close': float(r.close),
             'quote_volume': float(r.quote_volume)}
            for r in df.itertuples()]

def _actionable_fetch_hourly(inst_id):
    """ADX 1h 影子記錄用已收盤 1h K 線（OKX，110 根同訊號路徑）。"""
    df = candles('OKX', inst_id, '1h', 110)
    return [{'open_ms': int(r.open_ms), 'close_ms': int(r.close_ms),
             'open': float(r.open), 'high': float(r.high),
             'low': float(r.low), 'close': float(r.close),
             'quote_volume': float(r.quote_volume)}
            for r in df.itertuples()]


def _actionable_fetch_daily(inst_id):
    """日線結構影子記錄用已收盤日線（OKX，當日快取）。"""
    return fetch_daily_bars('OKX', inst_id)


def _actionable_fetch_price(inst_id):
    """A 級推播前即時價（OKX ticker），供進場過期守門。"""
    return live_price('OKX', inst_id)

def _actionable_notify_plan(text, plan, pending):
    """A 級推播：附倉位框圖（1h K 線＋Entry/SL/TP 框），
    圖表失敗 fallback 純文字；回傳是否送達。"""
    if SIGNAL_CHART_ENABLED:
        try:
            df = candles('OKX', plan['inst_id'], CHART_TIMEFRAME,
                         CHART_CANDLES)
            structure = analyze_structure(df)
            targets = staged_targets(plan['entry'], plan['stop'],
                                     plan['direction'])
            fib_line = fibonacci_line(structure, plan['entry'], targets)
            if fib_line:
                text = text + '\n' + fib_line
            photo = render_chart_png(
                df, plan['symbol'], plan['direction'], plan['entry'],
                plan['stop'], targets, structure, 'ACTIONABLE A (SHADOW)')
            short = '\n'.join(text.split('\n')[:6])
            cap, followup = _chart_caption_split(text, short)
            telegram_photo(photo, cap, kind='actionable_plan')
            if followup:
                try:
                    telegram(followup, kind='actionable_plan')
                except Exception:
                    LOG.warning('actionable caption followup failed %s',
                                plan['symbol'])
            return True
        except Exception:
            LOG.warning('actionable chart failed, fallback to text %s',
                        plan['symbol'])
    try:
        telegram(text, kind='actionable_plan')
        return True
    except Exception:
        LOG.warning('actionable A delivery failed %s', plan['symbol'])
        return False

def _actionable_plan_loop():
    time.sleep(60)
    while True:
        started = time.time()
        try:
            with sqlite3.connect(DB, timeout=30) as _apc:
                run_actionable_cycle(
                    _apc, _actionable_fetch_bars,
                    notify_plan=_actionable_notify_plan, logger=LOG,
                    fetch_price=_actionable_fetch_price,
                    fetch_daily_bars=_actionable_fetch_daily,
                    fetch_hourly_bars=(_actionable_fetch_hourly
                                       if ADX_BBW_ENABLED else None),
                    record_trend_volatility=ADX_BBW_ENABLED,
                    record_bottom_box=BOTTOM_BOX_ENABLED)
        except Exception:
            LOG.exception('actionable plan cycle failed; will retry')
        time.sleep(max(30, ACTIONABLE_INTERVAL_MIN * 60
                       - (time.time() - started)))

# radar56 在自己的執行緒跑，沿用獨立 Session，避免與主掃描共用
# 連線池；發送邏輯（逾時／重試／log）與主路徑一致。
_RADAR56_HTTP = requests.Session()
_RADAR56_HTTP.headers.update({'User-Agent': 'BinanceWinResearch/5.6'})

def _radar56_kind(message):
    if message.startswith('🌋'):
        return 'explosive'
    if message.startswith('🗞️'):
        return 'news'
    return 'move'

def radar56_telegram(message):
    token, chat = os.getenv('TELEGRAM_BOT_TOKEN'), os.getenv('TELEGRAM_CHAT_ID')
    return send_telegram_message(token, chat, message,
                                 kind=_radar56_kind(message),
                                 post=_RADAR56_HTTP.post)


def tw_time(iso):
    return datetime.fromisoformat(iso).astimezone(TZ).strftime('%Y/%m/%d %H:%M')

def fmt_price(v):
    return f'{v:,.2f}' if abs(v)>=10 else f'{v:,.5f}'.rstrip('0').rstrip('.')

def _strong_alert_due(last_sent, now_ts, cooldown_min=None):
    """強訊號是否到了該發 Telegram 的時候（純函式，可單獨測試）。

    2026-12-11 即時通知修正：第一次通知（last_sent 為 None／無法解析）
    永遠不被冷卻擋住；只有「上次已成功發送且未滿冷卻期」才擋。
    冷卻預設沿用 ALERT_COOLDOWN_MIN（120 分鐘），只防同一幣種＋方向
    短時間重複洗版，不改變評分、門檻與通知文案。
    """
    if cooldown_min is None:
        cooldown_min = ALERT_COOLDOWN_MIN
    if last_sent is None:
        return True
    try:
        last_ts = float(last_sent)
    except (TypeError, ValueError):
        return True
    return now_ts - last_ts >= cooldown_min * 60


def strong_alert_message(symbol, r, paper_block=''):
    """v2 強訊號 Telegram 訊息：附市場狀態、預期 R、衍生品確認
    項數與前方空間，讓使用者一眼看到這筆為什麼強。

    v2 明細由 v2_gate.apply_v2_gate 附在 r['v2']；沒有明細時
    （例如舊路徑）只顯示原有欄位，不造假數字。paper_block 為紙上
    執行層的計畫區塊（模擬倉位與風控狀態），空字串時訊息與原版
    完全一致。
    """
    lines = [f"🎯 BinanceWin V5.6｜{symbol} {r['direction']} {r['score']}分",
             f"進場 {r['lo']:.6g}～{r['hi']:.6g}｜SL {r['stop']:.6g}｜TP {r['target']:.6g}",
             f"ADX {r['adx']:.1f}｜放量 {r['volume']:.2f}×｜OI {r['oi']:+.1%}｜費率 {r['funding']:.4%}"]
    v2 = r.get('v2') or {}
    if v2:
        expected = v2.get('expected_r')
        expected_text = f"{expected:+.2f}" if expected is not None else '—'
        room = v2.get('room_r')
        # room_r 為 None：前方無支撐／壓力，空間開放（v2 視為通過）。
        room_text = f"{room:.1f}R" if room is not None else '開放'
        lines.append(
            f"市場狀態 {v2.get('regime_label', '—')}｜預期R {expected_text}"
            f"｜衍生品確認 {v2.get('confirmations', 0)}/3｜空間 {room_text}")
    lines.append(f"狀態：等待進場｜回踩 {'是' if r['retest'] else '否'}")
    if paper_block:
        lines.append(paper_block)
    lines.append('僅供研究，不自動下單')
    return '\n'.join(lines)


def notify(venue,symbol,row):
    """Only first appearance, material score rise, upgrade, direction change or expired cooldown.
    Update state only after Telegram confirms success; scans continue every 15 minutes.
    """
    now=datetime.now(timezone.utc)
    with sqlite3.connect(DB,timeout=30) as c:
        prev=c.execute('SELECT grade,score,active,last_sent_utc FROM alert_state WHERE venue=? AND symbol=? AND direction=?',
                       (venue,symbol,row['direction'])).fetchone()
        reason='首次發現'
        if prev and prev[2]:
            old_grade,old_score,_,last_sent=prev
            elapsed=(now-datetime.fromisoformat(last_sent)).total_seconds()/60 if last_sent else 1e9
            if row['grade']=='強訊號' and old_grade!='強訊號': reason='升級強訊號'
            elif row['score']-old_score>=SCORE_CHANGE_ALERT: reason=f'評分增強 {old_score}→{row["score"]}'
            elif elapsed>=ALERT_COOLDOWN_MIN and row['grade']=='強訊號': reason='強訊號持續'
            else:
                # Persist latest grade/score, not a new alert; retain last sent timestamp.
                c.execute('UPDATE alert_state SET grade=?,score=?,updated_utc=? WHERE venue=? AND symbol=? AND direction=?',
                          (row['grade'],row['score'],now.isoformat(),venue,symbol,row['direction']))
                return False
        checks=row.get('checks',{})
        passed=sum(bool(x) for x in checks.values())
        if checks and passed==len(checks): confirmation='全部通過'
        elif passed: confirmation=f'部分通過 {passed}/{len(checks)}'
        else: confirmation='未通過'
        missing=', '.join(k for k,v in checks.items() if not v)
        tp1=row['price']+(row['target']-row['price'])*(1.5/RISK_REWARD)
        message=(f'🔔 BinanceWin V5.6｜{reason}｜{row["direction"]} {row["grade"]} {row["score"]}/100\n'
                 f'{venue}｜{symbol}｜{tw_time(row["candle"])}\n'
                 f'進場參考 {fmt_price(row["price"])}｜SL {fmt_price(row["stop"])}\n'
                 f'TP1 {fmt_price(tp1)}｜TP2 {fmt_price(row["target"])}\n'
                 f'量 {row["volume"]:.2f}×｜RSI {row["rsi"]:.1f}｜KDJ {row["k"]:.0f}/{row["d"]:.0f}\n'
                 f'確認狀態：{confirmation}'+(f'（未過：{missing}）' if missing else '')+'\n'
                 '研究訊號｜非實際成交｜不自動下單。')
        telegram(message, kind='alert')
        c.execute('INSERT INTO alert_state (venue,symbol,direction,grade,score,active,last_sent_utc,updated_utc) VALUES (?,?,?,?,?,1,?,?) '
                  'ON CONFLICT(venue,symbol,direction) DO UPDATE SET grade=excluded.grade,score=excluded.score,active=1,last_sent_utc=excluded.last_sent_utc,updated_utc=excluded.updated_utc',
                  (venue,symbol,row['direction'],row['grade'],row['score'],now.isoformat(),now.isoformat()))
        c.execute('INSERT OR IGNORE INTO alerts VALUES (?,?,?,?,?)',(venue,symbol,row['direction']+'/'+row['grade'],row['candle'],now.isoformat()))
        return True

def expire_alerts(seen):
    """Deactivate vanished observations, without spamming per-symbol cancellation alerts."""
    now=datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(DB,timeout=30) as c:
        rows=c.execute('SELECT venue,symbol,direction FROM alert_state WHERE active=1').fetchall()
        for venue,symbol,direction in rows:
            if (venue,symbol,direction) not in seen:
                c.execute('UPDATE alert_state SET active=0,updated_utc=? WHERE venue=? AND symbol=? AND direction=?',
                          (now,venue,symbol,direction))


def record_v5_signal(venue,symbol,result):
    with sqlite3.connect(DB,timeout=30) as c:
        c.execute('INSERT OR IGNORE INTO v5_signals (venue,symbol,direction,grade,candle,entry,stop,target,score,created_utc) VALUES (?,?,?,?,?,?,?,?,?,?)',
                  (venue,symbol,result['direction'],result['grade'],result['candle'],result['price'],result['stop'],result['target'],result['score'],datetime.now(timezone.utc).isoformat()))

def settle_v5(venue,symbol,d15):
    """Conservative same-bar TP/SL tie: SL first. Only bars after signal close."""
    with sqlite3.connect(DB,timeout=30) as c:
        pending=c.execute('SELECT direction,grade,candle,entry,stop,target FROM v5_signals WHERE venue=? AND symbol=? AND outcome IS NULL AND created_utc>=?',
                          (venue,symbol,datetime.fromtimestamp(time.time()-8*86400,timezone.utc).isoformat())).fetchall()
        for direction,grade,candle,entry,stop,target in pending:
            start_ms=int(datetime.fromisoformat(candle).timestamp()*1000)
            future=d15[(d15.close_ms>start_ms) & (d15.close_ms<=start_ms+24*3600000)]
            if future.empty: continue
            outcome=None; exit_price=None
            for bar in future.itertuples():
                hit_sl=bar.low<=stop if direction=='偏多' else bar.high>=stop
                hit_tp=bar.high>=target if direction=='偏多' else bar.low<=target
                if hit_sl: outcome='SL';exit_price=stop;break
                if hit_tp: outcome='TP';exit_price=target;break
            if outcome is None and int(future.iloc[-1].close_ms)-start_ms>=24*3600000-60000:
                outcome='24H';exit_price=float(future.iloc[-1].close)
            if outcome:
                sign=1 if direction=='偏多' else -1
                pnl=100*sign*(exit_price/entry-1)-(FEE_BPS+SLIPPAGE_BPS)/100
                c.execute('UPDATE v5_signals SET outcome=?,net_pct=?,settled_utc=? WHERE venue=? AND symbol=? AND direction=? AND grade=? AND candle=?',
                          (outcome,pnl,datetime.now(timezone.utc).isoformat(),venue,symbol,direction,grade,candle))

def v5_summary():
    with sqlite3.connect(DB,timeout=30) as c:
        rows=c.execute("SELECT outcome,net_pct FROM v5_signals WHERE outcome IS NOT NULL AND grade='強訊號'").fetchall()
    if not rows:return '尚無已結算強訊號（非實際交易）'
    n=len(rows); wins=sum(p>0 for _,p in rows); avg=sum(p for _,p in rows)/n
    tp=sum(o=='TP' for o,_ in rows);sl=sum(o=='SL' for o,_ in rows)
    return f'{n}筆｜淨報酬為正 {wins/n:.0%}｜平均 {avg:+.2f}%｜TP {tp}／SL {sl}（模擬）'

def live_price(venue,symbol):
    if venue=='OKX':
        rows=okx_get('/api/v5/market/ticker',{'instId':symbol})
        return float(rows[0]['last'])
    data=bingx_get('/openApi/swap/v2/quote/ticker',{'symbol':symbol})
    if isinstance(data,list):data=data[0]
    return float(data['lastPrice'])

def entry_price_safe(venue,symbol,result):
    price=live_price(venue,symbol)
    if price<=0 or not np.isfinite(price):return False
    return abs(price-result['price'])<=MAX_ENTRY_DRIFT_ATR*result['atr']

from strategy53 import assess, simulate

def init53():
    with sqlite3.connect(DB) as c:
        c.execute("CREATE TABLE IF NOT EXISTS v53 (venue TEXT,symbol TEXT,mode TEXT,exit_mode TEXT,t INTEGER,grade TEXT,payload TEXT,outcome TEXT,net REAL,r REAL,exit_ms INTEGER,PRIMARY KEY(venue,symbol,mode,exit_mode,t))")
        c.execute("CREATE TABLE IF NOT EXISTS oi53 (venue TEXT,symbol TEXT,t INTEGER,oi REAL,PRIMARY KEY(venue,symbol,t))")
        c.execute("CREATE TABLE IF NOT EXISTS funding53 (venue TEXT,symbol TEXT,t INTEGER,rate REAL,PRIMARY KEY(venue,symbol,t))")

OI_STALE_MAX_S = float(os.getenv('OI_STALE_MAX_S', '1800'))

def _fetch_oi(venue,symbol):
    if venue=='OKX':
        x=okx_get('/api/v5/public/open-interest',{'instType':'SWAP','instId':symbol})[0]
        return float(x['oi']),int(x['ts'])
    x=bingx_get('/openApi/swap/v2/quote/openInterest',{'symbol':symbol})
    return float(x['openInterest']),int(time.time()*1000)

def _oi_changes(c,venue,symbol,stamp,value):
    """由 oi53 歷史算 (oi_1h, oi_24h, oi_1h_baseline_age_s)。

    oi_1h 基準：在 [30,120] 分鐘前範圍內取最接近 60 分鐘前的一筆，
    並回傳基準的實際年齡秒數供記錄。2026-12-18 修復：舊窗
    [60,75] 分鐘太窄，單次輪詢失敗、標的被 K 線檢查跳過或容器
    重啟間隔都會讓整窗失效（首夜檢查新列 OI 完整率全期 85.9%）；
    新窗容忍 1-2 次漏抓與短重啟，基準年齡照實記錄在
    feature_ages，不假裝恰好 1 小時。
    oi_24h 基準：[23,25] 小時前最接近 24 小時前一筆（不變）。
    找不到基準就回傳 None，絕不拿其他時間尺度的值假裝。
    """
    oi_1h=oi_24h=baseline_age_s=None
    base=c.execute('SELECT t,oi FROM oi53 WHERE venue=? AND symbol=? AND t BETWEEN ? AND ? ORDER BY ABS(t-?) LIMIT 1',
                   (venue,symbol,stamp-7200000,stamp-1800000,stamp-3600000)).fetchone()
    if base and base[1] and base[1]>0:
        oi_1h=value/base[1]-1
        baseline_age_s=(stamp-base[0])/1000.0
    old24=c.execute('SELECT oi FROM oi53 WHERE venue=? AND symbol=? AND t BETWEEN ? AND ? ORDER BY ABS(t-?) LIMIT 1',
                    (venue,symbol,stamp-90000000,stamp-82800000,stamp-86400000)).fetchone()
    if old24 and old24[0]>0:oi_24h=value/old24[0]-1
    return oi_1h,oi_24h,baseline_age_s

def derivatives(venue,symbol,t):
    """回傳 (oi_1h, funding, oi_24h, funding_pctile_7d, ages)。

    oi_1h：與約 1 小時前 oi53 紀錄的變化比率（基準窗與年齡
        記錄見 _oi_changes）。
    oi_24h：與約 24 小時前最近一筆 oi53 紀錄的變化比率；沒有
        24 小時前的紀錄就回傳 None，絕不拿 1 小時的值假裝是 24 小時。
    funding_pctile_7d：當前資金費率在過去 7 天 funding53 紀錄裡的
        分位（0~1）；歷史樣本 < 10 筆就回傳 None（分位不可信）。
    任何一項拿不到都回傳 None，不影響評分與門檻，只影響記錄。

    2026-12-16 影子精進：多回傳 ages dict（oi_age_s / funding_age_s，
    資料時間與現在的延遲秒數），供 signal_features 記錄數據新鮮度；
    拿不到時間就缺該鍵，不造假。

    2026-12-18 OI 管線修復：抓取失敗先短暫重試一次；仍失敗時改用
    oi53 最新一筆（年齡 ≤ OI_STALE_MAX_S，預設 1800 秒）計算變化，
    ages 標記 oi_stale=1 且 oi_age_s 為該筆實際年齡；太舊或無紀錄
    就維持 None，v2 數據門檻照常擋下（修供給端，不放寬門檻）。
    """
    oi=funding=oi_24h=funding_pctile=None
    ages={}
    try:
        try:
            value,stamp=_fetch_oi(venue,symbol)
        except Exception:
            time.sleep(2)
            value,stamp=_fetch_oi(venue,symbol)
        with sqlite3.connect(DB) as c:
            c.execute('INSERT OR IGNORE INTO oi53 VALUES(?,?,?,?)',(venue,symbol,stamp,value))
            oi,oi_24h,baseline_age_s=_oi_changes(c,venue,symbol,stamp,value)
        ages['oi_age_s']=max(0.0,(time.time()*1000-stamp)/1000.0)
        if baseline_age_s is not None:ages['oi_1h_baseline_age_s']=baseline_age_s
    except Exception:
        try:
            with sqlite3.connect(DB) as c:
                last=c.execute('SELECT t,oi FROM oi53 WHERE venue=? AND symbol=? ORDER BY t DESC LIMIT 1',(venue,symbol)).fetchone()
                age_s=(time.time()*1000-last[0])/1000.0 if last else None
                if last and last[1] and last[1]>0 and age_s<=OI_STALE_MAX_S:
                    oi,oi_24h,baseline_age_s=_oi_changes(c,venue,symbol,last[0],last[1])
                    ages['oi_age_s']=max(0.0,age_s);ages['oi_stale']=1
                    if baseline_age_s is not None:ages['oi_1h_baseline_age_s']=baseline_age_s
                    LOG.warning('OI fetch failed %s; using last-good age %.0fs',symbol,age_s)
                elif last:
                    LOG.warning('OI unavailable %s (last-good too old %.0fs)',symbol,age_s)
                else:
                    LOG.warning('OI unavailable %s',symbol)
        except Exception: LOG.warning('OI unavailable %s',symbol)
    try:
        if venue=='OKX':funding=float(okx_get('/api/v5/public/funding-rate',{'instId':symbol})[0]['fundingRate'])
        else:funding=float(bingx_get('/openApi/swap/v2/quote/premiumIndex',{'symbol':symbol})['lastFundingRate'])
        stamp=int(time.time()*1000)
        with sqlite3.connect(DB) as c:
            c.execute('INSERT OR IGNORE INTO funding53 VALUES(?,?,?,?)',(venue,symbol,stamp,funding))
            history=[row[0] for row in c.execute('SELECT rate FROM funding53 WHERE venue=? AND symbol=? AND t>=? ORDER BY t',(venue,symbol,stamp-7*86400000)).fetchall()]
        funding_pctile = funding_percentile(history, funding)
        ages['funding_age_s']=max(0.0,(time.time()*1000-stamp)/1000.0)
    except Exception:LOG.warning('Funding unavailable %s',symbol)
    return oi,funding,oi_24h,funding_pctile,ages

def settle53(venue,symbol,d):
    with sqlite3.connect(DB) as c:
        for mode,ex,t,payload in c.execute('SELECT mode,exit_mode,t,payload FROM v53 WHERE venue=? AND symbol=? AND outcome IS NULL',(venue,symbol)).fetchall():
            result=simulate(json.loads(payload),d,FEE_BPS+SLIPPAGE_BPS,ex)
            if result:
                c.execute('UPDATE v53 SET outcome=?,net=?,r=?,exit_ms=? WHERE venue=? AND symbol=? AND mode=? AND exit_mode=? AND t=?',(result['outcome'],result.get('net_pct'),result.get('r'),result.get('exit_ms'),venue,symbol,mode,ex,t))
                # --- signal_features：只用 fixed 出場寫結算結果 ---
                if ex == 'fixed':
                    try:
                        grade = json.loads(payload).get('grade')
                        outcome = result['outcome']
                        if outcome == '24H':
                            outcome = 'TIME'
                        update_outcome(c, venue, symbol, t, mode, grade,
                                       outcome,
                                       net_pct=result.get('net_pct'),
                                       r_multiple=result.get('r'),
                                       exit_ms=result.get('exit_ms'))
                    except Exception:
                        LOG.warning('signal_features outcome update failed %s', symbol)

# 最近一輪掃描的候選池（每日候選層用）：scan_once 每輪覆寫，
# maybe_send_daily_candidates 在每日發送時間取用。rows 含 r dict
# 本體（不可 JSON 化者不進 stats，只留在此全域）。
_LAST_CANDIDATE_POOL = {'venue': None, 'rows': [], 'scan_completed': 0}

def scan_once():
    global _LAST_CANDIDATE_POOL
    init53(); init_tracking(); notes=[];venue=None
    for name,probe in [('OKX',okx_universe),('BingX',bingx_universe)]:
        try:
            symbols=probe();candles(name,symbols[0],'15m',60);venue=name;break
        except Exception:notes.append(name+' unavailable')
    stats=dict(venue=venue or 'NONE',attempted=0,successful=0,crypto_listed=0,equity_matched=0,equity_missing=EQUITY_SYMBOLS[:],equity_verified=0,equity_unverified=[],candidates=0,watch=0,sent=0,errors=0,notes=notes)
    stats.update(watch_rows=[], rejection_counts={}, diagnosed=0, v2_demoted=0,
                 v2_demotion_reasons={}, candidate_pool_size=0)
    if EARLY_BREAKOUT_ENABLED:
        # 早期突破觀察：本輪觸發數（停用時不加此鍵，Scan
        # complete 輸出與上線前一致）。
        stats['early_breakout']=0
    candidate_pool=[]
    # v2 自動降級狀態：每小時由 main() 檢查後寫入 state，這裡讀一次。
    v2_auto_demoted = get_state('v2_auto_demote') == '1'
    if not venue:return stats
    diagnostics_counts=Counter()
    stats['crypto_listed']=len(symbols);extras=[]
    try:
        extras,missing=equity_universe(venue);stats.update(equity_matched=len(extras),equity_missing=missing,equity_verified=sum(x in VERIFIED_EQUITY_CONTRACTS for x in extras),equity_unverified=[x for x in extras if x not in VERIFIED_EQUITY_CONTRACTS])
    except Exception:notes.append('指定合約查詢失敗')
    btc=None
    try:
        bs='BTC-USDT-SWAP' if venue=='OKX' else 'BTC-USDT'; bh=candles(venue,bs,'1h',110);bf=candles(venue,bs,'4h',110); a=float(macd_hist(bh.close).iloc[-1]);b=float(macd_hist(bf.close).iloc[-1]);btc=1 if a>0 and b>0 else -1 if a<0 and b<0 else 0
    except Exception:notes.append('BTC方向缺失')
    with sqlite3.connect(DB) as c:pending=[x[0] for x in c.execute('SELECT DISTINCT symbol FROM v53 WHERE venue=? AND outcome IS NULL',(venue,))]
    if PAPER_EXEC_ENABLED:
        # 紙上持倉的標的也要抓 K 線結算，即使不在本輪熱門名單。
        try:
            with sqlite3.connect(DB,timeout=30) as _pc:
                pending=list(dict.fromkeys(pending+open_paper_symbols(_pc)))
        except Exception:LOG.warning('paper pending symbols failed')
    if EARLY_BREAKOUT_ENABLED:
        # 早期突破未定案觸發的標的也要抓 K 線更新結果，即使
        # 已不在本輪熱門名單（24h 窗口內必須跟完）。
        try:
            with sqlite3.connect(DB,timeout=30) as _ec:
                pending=list(dict.fromkeys(
                    pending+open_early_breakout_symbols(_ec)))
        except Exception:LOG.warning('early breakout pending symbols failed')
    stats['regime']='多頭' if btc==1 else '空頭' if btc==-1 else '震盪' if btc==0 else '未知'
    ranked=[]; universe=list(dict.fromkeys(symbols+extras))
    for symbol in list(dict.fromkeys(universe+pending)):
        stats['attempted']+=1
        try:
            d=candles(venue,symbol,'15m',220);settle53(venue,symbol,d);settle_v5(venue,symbol,d)
            if PAPER_EXEC_ENABLED:
                # 紙上結算與影子結算共用同一份 15m K 線；紙上出錯
                # 只寫 warning，不影響掃描與影子結算。
                try:
                    _bars=[{'open_ms':int(b.open_ms),'close_ms':int(b.close_ms),
                            'open':float(b.open),'high':float(b.high),
                            'low':float(b.low),'close':float(b.close)}
                           for b in d.itertuples()]
                    with sqlite3.connect(DB,timeout=30) as _pc:
                        settle_paper(_pc,venue,symbol,_bars,
                                     notify=lambda m: telegram(
                                         m,kind='paper',
                                         retry_ambiguous=False))
                except Exception:LOG.warning('paper settle failed %s',symbol)
            if EARLY_BREAKOUT_ENABLED:
                # 早期突破觀察（影子量測）：與紙上結算共用同一份
                # 已收盤 15m K 線，不額外抓取、不增加 OKX 請求。
                # 結果更新對所有抓到 K 線的標的執行（含 pending
                # 補抓者）；觸發評估只對本輪 universe 標的。觸發
                # 先查冷卻、通知後記帳（notified 記錄送達與否）。
                # 本層出錯只寫 warning，絕不拖垮掃描與強訊號。
                try:
                    _eb_bars=[{'open_ms':int(b.open_ms),
                               'close_ms':int(b.close_ms),
                               'open':float(b.open),'high':float(b.high),
                               'low':float(b.low),'close':float(b.close),
                               'quote_volume':float(b.quote_volume)}
                              for b in d.itertuples()]
                    with sqlite3.connect(DB,timeout=30) as _ec:
                        update_early_breakout_outcomes(_ec,symbol,_eb_bars)
                        # 觸發評估加新鮮度守門（與 assess 同門檻）：
                        # K 線過舊時不觸發，避免場館數據延遲時
                        # 遲到通知；結果更新不受此限（用歷史根）。
                        _eb_fresh=(time.time()*1000
                                   -int(d.iloc[-1].close_ms)
                                   <=MAX_CANDLE_AGE_MIN*60000)
                        if symbol in universe and _eb_fresh:
                            _eb_metrics=evaluate_early_breakout(_eb_bars)
                            if _eb_metrics is not None and \
                                    early_breakout_cooldown_ok(
                                        _ec,symbol,
                                        _eb_metrics['trigger_ts']):
                                # 趨勢分組（2026-12-22 逆勢過濾）：
                                # 只在觸發時多抓一次 1h K 線算
                                # EMA50（觸發稀少，不增加每輪掃描
                                # 請求）；抓取失敗或根數不足分組為
                                # unknown，視同順勢照常通知並在
                                # log 標記 ema50_missing。
                                try:
                                    _eb_1h=candles(venue,symbol,'1h',300)
                                    _eb_hourly=[
                                        {'close_ms':int(b.close_ms),
                                         'close':float(b.close)}
                                        for b in _eb_1h.itertuples()]
                                    _eb_class=classify_trend(
                                        _eb_metrics['trigger_close'],
                                        _eb_metrics['trigger_ts'],
                                        _eb_hourly)
                                except Exception:
                                    _eb_class={
                                        'trend_class':TREND_UNKNOWN,
                                        'ema50_1h':None,
                                        'ema50_dist_pct':None,
                                        'ema50_bars':0}
                                _eb_metrics.update(_eb_class)
                                if should_notify_early_breakout(
                                        _eb_class['trend_class'],
                                        EARLY_BREAKOUT_FILTER_COUNTER_TREND) \
                                        and not shadow_notify_enabled(
                                            'early_breakout'):
                                    # 降噪（2026-12-25）：觸發照常
                                    # 記帳與追蹤，不即時推播；
                                    # SHADOW_NOTIFY_EARLY_BREAKOUT=1
                                    # 恢復。notified=0＋
                                    # notify_suppressed=1 標記。
                                    _eb_metrics['notify_suppressed']=1
                                    _eb_notified=False
                                    LOG.info(
                                        'shadow notify suppressed '
                                        'channel=early_breakout %s '
                                        'close=%s trend=%s '
                                        'shadow_recorded=True',
                                        symbol,
                                        _eb_metrics['trigger_close'],
                                        _eb_class['trend_class'])
                                elif should_notify_early_breakout(
                                        _eb_class['trend_class'],
                                        EARLY_BREAKOUT_FILTER_COUNTER_TREND):
                                    if _eb_class['trend_class']==TREND_UNKNOWN:
                                        LOG.info(
                                            'early breakout ema50_missing '
                                            '%s close=%s bars=%s '
                                            'notified as trend '
                                            '(fail-open)', symbol,
                                            _eb_metrics['trigger_close'],
                                            _eb_class.get('ema50_bars'))
                                    _eb_notified=send_early_breakout_alert(
                                        venue,symbol,_eb_metrics)
                                else:
                                    # 逆勢過濾：不發 Telegram，照常
                                    # 記帳與追蹤結果（影子記錄不
                                    # 中斷，100 次評估需要完整樣本）。
                                    _eb_metrics['notify_suppressed']=1
                                    _eb_notified=False
                                    LOG.info(
                                        'early breakout counter-trend '
                                        'filtered （逆勢過濾，通知已抑制） '
                                        '%s close=%s ema50=%s '
                                        'dist_pct=%+.2f rvol=%.2f '
                                        'notified=False '
                                        'shadow_recorded=True',
                                        symbol,
                                        _eb_metrics['trigger_close'],
                                        _eb_class['ema50_1h'],
                                        _eb_class['ema50_dist_pct'],
                                        _eb_metrics['rvol'])
                                record_early_breakout_trigger(
                                    _ec,symbol,_eb_metrics,_eb_notified)
                                stats['early_breakout']+=1
                                LOG.info('early breakout %s close=%s '
                                         'rvol=%.2f trend=%s notified=%s',
                                         symbol,
                                         _eb_metrics['trigger_close'],
                                         _eb_metrics['rvol'],
                                         _eb_class['trend_class'],
                                         _eb_notified)
                except Exception:LOG.warning('early breakout failed %s',symbol)
            if symbol not in universe:stats['successful']+=1;continue
            h=candles(venue,symbol,'1h',110);f=candles(venue,symbol,'4h',110);m=candles(venue,symbol,'5m',110)
            if min(map(len,(d,h,f,m)))<40 or time.time()*1000-int(d.iloc[-1].close_ms)>MAX_CANDLE_AGE_MIN*60000:raise MarketError('stale/short history')
            stats['successful']+=1; equity=symbol.split('-')[0] in EQUITY_SYMBOLS
            if equity and symbol not in VERIFIED_EQUITY_CONTRACTS:continue
            oi,fr,oi_24h,funding_pctile,deriv_ages=derivatives(venue,symbol,int(d.iloc[-1].close_ms))
            # 2026-12-16 影子精進：ATR 百分位（該標的近 220 根 15m 的
            # ATR14 分布中，最新一根的百分位 0~1），只記錄不篩選。
            try:
                _pc=d.close.shift()
                _tr=pd.concat([d.high-d.low,(d.high-_pc).abs(),(d.low-_pc).abs()],axis=1).max(axis=1)
                _atr=_tr.rolling(14).mean().dropna()
                atr_pctile=float((_atr<=_atr.iloc[-1]).mean()) if len(_atr)>=30 else None
            except Exception: atr_pctile=None
            diagnostics={}
            rows=assess(__import__("sys").modules[__name__],d,h,f,m,btc,oi,fr,equity,diagnostics=diagnostics)
            stats['diagnosed']+=1
            # 新因子先附到每列（v2 門檻與後續記錄都要用）：24h OI 變化、
            # 7 天資金費分位、數據新鮮度、ATR 百分位。缺資料時是 None，
            # log_signal 會存 NULL，絕不造假。
            for r in rows:
                r['oi_change_24h'] = oi_24h
                r['funding_pctile_7d'] = funding_pctile
                r['oi_age_s'] = deriv_ages.get('oi_age_s')
                r['oi_1h_baseline_age_s'] = deriv_ages.get('oi_1h_baseline_age_s')
                r['oi_stale'] = deriv_ages.get('oi_stale')
                r['funding_age_s'] = deriv_ages.get('funding_age_s')
                r['atr_pctile'] = atr_pctile
            # 日線結構（2026-12-31）：只在有訊號列時抓日線
            # （當日快取），五欄附到每列隨 log_signal 記錄；
            # 只記錄，不進 v2 門檻/評分/推播。失敗存 NULL。
            if rows:
                _daily_bars = None
                try:
                    _daily_bars = fetch_daily_bars(venue, symbol)
                    _daily = daily_structure_from_bars(
                        _daily_bars,
                        current_price=rows[0].get('price'),
                        as_of_ms=int(d.iloc[-1].close_ms))
                    for r in rows:
                        r.update(_daily)
                except Exception:
                    LOG.warning('daily structure failed %s', symbol)
                # 底部箱體分形（2027-01-02）：同一份已收盤日線、
                # 同一切面，九欄附到每列隨 log_signal 記錄；
                # 只記錄，不進 v2 門檻/評分/推播。失敗存 NULL。
                if BOTTOM_BOX_ENABLED and _daily_bars is not None:
                    try:
                        _box = bottom_box_from_bars(
                            _daily_bars,
                            current_price=rows[0].get('price'),
                            as_of_ms=int(d.iloc[-1].close_ms))
                        for r in rows:
                            r.update(_box)
                    except Exception:
                        LOG.warning('bottom box failed %s', symbol)
            # v2 主設定：既有強訊號再過五道門檻，未過關降級為觀察
            # （仍記錄、進 digest，不發即時強訊號）。必須在 watch_rows
            # 與 ranked 判定之前套用，降級原因會進 digest 的「未通過」。
            candle_age_s=(time.time()*1000-int(d.iloc[-1].close_ms))/1000.0
            stats['v2_demoted']+=apply_v2_gate(
                rows, stats.get('regime'), btc, candle_age_s,
                spread_bps=None, auto_demoted=v2_auto_demoted)
            # 降級原因分布（2026-12-17）：Scan complete 的 JSON 會帶
            # v2_demotion_reasons，例如 {"data_missing":2,"regime_bull":1}，
            # 讓 log 能直接看出降級卡在哪道門檻（先前只有總數）。
            for _code,_n in demotion_reason_counts(rows).items():
                stats['v2_demotion_reasons'][_code]=stats['v2_demotion_reasons'].get(_code,0)+_n
            # 每日候選層候選池（2026-12-18）：strict 列一標的一列；
            # 已通過 v2 的強訊號屬強訊號層，不進候選池（已即時
            # 通知）。強訊號列的 v2 明細已由 apply_v2_gate 附上；
            # 其餘列以 evaluate_v2_gate 補算明細（只取 info，
            # 不改 grade、不影響既有流程）。候選池出錯只寫
            # warning，不拖垮掃描。
            if DAILY_CANDIDATE_ENABLED:
                try:
                    _strict_row=next((item for item in rows if item['mode']=='strict'),None)
                    if _strict_row is not None and not _strict_row.get('v2_passed'):
                        _info=_strict_row.get('v2')
                        if _info is None:
                            _info=evaluate_v2_gate(
                                _strict_row, stats.get('regime'), btc,
                                candle_age_s, spread_bps=None,
                                auto_demoted=v2_auto_demoted)[2]
                        _strict_row['candidate_info']=_info
                        candidate_pool.append({
                            'venue':venue,'symbol':symbol,'r':_strict_row,
                            'info':_info,'regime':stats.get('regime'),
                            'btc_direction':btc,
                            'auto_demoted':v2_auto_demoted})
                except Exception:LOG.warning('candidate pool build failed %s',symbol)
            # Count each reason at most once per analyzed symbol. These are overlapping counts.
            reasons=set(diagnostics.get('reasons',{'技術資料不足'}))
            strict=next((item for item in rows if item['mode']=='strict'),None)
            if strict and strict.get('v2_demoted'):
                # v2 降級原因進 digest 的「未通過」，讓使用者看得到
                # 這筆為什麼從強訊號變觀察。
                reasons.update(strict.get('v2_reasons', []))
            if strict:
                reasons.update(failed_extended(strict['checks'],oi,fr,btc))
                if strict['grade']!='強訊號':
                    past=d.iloc[-21:-1]; sign=1 if strict['direction']=='偏多' else -1
                    edge=float(past.high.max() if sign==1 else past.low.min())
                    boundary=edge+sign*BREAKOUT_BUFFER_ATR*strict['atr']
                    stats['watch_rows'].append(watch_entry(venue,symbol,strict,boundary,reasons))
                else:
                    reasons.clear()
            if not strict and reasons != {'事件封鎖'}:
                # Data health counts remain visible even if an earlier technical gate blocked assessment.
                if oi is None or not np.isfinite(oi): reasons.add('OI缺資料')
                elif oi<0: reasons.add('OI下降')
                if fr is None or not np.isfinite(fr): reasons.add('費率缺資料')
            tally(diagnostics_counts,reasons)
            for r in rows:
                # 新因子（OI 24h、資金費分位、新鮮度、ATR 百分位）已在
                # assess 後、v2 門檻前附到每列，這裡直接用於 v53 payload
                # 與 signal_features 記錄。
                if r['mode']=='strict':
                    if r['grade']=='強訊號':stats['candidates']+=1;ranked.append((symbol,r))
                    else:stats['watch']+=1
                with sqlite3.connect(DB) as c:
                    for ex in ('fixed','breakeven','trailing'):
                        if r['grade']!='強訊號' and ex!='fixed':continue
                        if c.execute('SELECT 1 FROM v53 WHERE venue=? AND symbol=? AND mode=? AND exit_mode=? AND grade=? AND outcome IS NULL',(venue,symbol,r['mode'],ex,r['grade'])).fetchone():continue
                        c.execute('INSERT OR IGNORE INTO v53 VALUES(?,?,?,?,?,?,?,NULL,NULL,NULL,NULL)',(venue,symbol,r['mode'],ex,r['t'],r['grade'],json.dumps(r,default=float)))
                # --- signal_features：只記一次（每個 mode 一列） ---
                try:
                    with sqlite3.connect(DB) as c:
                        log_signal(c, venue, symbol, r, btc,
                                   stats.get('regime'), spread_bps=None)
                except Exception:
                    LOG.warning('signal_features log failed %s', symbol)
        except Exception as e:stats['errors']+=1;LOG.warning('scan %s: %s',symbol,e)
    for symbol,r in sorted(ranked,key=lambda x:(x[1]['score'],x[1]['adx'],x[1]['volume']),reverse=True)[:3]:
        try:
            key='v53_alert_'+venue+symbol+r['direction']; last=get_state(key)
            # v2 冷卻：同一標的＋方向強訊號發出後 4 小時內不再發
            # （沿用既有 state 冷卻機制，冷卻分鐘數改用 v2 常數）。
            if not _strong_alert_due(last, time.time(), cooldown_min=V2_STRONG_COOLDOWN_MIN):continue
            if in_event_blackout(datetime.now(timezone.utc)):continue
            # 紙上計畫在通知前算好並附進訊息；紙上出錯不擋通知
            # （區塊留空、訊息與原版一致）。紙上開倉在 Telegram
            # 成功後才寫入，通知失敗不開倉。
            _paper_plan=None;_paper_block=''
            if PAPER_EXEC_ENABLED:
                try:
                    with sqlite3.connect(DB,timeout=30) as _pc:
                        _paper_plan=plan_paper_trade(_pc,venue,symbol,r)
                    _paper_block=paper_plan_block(_paper_plan)
                except Exception:LOG.warning('paper plan failed %s',symbol);_paper_plan=None
            if SIGNAL_CHART_ENABLED:
                def _strong_caption(structure, targets,
                                    _sym=symbol, _r=r, _pb=_paper_block):
                    full = build_strong_caption(_sym, _r, structure,
                                                targets, _pb)
                    short = (f"🎯 {_sym} {_r['direction']} 強訊號層\n"
                             + narrative_line(_sym, _r['direction'],
                                              structure))
                    return full, short
                send_signal_with_chart(
                    venue, symbol, r, _strong_caption, 'STRONG',
                    'strong', strong_alert_message(symbol, r, _paper_block))
            else:
                telegram(strong_alert_message(symbol, r, _paper_block), kind='strong')
            set_state(key,time.time());stats['sent']+=1
            if _paper_plan is not None and _paper_plan.get('executable'):
                try:
                    with sqlite3.connect(DB,timeout=30) as _pc:
                        open_paper_trade(_pc,venue,symbol,r,_paper_plan)
                except Exception:LOG.warning('paper open failed %s',symbol)
        except Exception:LOG.warning('alert failed %s',symbol)
        # 2026-12-11 即時通知修正：追蹤佇列與通知脫鉤。舊寫法在這裡
        # 用 queue_tracking() 的回傳值擋 Telegram——同一幣種已有
        # WAIT／OPEN 追蹤列時直接 continue，最長可擋 24 小時（OPEN
        # 到期），強訊號明明出現了卻收不到通知。現在通知只看冷卻
        # 與事件封鎖，佇列失敗只寫 warning，不影響通知；追蹤仍照
        # 原規則每幣種同時只追一筆。
        try:
            queue_tracking(venue,symbol,r)
        except Exception:LOG.warning('tracking queue failed %s',symbol)
    stats['rejection_counts']=dict(diagnostics_counts)
    stats['scan_completed']=time.time()
    stats['candidate_pool_size']=len(candidate_pool)
    _LAST_CANDIDATE_POOL={'venue':venue,'rows':candidate_pool,
                          'scan_completed':stats['scan_completed']}
    LOG.info('Scan complete: %s',json.dumps({k:v for k,v in stats.items() if k!='watch_rows'},ensure_ascii=False))
    return stats

def maybe_send_daily_candidates():
    """每日候選層發送：台北 DAILY_CANDIDATE_HOUR_TPE 之後、當日
    未發過時，以最近一輪掃描的候選池挑前 N 名。

    紙上計畫在 Telegram 發送前逐筆算好（同批以 reserved_opens
    互相計入同方向上限與禁止加倉）；紙上開倉與挑選記帳在
    Telegram 成功後才寫入。發送失敗不寫去重狀態，下一輪掃描
    重試（被擋挑選的 attempt 紀錄可能重複，屬可接受的稽核
    噪音；已開倉不會重複，因去重狀態在成功後寫入且開倉前
    已查持倉）。PAPER_EXEC_ENABLED=0 時只發名單、不開紙上倉。
    """
    if not DAILY_CANDIDATE_ENABLED:return
    if not _LAST_CANDIDATE_POOL.get('scan_completed'):return
    local=datetime.now(TZ); today=local.strftime('%Y-%m-%d')
    if local.hour<DAILY_CANDIDATE_HOUR_TPE:return
    if get_state('last_daily_candidates_day')==today:return
    pool=_LAST_CANDIDATE_POOL.get('rows') or []
    now=datetime.now(timezone.utc)
    # 混合保底自動停用判定（已結算保底平均 R 觸發煞車時停用）；
    # 判定失敗視為未觸發，不擋名單發送。
    guarantee_status=None
    if CANDIDATE_GUARANTEE_ENABLED:
        try:
            with sqlite3.connect(DB,timeout=30) as _gc:
                guarantee_status=guarantee_auto_off_status(_gc,now=now)
        except Exception:
            LOG.warning('candidate guarantee auto-off check failed')
            guarantee_status=None
    guarantee_allowed=not (guarantee_status and guarantee_status.get('disabled'))
    selection=select_daily_candidates(pool,guarantee_allowed=guarantee_allowed)
    if guarantee_status is not None:
        selection['guarantee_auto_off']=guarantee_status
    pick_records=[]; reserved=[]
    for pick in selection['picks']:
        record={'entry':pick,'plan':None,'paper_status':'paper_disabled',
                'block_reason':None,'paper_trade_id':None}
        if PAPER_EXEC_ENABLED:
            try:
                with sqlite3.connect(DB,timeout=30) as _pc:
                    plan=plan_paper_trade(
                        _pc,pick['venue'],pick['symbol'],pick['r'],now=now,
                        tier=TIER_CANDIDATE,reserved_opens=reserved,
                        guarantee=bool(pick.get('guarantee')))
                record['plan']=plan
                if plan.get('executable'):
                    record['paper_status']='planned'
                    reserved.append((pick['venue'],pick['symbol'],
                                     pick['r'].get('direction')))
                else:
                    record['paper_status']='blocked'
                    record['block_reason']=plan.get('reason')
            except Exception:
                LOG.warning('candidate paper plan failed %s',pick['symbol'])
                record['paper_status']='blocked'
                record['block_reason']='plan_error'
        pick_records.append(record)
    if SIGNAL_CHART_ENABLED and pick_records:
        # 附圖路徑：先送表頭，再逐筆照片＋caption（圖表失敗的
        # 單筆 fallback 該筆純文字 caption）。全部送達後才往下
        # 開紙上倉與寫去重狀態；任一最終失敗拋出、下一輪重試
        # （表頭可能重複，屬可接受噪音；紙上倉不會重複開）。
        _guarantee_note=('⚠️ 今日為保底標的（低信心，預期R 未達門檻），'
                         '紙上風險已減半。\n'
                         if selection.get('guarantee_pick') else '')
        telegram(f'📋 今日可操作候選（候選層）｜{today}（台北）\n'
                 f"共 {len(pick_records)} 檔，逐檔附圖如下。\n"
                 +_guarantee_note+
                 '候選層歷史期望值低於強訊號層，紙上分開追蹤。\n'
                 '僅供研究，不自動下單', kind='candidate')
        for record in pick_records:
            _entry=record['entry']; _r=_entry.get('r') or {}
            def _cand_caption(structure, targets, _rec=record):
                full=build_candidate_caption(_rec, structure, targets)
                short=(f"📋 {_rec['entry'].get('rank')}. "
                       f"{_rec['entry'].get('symbol')} "
                       f"{(_rec['entry'].get('r') or {}).get('direction')}"
                       '｜候選層\n'
                       + narrative_line(_rec['entry'].get('symbol'),
                                        (_rec['entry'].get('r') or {}).get('direction'),
                                        structure))
                return full, short
            send_signal_with_chart(
                _entry['venue'], _entry['symbol'], _r, _cand_caption,
                'CANDIDATE', 'candidate',
                lambda _rec=record: build_daily_message(today, [_rec],
                                                        selection))
    else:
        telegram(build_daily_message(today,pick_records,selection),
                 kind='candidate')
    for record in pick_records:
        plan=record.get('plan')
        if plan is not None and plan.get('executable'):
            try:
                with sqlite3.connect(DB,timeout=30) as _pc:
                    record['paper_trade_id']=open_paper_trade(
                        _pc,record['entry']['venue'],
                        record['entry']['symbol'],record['entry']['r'],
                        plan,now=now,tier=TIER_CANDIDATE)
                record['paper_status']='opened'
            except Exception:
                LOG.warning('candidate paper open failed %s',
                            record['entry']['symbol'])
                record['paper_status']='open_failed'
                record['block_reason']='open_error'
    try:
        with sqlite3.connect(DB,timeout=30) as _dc:
            record_daily_picks(_dc,today,pick_records,now=now)
    except Exception:LOG.warning('daily candidates record failed')
    set_state('last_daily_candidates_day',today)
    LOG.info('Daily candidates sent: pool=%s passed=%s picks=%s '
             'guarantee=%s rejections=%s',
             selection['pool_size'],selection['passed_count'],
             len(pick_records),bool(selection.get('guarantee_pick')),
             selection['rejection_counts'])

def status_message(stats,last_error=None):
    now=datetime.now(TZ).strftime('%Y/%m/%d %H:%M 台灣時間')
    rate=100*stats['successful']/stats['attempted'] if stats['attempted'] else 0
    message=(f'📡 BinanceWin V5.6 每小時狀態\n時間：{now}\n行情來源：{stats["venue"]}\n'
            f'去重後掃描：{stats["successful"]}/{stats["attempted"]}（{rate:.0f}%）\n'
            f'加密熱門名單：{stats.get("crypto_listed", 0)}｜指定代號匹配：{stats.get("equity_matched", 0)}/{len(EQUITY_SYMBOLS)}\n'
            f'未匹配：{", ".join(stats.get("equity_missing", [])) or "無"}\n'
            f'強訊號：{stats["candidates"]}｜候選/觀察：{stats["watch"]}｜已發通知：{stats["sent"]}\n'
            f'單幣錯誤：{stats["errors"]}｜異常：{last_error or "; ".join(stats["notes"]) or "無"}\n'
            f'追蹤中：{tracking_count()}｜市場：{stats.get("regime","未知")}')
    if PAPER_EXEC_ENABLED:
        # 紙上摘要（合計行＋候選層啟用時加候選層行）；讀取失敗
        # 回傳空字串，狀態訊息照常送出。
        try:
            with sqlite3.connect(DB,timeout=30) as _pc:
                _paper_line=paper_status_line(
                    _pc, include_candidate=DAILY_CANDIDATE_ENABLED)
        except Exception:_paper_line=''
        if _paper_line:message+='\n'+_paper_line
    if ACTIONABLE_PLAN_ENABLED:
        # B 級摘要一行（無資料回空字串，狀態訊息逐字不變）。
        try:
            with sqlite3.connect(DB,timeout=30) as _apc:
                _b_line=b_digest_line(_apc)
        except Exception:_b_line=''
        if _b_line:message+='\n'+_b_line
    # 影子觸發統計一行（降噪後讓使用者知道系統有在跑；
    # 本小時無觸發回空字串，狀態訊息逐字不變）。
    try:
        with sqlite3.connect(DB,timeout=30) as _snc:
            _shadow_line=shadow_digest_line(_snc)
    except Exception:_shadow_line=''
    if _shadow_line:message+='\n'+_shadow_line
    return message+'\n僅供研究，不自動下單。'

def send_hourly_status(stats,last_error=None):
    """Report observations with the existing heartbeat; persist cooldown only after send."""
    now=time.time()
    try:
        cached=json.loads(get_state(STATS_KEY) or '{}')
        if not isinstance(cached,dict): cached={}
        sent={k:v for k,v in cached.items() if isinstance(v,(float,int)) and 0<=now-v<86400}
    except (TypeError,ValueError):
        sent={}
    message=status_message(stats,last_error)
    # Suppress stale watch prices following a failed scan.
    if not last_error:
        digest, keys=build_digest(stats,now,sent,maximum=CANDIDATE_DIGEST_MAX if CANDIDATE_DIGEST_ENABLED else 0,
                                  cooldown=CANDIDATE_DIGEST_COOLDOWN_MIN*60,max_age=CANDIDATE_DIGEST_MAX_AGE)
        message+='\n\n'+digest
    else:
        keys=[]
    # 整點心跳與整點掃描槽重疊、同時打外部 API，整點最容易撞上
    # Telegram 逾時尖峰；發送前錯開 3–15 秒（內容與格式不變）。
    time.sleep(random.uniform(3, 15))
    telegram(message, kind='hourly')
    if keys:
        sent.update({key:now for key in keys})
        set_state(STATS_KEY,json.dumps(sent,ensure_ascii=False))


def backup_database():
    """Consistent SQLite backup on same persistent mount. Local backup is not off-site."""
    BACKUP_DIR.mkdir(parents=True,exist_ok=True)
    day=datetime.now(TZ).strftime('%Y-%m-%d')
    dest=BACKUP_DIR / f'scanner-{day}.sqlite3'
    if not dest.exists():
        with sqlite3.connect(DB,timeout=30) as src, sqlite3.connect(dest) as dst:
            src.backup(dst)
        LOG.info('SQLite backup created: %s',dest)
    cutoff=datetime.now(TZ).date()-timedelta(days=BACKUP_KEEP_DAYS)
    for old in BACKUP_DIR.glob('scanner-????-??-??.sqlite3'):
        try:
            if datetime.strptime(old.stem[8:],'%Y-%m-%d').date()<cutoff: old.unlink()
        except ValueError: pass

def legacy_daily_report():
    """Summary of stored simulated signals, not real filled trades."""
    since=(datetime.now(timezone.utc)-timedelta(days=1)).isoformat()
    with sqlite3.connect(DB,timeout=30) as c:
        new=c.execute('SELECT grade,COUNT(*) FROM v5_signals WHERE created_utc>=? GROUP BY grade',(since,)).fetchall()
        closed=c.execute('SELECT outcome,net_pct FROM v5_signals WHERE settled_utc>=? AND outcome IS NOT NULL',(since,)).fetchall()
        pending=c.execute('SELECT COUNT(*) FROM v5_signals WHERE outcome IS NULL').fetchone()[0]
    counts=dict(new)
    if closed:
        win=sum(p>0 for _,p in closed)/len(closed)
        avg=sum(p for _,p in closed)/len(closed)
        result=f'{len(closed)} 筆｜淨正報酬比例 {win:.1%}｜平均 {avg:+.2f}%'
    else: result='尚無已結算訊號'
    return (f'📊 BinanceWin V5.6 每日模擬報告｜{datetime.now(TZ):%Y/%m/%d}\n'
            f'近24小時：強訊號 {counts.get("強訊號",0)}｜候選 {counts.get("候選訊號",0)}｜觀察 {counts.get("觀察訊號",0)}\n'
            f'近24小時結算：{result}\n未結算：{pending} 筆\n'
            f'歷史強訊號：{v5_summary()}\n模擬不等於實盤，無自動下單。')

def daily_report():
    from backtest import metrics
    lines=['📊 BinanceWin V5.6 每日研究報告（累計；未含資金費實際結算）']
    with sqlite3.connect(DB) as c:
        groups=c.execute('SELECT DISTINCT mode,exit_mode,grade FROM v53').fetchall()
        ranking=[]
        for mode,ex,grade in groups:
            rows=c.execute('SELECT net,r FROM v53 WHERE mode=? AND exit_mode=? AND grade=? AND net IS NOT NULL ORDER BY exit_ms',(mode,ex,grade)).fetchall()
            if not rows:continue
            m=metrics([{'net_pct':x[0]} for x in rows]);pf=m['profit_factor'];avg_r=sum(x[1] for x in rows)/len(rows)
            line=f"{mode}/{ex}/{grade} {len(rows)}筆｜正報酬 {m['positive_net_rate']:.0%}｜平均R {avg_r:+.2f}｜PF {pf:.2f}" if pf is not None else f"{mode}/{ex}/{grade} {len(rows)}筆｜平均R {avg_r:+.2f}｜PF 無虧損"
            line=line.replace('balanced','平衡').replace('strict','嚴格').replace('retest','回踩').replace('fixed','固定').replace('breakeven','保本').replace('trailing','移動')
            ranking.append((len(rows)>=30,avg_r,line+('｜樣本不足' if len(rows)<30 else '')))
        lines.extend(x[2] for x in sorted(ranking,reverse=True)[:3]);lines.append('未結算 '+str(c.execute('SELECT COUNT(*) FROM v53 WHERE outcome IS NULL').fetchone()[0]))
    return '\n'.join(lines+[tracking_summary(),'排名僅供研究；非實盤績效。'])[:3900]

def refresh_auto_demote():
    """v2 自動降級檢查：滾動最近 50 筆已結算強訊號平均 R < 0 時
    把強訊號降級為觀察，直到滾動平均回到 >= 0（或人工以環境變數
    V2_AUTO_DEMOTE_ENABLED=0 關閉）。結果寫入 state 供 scan_once 讀，
    啟動與每小時各檢查一次；檢查失敗不拖垮 worker（維持舊狀態）。
    """
    try:
        with sqlite3.connect(DB, timeout=30) as c:
            demoted, info = auto_demote_state(c)
    except Exception:
        LOG.warning('v2 auto-demote check failed; keeping previous state')
        return
    previous = get_state('v2_auto_demote')
    set_state('v2_auto_demote', '1' if demoted else '0')
    if demoted:
        LOG.warning('AUTO_DEMOTE active: rolling strong avg R %+.3f (n=%d/%d); '
                    'strong signals demoted to watch',
                    info['avg_r'] or 0.0, info['n'], info['window'])
    elif previous == '1':
        LOG.info('AUTO_DEMOTE cleared: rolling strong avg R %s (n=%d)',
                 f"{info['avg_r']:+.3f}" if info['avg_r'] is not None else 'n/a',
                 info['n'])


def due_scan_slot(now):
    """Most recent 15-minute boundary + offset, expressed as integer slot."""
    return int((now - SCAN_OFFSET) // 900)

def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    # Volume 持久化：先確保 DB 目錄存在並在需要時把舊暫存 DB 遷移到
    # /app/data，再 init。啟動 log 會印 DB_PATH 與 persistent_mount_check。
    ensure_db_ready(DB, DB_SOURCE)
    init_db()
    init53()
    init_tracking()
    init_signal_log(sqlite3.connect(DB, timeout=30))
    if PAPER_EXEC_ENABLED:
        # 紙上層建表（Volume DB 上的新表）；失敗不拖垮 worker，
        # 紙上功能停用但訊號與通知照常。
        try:
            with sqlite3.connect(DB, timeout=30) as _pc:
                init_paper(_pc)
            LOG.info('paper execution layer enabled (simulation only)')
        except Exception: LOG.warning('paper init failed; paper layer disabled this run')
    if DAILY_CANDIDATE_ENABLED:
        # 每日候選層建表（名單在紙上層停用時仍發送，故獨立於
        # PAPER_EXEC_ENABLED 建表）；失敗不拖垮 worker。
        try:
            with sqlite3.connect(DB, timeout=30) as _dc:
                init_daily_candidates(_dc)
            LOG.info('daily candidate layer enabled (top %s at %02d:00 TPE, '
                     'guarantee %s)',
                     DAILY_CANDIDATE_TOP_N, DAILY_CANDIDATE_HOUR_TPE,
                     'on' if CANDIDATE_GUARANTEE_ENABLED else 'off')
        except Exception: LOG.warning('daily candidate init failed; candidate layer disabled this run')
    if SIGNAL_CHART_ENABLED:
        LOG.info('signal chart layer enabled (%s, %s candles)',
                 CHART_TIMEFRAME, CHART_CANDLES)
    if EARLY_BREAKOUT_ENABLED:
        # 早期突破觀察建表（影子量測）；失敗不拖垮 worker，
        # 本層停用但掃描與其他通知照常。
        try:
            with sqlite3.connect(DB, timeout=30) as _ec:
                init_early_breakout(_ec)
            LOG.info('early breakout observation enabled (shadow '
                     'measurement only, RVOL>=%.1f, cooldown %sh, '
                     'counter-trend filter %s)',
                     EARLY_BREAKOUT_RVOL_MIN,
                     EARLY_BREAKOUT_COOLDOWN_HOURS,
                     'on' if EARLY_BREAKOUT_FILTER_COUNTER_TREND
                     else 'off')
        except Exception: LOG.warning('early breakout init failed; layer disabled this run')
    else:
        LOG.info('early breakout observation disabled')
    if EVAA_SCREENER_ENABLED:
        # EVAA 型軋空候選掃描建表（影子量測）；失敗不拖垮
        # worker，本層停用但掃描與其他通知照常。
        try:
            with sqlite3.connect(DB, timeout=30) as _sc:
                init_evaa_screener(_sc)
            LOG.info('evaa screener shadow lane enabled (scan every '
                     '%sh, absolute score>=%s or oi_ratio>%.2f or '
                     'short>%.0f%%, relative cal>=%s, cooldown %sd)',
                     EVAA_SCREENER_INTERVAL_HOURS,
                     EVAA_SCREENER_ABS_SCORE_MIN,
                     EVAA_SCREENER_ABS_OI_RATIO,
                     EVAA_SCREENER_ABS_SHORT_PCT,
                     EVAA_SCREENER_REL_SCORE_MIN,
                     EVAA_SCREENER_COOLDOWN_DAYS)
        except Exception: LOG.warning('evaa screener init failed; layer disabled this run')
    else:
        LOG.info('evaa screener shadow lane disabled')
    if ACCUM_WATCH_ENABLED:
        # 蓄勢觀察建表（影子量測）；失敗不拖垮 worker。
        try:
            with sqlite3.connect(DB, timeout=30) as _ac:
                init_accum_watch(_ac)
            LOG.info('accum watch shadow lane enabled (scan every '
                     '%sh, score>=%s, cooldown %sh)',
                     ACCUM_WATCH_INTERVAL_HOURS,
                     ACCUM_WATCH_SCORE_MIN,
                     ACCUM_WATCH_COOLDOWN_HOURS)
        except Exception: LOG.warning('accum watch init failed; layer disabled this run')
    else:
        LOG.info('accum watch shadow lane disabled')
    if VELOCITY_ALERT_ENABLED:
        # 加速異動建表（影子量測）；失敗不拖垮 worker。
        try:
            with sqlite3.connect(DB, timeout=30) as _vc:
                init_velocity_alert(_vc)
            LOG.info('velocity alert shadow lane enabled (scan every '
                     '%smin, 5m>=%.1f%% or 15m>=%.1f%%, RVOL>=%.1f, '
                     'capitulation %s, cooldown %sh)',
                     VELOCITY_ALERT_INTERVAL_MIN,
                     VELOCITY_ALERT_CHANGE_5M_MIN_PCT,
                     VELOCITY_ALERT_CHANGE_15M_MIN_PCT,
                     VELOCITY_ALERT_RVOL_MIN,
                     'on' if VELOCITY_CAP_ENABLED else 'off',
                     VELOCITY_ALERT_COOLDOWN_HOURS)
        except Exception: LOG.warning('velocity alert init failed; layer disabled this run')
    else:
        LOG.info('velocity alert shadow lane disabled')
    if ACTIONABLE_PLAN_ENABLED:
        # 可操作計畫層建表（影子驗證）；失敗不拖垮 worker。
        try:
            with sqlite3.connect(DB, timeout=30) as _apc:
                init_actionable_plan(_apc)
            LOG.info('actionable plan shadow layer enabled '
                     '(confirm %s bars, A score>=%.0f, cooldown %sh, '
                     'poll every %smin)',
                     ACTIONABLE_CONFIRM_BARS, ACTIONABLE_A_SCORE_MIN,
                     ACTIONABLE_A_COOLDOWN_H, ACTIONABLE_INTERVAL_MIN)
        except Exception: LOG.warning('actionable plan init failed; layer disabled this run')
    else:
        LOG.info('actionable plan shadow layer disabled')
    # 一次性合併：init 之後、健康檢查之前執行，讓 startup health
    # 反映合併後筆數。失敗不拖垮 worker（模組內已處理，這裡再包一層）。
    try:
        with sqlite3.connect(DB, timeout=30) as _merge_conn:
            merge_backup_once(_merge_conn, db_path=DB)
    except Exception:
        LOG.warning('merge_backup_once failed at startup; continuing')
    # 2026-12-16 影子精進：啟動時記錄 signal_features 健康檢查，
    # 重啟後看這行 log 就知道累積有沒有恢復（只寫 log，不發通知）。
    try:
        with sqlite3.connect(DB, timeout=30) as _hc:
            LOG.info('signal_features health (startup): %s', health_check(_hc))
    except Exception: LOG.warning('signal_features health check failed at startup')
    # v2 自動降級：啟動時先檢查一次，之後每小時心跳再檢查。
    refresh_auto_demote()
    if os.getenv('TEST_TELEGRAM', '0') == '1':
        telegram('\u2705 BinanceWin V5.6 Telegram \u6e2c\u8a66\u6210\u529f\uff1b\u4e0d\u4ee3\u8868\u884c\u60c5\u6383\u63cf\u6210\u529f\u3002', kind='test')
        return
    if os.getenv('ONCE', '0') == '1':
        stats = scan_once()
        send_hourly_status(stats)
        return
    try:
        from radar56 import start as start_radar56
        start_radar56(DB, radar56_telegram)
    except Exception:
        LOG.exception('V5.6 optional radar failed to start; original scan continues')
    if EVAA_SCREENER_ENABLED:
        # 背景執行緒常駐掃描（每輪數分鐘抓取不阻塞主迴圈）；
        # 啟動失敗只寫 log，主掃描照常。
        try:
            threading.Thread(target=_evaa_screener_loop, daemon=True,
                             name='evaa-screener').start()
        except Exception:
            LOG.exception('evaa screener thread failed to start; main scan continues')
    if ACCUM_WATCH_ENABLED:
        try:
            threading.Thread(target=_accum_watch_loop, daemon=True,
                             name='accum-watch').start()
        except Exception:
            LOG.exception('accum watch thread failed to start; main scan continues')
    if VELOCITY_ALERT_ENABLED:
        try:
            threading.Thread(target=_velocity_alert_loop, daemon=True,
                             name='velocity-alert').start()
        except Exception:
            LOG.exception('velocity alert thread failed to start; main scan continues')
    if ACTIONABLE_PLAN_ENABLED:
        try:
            threading.Thread(target=_actionable_plan_loop, daemon=True,
                             name='actionable-plan').start()
        except Exception:
            LOG.exception('actionable plan thread failed to start; main scan continues')
    LOG.info('shadow notify (instant push per shadow lane): %s',
             shadow_notify_status())
    LOG.info('BinanceWin V5.6 started; OKX primary, BingX fallback, TOP_N=%s, equity_watch=%s', TOP_N, ','.join(EQUITY_SYMBOLS))
    last_stats = {'venue': 'WAITING', 'attempted': 0, 'successful': 0, 'candidates': 0, 'watch': 0, 'crypto_listed': 0, 'equity_matched': 0, 'equity_missing': EQUITY_SYMBOLS[:], 'equity_unverified': [], 'sent': 0, 'errors': 0, 'notes': []}
    last_error = None
    while True:
        now = time.time()
        slot = due_scan_slot(now)
        previous = get_state('v54_last_scan_slot')
        if previous != str(slot):
            # Record the slot before scanning: avoids duplicate cycles on restarts.
            set_state('v54_last_scan_slot', slot)
            try:
                last_stats = scan_once()
                last_error = None if last_stats['successful'] > 0 else '\u672c\u8f2a\u6c92\u6709\u6210\u529f\u53d6\u5f97\u884c\u60c5'
                set_state('v53_last_stats', json.dumps(last_stats, ensure_ascii=False))
            except Exception as exc:
                last_error = str(exc)[:200]
                LOG.exception('Scan cycle failed')
        else:
            saved = get_state('v53_last_stats')
            if saved:
                try:
                    last_stats = json.loads(saved)
                except ValueError:
                    pass
        # 每日候選層：掃描完成後檢查是否到了每日發送時間；
        # 發送失敗下一輪掃描重試，不拖垮主迴圈。
        try:
            maybe_send_daily_candidates()
        except TelegramDeliveryError:
            LOG.warning('Daily candidates delivery failed; will retry next scan')
        except Exception:
            LOG.exception('Daily candidates failed; will retry next scan')
        if int(now//60)!=getattr(main,'track_slot',None):
            main.track_slot=int(now//60)
            try: track_active()
            except Exception: LOG.exception('Tracking failed')
        # Backup once per local day; do not report success until SQLite backup finishes.
        today=datetime.now(TZ).strftime('%Y-%m-%d')
        if get_state('last_backup_day')!=today:
            try:
                backup_database()
                set_state('last_backup_day',today)
            except Exception: LOG.exception('SQLite backup failed')
        local=datetime.now(TZ)
        if local.hour>=DAILY_REPORT_HOUR and get_state('last_daily_report_day')!=today:
            try:
                telegram(daily_report(), kind='daily')
                set_state('last_daily_report_day',today)
            except TelegramDeliveryError:
                # 發送失敗已在 telegram_send 寫單行 warning，這裡不再
                # 印 traceback；last_daily_report_day 未寫，稍後會重試。
                LOG.warning('Daily report delivery failed; will retry')
            except Exception: LOG.exception('Daily report failed; will retry')
        # 紙上週檢討：每週 PAPER_REVIEW_WEEKDAY（預設週一，台北）
        # 的每日報告時段發送一次；以 ISO 週次去重，發送失敗下輪重試。
        if PAPER_EXEC_ENABLED and local.weekday()==PAPER_REVIEW_WEEKDAY \
                and local.hour>=DAILY_REPORT_HOUR:
            _week_key=f"{local.isocalendar()[0]}-W{local.isocalendar()[1]:02d}"
            if get_state('last_paper_review_week')!=_week_key:
                try:
                    with sqlite3.connect(DB,timeout=30) as _pc:
                        _review=build_weekly_review(_pc)
                        if EARLY_BREAKOUT_ENABLED:
                            # 早期突破影子段：本週無觸發時回空
                            # 字串，週檢討與上線前逐字一致。
                            try:
                                _eb_section=(
                                    build_early_breakout_review_section(
                                        _pc))
                                if _eb_section:
                                    _review=_review+'\n\n'+_eb_section
                            except Exception:
                                LOG.warning('early breakout review '
                                            'section failed')
                        if EVAA_SCREENER_ENABLED:
                            # EVAA 型候選影子段：本週無掃描快照
                            # 時回空字串，週檢討逐字不變。
                            try:
                                _evaa_section=(
                                    build_evaa_review_section(_pc))
                                if _evaa_section:
                                    _review=_review+'\n\n'+_evaa_section
                            except Exception:
                                LOG.warning('evaa screener review '
                                            'section failed')
                        if ACCUM_WATCH_ENABLED:
                            # 蓄勢觀察影子段：本週無掃描快照
                            # 時回空字串，週檢討逐字不變。
                            try:
                                _accum_section=(
                                    build_accum_review_section(_pc))
                                if _accum_section:
                                    _review=_review+'\n\n'+_accum_section
                            except Exception:
                                LOG.warning('accum watch review '
                                            'section failed')
                        if VELOCITY_ALERT_ENABLED:
                            # 加速異動影子段：本週無觸發時回
                            # 空字串，週檢討逐字不變。
                            try:
                                _velocity_section=(
                                    build_velocity_review_section(_pc))
                                if _velocity_section:
                                    _review=_review+'\n\n'+_velocity_section
                            except Exception:
                                LOG.warning('velocity alert review '
                                            'section failed')
                        if ACTIONABLE_PLAN_ENABLED:
                            try:
                                _ap_section=(
                                    build_actionable_review_section(_pc))
                                if _ap_section:
                                    _review=_review+'\n\n'+_ap_section
                            except Exception:
                                LOG.warning('actionable review '
                                            'section failed')
                    telegram(_review, kind='paper')
                    set_state('last_paper_review_week',_week_key)
                    LOG.info('Paper weekly review sent for %s',_week_key)
                except TelegramDeliveryError:
                    LOG.warning('Paper weekly review delivery failed; will retry')
                except Exception: LOG.exception('Paper weekly review failed; will retry')
        # Heartbeat on UTC hour, rather than 3600s after container boot.
        hour = int(time.time() // 3600)
        if get_state('last_heartbeat_hour') != str(hour):
            # 每小時記錄 signal_features 累積健康度（只寫 log，不發通知），
            # 驗證方式：看 Railway Logs 的 'signal_features health (hourly)'。
            try:
                with sqlite3.connect(DB, timeout=30) as _hc:
                    LOG.info('signal_features health (hourly): %s', health_check(_hc))
            except Exception: LOG.warning('signal_features health check failed (hourly)')
            # v2 自動降級每小時檢查（滾動強訊號平均 R）。
            refresh_auto_demote()
            try:
                send_hourly_status(last_stats, last_error)
                set_state('last_heartbeat_hour', hour)
                LOG.info('Hourly status sent for UTC hour %s', hour)
            except TelegramDeliveryError:
                # 發送失敗已在 telegram_send 寫單行 warning（kind=hourly），
                # 這裡不再印 traceback；last_heartbeat_hour 未寫，
                # 下一輪迴圈會再試。
                LOG.warning('Hourly status delivery failed; retrying later')
            except Exception:
                LOG.exception('Hourly status failed; retrying later')
        # Avoid sleeping across a scan boundary. Cap sleep for failed Telegram retries.
        next_boundary = (int((time.time() - SCAN_OFFSET) // 900) + 1) * 900 + SCAN_OFFSET
        time.sleep(max(1, min(30, next_boundary - time.time())))

from tracking54 import init_tracking, queue_tracking, track_active, tracking_count, tracking_summary

if __name__ == '__main__':
    main()
