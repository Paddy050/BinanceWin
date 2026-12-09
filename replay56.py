"""Replay the IOTX case with closed historical 1m candles, not simulated fills."""
from radar56 import Bar, FUT, get, instant, score

if __name__ == "__main__":
    t = int(instant("2026-12-09T11:40:00Z").timestamp() * 1000)
    rows = get(FUT+"/fapi/v1/klines", {"symbol":"IOTXUSDT","interval":"1m","limit":61,"endTime":t+59999})
    bars = [Bar.rest(row) for row in rows]
    if not bars or bars[-1].t != t:
        raise SystemExit("Historical 19:40 bar not returned")
    hit = score(bars[:-1],bars[-1],30_000,3)
    print(f"19:40 Taipei close {bars[-1].price:.6f}; volume {bars[-1].quote:,.0f} U; filter {hit}")
    print("Closed-bar replay only. No claim of live detection time, spread, fill, or profits.")
