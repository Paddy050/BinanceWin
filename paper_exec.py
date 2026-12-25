"""BinanceWin 紙上執行層（Phase 1，2026-12-18 使用者授權建置）。

目的：在不接交易所 API、不需要金鑰、不下真單的前提下，把通過 v2
（含牛市狀態門檻）的強訊號轉成「可執行紙上交易」：自動算倉位、
強平距離檢查、成本折算 R、寫死的風控停手規則，並用實際 15m 行情
結算（含手續費、滑價、資金費估算），產出成交級紀錄作為 100 筆
驗證判定的材料（見執行層與驗證計畫第二、三節）。

硬性原則：
- 紙上層永遠不影響訊號產生、v2 門檻、影子結算與強訊號 Telegram
  的送達時機；本模組所有對外函式失敗都由呼叫端包 try/except，
  紙上出錯只寫 warning，絕不拖垮 worker 迴圈。
- PAPER_EXEC_ENABLED=0 時 worker 的訊號流程與未加本層時一致
  （強訊號訊息不加紙上區塊、不建表、不結算）。
- 風控寫死在程式：單日 -2R 停手、月虧損 500 USDT 上限（淨額與
  毛額兩種口徑同時追蹤，任一觸發即停手並記錄觸發口徑；口徑
  定案留待真錢前）、同方向最多 2 筆、禁止虧損加倉與放寬止損
  （本引擎根本沒有這兩個操作）、紙上強平後冷靜 7 天。
- 手動否決：本 codebase 沒有 Telegram 入站處理（無 getUpdates／
  polling），否決走 paper_veto 資料表旗標＋paper_cli.py 命令列：
  否決須在訊號觸發「之前」登記（veto-next 語意），觸發時命中
  即不開倉並記錄；另提供 close 指令以即時價手動結算紙上持倉。

結算慣例（與既有影子結算一致）：進場價 = 訊號價；訊號 K 線之後
的 15m K 線逐根檢查；同根同時觸及止損與目標時止損優先；跳空
穿過止損以該根開盤價成交（保守）；跳空穿過強平價記為強平；
24 小時到期以最後一根收盤價結算。資金費以進場時訊號的
funding_rate 按持有跨過的完整 8 小時期數估算（文件化近似，
不是交易所實際結算值）。

兩層（2026-12-18 使用者授權新增每日候選層）：強訊號層
（tier='strong'，v2 全門檻）與候選層（tier='candidate'，
每日排名挑選，見 daily_candidates.py）共用本引擎，DB／Telegram／
週檢討全程分開標示與結算。候選層每筆風險較低、牛市減半；
單日停手分層計算（合計 -3R 兩層都停），月上限與同方向上限
兩層合計。兩層各自累積 100 筆已結算後分開判定邊際，不混合。
"""
import logging
import math
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

LOG = logging.getLogger('binancewin')

TZ_TW = ZoneInfo('Asia/Taipei')
FUNDING_PERIOD_MS = 8 * 3600 * 1000
PAPER_EXPIRY_MS = 24 * 3600 * 1000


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


def _env_bool(name, default):
    raw = os.getenv(name)
    if raw is None:
        return bool(default)
    return raw.strip().lower() in ('1', 'true', 'yes', 'on')


# --- 設定（全部 env 可覆寫；預設值與執行層計畫一致） -------------------
PAPER_EXEC_ENABLED = _env_bool('PAPER_EXEC_ENABLED', True)
# 紙上帳戶名目金額（只用於倉位計算，不是真實資金）。
PAPER_ACCOUNT_USDT = _env_float('PAPER_ACCOUNT_USDT', 10000.0)
# 每筆風險占紙上帳戶百分比（與交易紀錄表預設一致）。
PAPER_RISK_PCT = _env_float('PAPER_RISK_PCT', 0.5)
# 強平距離至少為止損距離的倍數（計畫 3–5，預設 3）。
PAPER_LIQ_MULT_MIN = _env_float('PAPER_LIQ_MULT_MIN', 3.0)
# 槓桿上限與維持保證金率（強平價估算用，隔離保證金近似）。
PAPER_LEVERAGE_MAX = _env_float('PAPER_LEVERAGE_MAX', 20.0)
PAPER_MMR = _env_float('PAPER_MMR', 0.005)
# 單筆保證金占紙上帳戶上限：超過就縮倉，縮到風險低於下限就否決。
PAPER_MAX_MARGIN_PCT = _env_float('PAPER_MAX_MARGIN_PCT', 25.0)
PAPER_MIN_RISK_USDT = _env_float('PAPER_MIN_RISK_USDT', 1.0)
# 單邊手續費（bps）與單邊滑價預留（bps）。
PAPER_FEE_BPS_ONEWAY = _env_float('PAPER_FEE_BPS_ONEWAY', 5.0)
PAPER_SLIPPAGE_BPS = _env_float('PAPER_SLIPPAGE_BPS', 2.0)
# 寫死風控。
PAPER_DAILY_STOP_R = _env_float('PAPER_DAILY_STOP_R', -2.0)
PAPER_MONTHLY_CAP_USDT = _env_float('PAPER_MONTHLY_CAP_USDT', 500.0)
PAPER_MAX_SAME_DIR = _env_int('PAPER_MAX_SAME_DIR', 2)
PAPER_LIQ_COOLOFF_DAYS = _env_int('PAPER_LIQ_COOLOFF_DAYS', 7)
# 否決登記的有效期（分鐘）：過期未被觸發的否決自動失效。
PAPER_VETO_WINDOW_MIN = _env_int('PAPER_VETO_WINDOW_MIN', 1440)
# 週檢討發送星期（0=週一，台北時間）。
PAPER_REVIEW_WEEKDAY = _env_int('PAPER_REVIEW_WEEKDAY', 0)

# --- 每日候選層（2026-12-18 使用者授權新增） -------------------------------
# 兩層分開記帳：強訊號層（v2 全門檻，風險 PAPER_RISK_PCT）與候選層
# （每日排名前 N 的可操作標的，較輕門檻，見 daily_candidates.py）。
# 候選層每筆風險較低；牛市狀態不隱藏候選，但紙上風險減半並在訊息
# 標示（誠實靠標示與分開結算，不靠把標的藏起來）。
TIER_STRONG = 'strong'
TIER_CANDIDATE = 'candidate'
# 可操作計畫層（2026-12-25 使用者批准，影子驗證）：A 級計畫
# 獨立 tier 結算，與強訊號/候選分開統計；不計入兩層合計
# 月上限與合計單日停手（避免影子樣本污染既有判定），自身
# 單日 -2R 與月上限 500 雙口徑獨立判定。每筆風險預設
# 0.25%（紙上帳戶 10,000 → 25 USDT，與計畫推播範例一致）。
TIER_ACTIONABLE = 'actionable_shadow'
TIER_ZH = {TIER_STRONG: '強訊號層', TIER_CANDIDATE: '候選層',
           TIER_ACTIONABLE: '可操作計畫層（影子）'}
PAPER_ACTIONABLE_RISK_PCT = _env_float('PAPER_ACTIONABLE_RISK_PCT', 0.25)
PAPER_CANDIDATE_RISK_PCT = _env_float('PAPER_CANDIDATE_RISK_PCT', 0.25)
PAPER_CANDIDATE_BULL_RISK_MULT = _env_float('PAPER_CANDIDATE_BULL_RISK_MULT', 0.5)
# 保底標的（2026-12-19 使用者批准的混合保底）：當日無候選通過
# 預期 R 門檻時，取最佳排名 1 名並豁免預期 R 下限（其餘檢查
# 不豁免），紙上風險再乘此倍數（預設減半：一般 0.125%、牛市
# 0.0625%）。保底的開關與自動停用門檻在 daily_candidates.py；
# 風險倍數屬倉位數學，放在本模組與其他風險設定並列。
CANDIDATE_GUARANTEE_RISK_MULT = _env_float('CANDIDATE_GUARANTEE_RISK_MULT', 0.5)
# 兩層合計單日停手線：任一層達 PAPER_DAILY_STOP_R（-2R）只停該層；
# 合計達此值（預設 -3R）兩層都停。月上限 500 雙口徑則兩層合計計算
# （候選層損益計入同一月上限），同方向持倉上限兩層合計計算。
PAPER_COMBINED_DAILY_STOP_R = _env_float('PAPER_COMBINED_DAILY_STOP_R', -3.0)

