"""紙上執行層命令列工具（否決與手動結算）。

為什麼是 CLI：本 codebase 沒有 Telegram 入站處理（無 getUpdates／
polling），Telegram 只能推播、不能收指令。手動否決因此走資料庫
旗標：先登記否決，下一筆符合的強訊號觸發時紙上層命中即不開倉
（veto-next 語意）。在 Railway Console Terminal 或本機對 Volume DB
執行皆可；DB 路徑沿用 db_path.resolve_db_path()。

用法：
  python paper_cli.py veto BTC-USDT-SWAP 偏多      # 否決下一筆該標的同方向紙上交易（強訊號層）
  python paper_cli.py veto BTC-USDT-SWAP 偏多 --tier candidate  # 否決候選層
  python paper_cli.py veto BTC-USDT-SWAP 偏多 --tier all        # 兩層都否決
  python paper_cli.py veto-all                    # 否決下一筆任意紙上交易（兩層）
  python paper_cli.py list                        # 列出未消費否決與紙上持倉（含層級）
  python paper_cli.py close 3                     # 以 OKX 即時價手動結算紙上持倉 #3
  python paper_cli.py close 3 --price 123.45      # 以指定價格結算
  python paper_cli.py status                      # 今日／當月風控狀態（合計＋分層）
"""
import argparse
import sqlite3
import sys
from datetime import datetime, timezone

from db_path import resolve_db_path
from paper_exec import (TIER_CANDIDATE, TIER_STRONG, TIER_ZH, init_paper,
                        register_veto, risk_state,
                        close_paper_trade_manual, REASON_ZH)


def _conn():
    db, _source = resolve_db_path()
    conn = sqlite3.connect(db, timeout=30)
    init_paper(conn)
    return conn


def _live_price(symbol):
    """OKX 公開 ticker 即時價（與 worker.live_price 同來源）。"""
    import requests
    resp = requests.get('https://www.okx.com/api/v5/market/ticker',
                        params={'instId': symbol}, timeout=12)
    resp.raise_for_status()
    data = resp.json().get('data') or []
    if not data:
        raise ValueError(f'OKX ticker 無資料：{symbol}')
    return float(data[0]['last'])


def main(argv=None):
    parser = argparse.ArgumentParser(description='BinanceWin 紙上執行層工具')
    sub = parser.add_subparsers(dest='cmd', required=True)
    p_veto = sub.add_parser('veto', help='否決下一筆指定標的同方向紙上交易')
    p_veto.add_argument('symbol')
    p_veto.add_argument('direction', choices=['偏多', '偏空'])
    p_veto.add_argument('--venue', default='OKX')
    p_veto.add_argument('--tier', default=TIER_STRONG,
                        choices=[TIER_STRONG, TIER_CANDIDATE, 'all'],
                        help='否決哪一層（預設強訊號層；all=兩層）')
    sub.add_parser('veto-all', help='否決下一筆任意紙上交易（兩層）')
    sub.add_parser('list', help='列出未消費否決與紙上持倉')
    p_close = sub.add_parser('close', help='手動結算紙上持倉')
    p_close.add_argument('trade_id', type=int)
    p_close.add_argument('--price', type=float, default=None)
    sub.add_parser('status', help='今日／當月風控狀態')
    args = parser.parse_args(argv)

    conn = _conn()
    now = datetime.now(timezone.utc)
    if args.cmd == 'veto':
        tier = '*' if args.tier == 'all' else args.tier
        vid = register_veto(conn, args.venue, args.symbol, args.direction,
                            now, note='cli', tier=tier)
        tier_text = '兩層' if tier == '*' else TIER_ZH.get(tier, tier)
        print(f'已登記否決 #{vid}：{args.venue} {args.symbol} {args.direction}'
              f'（{tier_text}下一筆符合者將不開紙上倉）')
    elif args.cmd == 'veto-all':
        vid = register_veto(conn, '*', '*', '*', now, note='cli veto-all',
                            tier='*')
        print(f'已登記全域否決 #{vid}：下一筆任意紙上交易（兩層）將不開倉')
    elif args.cmd == 'list':
        vetoes = conn.execute(
            'SELECT id, venue, symbol, direction, created_utc, tier '
            'FROM paper_veto WHERE consumed_utc IS NULL ORDER BY id'
        ).fetchall()
        print('未消費否決：' + ('' if vetoes else '無'))
        for v in vetoes:
            print(f'  #{v[0]} {v[1]} {v[2]} {v[3]}'
                  f'（{TIER_ZH.get(v[5], v[5])}）登記於 {v[4]}')
        trades = conn.execute(
            'SELECT id, venue, symbol, direction, entry, stop, target, '
            "risk_usdt, opened_utc, tier FROM paper_trades "
            "WHERE status='OPEN' ORDER BY id").fetchall()
        print('紙上持倉：' + ('' if trades else '無'))
        for t in trades:
            print(f'  #{t[0]} {t[1]} {t[2]} {t[3]}'
                  f'（{TIER_ZH.get(t[9], t[9])}）進場 {t[4]} SL {t[5]} '
                  f'TP {t[6]} 風險 {t[7]:.1f} USDT 開於 {t[8]}')
    elif args.cmd == 'close':
        row = conn.execute(
            'SELECT symbol FROM paper_trades WHERE id=? AND status=\'OPEN\'',
            (args.trade_id,)).fetchone()
        if row is None:
            print(f'找不到未結算的紙上持倉 #{args.trade_id}')
            return 1
        price = args.price if args.price is not None else _live_price(row[0])
        result = close_paper_trade_manual(conn, args.trade_id, price, now)
        print(f"已結算 #{args.trade_id}（{row[0]}）@{price}："
              f"淨 {result['net_r']:+.2f}R｜損益 {result['pnl_usdt']:+,.1f} USDT")
    elif args.cmd == 'status':
        state = risk_state(conn, now)
        print(f"合計：今日 {state['today_r']:+.2f}R｜本月淨 "
              f"{state['month_net_usdt']:+,.0f} USDT／毛虧 "
              f"{state['month_gross_loss_usdt']:,.0f} USDT｜持倉 "
              f"{state['open_count']} 筆")
        for tier in (TIER_STRONG, TIER_CANDIDATE):
            tier_state = state['tiers'][tier]
            print(f"{TIER_ZH[tier]}：今日 {tier_state['today_r']:+.2f}R"
                  f"｜本月淨 {tier_state['month_net_usdt']:+,.0f} USDT"
                  f"／毛虧 {tier_state['month_gross_loss_usdt']:,.0f} USDT"
                  f"｜持倉 {tier_state['open_count']} 筆")
        if state['liq_cooloff_until'] is not None and now < state['liq_cooloff_until']:
            print(f"紙上強平冷靜期至 {state['liq_cooloff_until'].isoformat()}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
