"""Read-only hourly watchlist and filter diagnostics; no signal execution."""
from collections import Counter
from math import isfinite

WATCH_GRADES = {'候選訊號': 1, '觀察訊號': 0}
STATS_KEY = 'v55_hourly_candidate_sent'


def failed_extended(checks, oi, funding, btc):
    """Describe actual strict gate failures, distinguishing missing data."""
    reasons = set()
    for key, actual in checks.items():
        if actual:
            continue
        if key == 'OI':
            reasons.add('OI缺資料' if oi is None or not isfinite(oi) else 'OI下降')
        elif key == '資金費率':
            reasons.add('費率缺資料' if funding is None or not isfinite(funding) else '費率過高')
        elif key == 'BTC方向':
            reasons.add('BTC方向缺資料' if btc is None else 'BTC震盪' if btc == 0 else 'BTC方向不同')
        elif key in {'前方空間', '盈虧空間'}:
            reasons.add('盈虧空間不足')
        else:
            reasons.add(key)
    return reasons


def tally(counts, reasons):
    counts.update(set(reasons))


def watch_entry(venue, symbol, row, boundary, reasons):
    return dict(
        key=f'{venue}|{symbol}|{row["direction"]}', symbol=symbol, direction=row['direction'],
        grade=row['grade'], score=int(row['score']), t=int(row['t']),
        trigger=float(boundary), invalidation=float(row['stop']),
        reasons=sorted(set(reasons)), volume=float(row['volume']),
    )


def fmt_px(x):
    return format(x, '.8g')


def build_digest(stats, now, sent, maximum=3, cooldown=7200, max_age=1800):
    """Analyze only recent rows from the most recent completed scan."""
    if not 0 <= now-stats.get('scan_completed', float('-inf')) <= max_age:
        return '診斷：沒有近期完成的掃描，略過候選摘要。', []
    counts = Counter(stats.get('rejection_counts', {}))
    failures = '、'.join(f'{reason} {n}' for reason,n in
                         sorted(counts.items(),key=lambda p:(-p[1],p[0]))[:3]) or '無'
    checked = stats.get('diagnosed', 0)
    lines = [f'嚴格版未過關前三（{checked} 個已診斷標的；原因可重複）：{failures}']
    if checked:
        lines.append(f'OI 缺資料 {counts["OI缺資料"]}｜OI 下降 {counts["OI下降"]}｜費率缺資料 {counts["費率缺資料"]}')
    if maximum <= 0:
        return '\n'.join(lines), []
    fresh = [
        r for r in stats.get('watch_rows', [])
        if r['grade'] in WATCH_GRADES
        and 0 <= now-r['t']/1000 <= max_age
        and all(isfinite(r[k]) and r[k]>0 for k in ('trigger', 'invalidation'))
    ]
    ranked = sorted(fresh, key=lambda r:(-WATCH_GRADES[r['grade']],-r['score'],-r['volume'],r['symbol']))
    selected, keys = [], set()
    for row in ranked:
        key = row['key']
        if key in keys or key in sent and now-float(sent[key]) < cooldown:
            continue
        keys.add(key)
        selected.append(row)
        if len(selected) == maximum:
            break
    lines.append('👀 候選／觀察（非進場訊號）')
    if not selected:
        lines.append('本輪無新的候選／觀察（或仍在冷卻）。' if fresh else '本輪沒有新鮮的候選／觀察。')
    for r in selected:
        side = '≥' if r['direction'] == '偏多' else '≤'
        why = '、'.join(r['reasons']) or '未達嚴格版'
        brief = '候選' if r['grade'] == '候選訊號' else '觀察'
        lines.append(f'{r["symbol"]}｜{r["direction"]} {brief} {r["score"]}/100')
        lines.append(f'15m 收盤參考 {side}{fmt_px(r["trigger"])}｜模型失效參考 {fmt_px(r["invalidation"])}')
        lines.append(f'未通過：{why}')
    return '\n'.join(lines), [row['key'] for row in selected]
