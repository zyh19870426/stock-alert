# -*- coding: utf-8 -*-
"""生成「回测参考统计」文件 fit-bt-ref.json（从既有回测结果 json 提炼，不改回测口径）。
用法: python build_fit_ref.py <5y_result.json> <6y_result.json> <out.json>
- 5y: result_m5_base_T1030cont_H7D1.json（2020-01-02~2026-10-21，10:30 冲高回落 7%/1%，424.76x）
- 6y: r6_ref.json（ds_real 复验版 2021-01-04~2026-12-23，145.07x）
"""
import json, io, sys, statistics as st, collections, time

sys.stdout.reconfigure(encoding="utf-8")
import argparse
_ap = argparse.ArgumentParser()
_ap.add_argument("p5"); _ap.add_argument("p6"); _ap.add_argument("out")
_ap.add_argument("--rule", default="10:30 cont H7 D1（冲高回落卖出：日内最高涨幅≥7% 且 现价≤最高×99%）")
_ap.add_argument("--label5", default="回测 2020-01-02~2026-10-21（424.76x）")
_ap.add_argument("--label6", default="六年版 2021-01-04~2026-12-23（145.07x）")
_ap.add_argument("--caliber", default="")
_a = _ap.parse_args()
P5, P6, OUT = _a.p5, _a.p6, _a.out


def streaks(seq):
    out = []; n = 0
    for x in seq:
        if x <= 0:
            n += 1
        elif n:
            out.append(n); n = 0
    if n: out.append(n)
    return out


def stats(trades, label):
    p = [float(t["pnlPct"]) * 100.0 for t in trades]
    holds = [float(t.get("holdDays", 0)) for t in trades]
    w = [x for x in p if x > 0]; l = [x for x in p if x <= 0]
    L = streaks(p)
    by = collections.defaultdict(list)
    for t, x in zip(trades, p):
        by[str(t.get("sellDate", ""))[:4]].append(x)
    byyear = {}
    for y in sorted(by):
        q = by[y]; ww = [x for x in q if x > 0]
        byyear[y] = {"n": len(q), "winRate": round(len(ww) / len(q) * 100, 2),
                     "avgPct": round(st.mean(q), 3)}
    tags = collections.Counter(t.get("tag", "?") for t in trades)
    return {
        "label": label,
        "n": len(p),
        "winRate": round(len(w) / len(p) * 100, 2),
        "avgPct": round(st.mean(p), 3),
        "medPct": round(st.median(p), 3),
        "sdPct": round(st.pstdev(p), 3),
        "avgWinPct": round(st.mean(w), 2) if w else 0,
        "avgLossPct": round(st.mean(l), 2) if l else 0,
        "profitFactor": round(sum(w) / abs(sum(l)), 3) if l and sum(l) != 0 else None,
        "avgHold": round(st.mean(holds), 2) if holds else 0,
        "maxLoseStreak": max(L) if L else 0,
        "streakLenHist": {str(k): v for k, v in sorted(collections.Counter(L).items())},
        "streakGe3": sum(1 for x in L if x >= 3),
        "streakGe5": sum(1 for x in L if x >= 5),
        "tagMix": {k: round(v / len(trades) * 100, 1) for k, v in tags.items()},
        "byYear": byyear,
    }


d5 = json.load(io.open(P5, encoding="utf-8"))
d6 = json.load(io.open(P6, encoding="utf-8"))
out = {
    "schema": 1,
    "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%S+08:00"),
    "rule": _a.rule,
    "refs": {
        "bt5": dict(stats(d5["trades"], _a.label5), key="bt5"),
        "bt6": dict(stats(d6["trades"], _a.label6), key="bt6"),
    },
}
if _a.caliber: out["caliber"] = _a.caliber
json.dump(out, io.open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
print("saved", OUT)
for k, v in out["refs"].items():
    print(" ", k, v["n"], v["winRate"], v["avgPct"], v["sdPct"], v["maxLoseStreak"], v["tagMix"])
