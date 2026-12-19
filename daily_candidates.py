"""BinanceWin 每日候選層（2026-12-18 使用者授權新增）。

定位：強訊號層（v2 全門檻）刻意稀有——牛市降級與嚴格門檻會讓
許多天強訊號為 0。使用者要的是「每天有標的可以操作」，解法不是
放寬強訊號門檻，而是加一層每日候選：每天固定時間從最近一輪
掃描的候選池中，依影子預期 R 排名挑前 N 名可操作標的，附完整
計畫，並以較低紙上風險（牛市再減半）分開追蹤結算。兩層品質
差異用各自累積的結算數據判定，不假裝等值。

候選門檻（candidate_filter，較 v2 輕）：
- 數據門檻通過：關鍵特徵無缺失、candle_age_s <= 120 秒、價差
  （有資料時）未超限——與 v2 數據門檻同定義，缺資料不進候選。
- 衍生品確認 >= 1/3（v2 強訊號要求 >= 2/3）。
- room_r >= 1.5 或 None（前方無支撐／壓力＝空間開放，與 v2
  語意一致；v2 要求 >= 2.0）。
- shadow_expected_r >= -0.05，不要求信心 ok（但記錄信心；
  v2 要求 >= 0 且信心 ok）。
- 自動降級（AUTO_DEMOTE）啟動中不產生候選：滾動強訊號平均 R
  為負時，連候選層也不進場，誠實回報原因。
- 牛市狀態不擋候選（使用者明確要每日標的），但訊息標示
  「牛市狀態」且紙上風險減半（見 paper_exec.effective_risk_pct）。
- 價格幾何須有效（進場／止損／目標齊全且止損在正確一側）。

排名：shadow_expected_r 由高到低；同分依衍生品確認項數、再依
score。不足 N 名只列通過者；0 名通過時發「今日無符合候選門檻
的標的」並附主要未通過原因，絕不偷偷放寬門檻湊數。

混合保底（2026-12-19 使用者批准，依據
binancewin-candidate-threshold/REPORT.md 的離線模擬）：當日 0 名
通過預期 R 門檻時，取最佳排名 1 名為保底標的，僅豁免預期 R
下限（數據門檻、衍生品、空間、幾何、自動降級檢查一律不
豁免；預期 R 缺值者不保底——沒有估計就不排名）。保底標的在
訊息中明確標示「保底標的（低信心，預期R 未達門檻）」並顯示
實際預期 R，紙上風險減半（見 paper_exec），記帳以 guarantee
欄位與一般候選分開。自動停用：已結算保底標的達
CANDIDATE_GUARANTEE_AUTO_OFF_MIN_N 筆且平均淨 R 低於
CANDIDATE_GUARANTEE_AUTO_OFF_MEAN_R 時自動停用保底並在名單
註明數字（離線模擬顯示保底交易有逆選擇跡象，故設此煞車；
100 筆候選層結算再驗證時以帶別實際 R 判定去留）。
CANDIDATE_GUARANTEE_ENABLED=0 時行為與保底上線前一致。

候選池由 worker 每輪掃描組裝（strict 模式列，一標的一列；
已通過 v2 的強訊號不進候選池——它們屬強訊號層，已即時通知）。
每日挑選結果寫入 daily_candidates 表（含被紙上風控擋下的
挑選與擋下原因），供日後稽核「每日名單本身」的命中率。

本模組只有標準函式庫與 paper_exec 的純函式／文案工具，不做
網路、不下單、不送 Telegram（worker 負責發送與開倉時機）。
candidate_filter 是刻意獨立的小函式：之後 1h MACD 過濾回測
若證明某過濾條件更划算，只換這個函式即可，不動排名與記帳。
"""
import math
import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from paper_exec import (CANDIDATE_GUARANTEE_RISK_MULT, REASON_ZH,
                        TIER_CANDIDATE, effective_risk_pct, plan_position)

TZ_TW = ZoneInfo('Asia/Taipei')