# 否決／阻擋原因碼（機器可讀，週檢討據此計數）。
REASON_DAILY_STOP = 'daily_stop'
REASON_MONTHLY_CAP_NET = 'monthly_cap_net'
REASON_MONTHLY_CAP_GROSS = 'monthly_cap_gross'
REASON_MAX_SAME_DIR = 'max_same_direction'
REASON_ALREADY_OPEN = 'already_open_same_symbol'
REASON_LIQ_COOLOFF = 'liquidation_cooloff'
REASON_LIQ_DISTANCE = 'liquidation_distance'
REASON_TOO_SMALL = 'position_too_small'
REASON_VETO = 'manual_veto'
REASON_BAD_SIGNAL = 'bad_signal_geometry'
REASON_DAILY_STOP_COMBINED = 'daily_stop_combined'

REASON_ZH = {
    REASON_DAILY_STOP: '單日紙上虧損已達停手線',
    REASON_DAILY_STOP_COMBINED: '兩層合計單日紙上虧損已達停手線',
    REASON_MONTHLY_CAP_NET: '本月紙上淨虧損已達 500 USDT 上限（淨額口徑）',
    REASON_MONTHLY_CAP_GROSS: '本月紙上毛虧損已達 500 USDT 上限（毛額口徑）',
    REASON_MAX_SAME_DIR: '同方向紙上持倉已達上限',
    REASON_ALREADY_OPEN: '同標的同方向已有紙上持倉（禁止加倉）',
    REASON_LIQ_COOLOFF: '紙上強平後冷靜期中',
    REASON_LIQ_DISTANCE: '強平距離不足（縮倉後仍不符）',
    REASON_TOO_SMALL: '縮倉後風險金額過小',
    REASON_VETO: '手動否決',
    REASON_BAD_SIGNAL: '訊號價格幾何異常',
}


# --- 資料表 ---------------------------------------------------------------
def _ensure_tier_column(conn, table):
    """既有 DB 遷移：paper 表補 tier 欄（舊列預設 'strong'）。

    新 DB 的 CREATE 已含 tier；舊 DB（候選層上線前建立）以
    ALTER TABLE 補欄，DEFAULT 'strong' 使既有列自動歸強訊號層，
    與上線前行為一致。
    """
    cols = {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}
    if cols and 'tier' not in cols:
        conn.execute(
            f"ALTER TABLE {table} ADD COLUMN tier TEXT DEFAULT 'strong'")


def _ensure_guarantee_column(conn):
    """既有 DB 遷移：paper_trades 補 guarantee 欄（舊列預設 0）。

    保底標的的紙上交易以 guarantee=1 標記，供自動停用判定與
    週檢討分開統計；舊列（保底上線前）預設 0＝非保底，與上線
    前行為一致。
    """
    cols = {row[1] for row in conn.execute('PRAGMA table_info(paper_trades)')}
    if cols and 'guarantee' not in cols:
        conn.execute(
            'ALTER TABLE paper_trades ADD COLUMN guarantee INTEGER DEFAULT 0')


def _ensure_settle_notified_column(conn):
    """既有 DB 遷移：paper_trades 補 settle_notified 欄。

    結算通知的持久化 claim（2026-12-20 結算通知重複修復）：
    settle_notified=1 表示該筆結算的 Telegram 通知已被領取
    （已送出或送出結果不確定），不得再發。遷移當下已 CLOSED
    的舊列一律回填 1——它們的通知已在舊機制下送出（或刻意
    未送，如手動結算），補發掃描不得把歷史結算重送一次；
    仍 OPEN 的列維持 0，未來結算時正常領取。
    """
    cols = {row[1] for row in conn.execute('PRAGMA table_info(paper_trades)')}
    if cols and 'settle_notified' not in cols:
        conn.execute(
            'ALTER TABLE paper_trades ADD COLUMN '
            'settle_notified INTEGER DEFAULT 0')
        conn.execute(
            "UPDATE paper_trades SET settle_notified=1 "
            "WHERE status='CLOSED'")


def init_paper(conn):
    """建紙上層資料表（migration-safe，CREATE TABLE IF NOT EXISTS）。

    候選層（2026-12-18）起所有 paper 表含 tier 欄（'strong'／
    'candidate'）；既有 DB 由 _ensure_tier_column 補欄，舊列
    預設 'strong'。
    """
    conn.execute(
        'CREATE TABLE IF NOT EXISTS paper_trades ('
        'id INTEGER PRIMARY KEY AUTOINCREMENT,'
        'venue TEXT, symbol TEXT, direction TEXT, signal_t INTEGER,'
        'candle TEXT, entry REAL, stop REAL, target REAL, liq_price REAL,'
        'atr REAL, stop_atr_mult REAL, target_r REAL, room_r REAL,'
        'regime_label TEXT, expected_r REAL, funding_rate REAL,'
        'notional_usdt REAL, margin_usdt REAL, leverage REAL,'
        'risk_usdt REAL, risk_pct REAL, est_cost_r REAL,'
        "status TEXT DEFAULT 'OPEN', outcome TEXT,"
        'exit_price REAL, exit_ms INTEGER, gross_r REAL, net_r REAL,'
        'pnl_usdt REAL, fees_usdt REAL, slippage_usdt REAL,'
        'funding_usdt REAL, opened_utc TEXT, closed_utc TEXT, note TEXT,'
        "tier TEXT DEFAULT 'strong', guarantee INTEGER DEFAULT 0,"
        'settle_notified INTEGER DEFAULT 0)')
    conn.execute(
        'CREATE TABLE IF NOT EXISTS paper_attempts ('
        'id INTEGER PRIMARY KEY AUTOINCREMENT,'
        'venue TEXT, symbol TEXT, direction TEXT, signal_t INTEGER,'
        'action TEXT, reason TEXT, detail TEXT, created_utc TEXT,'
        "tier TEXT DEFAULT 'strong')")
    conn.execute(
        'CREATE TABLE IF NOT EXISTS paper_veto ('
        'id INTEGER PRIMARY KEY AUTOINCREMENT,'
        'venue TEXT, symbol TEXT, direction TEXT,'
        'created_utc TEXT, consumed_utc TEXT, note TEXT,'
        "tier TEXT DEFAULT 'strong')")
    conn.execute(
        'CREATE TABLE IF NOT EXISTS paper_risk_state ('
        'key TEXT PRIMARY KEY, value TEXT, updated_utc TEXT,'
        "tier TEXT DEFAULT 'strong')")
    for table in ('paper_trades', 'paper_attempts', 'paper_veto',
                  'paper_risk_state'):
        _ensure_tier_column(conn, table)
    _ensure_guarantee_column(conn)
    _ensure_settle_notified_column(conn)
    conn.commit()


def _now_iso(now):
    return now.astimezone(timezone.utc).isoformat()


def _tw_date(now):
    return now.astimezone(TZ_TW).strftime('%Y-%m-%d')


def _tw_month(now):
    return now.astimezone(TZ_TW).strftime('%Y-%m')


def _finite(value):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


# --- 倉位與強平數學（純函式） ----------------------------------------------
def liquidation_price(entry, direction, leverage, mmr=None):
    """隔離保證金強平價近似：距離 = 1/槓桿 - 維持保證金率。

    多單強平價在進場下方、空單在上方；距離 <= 0 時回傳 None
    （槓桿高到一開倉就貼近強平，不可接受）。
    """
    if mmr is None:
        mmr = PAPER_MMR
    if entry is None or entry <= 0 or leverage is None or leverage <= 0:
        return None
    dist = 1.0 / leverage - mmr
    if dist <= 0:
        return None
    sign = 1 if direction == '偏多' else -1
    return entry * (1 - sign * dist)


