"""Walk-forward factor validation on the existing calibration signals.csv.
Stdlib only. Deduplicates to one row per base signal (balanced mode only,
same outcome across modes). Split: train < 2026-11-14T06:02:59.999+00:00,
test >= that. Completed = outcome in TP/SL/24H with r_mult not null.
A factor is 'adoptable' only if BOTH train and test show a positive avg-R
gap (pass - fail) with >=30 trades in each bucket of each split.
"""
import csv, math
from collections import defaultdict

CSV = "/home/hatch/workspace/binancewin-calibration/signals.csv"
SPLIT = "2026-11-14T06:02:59.999000+00:00"

def pf(rows):
    pos = sum(r["net"] for r in rows if r["net"] > 0)
    neg = sum(-r["net"] for r in rows if r["net"] < 0)
    return pos / neg if neg else float("inf")

def stats(rows):
    n = len(rows)
    if n == 0:
        return dict(n=0, win=None, avg_r=None, pf=None)
    return dict(n=n, win=sum(1 for r in rows if r["net"] > 0) / n,
                avg_r=sum(r["r"] for r in rows) / n, pf=pf(rows))

def show(name, split_rows):
    out = {}
    for label, rows in split_rows.items():
        s = stats(rows)
        out[label] = s
        print(f"  {label}: n={s['n']} win={s['win'] if s['win'] is None else round(s['win'],3)} "
              f"avgR={s['avg_r'] if s['avg_r'] is None else round(s['avg_r'],3)} "
              f"PF={s['pf'] if s['pf'] is None else round(s['pf'],2)}")
    return out

rows = []
with open(CSV, newline="") as f:
    for rec in csv.DictReader(f):
        if rec["mode"] != "balanced":
            continue
        if rec["outcome"] not in ("TP", "SL", "24H"):
            continue
        try:
            r = float(rec["r_mult"]); net = float(rec["net_pct"])
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(r) and math.isfinite(net)):
            continue
        rows.append(dict(
            t=rec["signal_time_utc"], r=r, net=net,
            adx=float(rec["adx"]) if rec["adx"] else None,
            room=float(rec["room_r"]) if rec["room_r"] else None,
            oi=float(rec["oi_change"]) if rec["oi_change"] else None,
            funding=float(rec["funding"]) if rec["funding"] else None,
            direction=rec["direction"],
            check_funding=rec["check_funding"] == "True",
            check_oi=rec["check_oi"] == "True",
            check_room=rec["check_room"] == "True",
            check_profit_room=rec["check_profit_room"] == "True",
        ))
print(f"base completed rows (balanced only): {len(rows)}")
train = [x for x in rows if x["t"] < SPLIT]
test = [x for x in rows if x["t"] >= SPLIT]
print(f"train n={len(train)} test n={len(test)}")

def factor(name, pred):
    print(f"\n## {name}")
    res = {}
    for split_name, data in (("train", train), ("test", test)):
        p = [x for x in data if pred(x) is True]
        f = [x for x in data if pred(x) is False]
        print(f" pass ({split_name}):"); sp = stats(p)
        print(f"  n={sp['n']} win={sp['win'] and round(sp['win'],3)} avgR={sp['avg_r'] and round(sp['avg_r'],3)} PF={sp['pf'] and round(sp['pf'],2)}")
        print(f" fail ({split_name}):"); sf = stats(f)
        print(f"  n={sf['n']} win={sf['win'] and round(sf['win'],3)} avgR={sf['avg_r'] and round(sf['avg_r'],3)} PF={sf['pf'] and round(sf['pf'],2)}")
        gap = (sp["avg_r"] - sf["avg_r"]) if sp["avg_r"] is not None and sf["avg_r"] is not None else None
        print(f" gap avgR pass-fail ({split_name}): {gap and round(gap,3)}")
        res[split_name] = dict(pass_n=sp["n"], fail_n=sf["n"], gap=gap)
    return res

results = {}
results["ADX>=25"] = factor("ADX >= 25", lambda x: x["adx"] is not None and x["adx"] >= 25)
results["room>=1.5R (check_room: room_r is None or >=1.5)"] = factor("check_room (room_r is None or >= 1.5R)",
    lambda x: x["check_room"])
results["room_r numeric >=1.5 (only rows with a measured room)"] = factor("room_r numeric >= 1.5",
    lambda x: x["room"] is not None and x["room"] >= 1.5)
results["ADX>=25 AND room>=1.5R"] = factor("ADX>=25 AND room>=1.5R",
    lambda x: x["adx"] is not None and x["adx"] >= 25 and x["room"] is not None and x["room"] >= 1.5)
results["OI>=0 (oi present only)"] = factor("OI change >= 0 (only rows with OI data)",
    lambda x: x["oi"] is not None and x["oi"] >= 0)
# funding: signed funding <= 0.0005, direction-aware; only rows with funding
def funding_pass(x):
    if x["funding"] is None: return None
    s = 1 if x["direction"] == "偏多" else -1
    return s * x["funding"] <= 0.0005
print("\n## funding pass (signed <= 0.0005, funding present only)")
for split_name, data in (("train", train), ("test", test)):
    sub = [x for x in data if x["funding"] is not None]
    p = [x for x in sub if funding_pass(x)]; f = [x for x in sub if not funding_pass(x)]
    print(f" {split_name}: with funding n={len(sub)} pass n={len(p)} fail n={len(f)}")
    for lab, rr in (("pass", p), ("fail", f)):
        s = stats(rr); print(f"  {lab}: n={s['n']} win={s['win'] and round(s['win'],3)} avgR={s['avg_r'] and round(s['avg_r'],3)} PF={s['pf'] and round(s['pf'],2)}")
    if p and f:
        print(f"  gap: {round(stats(p)['avg_r']-stats(f)['avg_r'],3)}")
print("\nOI coverage: rows with OI data:", sum(1 for x in rows if x["oi"] is not None), "/", len(rows))
print("funding coverage: rows with funding data:", sum(1 for x in rows if x["funding"] is not None), "/", len(rows))
