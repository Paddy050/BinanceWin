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
"""
import math
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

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

REASON_ZH = {
    REASON_DAILY_STOP: '單日紙上虧損已達停手線',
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
def init_paper(conn):
    """建紙上層資料表（migration-safe，CREATE TABLE IF NOT EXISTS）。"""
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
        'funding_usdt REAL, opened_utc TEXT, closed_utc TEXT, note TEXT)')
    conn.execute(
        'CREATE TABLE IF NOT EXISTS paper_attempts ('
        'id INTEGER PRIMARY KEY AUTOINCREMENT,'
        'venue TEXT, symbol TEXT, direction TEXT, signal_t INTEGER,'
        'action TEXT, reason TEXT, detail TEXT, created_utc TEXT)')
    conn.execute(
        'CREATE TABLE IF NOT EXISTS paper_veto ('
        'id INTEGER PRIMARY KEY AUTOINCREMENT,'
        'venue TEXT, symbol TEXT, direction TEXT,'
        'created_utc TEXT, consumed_utc TEXT, note TEXT)')
    conn.execute(
        'CREATE TABLE IF NOT EXISTS paper_risk_state ('
        'key TEXT PRIMARY KEY, value TEXT, updated_utc TEXT)')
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
        "SELECT direction, net_r, pnl_usdt, closed_utc, outcome "
        "FROM paper_trades WHERE status='CLOSED' AND closed_utc IS NOT NULL"
    ).fetchall()


def risk_state(conn, now):
    """今日／當月紙上風控狀態（淨額與毛額雙口徑）。"""
    today = _tw_date(now)
    month = _tw_month(now)
    today_r = 0.0
    month_net = 0.0
    month_gross_loss = 0.0
    month_r = 0.0
    last_liq_utc = None
    for _direction, net_r, pnl, closed_utc, outcome in _settled_rows(conn):
        try:
            closed = datetime.fromisoformat(closed_utc)
        except (TypeError, ValueError):
            continue
        if closed.tzinfo is None:
            closed = closed.replace(tzinfo=timezone.utc)
        tw = closed.astimezone(TZ_TW)
        net_r = net_r or 0.0
        pnl = pnl or 0.0
        if tw.strftime('%Y-%m-%d') == today:
            today_r += net_r
        if tw.strftime('%Y-%m') == month:
            month_net += pnl
            month_r += net_r
            if pnl < 0:
                month_gross_loss += -pnl
        if outcome == 'LIQ':
            if last_liq_utc is None or closed > last_liq_utc:
                last_liq_utc = closed
    open_rows = conn.execute(
        "SELECT venue, symbol, direction FROM paper_trades WHERE status='OPEN'"
    ).fetchall()
    open_by_dir = {}
    open_keys = set()
    for venue, symbol, direction in open_rows:
        open_by_dir[direction] = open_by_dir.get(direction, 0) + 1
        open_keys.add((venue, symbol, direction))
    cooloff_until = None
    if last_liq_utc is not None:
        cooloff_until = last_liq_utc + timedelta(days=PAPER_LIQ_COOLOFF_DAYS)
    return {
        'today_r': today_r, 'month_net_usdt': month_net,
        'month_gross_loss_usdt': month_gross_loss, 'month_r': month_r,
        'open_count': len(open_rows), 'open_by_direction': open_by_dir,
        'open_keys': open_keys, 'liq_cooloff_until': cooloff_until,
    }


def _record_attempt(conn, venue, symbol, direction, signal_t, action,
                    reason, detail, now):
    conn.execute(
        'INSERT INTO paper_attempts (venue,symbol,direction,signal_t,'
        'action,reason,detail,created_utc) VALUES (?,?,?,?,?,?,?,?)',
        (venue, symbol, direction, signal_t, action, reason, detail,
         _now_iso(now)))


def _set_risk_state(conn, key, value, now):
    conn.execute(
        'INSERT INTO paper_risk_state (key,value,updated_utc) VALUES (?,?,?) '
        'ON CONFLICT(key) DO UPDATE SET value=excluded.value,'
        'updated_utc=excluded.updated_utc',
        (key, value, _now_iso(now)))


def _check_veto(conn, venue, symbol, direction, now):
    """找未消費且未過期的否決（同標的同方向，或全域 '*'）。命中即消費。"""
    cutoff = now - timedelta(minutes=PAPER_VETO_WINDOW_MIN)
    rows = conn.execute(
        'SELECT id, venue, symbol, direction, created_utc FROM paper_veto '
        'WHERE consumed_utc IS NULL ORDER BY id').fetchall()
    for vid, v_venue, v_symbol, v_direction, created in rows:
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
        if venue_ok and symbol_ok and dir_ok:
            conn.execute('UPDATE paper_veto SET consumed_utc=? WHERE id=?',
                         (_now_iso(now), vid))
            return vid
    return None


def register_veto(conn, venue, symbol, direction, now=None, note=''):
    """登記一筆否決（paper_cli 與測試共用）。symbol='*' 表示全部。"""
    now = now or datetime.now(timezone.utc)
    cur = conn.execute(
        'INSERT INTO paper_veto (venue,symbol,direction,created_utc,'
        'consumed_utc,note) VALUES (?,?,?,?,NULL,?)',
        (venue, symbol, direction, _now_iso(now), note))
    conn.commit()
    return cur.lastrowid


# --- 開倉計畫 ---------------------------------------------------------------
def plan_paper_trade(conn, venue, symbol, r, now=None):
    """為一筆通過 v2 的強訊號算紙上計畫；回傳 plan dict。

    plan['executable'] 為 True 時可開倉；False 時 plan['reason'] 為
    阻擋原因碼。無論可否執行都寫入 paper_attempts 供週檢討計數
    （OPENED 在實際開倉時另記）。本函式不開倉、不送 Telegram。
    """
    now = now or datetime.now(timezone.utc)
    direction = r.get('direction')
    signal_t = r.get('t')
    state = risk_state(conn, now)
    plan = {'executable': False, 'reason': None, 'state': state,
            'position': None, 'costs': None, 'veto_id': None}

    def blocked(reason, detail=''):
        plan['reason'] = reason
        _record_attempt(conn, venue, symbol, direction, signal_t,
                        'BLOCKED' if reason != REASON_VETO else 'VETOED',
                        reason, detail, now)
        conn.commit()
        return plan

    # 風控檢查順序：冷靜期 → 月上限（雙口徑）→ 單日停手 → 持倉上限
    # → 同標的禁止加倉 → 手動否決 → 倉位幾何。
    if state['liq_cooloff_until'] is not None and now < state['liq_cooloff_until']:
        return blocked(REASON_LIQ_COOLOFF,
                       f"until {state['liq_cooloff_until'].isoformat()}")
    if state['month_net_usdt'] <= -PAPER_MONTHLY_CAP_USDT:
        _set_risk_state(conn, f"monthly_cap_trigger_{_tw_month(now)}",
                        REASON_MONTHLY_CAP_NET, now)
        return blocked(REASON_MONTHLY_CAP_NET,
                       f"net {state['month_net_usdt']:.2f}")
    if state['month_gross_loss_usdt'] >= PAPER_MONTHLY_CAP_USDT:
        _set_risk_state(conn, f"monthly_cap_trigger_{_tw_month(now)}",
                        REASON_MONTHLY_CAP_GROSS, now)
        return blocked(REASON_MONTHLY_CAP_GROSS,
                       f"gross {state['month_gross_loss_usdt']:.2f}")
    if state['today_r'] <= PAPER_DAILY_STOP_R:
        return blocked(REASON_DAILY_STOP, f"today_r {state['today_r']:.3f}")
    if state['open_by_direction'].get(direction, 0) >= PAPER_MAX_SAME_DIR:
        return blocked(REASON_MAX_SAME_DIR,
                       f"open {state['open_by_direction'].get(direction, 0)}")
    if (venue, symbol, direction) in state['open_keys']:
        return blocked(REASON_ALREADY_OPEN)
    veto_id = _check_veto(conn, venue, symbol, direction, now)
    if veto_id is not None:
        plan['veto_id'] = veto_id
        return blocked(REASON_VETO, f'veto_id {veto_id}')

    position, reason = plan_position(r.get('price'), r.get('stop'), direction)
    if position is None:
        return blocked(reason)
    costs = estimate_costs_r(position['stop_dist_pct'],
                             funding_rate=r.get('funding'),
                             direction=direction)
    plan['position'] = position
    plan['costs'] = costs
    plan['executable'] = True
    return plan


def open_paper_trade(conn, venue, symbol, r, plan, now=None):
    """實際寫入紙上持倉（Telegram 成功送出後由 worker 呼叫）。"""
    now = now or datetime.now(timezone.utc)
    pos = plan['position']
    costs = plan['costs'] or {}
    entry = pos['entry']
    stop = pos['stop']
    target = _finite(r.get('target'))
    atr = _finite(r.get('atr'))
    risk = abs(entry - stop)
    stop_atr_mult = risk / atr if atr else None
    target_r = abs(target - entry) / risk if target is not None and risk else None
    v2 = r.get('v2') or {}
    cur = conn.execute(
        'INSERT INTO paper_trades (venue,symbol,direction,signal_t,candle,'
        'entry,stop,target,liq_price,atr,stop_atr_mult,target_r,room_r,'
        'regime_label,expected_r,funding_rate,notional_usdt,margin_usdt,'
        'leverage,risk_usdt,risk_pct,est_cost_r,status,opened_utc,note) '
        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (venue, symbol, r.get('direction'), r.get('t'), r.get('candle'),
         entry, stop, target, pos['liq_price'], atr, stop_atr_mult,
         target_r, _finite(r.get('room_r')), v2.get('regime_label'),
         _finite(v2.get('expected_r')), _finite(r.get('funding')),
         pos['notional_usdt'], pos['margin_usdt'], pos['leverage'],
         pos['risk_usdt'], pos['stop_dist_pct'], costs.get('total_r'),
         'OPEN', _now_iso(now),
         'shrunk' if pos.get('shrunk') else ''))
    _record_attempt(conn, venue, symbol, r.get('direction'), r.get('t'),
                    'OPENED', None, f"trade_id {cur.lastrowid}", now)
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


def _apply_settlement(conn, trade_id, result, now):
    conn.execute(
        "UPDATE paper_trades SET status='CLOSED', outcome=?, exit_price=?,"
        'exit_ms=?, gross_r=?, net_r=?, pnl_usdt=?, fees_usdt=?,'
        'slippage_usdt=?, funding_usdt=?, closed_utc=? WHERE id=?',
        (result['outcome'], result['exit_price'], result['exit_ms'],
         result['gross_r'], result['net_r'], result['pnl_usdt'],
         result['fees_usdt'], result['slippage_usdt'],
         result['funding_usdt'], _now_iso(now), trade_id))
    conn.commit()


def settle_paper(conn, venue, symbol, bars, now=None, notify=None):
    """結算該標的的紙上持倉；有結算時以 notify(message) 送紙上結算訊息。

    回傳已結算筆數。notify 失敗不影響結算寫入（呼叫端再包一層）。
    """
    now = now or datetime.now(timezone.utc)
    rows = conn.execute(
        'SELECT id, direction, signal_t, entry, stop, target, liq_price,'
        'funding_rate, notional_usdt, risk_pct FROM paper_trades '
        "WHERE venue=? AND symbol=? AND status='OPEN'",
        (venue, symbol)).fetchall()
    settled = 0
    for row in rows:
        trade = {'id': row[0], 'direction': row[1], 'signal_t': row[2],
                 'entry': row[3], 'stop': row[4], 'target': row[5],
                 'liq_price': row[6], 'funding_rate': row[7],
                 'notional_usdt': row[8], 'risk_pct': row[9]}
        result = settle_position(trade, bars)
        if result is None:
            continue
        _apply_settlement(conn, trade['id'], result, now)
        settled += 1
        if notify is not None:
            try:
                notify(paper_close_message(conn, symbol, trade, result, now))
            except Exception:
                pass
    return settled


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
    _apply_settlement(conn, trade_id, result, now)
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


def paper_plan_block(plan):
    """強訊號訊息的紙上計畫區塊（明確標示模擬，避免與真單混淆）。"""
    state = plan['state']
    risk_line = (
        f"風控：今日 {state['today_r']:+.2f}R｜本月淨 "
        f"{state['month_net_usdt']:+,.0f} USDT／毛虧 "
        f"{state['month_gross_loss_usdt']:,.0f} USDT｜持倉 "
        f"{state['open_count']} 筆")
    if not plan['executable']:
        reason_zh = REASON_ZH.get(plan['reason'], plan['reason'])
        return (f"🧪 紙上執行（模擬，非真實下單）：本筆未開倉（{reason_zh}）\n"
                f"{risk_line}")
    pos = plan['position']
    costs = plan['costs'] or {}
    funding_note = '' if costs.get('funding_known') else '（資金費率缺資料，未估）'
    lines = [
        '🧪 紙上執行（模擬，非真實下單）',
        f"倉位 {_fmt_usdt(pos['notional_usdt'])} USDT｜風險 "
        f"{pos['risk_usdt']:.1f} USDT（{pos['risk_pct_of_account']:.2f}%）"
        f"｜強平距離 {pos['liq_mult']:.1f}×止損",
        f"預估成本 {costs.get('total_r', 0):.2f}R（手續費 "
        f"{costs.get('fees_r', 0):.2f}R＋滑價 {costs.get('slippage_r', 0):.2f}R"
        f"＋資金費 {costs.get('funding_r', 0):.2f}R）{funding_note}",
        risk_line,
    ]
    if pos.get('shrunk'):
        lines.append('（保證金上限觸發，已自動縮倉）')
    return '\n'.join(lines)


def paper_close_message(conn, symbol, trade, result, now=None):
    now = now or datetime.now(timezone.utc)
    state = risk_state(conn, now)
    outcome_zh = {'TP': '達標', 'SL': '止損', '24H': '24H到期',
                  'LIQ': '紙上強平', 'MANUAL': '手動結算'}.get(
                      result['outcome'], result['outcome'])
    return (
        f"🧪 紙上結算（模擬）｜{symbol} {trade['direction']}｜{outcome_zh}\n"
        f"淨 {result['net_r']:+.2f}R（毛 {result['gross_r']:+.2f}R）｜"
        f"損益 {result['pnl_usdt']:+,.1f} USDT\n"
        f"累計：今日 {state['today_r']:+.2f}R｜本月淨 "
        f"{state['month_net_usdt']:+,.0f} USDT／毛虧 "
        f"{state['month_gross_loss_usdt']:,.0f} USDT｜持倉 "
        f"{state['open_count']} 筆\n"
        '模擬結算，非實際成交。')


def paper_status_line(conn, now=None):
    """每小時狀態的紙上單行摘要（失敗回傳空字串，絕不拖垮狀態訊息）。"""
    try:
        now = now or datetime.now(timezone.utc)
        state = risk_state(conn, now)
        return (f"紙上（模擬）：持倉 {state['open_count']}｜今日 "
                f"{state['today_r']:+.2f}R｜本月淨 "
                f"{state['month_net_usdt']:+,.0f} USDT／毛虧 "
                f"{state['month_gross_loss_usdt']:,.0f} USDT")
    except Exception:
        return ''


# --- 週檢討 -------------------------------------------------------------------
def build_weekly_review(conn, now=None, days=7):
    """紙上週檢討：勝率、平均盈虧 R、最大單筆虧損、否決／阻擋計數、
    實際 R 與影子預期 R 落差、本月淨／毛雙口徑。"""
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    rows = conn.execute(
        'SELECT net_r, gross_r, pnl_usdt, expected_r, outcome, closed_utc '
        "FROM paper_trades WHERE status='CLOSED'").fetchall()
    week = []
    for net_r, gross_r, pnl, expected_r, outcome, closed_utc in rows:
        try:
            closed = datetime.fromisoformat(closed_utc)
        except (TypeError, ValueError):
            continue
        if closed.tzinfo is None:
            closed = closed.replace(tzinfo=timezone.utc)
        if closed >= since:
            week.append((net_r or 0.0, gross_r or 0.0, pnl or 0.0,
                         expected_r, outcome))
    attempts = conn.execute(
        'SELECT action, reason, created_utc FROM paper_attempts').fetchall()
    veto_count = 0
    block_counts = {}
    opened = 0
    for action, reason, created in attempts:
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
    state = risk_state(conn, now)
    tw_now = now.astimezone(TZ_TW)
    lines = [f'🧪 紙上執行週檢討（模擬）｜{tw_now:%Y/%m/%d}（近 {days} 天）']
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
    lines.append(
        f"本月累計：淨 {state['month_net_usdt']:+,.0f} USDT／毛虧 "
        f"{state['month_gross_loss_usdt']:,.0f} USDT｜持倉 "
        f"{state['open_count']} 筆")
    lines.append('紙上模擬，非實盤績效；月上限口徑定案前雙口徑並行追蹤。')
    return '\n'.join(lines)