def plan_position(entry, stop, direction, account_usdt=None, risk_pct=None,
                  liq_mult_min=None, leverage_max=None, mmr=None,
                  max_margin_pct=None, min_risk_usdt=None):
    """算紙上倉位與強平檢查；回傳 dict 或 (None, reason)。

    倉位 = 帳戶 × 每筆風險% ÷ 止損距離%。強平距離須 >= 止損距離
    × liq_mult_min：先以降低槓桿（多放保證金）滿足；保證金超過
    帳戶上限比例時縮小名目倉位（風險金額等比縮小）；縮到風險
    低於下限、或槓桿 1 倍仍不滿足強平倍數時否決。
    """
    account_usdt = PAPER_ACCOUNT_USDT if account_usdt is None else account_usdt
    risk_pct = PAPER_RISK_PCT if risk_pct is None else risk_pct
    liq_mult_min = PAPER_LIQ_MULT_MIN if liq_mult_min is None else liq_mult_min
    leverage_max = PAPER_LEVERAGE_MAX if leverage_max is None else leverage_max
    mmr = PAPER_MMR if mmr is None else mmr
    max_margin_pct = PAPER_MAX_MARGIN_PCT if max_margin_pct is None else max_margin_pct
    min_risk_usdt = PAPER_MIN_RISK_USDT if min_risk_usdt is None else min_risk_usdt

    entry = _finite(entry)
    stop = _finite(stop)
    if entry is None or stop is None or entry <= 0 or stop <= 0:
        return None, REASON_BAD_SIGNAL
    sign = 1 if direction == '偏多' else -1
    if sign * (entry - stop) <= 0:
        return None, REASON_BAD_SIGNAL
    stop_dist_pct = abs(entry - stop) / entry * 100.0
    if stop_dist_pct <= 0:
        return None, REASON_BAD_SIGNAL

    risk_usdt = account_usdt * risk_pct / 100.0
    notional = risk_usdt / (stop_dist_pct / 100.0)

    # 滿足強平倍數所需的最低強平距離（%）：liq_dist >= mult * stop_dist。
    need_dist = liq_mult_min * stop_dist_pct / 100.0
    # 距離 = 1/lev - mmr >= need_dist  →  lev <= 1/(need_dist+mmr)。
    max_lev_for_liq = 1.0 / (need_dist + mmr)
    if max_lev_for_liq < 1.0:
        # 連 1 倍槓桿（全額保證金）都拉不開強平距離：否決。
        return None, REASON_LIQ_DISTANCE
    leverage = min(leverage_max, max_lev_for_liq)
    margin = notional / leverage
    margin_cap = account_usdt * max_margin_pct / 100.0
    shrunk = False
    if margin > margin_cap:
        scale = margin_cap / margin
        notional *= scale
        risk_usdt *= scale
        margin = margin_cap
        shrunk = True
        if risk_usdt < min_risk_usdt:
            return None, REASON_TOO_SMALL
    liq = liquidation_price(entry, direction, leverage, mmr)
    if liq is None:
        return None, REASON_LIQ_DISTANCE
    liq_mult = abs(entry - liq) / abs(entry - stop)
    return {
        'entry': entry, 'stop': stop, 'direction': direction,
        'stop_dist_pct': stop_dist_pct, 'risk_pct_of_account': risk_pct,
        'risk_usdt': risk_usdt, 'notional_usdt': notional,
        'margin_usdt': margin, 'leverage': leverage,
        'liq_price': liq, 'liq_mult': liq_mult, 'shrunk': shrunk,
    }, None


def estimate_costs_r(stop_dist_pct, funding_rate=None, direction='偏多',
                     holding_periods=3, fee_bps_oneway=None,
                     slippage_bps=None):
    """預估成本折算 R：來回手續費＋來回滑價＋資金費（持有期數估算）。

    資金費：多單在費率為正時付費、空單在費率為正時收費；
    成本% = sign × rate × 期數 × 100（正值代表付出）。
    預設持有 3 期（24 小時上限），是保守估算；實際結算以實際
    持有期數計。funding_rate 缺失時資金費估算為 0 並標記。
    """
    fee_bps_oneway = PAPER_FEE_BPS_ONEWAY if fee_bps_oneway is None else fee_bps_oneway
    slippage_bps = PAPER_SLIPPAGE_BPS if slippage_bps is None else slippage_bps
    if stop_dist_pct is None or stop_dist_pct <= 0:
        return None
    fees_pct = 2 * fee_bps_oneway / 100.0
    slippage_pct = 2 * slippage_bps / 100.0
    sign = 1 if direction == '偏多' else -1
    rate = _finite(funding_rate)
    funding_pct = sign * rate * holding_periods * 100.0 if rate is not None else 0.0
    total_pct = fees_pct + slippage_pct + funding_pct
    return {
        'fees_pct': fees_pct, 'slippage_pct': slippage_pct,
        'funding_pct': funding_pct, 'funding_known': rate is not None,
        'total_pct': total_pct,
        'fees_r': fees_pct / stop_dist_pct,
        'slippage_r': slippage_pct / stop_dist_pct,
        'funding_r': funding_pct / stop_dist_pct,
        'total_r': total_pct / stop_dist_pct,
    }


# --- 風控狀態（由 paper_trades 衍生，台北日／月界線） ----------------------
def _settled_rows(conn):
    return conn.execute(
        "SELECT direction, net_r, pnl_usdt, closed_utc, outcome, tier "
        "FROM paper_trades WHERE status='CLOSED' AND closed_utc IS NOT NULL"
    ).fetchall()


def _blank_tier_state():
    return {'today_r': 0.0, 'month_net_usdt': 0.0,
            'month_gross_loss_usdt': 0.0, 'month_r': 0.0,
            'open_count': 0, 'open_by_direction': {}, 'open_keys': set()}


def risk_state(conn, now):
    """今日／當月紙上風控狀態（淨額與毛額雙口徑，兩層分開＋合計）。

    頂層欄位（today_r、month_net_usdt、month_gross_loss_usdt、
    month_r、open_count、open_by_direction、open_keys）為兩層
    合計，與候選層上線前的語意一致（月上限與同方向上限以合計
    判定）；'tiers' 另給每層各自的 today_r／月累計／持倉，供
    分層單日停手與週檢討分開呈現。tier 為 NULL 的舊列視為
    'strong'。紙上強平冷靜期以任一層的強平起算、兩層都停
    （保守：強平代表行情極端，候選層也不進場）。
    """
    today = _tw_date(now)
    month = _tw_month(now)
    tiers = {TIER_STRONG: _blank_tier_state(),
             TIER_CANDIDATE: _blank_tier_state(),
             TIER_ACTIONABLE: _blank_tier_state()}
    last_liq_utc = None
    for _direction, net_r, pnl, closed_utc, outcome, tier in _settled_rows(conn):
        try:
            closed = datetime.fromisoformat(closed_utc)
        except (TypeError, ValueError):
            continue
        if closed.tzinfo is None:
            closed = closed.replace(tzinfo=timezone.utc)
        tw = closed.astimezone(TZ_TW)
        net_r = net_r or 0.0
        pnl = pnl or 0.0
        bucket = tiers.get(tier or TIER_STRONG, tiers[TIER_STRONG])
        if tw.strftime('%Y-%m-%d') == today:
            bucket['today_r'] += net_r
        if tw.strftime('%Y-%m') == month:
            bucket['month_net_usdt'] += pnl
            bucket['month_r'] += net_r
            if pnl < 0:
                bucket['month_gross_loss_usdt'] += -pnl
        if outcome == 'LIQ':
            if last_liq_utc is None or closed > last_liq_utc:
                last_liq_utc = closed
    open_rows = conn.execute(
        "SELECT venue, symbol, direction, tier FROM paper_trades "
        "WHERE status='OPEN'"
    ).fetchall()
    open_by_dir = {}
    open_keys = set()
    for venue, symbol, direction, tier in open_rows:
        open_by_dir[direction] = open_by_dir.get(direction, 0) + 1
        open_keys.add((venue, symbol, direction))
        bucket = tiers.get(tier or TIER_STRONG, tiers[TIER_STRONG])
        bucket['open_count'] += 1
        bucket['open_by_direction'][direction] = \
            bucket['open_by_direction'].get(direction, 0) + 1
        bucket['open_keys'].add((venue, symbol, direction))
    cooloff_until = None
    if last_liq_utc is not None:
        cooloff_until = last_liq_utc + timedelta(days=PAPER_LIQ_COOLOFF_DAYS)
    # 合計口徑只含強訊號+候選兩層（與 actionable 上線前一致）；
    # actionable_shadow 獨立記帳，不污染月上限/合計停手判定。
    combined = [tiers[TIER_STRONG], tiers[TIER_CANDIDATE]]
    return {
        'today_r': sum(b['today_r'] for b in combined),
        'month_net_usdt': sum(b['month_net_usdt'] for b in combined),
        'month_gross_loss_usdt': sum(
            b['month_gross_loss_usdt'] for b in combined),
        'month_r': sum(b['month_r'] for b in combined),
        'open_count': sum(b['open_count'] for b in combined), 'open_by_direction': open_by_dir,
        'open_keys': open_keys, 'liq_cooloff_until': cooloff_until,
        'tiers': tiers,
    }