__all__ = [
    'DAILY_CANDIDATE_ENABLED', 'DAILY_CANDIDATE_HOUR_TPE',
    'DAILY_CANDIDATE_TOP_N', 'CANDIDATE_MIN_DERIVATIVES',
    'CANDIDATE_MIN_EXPECTED_R', 'CANDIDATE_MIN_ROOM_R',
    'CANDIDATE_MAX_CANDLE_AGE_S', 'CANDIDATE_REASON_ZH',
    'CANDIDATE_GUARANTEE_ENABLED', 'CANDIDATE_GUARANTEE_RISK_MULT',
    'CANDIDATE_GUARANTEE_AUTO_OFF_MIN_N',
    'CANDIDATE_GUARANTEE_AUTO_OFF_MEAN_R',
    'init_daily_candidates', 'candidate_filter', 'guarantee_eligible',
    'select_daily_candidates', 'guarantee_auto_off_status',
    'build_daily_message', 'record_daily_picks', 'daily_picks_for_date',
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
    return raw.strip().lower() in ('1', 'true', 'yes', 'on')


# --- 設定（全部 env 可覆寫） -------------------------------------------------
# 總開關：關閉時 worker 不組裝候選池、不發每日名單，行為回到
# 候選層上線前（強訊號層與紙上層照常）。
DAILY_CANDIDATE_ENABLED = _env_bool('DAILY_CANDIDATE_ENABLED', True)
# 每日發送時間（台北時間整點之後的第一輪掃描完成時發送）。
DAILY_CANDIDATE_HOUR_TPE = _env_int('DAILY_CANDIDATE_HOUR_TPE', 8)
# 每日挑選名額。
DAILY_CANDIDATE_TOP_N = _env_int('DAILY_CANDIDATE_TOP_N', 3)
# 候選門檻（起始值；兩層各累積 100 筆已結算後重新驗證）。
CANDIDATE_MIN_DERIVATIVES = _env_int('CANDIDATE_MIN_DERIVATIVES', 1)
CANDIDATE_MIN_EXPECTED_R = _env_float('CANDIDATE_MIN_EXPECTED_R', -0.05)
CANDIDATE_MIN_ROOM_R = _env_float('CANDIDATE_MIN_ROOM_R', 1.5)
# 數據新鮮度上限與 v2 數據門檻一致（120 秒，2026-12-16 定案值）。
CANDIDATE_MAX_CANDLE_AGE_S = _env_float('CANDIDATE_MAX_CANDLE_AGE_S', 120)
# 混合保底（2026-12-19 使用者批准）：總開關關閉時行為與保底
# 上線前逐字一致。風險倍數在 paper_exec（倉位數學），此處 re-export
# 供訊息與測試引用，env 名相同。
CANDIDATE_GUARANTEE_ENABLED = _env_bool('CANDIDATE_GUARANTEE_ENABLED', True)
# 自動停用煞車：已結算保底標的達此筆數且平均淨 R 低於此值即停用。
CANDIDATE_GUARANTEE_AUTO_OFF_MIN_N = _env_int(
    'CANDIDATE_GUARANTEE_AUTO_OFF_MIN_N', 10)
CANDIDATE_GUARANTEE_AUTO_OFF_MEAN_R = _env_float(
    'CANDIDATE_GUARANTEE_AUTO_OFF_MEAN_R', -0.30)

# 候選未通過原因碼（機器可讀；data_missing:<特徵> 逐特徵記錄，
# 統計時歸併為 data_missing）。
CANDIDATE_REASON_ZH = {
    'auto_demote': '自動降級中（滾動強訊號平均 R 為負）',
    'data_missing': '關鍵特徵缺失',
    'candle_age': 'K線資料過舊',
    'spread': '價差過大',
    'derivatives': '衍生品確認不足',
    'room': '盈虧空間不足',
    'expected_r': '預期R未達候選門檻',
    'bad_geometry': '價格幾何異常',
}

DISCLAIMER = '候選層歷史期望值低於強訊號層，紙上分開追蹤；模擬，非真實下單。'


def _finite(value):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


# --- 資料表 -------------------------------------------------------------------
def init_daily_candidates(conn):
    """建 daily_candidates 表（migration-safe）。

    每日挑選一列一名次：含被紙上風控擋下的挑選（paper_status=
    'blocked'、block_reason 記原因碼），供稽核每日名單命中率。
    主鍵 (date_tpe, rank)：同日重跑（例如 Telegram 失敗重試後
    成功）以 INSERT OR REPLACE 覆寫，不重複計列。
    """
    conn.execute(
        'CREATE TABLE IF NOT EXISTS daily_candidates ('
        'date_tpe TEXT NOT NULL, rank INTEGER NOT NULL,'
        'venue TEXT, symbol TEXT, direction TEXT, signal_t INTEGER,'
        'entry REAL, stop REAL, target REAL, stop_dist_pct REAL,'
        'expected_r REAL, confidence TEXT, derivatives INTEGER,'
        'regime TEXT, regime_label TEXT, score REAL,'
        'bull_regime INTEGER, paper_status TEXT, paper_trade_id INTEGER,'
        'block_reason TEXT, picked_at TEXT,'
        'guarantee INTEGER DEFAULT 0,'
        'PRIMARY KEY (date_tpe, rank))')
    # 既有 DB 遷移：補 guarantee 欄（舊列預設 0＝非保底）。
    cols = {row[1] for row in conn.execute(
        'PRAGMA table_info(daily_candidates)')}
    if cols and 'guarantee' not in cols:
        conn.execute(
            'ALTER TABLE daily_candidates '
            'ADD COLUMN guarantee INTEGER DEFAULT 0')
    conn.commit()


# --- 候選門檻（可替換的小函式） ----------------------------------------------
def candidate_filter(entry):
    """單一候選池條目是否通過候選門檻；回傳 (passed, reason_codes)。

    entry: {'r': assess strict 列, 'info': v2_gate 明細,
            'auto_demoted': bool}。info 由 worker 以
    v2_gate.evaluate_v2_gate 取得（與強訊號共用同一套特徵計算，
    候選層只改判定門檻、不重算特徵）。

    之後若 MACD 過濾回測證明新條件更划算，只換本函式的判定
    即可；排名、記帳、訊息不需改動。
    """
    r = entry.get('r') or {}
    info = entry.get('info') or {}
    reasons = []

    if entry.get('auto_demoted'):
        reasons.append('auto_demote')

    # 數據門檻：關鍵特徵缺失／K 線過舊／價差（與 v2 同定義）。
    for name in info.get('missing_features') or []:
        reasons.append(f'data_missing:{name}')
    age = _finite(info.get('candle_age_s'))
    if age is None or age > CANDIDATE_MAX_CANDLE_AGE_S:
        reasons.append('candle_age')
    if 'spread' in (info.get('reason_codes') or []):
        reasons.append('spread')

    # 衍生品確認（候選層 >= 1/3）。
    confirmations = info.get('confirmations') or 0
    if confirmations < CANDIDATE_MIN_DERIVATIVES:
        reasons.append('derivatives')

    # 風險幾何：room_r None = 空間開放，視為通過。
    room_r = _finite(info.get('room_r'))
    if room_r is not None and room_r < CANDIDATE_MIN_ROOM_R:
        reasons.append('room')

    # 預期 R（不要求信心 ok，但缺值不通過——沒有估計就不排名）。
    expected_r = _finite(info.get('expected_r'))
    if expected_r is None or expected_r < CANDIDATE_MIN_EXPECTED_R:
        reasons.append('expected_r')

    # 價格幾何：進場／止損／目標齊全且止損在正確一側。
    entry_price = _finite(r.get('price'))
    stop = _finite(r.get('stop'))
    target = _finite(r.get('target'))
    sign = 1 if r.get('direction') == '偏多' else -1
    if (entry_price is None or stop is None or target is None
            or entry_price <= 0 or stop <= 0 or target <= 0
            or sign * (entry_price - stop) <= 0
            or sign * (target - entry_price) <= 0):
        reasons.append('bad_geometry')

    return (not reasons), reasons


def guarantee_eligible(entry):
    """該池條目是否可作保底標的：僅預期 R 下限未過，其餘全過。

    判定方式：candidate_filter 的未通過原因恰為 ['expected_r']，
    且預期 R 有值（缺值不排名、不保底）。數據門檻、衍生品、
    空間、幾何、自動降級任一未過即不可保底。
    """
    info = entry.get('info') or {}
    if _finite(info.get('expected_r')) is None:
        return False
    _ok, reasons = candidate_filter(entry)
    return reasons == ['expected_r']


def _rank_key(entry):
    info = entry.get('info') or {}
    r = entry.get('r') or {}
    return (
        _finite(info.get('expected_r')) or -999.0,
        info.get('confirmations') or 0,
        _finite(r.get('score')) or 0.0,
    )


def select_daily_candidates(pool, top_n=None, guarantee_allowed=True):
    """從候選池挑每日前 N 名；回傳 dict。

    回傳 {'picks': [entry...]（已排名，含 rank；保底挑選另含
    guarantee=True）, 'passed_count': int, 'pool_size': int,
    'rejection_counts': {code: n}, 'guarantee_pick': bool}。
    未通過者每個原因碼各計一次（data_missing:<特徵> 歸併為
    data_missing）。不足 N 名只回通過者。

    混合保底：passed_count 為 0、保底啟用且 guarantee_allowed
    （自動停用未觸發）時，取最佳排名且 guarantee_eligible 的
    1 名為保底標的（僅豁免預期 R 下限）；池為空或無合格保底
    者時 picks 維持空清單，照舊發無標的訊息。guarantee_allowed
    由呼叫端依 guarantee_auto_off_status 判定；本函式不讀 DB。
    """
    if top_n is None:
        top_n = DAILY_CANDIDATE_TOP_N
    pool = list(pool or [])
    passed = []
    rejection_counts = {}
    for entry in pool:
        ok, reasons = candidate_filter(entry)
        if ok:
            passed.append(entry)
        else:
            for code in reasons:
                base = str(code).split(':', 1)[0]
                rejection_counts[base] = rejection_counts.get(base, 0) + 1
    passed.sort(key=_rank_key, reverse=True)
    picks = []
    for idx, entry in enumerate(passed[:max(0, top_n)], start=1):
        pick = dict(entry)
        pick['rank'] = idx
        picks.append(pick)
    guarantee_pick = False
    if (not passed and top_n >= 1 and CANDIDATE_GUARANTEE_ENABLED
            and guarantee_allowed):
        eligible = [e for e in pool if guarantee_eligible(e)]
        if eligible:
            eligible.sort(key=_rank_key, reverse=True)
            pick = dict(eligible[0])
            pick['rank'] = 1
            pick['guarantee'] = True
            picks = [pick]
            guarantee_pick = True
    return {
        'picks': picks,
        'passed_count': len(passed),
        'pool_size': len(pool),
        'rejection_counts': rejection_counts,
        'guarantee_pick': guarantee_pick,
    }


def guarantee_auto_off_status(conn, now=None):
    """保底自動停用判定：已結算保底標的的平均淨 R 是否觸發煞車。

    讀 paper_trades 中 guarantee=1 且已結算（CLOSED）的 net_r：
    筆數 >= CANDIDATE_GUARANTEE_AUTO_OFF_MIN_N 且平均 <
    CANDIDATE_GUARANTEE_AUTO_OFF_MEAN_R 時 disabled=True，並把
    觸發數字寫入 paper_risk_state（key
    'candidate_guarantee_auto_off'）留痕。紙上表不存在（紙上層
    未建表）時回傳未觸發。回傳 {'settled_n', 'mean_r', 'disabled',
    'min_n', 'mean_r_threshold'}。
    """
    status = {'settled_n': 0, 'mean_r': None, 'disabled': False,
              'min_n': CANDIDATE_GUARANTEE_AUTO_OFF_MIN_N,
              'mean_r_threshold': CANDIDATE_GUARANTEE_AUTO_OFF_MEAN_R}
    try:
        rows = conn.execute(
            "SELECT net_r FROM paper_trades WHERE guarantee=1 "
            "AND status='CLOSED'").fetchall()
    except Exception:
        return status
    values = [r[0] or 0.0 for r in rows]
    status['settled_n'] = len(values)
    if values:
        status['mean_r'] = sum(values) / len(values)
    if (status['settled_n'] >= CANDIDATE_GUARANTEE_AUTO_OFF_MIN_N
            and status['mean_r'] is not None
            and status['mean_r'] < CANDIDATE_GUARANTEE_AUTO_OFF_MEAN_R):
        status['disabled'] = True
        try:
            now = now or datetime.now(timezone.utc)
            conn.execute(
                'INSERT OR REPLACE INTO paper_risk_state '
                '(key,value,updated_utc,tier) VALUES (?,?,?,?)',
                ('candidate_guarantee_auto_off',
                 f"settled_n={status['settled_n']} "
                 f"mean_r={status['mean_r']:.4f}",
                 now.astimezone(timezone.utc).isoformat(), TIER_CANDIDATE))
            conn.commit()
        except Exception:
            pass
    return status


# --- Telegram 文案 -----------------------------------------------------------
def _fmt_price(v):
    v = float(v)
    return f'{v:,.2f}' if abs(v) >= 10 else f'{v:,.5f}'.rstrip('0').rstrip('.')


def _fmt_pct(v):
    """百分比顯示：最多 3 位小數去尾零（0.5／0.25／0.125）。"""
    return f'{v:.3f}'.rstrip('0').rstrip('.')


def _rejection_summary(rejection_counts, limit=4):
    if not rejection_counts:
        return '無'
    items = sorted(rejection_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return '｜'.join(
        f'{CANDIDATE_REASON_ZH.get(code, code)} {n}'
        for code, n in items[:limit])


def build_daily_message(date_tpe, pick_records, selection):
    """每日候選 Telegram 訊息。

    pick_records: [{'entry': pick, 'plan': plan 或 None,
    'paper_status': 'planned'／'blocked'／'paper_disabled',
    'block_reason': 原因碼或 None}]，依 rank 排序。plan 為
    paper_exec.plan_paper_trade(tier='candidate') 的結果；紙上層
    停用時 plan 為 None，改以 plan_position 純數學顯示建議倉位
    並註明未開倉。
    """
    header = f'📋 今日可操作候選（候選層）｜{date_tpe}（台北）'
    if not pick_records:
        lines = [
            header,
            f"今日無符合候選門檻的標的（候選池 {selection['pool_size']} 檔）。",
            f"主要未通過原因：{_rejection_summary(selection['rejection_counts'])}",
        ]
        auto_off = selection.get('guarantee_auto_off') or {}
        if auto_off.get('disabled'):
            mean_r = auto_off.get('mean_r')
            mean_text = f'{mean_r:+.2f}' if mean_r is not None else '—'
            lines.append(
                '保底已自動停用：已結算保底標的 '
                f"{auto_off.get('settled_n', 0)} 筆，平均淨 R {mean_text}"
                f"（門檻：>= {auto_off.get('min_n', 10)} 筆且平均 < "
                f"{auto_off.get('mean_r_threshold', -0.30):+.2f} 即停用）。")
        lines.append('門檻未自動放寬湊數；強訊號層照常即時通知。')
        lines.append(DISCLAIMER)
        return '\n'.join(lines)

    lines = [header]
    for record in pick_records:
        entry = record['entry']
        r = entry.get('r') or {}
        info = entry.get('info') or {}
        symbol = entry.get('symbol')
        direction = r.get('direction')
        entry_price = _finite(r.get('price'))
        stop = _finite(r.get('stop'))
        target = _finite(r.get('target'))
        stop_dist_pct = (abs(entry_price - stop) / entry_price * 100.0
                         if entry_price and stop else None)
        expected_r = _finite(info.get('expected_r'))
        expected_text = f'{expected_r:+.4f}' if expected_r is not None else '—'
        bull = bool(info.get('bull_regime'))
        lines.append(
            f"{entry.get('rank')}. {symbol} {direction}｜進場 "
            f"{_fmt_price(entry_price)}｜止損 {_fmt_price(stop)}"
            f"（{stop_dist_pct:.2f}%）｜目標 {_fmt_price(target)}（2R）")
        plan = record.get('plan')
        if plan is not None and plan.get('executable'):
            pos = plan['position']
            lines.append(
                f"   紙上倉位 {pos['notional_usdt']:,.0f} USDT｜風險 "
                f"{pos['risk_usdt']:.1f} USDT"
                f"（{_fmt_pct(pos['risk_pct_of_account'])}%）｜強平距離 "
                f"{pos['liq_mult']:.1f}×止損")
        elif plan is not None:
            reason_zh = REASON_ZH.get(plan.get('reason'), plan.get('reason'))
            lines.append(f'   紙上未開倉（{reason_zh}）')
        else:
            # 紙上層停用：純數學建議倉位，明確註明未開倉。
            risk_pct = effective_risk_pct(TIER_CANDIDATE, bull,
                                          bool(entry.get('guarantee')))
            pos, _reason = plan_position(entry_price, stop, direction,
                                         risk_pct=risk_pct)
            if pos is not None:
                lines.append(
                    f"   建議紙上倉位 {pos['notional_usdt']:,.0f} USDT"
                    f"｜風險 {pos['risk_usdt']:.1f} USDT"
                    f"（{_fmt_pct(risk_pct)}%）（紙上層停用，未開倉）")
            else:
                lines.append('   建議倉位無法計算（紙上層停用，未開倉）')
        lines.append(
            f"   預期R {expected_text}（信心 {info.get('confidence', '—')}）"
            f"｜衍生品確認 {info.get('confirmations', 0)}/3"
            f"｜市場狀態 {info.get('regime_label', '—')}")
        if entry.get('guarantee'):
            lines.append(
                '   ⚠️ 保底標的（低信心，預期R 未達門檻）：今日無標的'
                f'通過預期R 門檻（{CANDIDATE_MIN_EXPECTED_R:+.2f}），'
                '此為最佳排名保底，紙上風險已減半，'
                '與一般候選分開追蹤。')
        if bull:
            lines.append('   ⚠️ 牛市狀態：候選照列，紙上風險已減半')
    lines.append(DISCLAIMER)
    lines.append('強訊號層（v2 全門檻）照常即時通知，與候選層分開結算。')
    return '\n'.join(lines)


# --- 記帳 ---------------------------------------------------------------------
def record_daily_picks(conn, date_tpe, pick_records, now=None):
    """把每日挑選寫入 daily_candidates（同日同名次覆寫）。

    pick_records 每筆須含 'entry'、'paper_status'（'opened'／
    'blocked'／'paper_disabled'／'open_failed'）、'block_reason'、
    'paper_trade_id'。回傳寫入筆數。
    """
    now = now or datetime.now(timezone.utc)
    picked_at = now.astimezone(timezone.utc).isoformat()
    written = 0
    for record in pick_records:
        entry = record['entry']
        r = entry.get('r') or {}
        info = entry.get('info') or {}
        entry_price = _finite(r.get('price'))
        stop = _finite(r.get('stop'))
        stop_dist_pct = (abs(entry_price - stop) / entry_price * 100.0
                         if entry_price and stop else None)
        conn.execute(
            'INSERT OR REPLACE INTO daily_candidates ('
            'date_tpe,rank,venue,symbol,direction,signal_t,entry,stop,'
            'target,stop_dist_pct,expected_r,confidence,derivatives,'
            'regime,regime_label,score,bull_regime,paper_status,'
            'paper_trade_id,block_reason,picked_at,guarantee) '
            'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (date_tpe, entry.get('rank'), entry.get('venue'),
             entry.get('symbol'), r.get('direction'), r.get('t'),
             entry_price, stop, _finite(r.get('target')), stop_dist_pct,
             _finite(info.get('expected_r')), info.get('confidence'),
             info.get('confirmations'), entry.get('regime'),
             info.get('regime_label'), _finite(r.get('score')),
             1 if info.get('bull_regime') else 0,
             record.get('paper_status'), record.get('paper_trade_id'),
             record.get('block_reason'), picked_at,
             1 if entry.get('guarantee') else 0))
        written += 1
    conn.commit()
    return written


def daily_picks_for_date(conn, date_tpe):
    """讀某日挑選紀錄（稽核／測試用），依 rank 排序回傳 dict 清單。"""
    cols = ('date_tpe', 'rank', 'venue', 'symbol', 'direction',
            'signal_t', 'entry', 'stop', 'target', 'stop_dist_pct',
            'expected_r', 'confidence', 'derivatives', 'regime',
            'regime_label', 'score', 'bull_regime', 'paper_status',
            'paper_trade_id', 'block_reason', 'picked_at', 'guarantee')
    rows = conn.execute(
        f"SELECT {','.join(cols)} FROM daily_candidates "
        'WHERE date_tpe=? ORDER BY rank', (date_tpe,)).fetchall()
    return [dict(zip(cols, row)) for row in rows]