def _record_attempt(conn, venue, symbol, direction, signal_t, action,
                    reason, detail, now, tier=TIER_STRONG):
    conn.execute(
        'INSERT INTO paper_attempts (venue,symbol,direction,signal_t,'
        'action,reason,detail,created_utc,tier) VALUES (?,?,?,?,?,?,?,?,?)',
        (venue, symbol, direction, signal_t, action, reason, detail,
         _now_iso(now), tier))


def _set_risk_state(conn, key, value, now):
    conn.execute(
        'INSERT INTO paper_risk_state (key,value,updated_utc) VALUES (?,?,?) '
        'ON CONFLICT(key) DO UPDATE SET value=excluded.value,'
        'updated_utc=excluded.updated_utc',
        (key, value, _now_iso(now)))


def _check_veto(conn, venue, symbol, direction, now, tier=TIER_STRONG):
    """找未消費且未過期的否決（同標的同方向，或全域 '*'）。命中即消費。

    tier 匹配：否決的 tier 為 '*'／'all' 時兩層都命中；為特定層時
    只命中該層。舊否決（tier 預設 'strong'）只擋強訊號層，與
    候選層上線前行為一致。
    """
    cutoff = now - timedelta(minutes=PAPER_VETO_WINDOW_MIN)
    rows = conn.execute(
        'SELECT id, venue, symbol, direction, created_utc, tier '
        'FROM paper_veto WHERE consumed_utc IS NULL ORDER BY id').fetchall()
    for vid, v_venue, v_symbol, v_direction, created, v_tier in rows:
        try:
            created_dt = datetime.fromisoformat(created)
        except (TypeError, ValueError):
            continue
        if created_dt.tzinfo is None:
            created_dt = created_dt.replace(tzinfo=timezone.utc)
        if created_dt < cutoff:
            continue
        venue_ok = v_venue in (None, '', '*', venue)
        symbol_ok = v_symbol in ('*', symbol)
        dir_ok = v_direction in (None, '', '*', direction)
        tier_ok = v_tier in (None, '', '*', 'all', tier)
        if venue_ok and symbol_ok and dir_ok and tier_ok:
            conn.execute('UPDATE paper_veto SET consumed_utc=? WHERE id=?',
                         (_now_iso(now), vid))
            return vid
    return None


def register_veto(conn, venue, symbol, direction, now=None, note='',
                  tier=TIER_STRONG):
    """登記一筆否決（paper_cli 與測試共用）。symbol='*' 表示全部標的；
    tier='*' 表示兩層都否決，預設只否決強訊號層（舊行為）。"""
    now = now or datetime.now(timezone.utc)
    cur = conn.execute(
        'INSERT INTO paper_veto (venue,symbol,direction,created_utc,'
        'consumed_utc,note,tier) VALUES (?,?,?,?,NULL,?,?)',
        (venue, symbol, direction, _now_iso(now), note, tier))
    conn.commit()
    return cur.lastrowid


# --- 開倉計畫 ---------------------------------------------------------------
def _signal_bull_regime(r):
    """訊號是否處於牛市（多頭）狀態：讀 v2 明細，候選層讀 candidate_info。"""
    for key in ('v2', 'candidate_info'):
        info = r.get(key) or {}
        if info.get('bull_regime'):
            return True
    return False


def effective_risk_pct(tier, bull_regime, guarantee=False):
    """該層實際每筆風險%：強訊號層 PAPER_RISK_PCT；候選層
    PAPER_CANDIDATE_RISK_PCT，牛市狀態再乘
    PAPER_CANDIDATE_BULL_RISK_MULT（預設減半）；保底標的再乘
    CANDIDATE_GUARANTEE_RISK_MULT（預設減半：一般 0.125%、
    牛市 0.0625%）。guarantee 只對候選層有意義。"""
    if tier == TIER_ACTIONABLE:
        return PAPER_ACTIONABLE_RISK_PCT
    if tier == TIER_CANDIDATE:
        pct = PAPER_CANDIDATE_RISK_PCT
        if bull_regime:
            pct *= PAPER_CANDIDATE_BULL_RISK_MULT
        if guarantee:
            pct *= CANDIDATE_GUARANTEE_RISK_MULT
        return pct
    return PAPER_RISK_PCT


def plan_paper_trade(conn, venue, symbol, r, now=None, tier=TIER_STRONG,
                     reserved_opens=None, guarantee=False):
    """為一筆訊號算紙上計畫；回傳 plan dict。

    tier='strong'（預設）為通過 v2 的強訊號；tier='candidate' 為
    每日候選層的挑選標的。兩層共用倉位／強平／成本數學，差異在
    每筆風險%（候選層較低、牛市減半）與風控判定（見下）。

    風控（寫死）：
    - 紙上強平冷靜期：任一層強平後 7 天兩層都停。
    - 月上限 500 USDT 雙口徑：兩層合計計算（候選層損益計入
      同一上限），任一口徑觸發兩層都停並記錄觸發口徑。
    - 單日停手：該層今日已實現 R <= PAPER_DAILY_STOP_R（-2R）
      只停該層；兩層合計 <= PAPER_COMBINED_DAILY_STOP_R（-3R）
      兩層都停。
    - 同方向持倉上限：兩層合計最多 PAPER_MAX_SAME_DIR 筆。
    - 禁止加倉：同標的同方向任一層已有持倉即跳過。
    - 手動否決：依 tier 匹配（見 _check_veto）。

    reserved_opens：同批規劃中已確定要開、但尚未寫入 DB 的
    (venue, symbol, direction) 清單（每日候選一次規劃多筆時用），
    計入同方向上限與禁止加倉判定，避免同批互相擠爆上限。

    plan['executable'] 為 True 時可開倉；False 時 plan['reason'] 為
    阻擋原因碼。阻擋／否決寫入 paper_attempts（OPENED 在實際
    開倉時另記）。本函式不開倉、不送 Telegram。
    """
    now = now or datetime.now(timezone.utc)
    direction = r.get('direction')
    signal_t = r.get('t')
    state = risk_state(conn, now)
    tier_state = state['tiers'].get(tier, state['tiers'][TIER_STRONG])
    bull = _signal_bull_regime(r)
    guarantee = bool(guarantee) and tier == TIER_CANDIDATE
    plan = {'executable': False, 'reason': None, 'state': state,
            'position': None, 'costs': None, 'veto_id': None,
            'tier': tier, 'bull_regime': bull, 'guarantee': guarantee,
            'risk_pct_effective': effective_risk_pct(tier, bull, guarantee)}

    def blocked(reason, detail=''):
        plan['reason'] = reason
        _record_attempt(conn, venue, symbol, direction, signal_t,
                        'BLOCKED' if reason != REASON_VETO else 'VETOED',
                        reason, detail, now, tier=tier)
        conn.commit()
        return plan

    # 風控檢查順序：冷靜期 → 月上限（合計雙口徑）→ 合計單日停手
    # → 該層單日停手 → 持倉上限（合計）→ 同標的禁止加倉
    # → 手動否決 → 倉位幾何。
    if state['liq_cooloff_until'] is not None and now < state['liq_cooloff_until']:
        return blocked(REASON_LIQ_COOLOFF,
                       f"until {state['liq_cooloff_until'].isoformat()}")
    if tier == TIER_ACTIONABLE:
        # 獨立月上限（自身雙口徑），不與兩層合計互擋。
        if tier_state['month_net_usdt'] <= -PAPER_MONTHLY_CAP_USDT:
            return blocked(REASON_MONTHLY_CAP_NET,
                           f"actionable net {tier_state['month_net_usdt']:.2f}")
        if tier_state['month_gross_loss_usdt'] >= PAPER_MONTHLY_CAP_USDT:
            return blocked(REASON_MONTHLY_CAP_GROSS,
                           f"actionable gross {tier_state['month_gross_loss_usdt']:.2f}")
    elif state['month_net_usdt'] <= -PAPER_MONTHLY_CAP_USDT:
        _set_risk_state(conn, f"monthly_cap_trigger_{_tw_month(now)}",
                        REASON_MONTHLY_CAP_NET, now)
        return blocked(REASON_MONTHLY_CAP_NET,
                       f"net {state['month_net_usdt']:.2f}")
    if state['month_gross_loss_usdt'] >= PAPER_MONTHLY_CAP_USDT:
        _set_risk_state(conn, f"monthly_cap_trigger_{_tw_month(now)}",
                        REASON_MONTHLY_CAP_GROSS, now)
        return blocked(REASON_MONTHLY_CAP_GROSS,
                       f"gross {state['month_gross_loss_usdt']:.2f}")
    if tier != TIER_ACTIONABLE and \
            state['today_r'] <= PAPER_COMBINED_DAILY_STOP_R:
        return blocked(REASON_DAILY_STOP_COMBINED,
                       f"combined today_r {state['today_r']:.3f}")
    if tier_state['today_r'] <= PAPER_DAILY_STOP_R:
        return blocked(REASON_DAILY_STOP,
                       f"{tier} today_r {tier_state['today_r']:.3f}")
    reserved = list(reserved_opens or [])
    reserved_dir = sum(1 for _v, _s, d in reserved if d == direction)
    if (state['open_by_direction'].get(direction, 0) + reserved_dir
            >= PAPER_MAX_SAME_DIR):
        return blocked(REASON_MAX_SAME_DIR,
                       f"open {state['open_by_direction'].get(direction, 0)}"
                       f"+reserved {reserved_dir}")
    if (venue, symbol, direction) in state['open_keys'] or \
            (venue, symbol, direction) in reserved:
        return blocked(REASON_ALREADY_OPEN)
    veto_id = _check_veto(conn, venue, symbol, direction, now, tier=tier)
    if veto_id is not None:
        plan['veto_id'] = veto_id
        return blocked(REASON_VETO, f'veto_id {veto_id}')

    position, reason = plan_position(
        r.get('price'), r.get('stop'), direction,
        risk_pct=plan['risk_pct_effective'])
    if position is None:
        return blocked(reason)
    costs = estimate_costs_r(position['stop_dist_pct'],
                             funding_rate=r.get('funding'),
                             direction=direction)
    plan['position'] = position
    plan['costs'] = costs
    plan['executable'] = True
    return plan


def open_paper_trade(conn, venue, symbol, r, plan, now=None,
                     tier=TIER_STRONG):
    """實際寫入紙上持倉（Telegram 成功送出後由 worker 呼叫）。

    tier 預設取 plan['tier']（plan_paper_trade 已標記），未標記時
    用參數值。expected_r／regime_label 優先讀 v2 明細，候選層
    讀 candidate_info。
    """
    now = now or datetime.now(timezone.utc)
    tier = plan.get('tier', tier)
    pos = plan['position']
    costs = plan['costs'] or {}
    entry = pos['entry']
    stop = pos['stop']
    target = _finite(r.get('target'))
    atr = _finite(r.get('atr'))
    risk = abs(entry - stop)
    stop_atr_mult = risk / atr if atr else None
    target_r = abs(target - entry) / risk if target is not None and risk else None
    info = r.get('v2') or r.get('candidate_info') or {}
    cur = conn.execute(
        'INSERT INTO paper_trades (venue,symbol,direction,signal_t,candle,'
        'entry,stop,target,liq_price,atr,stop_atr_mult,target_r,room_r,'
        'regime_label,expected_r,funding_rate,notional_usdt,margin_usdt,'
        'leverage,risk_usdt,risk_pct,est_cost_r,status,opened_utc,note,'
        'tier,guarantee) '
        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (venue, symbol, r.get('direction'), r.get('t'), r.get('candle'),
         entry, stop, target, pos['liq_price'], atr, stop_atr_mult,
         target_r, _finite(r.get('room_r')), info.get('regime_label'),
         _finite(info.get('expected_r')), _finite(r.get('funding')),
         pos['notional_usdt'], pos['margin_usdt'], pos['leverage'],
         pos['risk_usdt'], pos['stop_dist_pct'], costs.get('total_r'),
         'OPEN', _now_iso(now),
         'shrunk' if pos.get('shrunk') else '', tier,
         1 if plan.get('guarantee') else 0))
    _record_attempt(conn, venue, symbol, r.get('direction'), r.get('t'),
                    'OPENED', None, f"trade_id {cur.lastrowid}", now,
                    tier=tier)
    conn.commit()
    return cur.lastrowid


# --- 結算 -------------------------------------------------------------------
def settle_position(trade, bars):
    """以 15m K 線結算一筆紙上持倉；未到期回傳 None。

    trade: dict（entry/stop/target/liq_price/direction/signal_t/
    funding_rate/notional_usdt/risk_pct）。bars: dict 列表
    {open_ms, close_ms, open, high, low, close}，須涵蓋訊號後區間。
    慣例：跳空穿強平 → LIQ（強平價）；跳空穿止損 → SL（開盤價）；
    同根觸及止損與目標 → SL 優先；24h 到期 → 24H（收盤價）。
    """
    entry = trade['entry']
    stop = trade['stop']
    target = trade['target']
    liq = trade.get('liq_price')
    sign = 1 if trade['direction'] == '偏多' else -1
    t0 = int(trade['signal_t'])
    future = [b for b in bars
              if int(b['close_ms']) > t0 and int(b['close_ms']) <= t0 + PAPER_EXPIRY_MS]
    future.sort(key=lambda b: int(b['close_ms']))
    if not future:
        return None
    outcome = None
    exit_price = None
    exit_ms = None
    for bar in future:
        o, h, l, c = (float(bar['open']), float(bar['high']),
                      float(bar['low']), float(bar['close']))
        close_ms = int(bar['close_ms'])
        # 跳空：開盤已穿過強平價（強平在止損之外，穿強平必先穿止損，
        # 但實際成交以強平價計，虧損大於止損）。
        if liq is not None and sign * (o - liq) <= 0:
            outcome, exit_price, exit_ms = 'LIQ', liq, close_ms
            break
        if sign * (o - stop) <= 0:
            outcome, exit_price, exit_ms = 'SL', o, close_ms
            break
        hit_sl = l <= stop if sign == 1 else h >= stop
        hit_tp = h >= target if sign == 1 else l <= target
        hit_liq = liq is not None and (l <= liq if sign == 1 else h >= liq)
        if hit_sl:
            outcome, exit_price, exit_ms = 'SL', stop, close_ms
            break
        if hit_liq:
            # 理論上強平距離 >= 3×止損距離，同根先碰止損；保留此分支
            # 處理資料異常（例如強平價被外部改動）。
            outcome, exit_price, exit_ms = 'LIQ', liq, close_ms
            break
        if hit_tp:
            outcome, exit_price, exit_ms = 'TP', target, close_ms
            break
        if close_ms - t0 >= PAPER_EXPIRY_MS - 60000:
            outcome, exit_price, exit_ms = '24H', c, close_ms
            break
    if outcome is None:
        return None
    risk_pct = trade['risk_pct']
    notional = trade['notional_usdt']
    gross_pct = 100.0 * sign * (exit_price / entry - 1.0)
    fees_pct = 2 * PAPER_FEE_BPS_ONEWAY / 100.0
    slippage_pct = 2 * PAPER_SLIPPAGE_BPS / 100.0
    periods = max(0, int((exit_ms - t0) // FUNDING_PERIOD_MS))
    rate = _finite(trade.get('funding_rate'))
    funding_pct = sign * rate * periods * 100.0 if rate is not None else 0.0
    net_pct = gross_pct - fees_pct - slippage_pct - funding_pct
    return {
        'outcome': outcome, 'exit_price': exit_price, 'exit_ms': exit_ms,
        'gross_r': gross_pct / risk_pct, 'net_r': net_pct / risk_pct,
        'pnl_usdt': net_pct / 100.0 * notional,
        'fees_usdt': fees_pct / 100.0 * notional,
        'slippage_usdt': slippage_pct / 100.0 * notional,
        'funding_usdt': funding_pct / 100.0 * notional,
        'funding_periods': periods,
    }


def _apply_settlement(conn, trade_id, result, now, notified=False):
    """把 OPEN 交易寫入結算結果；回傳是否真的完成狀態轉換。

    UPDATE 帶 status='OPEN' 守門：同一筆交易被重複結算（重跑
    settle、另一條路徑先結算）時第二次 rowcount=0，不覆寫
    已結算結果、呼叫端也不得再發通知。notified=True 用於手動
    結算（paper_cli close 已在主控台回報操作者，維持不發
    Telegram 結算通知的既有行為，直接標記通知已領取）。
    """
    cur = conn.execute(
        "UPDATE paper_trades SET status='CLOSED', outcome=?, exit_price=?,"
        'exit_ms=?, gross_r=?, net_r=?, pnl_usdt=?, fees_usdt=?,'
        'slippage_usdt=?, funding_usdt=?, closed_utc=?, settle_notified=? '
        "WHERE id=? AND status='OPEN'",
        (result['outcome'], result['exit_price'], result['exit_ms'],
         result['gross_r'], result['net_r'], result['pnl_usdt'],
         result['fees_usdt'], result['slippage_usdt'],
         result['funding_usdt'], _now_iso(now),
         1 if notified else 0, trade_id))
    conn.commit()
    return cur.rowcount == 1


def _claim_settle_notification(conn, trade_id):
    """原子領取一筆結算的通知權；領到回 True，否則 False。

    以單一 UPDATE ... WHERE settle_notified=0 完成領取並立即
    commit：同一筆結算無論被 settle 重跑、補發掃描或未來
    新增的呼叫路徑碰到幾次，只有第一次領取成功者能發送，
    其餘一律跳過——通知發射點因此在資料層唯一。
    """
    cur = conn.execute(
        'UPDATE paper_trades SET settle_notified=1 '
        "WHERE id=? AND status='CLOSED' AND settle_notified=0",
        (trade_id,))
    conn.commit()
    return cur.rowcount == 1


def _release_settle_notification(conn, trade_id):
    """釋放通知領取（送出已確認失敗時），讓補發掃描稍後重試。"""
    conn.execute(
        'UPDATE paper_trades SET settle_notified=0 WHERE id=?',
        (trade_id,))
    conn.commit()


def _notify_settlement(conn, symbol, trade, result, now, notify):
    """領取後送出一筆結算通知；回傳是否已領取（不論送達與否）。

    送出結果分三類：
    - 成功：領取保留，不再補發。
    - 模糊失敗（例外帶 uncertain=True，如 read timeout 後
      Telegram 可能已處理）：領取保留、不補發——補發正是
      2026-12-20 重複通知的成因；結算結果另可由每小時
      紙上摘要與週檢討查得。
    - 確認失敗（重試耗盡仍未送達）：釋放領取，下一輪掃描
      的補發掃描會再試（48 小時窗內）。
    訊息組裝失敗（組裝在領取之前）不領取，補發掃描會重試
    組裝並在 log 留下 warning，不會靜默吞掉。
    """
    message = paper_close_message(conn, symbol, trade, result, now)
    if not _claim_settle_notification(conn, trade['id']):
        return False
    try:
        notify(message)
    except Exception as exc:
        if getattr(exc, 'uncertain', False):
            LOG.warning(
                'paper settle notify uncertain trade=%s symbol=%s; '
                'kept claim to avoid duplicate', trade['id'], symbol)
        else:
            LOG.warning(
                'paper settle notify failed trade=%s symbol=%s: %s; '
                'will retry via sweep', trade['id'], symbol, exc)
            _release_settle_notification(conn, trade['id'])
    return True


# 補發掃描只重試此時間窗內的未通知結算：結算通知是即時資訊，
# 太舊的補發只會造成困惑；窗外的未通知結算仍可在每小時摘要
# 與週檢討查得，不再補發。
SETTLE_NOTIFY_SWEEP_HOURS = 48


def settle_paper(conn, venue, symbol, bars, now=None, notify=None):
    """結算該標的的紙上持倉；有結算時以 notify(message) 送紙上結算訊息。

    回傳新結算筆數。notify 失敗不影響結算寫入（呼叫端再包一層）。

    通知恰好一次（2026-12-20 重複通知修復）：結算寫入帶
    status='OPEN' 守門且只在真的完成轉換時才通知；通知前以
    settle_notified 原子領取，同一筆結算重跑 settle 或被補發
    掃描碰到都不會再發。送出確認失敗時釋放領取，本函式末尾
    的補發掃描會在後續掃描重試（48 小時窗內）；送出結果
    不確定（可能已送達）時保留領取、不補發，避免重複。
    """
    now = now or datetime.now(timezone.utc)
    rows = conn.execute(
        'SELECT id, direction, signal_t, entry, stop, target, liq_price,'
        'funding_rate, notional_usdt, risk_pct, tier, guarantee '
        'FROM paper_trades '
        "WHERE venue=? AND symbol=? AND status='OPEN'",
        (venue, symbol)).fetchall()
    settled = 0
    settled_ids = set()
    for row in rows:
        trade = {'id': row[0], 'direction': row[1], 'signal_t': row[2],
                 'entry': row[3], 'stop': row[4], 'target': row[5],
                 'liq_price': row[6], 'funding_rate': row[7],
                 'notional_usdt': row[8], 'risk_pct': row[9],
                 'tier': row[10] or TIER_STRONG,
                 'guarantee': bool(row[11])}
        result = settle_position(trade, bars)
        if result is None:
            continue
        if not _apply_settlement(conn, trade['id'], result, now):
            # 已被其他路徑結算：不重複計數、不重複通知。
            continue
        settled += 1
        settled_ids.add(trade['id'])
        if notify is not None:
            try:
                _notify_settlement(conn, symbol, trade, result, now, notify)
            except Exception:
                LOG.warning('paper settle notify build failed trade=%s '
                            'symbol=%s', trade['id'], symbol)
    if notify is not None:
        _sweep_unnotified_settlements(conn, venue, symbol, now, notify,
                                      exclude_ids=settled_ids)
    return settled


def _sweep_unnotified_settlements(conn, venue, symbol, now, notify,
                                  exclude_ids=()):
    """補發掃描：重試已結算但通知確認失敗（settle_notified=0）的結算。

    只處理 SETTLE_NOTIFY_SWEEP_HOURS 窗內的結算；本輪剛結算的
    交易排除在外（其通知剛嘗試過，下一輪掃描再補）。訊息以
    DB 已存的結算欄位重建，累計行以補發當下狀態計算。
    """
    cutoff = _now_iso(now - timedelta(hours=SETTLE_NOTIFY_SWEEP_HOURS))
    rows = conn.execute(
        'SELECT id, direction, tier, guarantee, outcome, gross_r, net_r,'
        'pnl_usdt FROM paper_trades '
        "WHERE venue=? AND symbol=? AND status='CLOSED' "
        'AND settle_notified=0 AND closed_utc>=?',
        (venue, symbol, cutoff)).fetchall()
    for row in rows:
        trade_id = row[0]
        if trade_id in exclude_ids:
            continue
        trade = {'id': trade_id, 'direction': row[1],
                 'tier': row[2] or TIER_STRONG,
                 'guarantee': bool(row[3])}
        result = {'outcome': row[4], 'gross_r': row[5], 'net_r': row[6],
                  'pnl_usdt': row[7]}
        try:
            _notify_settlement(conn, symbol, trade, result, now, notify)
        except Exception:
            LOG.warning('paper settle notify sweep failed trade=%s '
                        'symbol=%s', trade_id, symbol)


def close_paper_trade_manual(conn, trade_id, exit_price, now=None):
    """手動結算（paper_cli close）：以指定價格結算，計入成本。"""
    now = now or datetime.now(timezone.utc)
    row = conn.execute(
        'SELECT direction, signal_t, entry, stop, target, liq_price,'
        'funding_rate, notional_usdt, risk_pct, symbol FROM paper_trades '
        "WHERE id=? AND status='OPEN'", (trade_id,)).fetchone()
    if row is None:
        return None
    trade = {'direction': row[0], 'signal_t': row[1], 'entry': row[2],
             'stop': row[3], 'target': row[4], 'liq_price': row[5],
             'funding_rate': row[6], 'notional_usdt': row[7],
             'risk_pct': row[8]}
    sign = 1 if trade['direction'] == '偏多' else -1
    entry = trade['entry']
    exit_ms = int(now.timestamp() * 1000)
    gross_pct = 100.0 * sign * (exit_price / entry - 1.0)
    fees_pct = 2 * PAPER_FEE_BPS_ONEWAY / 100.0
    slippage_pct = 2 * PAPER_SLIPPAGE_BPS / 100.0
    periods = max(0, int((exit_ms - int(trade['signal_t'])) // FUNDING_PERIOD_MS))
    rate = _finite(trade.get('funding_rate'))
    funding_pct = sign * rate * periods * 100.0 if rate is not None else 0.0
    net_pct = gross_pct - fees_pct - slippage_pct - funding_pct
    result = {
        'outcome': 'MANUAL', 'exit_price': exit_price, 'exit_ms': exit_ms,
        'gross_r': gross_pct / trade['risk_pct'],
        'net_r': net_pct / trade['risk_pct'],
        'pnl_usdt': net_pct / 100.0 * trade['notional_usdt'],
        'fees_usdt': fees_pct / 100.0 * trade['notional_usdt'],
        'slippage_usdt': slippage_pct / 100.0 * trade['notional_usdt'],
        'funding_usdt': funding_pct / 100.0 * trade['notional_usdt'],
        'funding_periods': periods,
    }
    # 手動結算由 paper_cli 在主控台回報操作者，維持不發 Telegram
    # 結算通知的既有行為：直接標記通知已領取，補發掃描不會補發。
    if not _apply_settlement(conn, trade_id, result, now, notified=True):
        return None
    return result


def open_paper_symbols(conn):
    """有紙上持倉的標的（worker 需一併抓 K 線結算，即使不在熱門名單）。"""
    try:
        return [r[0] for r in conn.execute(
            "SELECT DISTINCT symbol FROM paper_trades WHERE status='OPEN'")]
    except sqlite3.Error:
        return []


# --- Telegram 文案 -----------------------------------------------------------
def _fmt_usdt(v):
    return f'{v:,.0f}'


def _fmt_pct(v):
    """百分比顯示：最多 3 位小數去尾零（0.5／0.25／0.125）。"""
    return f'{v:.3f}'.rstrip('0').rstrip('.')


def paper_plan_block(plan):
    """紙上計畫區塊（明確標示模擬與層級，避免與真單／另一層混淆）。

    強訊號層文案與候選層上線前逐字一致；候選層標示「候選層」，
    牛市狀態時註明紙上風險已減半。風控行顯示兩層合計（月上限
    與持倉上限以合計判定）。
    """
    state = plan['state']
    tier = plan.get('tier', TIER_STRONG)
    tier_label = '候選層，' if tier == TIER_CANDIDATE else ''
    risk_line = (
        f"風控：今日 {state['today_r']:+.2f}R｜本月淨 "
        f"{state['month_net_usdt']:+,.0f} USDT／毛虧 "
        f"{state['month_gross_loss_usdt']:,.0f} USDT｜持倉 "
        f"{state['open_count']} 筆")
    if not plan['executable']:
        reason_zh = REASON_ZH.get(plan['reason'], plan['reason'])
        return (f"🧪 紙上執行（{tier_label}模擬，非真實下單）："
                f"本筆未開倉（{reason_zh}）\n"
                f"{risk_line}")
    pos = plan['position']
    costs = plan['costs'] or {}
    funding_note = '' if costs.get('funding_known') else '（資金費率缺資料，未估）'
    lines = [
        f'🧪 紙上執行（{tier_label}模擬，非真實下單）',
        f"倉位 {_fmt_usdt(pos['notional_usdt'])} USDT｜風險 "
        f"{pos['risk_usdt']:.1f} USDT（{_fmt_pct(pos['risk_pct_of_account'])}%）"
        f"｜強平距離 {pos['liq_mult']:.1f}×止損",
        f"預估成本 {costs.get('total_r', 0):.2f}R（手續費 "
        f"{costs.get('fees_r', 0):.2f}R＋滑價 {costs.get('slippage_r', 0):.2f}R"
        f"＋資金費 {costs.get('funding_r', 0):.2f}R）{funding_note}",
        risk_line,
    ]
    if tier == TIER_CANDIDATE and plan.get('bull_regime'):
        lines.append('（牛市狀態：候選層紙上風險已減半）')
    if plan.get('guarantee'):
        lines.append('（保底標的：預期R 未達門檻，紙上風險已減半）')
    if pos.get('shrunk'):
        lines.append('（保證金上限觸發，已自動縮倉）')
    return '\n'.join(lines)


def paper_close_message(conn, symbol, trade, result, now=None):
    now = now or datetime.now(timezone.utc)
    state = risk_state(conn, now)
    outcome_zh = {'TP': '達標', 'SL': '止損', '24H': '24H到期',
                  'LIQ': '紙上強平', 'MANUAL': '手動結算'}.get(
                      result['outcome'], result['outcome'])
    tier = trade.get('tier') or TIER_STRONG
    tier_label = '候選層，' if tier == TIER_CANDIDATE else ''
    if trade.get('guarantee'):
        tier_label = '候選層保底標的，'
    tier_state = state['tiers'][tier]
    tier_line = ''
    if tier == TIER_CANDIDATE:
        tier_line = (
            f"\n候選層累計：今日 {tier_state['today_r']:+.2f}R｜本月淨 "
            f"{tier_state['month_net_usdt']:+,.0f} USDT｜持倉 "
            f"{tier_state['open_count']} 筆")
    return (
        f"🧪 紙上結算（{tier_label}模擬）｜{symbol} {trade['direction']}｜{outcome_zh}\n"
        f"淨 {result['net_r']:+.2f}R（毛 {result['gross_r']:+.2f}R）｜"
        f"損益 {result['pnl_usdt']:+,.1f} USDT\n"
        f"累計：今日 {state['today_r']:+.2f}R｜本月淨 "
        f"{state['month_net_usdt']:+,.0f} USDT／毛虧 "
        f"{state['month_gross_loss_usdt']:,.0f} USDT｜持倉 "
        f"{state['open_count']} 筆{tier_line}\n"
        '模擬結算，非實際成交。')


def paper_status_line(conn, now=None, include_candidate=False):
    """每小時狀態的紙上摘要（失敗回傳空字串，絕不拖垮狀態訊息）。

    第一行兩層合計（與候選層上線前一致）；include_candidate 為
    True（每日候選層啟用）時再加一行候選層持倉／今日 R／本月淨。
    """
    try:
        now = now or datetime.now(timezone.utc)
        state = risk_state(conn, now)
        line = (f"紙上（模擬）：持倉 {state['open_count']}｜今日 "
                f"{state['today_r']:+.2f}R｜本月淨 "
                f"{state['month_net_usdt']:+,.0f} USDT／毛虧 "
                f"{state['month_gross_loss_usdt']:,.0f} USDT")
        if include_candidate:
            cand = state['tiers'][TIER_CANDIDATE]
            line += (f"\n紙上候選層：持倉 {cand['open_count']}｜今日 "
                     f"{cand['today_r']:+.2f}R｜本月淨 "
                     f"{cand['month_net_usdt']:+,.0f} USDT")
        return line
    except Exception:
        return ''


# --- 週檢討 -------------------------------------------------------------------
def _review_section(label, week, opened, veto_count, block_counts):
    """單一範圍（合計或單層）的週檢討段落行。week 為
    (net_r, gross_r, pnl, expected_r, outcome) 清單。"""
    lines = [label]
    if week:
        wins = [w for w in week if w[0] > 0]
        losses = [w for w in week if w[0] <= 0]
        win_rate = len(wins) / len(week)
        avg_win = sum(w[0] for w in wins) / len(wins) if wins else 0.0
        avg_loss = sum(w[0] for w in losses) / len(losses) if losses else 0.0
        max_loss = min(w[0] for w in week)
        total_r = sum(w[0] for w in week)
        gross_win = sum(w[2] for w in week if w[2] > 0)
        gross_loss = -sum(w[2] for w in week if w[2] < 0)
        pf = gross_win / gross_loss if gross_loss > 0 else None
        exp_pairs = [(w[0], w[3]) for w in week if w[3] is not None]
        gap = (sum(a - e for a, e in exp_pairs) / len(exp_pairs)
               if exp_pairs else None)
        lines.append(
            f'結算 {len(week)} 筆｜勝率 {win_rate:.0%}｜平均盈 {avg_win:+.2f}R'
            f'／平均虧 {avg_loss:+.2f}R｜最大單筆虧損 {max_loss:+.2f}R')
        lines.append(
            f'週總淨 {total_r:+.2f}R｜PF {pf:.2f}' if pf is not None
            else f'週總淨 {total_r:+.2f}R｜PF 無虧損')
        if gap is not None:
            lines.append(
                f'實際 R 與影子預期 R 平均落差 {gap:+.3f}R（n={len(exp_pairs)}）')
        outcomes = {}
        for w in week:
            outcomes[w[4]] = outcomes.get(w[4], 0) + 1
        lines.append('結算型態：' + '｜'.join(
            f'{k} {v}' for k, v in sorted(outcomes.items())))
    else:
        lines.append('本週尚無紙上結算。')
    lines.append(f'本週開倉 {opened} 筆｜手動否決 {veto_count} 筆')
    if block_counts:
        lines.append('風控阻擋：' + '｜'.join(
            f'{REASON_ZH.get(k, k)} {v}' for k, v in
            sorted(block_counts.items(), key=lambda x: -x[1])))
    return lines


def build_weekly_review(conn, now=None, days=7):
    """紙上週檢討：兩層合計＋強訊號層／候選層分開呈現。

    每段含勝率、平均盈虧 R、最大單筆虧損、PF、實際 R 與影子
    預期 R 落差、開倉／否決／阻擋計數；月累計給合計（月上限
    判定口徑）與分層數字。tier 為 NULL 的舊列視為強訊號層。
    """
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    rows = conn.execute(
        'SELECT net_r, gross_r, pnl_usdt, expected_r, outcome, closed_utc,'
        ' tier FROM paper_trades WHERE status=\'CLOSED\'').fetchall()
    weeks = {TIER_STRONG: [], TIER_CANDIDATE: [], TIER_ACTIONABLE: []}
    for net_r, gross_r, pnl, expected_r, outcome, closed_utc, tier in rows:
        try:
            closed = datetime.fromisoformat(closed_utc)
        except (TypeError, ValueError):
            continue
        if closed.tzinfo is None:
            closed = closed.replace(tzinfo=timezone.utc)
        if closed >= since:
            bucket = weeks.get(tier or TIER_STRONG, weeks[TIER_STRONG])
            bucket.append((net_r or 0.0, gross_r or 0.0, pnl or 0.0,
                           expected_r, outcome))
    attempts = conn.execute(
        'SELECT action, reason, created_utc, tier FROM paper_attempts'
    ).fetchall()

    def _attempt_counts(tier_filter):
        veto_count = 0
        block_counts = {}
        opened = 0
        for action, reason, created, tier in attempts:
            if tier_filter is None and \
                    (tier or TIER_STRONG) == TIER_ACTIONABLE:
                continue  # 合計段不含影子計畫層
            if tier_filter is not None and \
                    (tier or TIER_STRONG) != tier_filter:
                continue
            try:
                created_dt = datetime.fromisoformat(created)
            except (TypeError, ValueError):
                continue
            if created_dt.tzinfo is None:
                created_dt = created_dt.replace(tzinfo=timezone.utc)
            if created_dt < since:
                continue
            if action == 'OPENED':
                opened += 1
            elif action == 'VETOED':
                veto_count += 1
            elif action == 'BLOCKED':
                block_counts[reason] = block_counts.get(reason, 0) + 1
        return opened, veto_count, block_counts

    state = risk_state(conn, now)
    tw_now = now.astimezone(TZ_TW)
    lines = [f'🧪 紙上執行週檢討（模擬）｜{tw_now:%Y/%m/%d}（近 {days} 天）']
    combined_week = weeks[TIER_STRONG] + weeks[TIER_CANDIDATE]
    lines.extend(_review_section(
        '【兩層合計】', combined_week, *_attempt_counts(None)))
    for tier in (TIER_STRONG, TIER_CANDIDATE):
        lines.extend(_review_section(
            f'【{TIER_ZH[tier]}】', weeks[tier], *_attempt_counts(tier)))
        tier_state = state['tiers'][tier]
        lines.append(
            f"{TIER_ZH[tier]}本月：淨 {tier_state['month_net_usdt']:+,.0f} "
            f"USDT／毛虧 {tier_state['month_gross_loss_usdt']:,.0f} USDT"
            f"｜持倉 {tier_state['open_count']} 筆")
    # 可操作計畫層（影子）分開呈現：只有曾有結算/開倉/阻擋
    # 紀錄時才顯示，無紀錄時週檢討與上線前逐字一致。
    _act_opened, _act_veto, _act_blocks = _attempt_counts(TIER_ACTIONABLE)
    if weeks[TIER_ACTIONABLE] or _act_opened or _act_blocks:
        lines.extend(_review_section(
            f'【{TIER_ZH[TIER_ACTIONABLE]}】', weeks[TIER_ACTIONABLE],
            _act_opened, _act_veto, _act_blocks))
        _act_state = state['tiers'][TIER_ACTIONABLE]
        lines.append(
            f"{TIER_ZH[TIER_ACTIONABLE]}本月：淨 "
            f"{_act_state['month_net_usdt']:+,.0f} USDT／毛虧 "
            f"{_act_state['month_gross_loss_usdt']:,.0f} USDT"
            f"｜持倉 {_act_state['open_count']} 筆")
        lines.append(
            '預先登記評估：累積 40 筆結算，平均淨 R>0 且勝率>=40% '
            '討論升級；平均淨 R<-0.30 討論停用；未滿不下結論。')
    # 保底標的分開統計（供 100 筆結算再驗證與自動停用判定對照）：
    # 只有曾開過保底紙上倉時才顯示，保底未啟用過的檢討與上線前一致。
    try:
        g_rows = conn.execute(
            'SELECT net_r, closed_utc, status FROM paper_trades '
            'WHERE guarantee=1').fetchall()
    except Exception:
        g_rows = []
    if g_rows:
        g_settled = []
        g_week = []
        g_open = 0
        for net_r, closed_utc, status in g_rows:
            if status == 'OPEN':
                g_open += 1
                continue
            if status != 'CLOSED':
                continue
            g_settled.append(net_r or 0.0)
            try:
                closed = datetime.fromisoformat(closed_utc)
            except (TypeError, ValueError):
                continue
            if closed.tzinfo is None:
                closed = closed.replace(tzinfo=timezone.utc)
            if closed >= since:
                g_week.append(net_r or 0.0)
        g_mean = (sum(g_settled) / len(g_settled)) if g_settled else None
        g_week_mean = (sum(g_week) / len(g_week)) if g_week else None
        lines.append(
            '【保底標的（候選層子集）】'
            f"本週結算 {len(g_week)} 筆"
            + (f'，平均 {g_week_mean:+.2f}R' if g_week_mean is not None
               else '')
            + f'｜累計結算 {len(g_settled)} 筆'
            + (f'，平均 {g_mean:+.2f}R' if g_mean is not None else '')
            + f'｜持倉 {g_open} 筆')
        lines.append(
            '保底自動停用門檻：累計結算 >= 10 筆且平均淨 R < -0.30 '
            '即自動停用保底（門檻 env 可調）。')
    lines.append(
        f"本月累計：淨 {state['month_net_usdt']:+,.0f} USDT／毛虧 "
        f"{state['month_gross_loss_usdt']:,.0f} USDT｜持倉 "
        f"{state['open_count']} 筆")
    lines.append('紙上模擬，非實盤績效；月上限口徑定案前雙口徑並行追蹤。')
    lines.append('候選層歷史期望值低於強訊號層，兩層分開判定、勿混合解讀。')
    return '\n'.join(lines)
