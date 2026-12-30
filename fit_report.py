# -*- coding: utf-8 -*-
"""实盘·操作清单账本 vs 回测：交易统计与贴合度（纯标准库，可离线跑）
用法:
  python fit_report.py                      # 默认读 espv1-daily/data/ledger-new.json + espv1-daily/data/fit-bt-ref.json
  python fit_report.py --ledger A --out B   # 指定输入输出（--force 无变化也重写）
输出: espv1-daily/data/fit-new.json（页面「回测贴合度」卡片直接渲染）

指标口径（与页面账本一致）:
  胜率 = pnlPct>0 的笔数 / 已结清笔数
  单笔期望 = 已结清每笔 pnlPct 的算术平均（=avgPct）
  盈亏比(PF) = 盈利笔 pnlPct 之和 / |亏损笔 pnlPct 之和|
  连亏 = 按卖出日排序后连续 pnlPct<=0 的笔数
偏离度:
  回测视作 iid 基准：胜率 z=(p_live-p_bt)/sqrt(p_bt(1-p_bt)/n)；均单笔 z=(avg_live-avg_bt)/(sd_bt/sqrt(n))
  |z|<1 贴合；1<=|z|<2 观察；|z|>=2 偏离（n<8 不做判定，仅列数值）
"""
import json, io, os, sys, math, time, argparse, collections

sys.stdout.reconfigure(encoding="utf-8")
HERE = os.path.dirname(os.path.abspath(__file__))


def _phi(z):
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _p2(z):
    return 2.0 * (1.0 - _phi(abs(z)))


def _streaks(seq):
    out = []; n = 0
    for x in seq:
        if x <= 0:
            n += 1
        elif n:
            out.append(n); n = 0
    if n: out.append(n)
    return out


def live_stats(closed):
    closed = sorted(closed, key=lambda t: (str(t.get("sellDate", "")), str(t.get("buyDate", ""))))
    p = [float(t["pnlPct"]) for t in closed]
    n = len(p)
    if n == 0:
        return {"n": 0, "closed": [], "curLoseStreak": 0, "maxLoseStreak": 0}
    w = [x for x in p if x > 0]; l = [x for x in p if x <= 0]
    st_k = _streaks(p)
    cur = 0
    for x in reversed(p):
        if x <= 0: cur += 1
        else: break
    reasons = collections.Counter(t.get("reason", "?") for t in closed)
    return {
        "n": n, "win": len(w), "loss": len(l),
        "winRate": round(len(w) / n * 100, 2),
        "avgPct": round(sum(p) / n, 3),
        "medPct": round(sorted(p)[n // 2] if n % 2 else (sorted(p)[n // 2 - 1] + sorted(p)[n // 2]) / 2, 3),
        "avgWinPct": round(sum(w) / len(w), 2) if w else 0.0,
        "avgLossPct": round(sum(l) / len(l), 2) if l else 0.0,
        "profitFactor": round(sum(w) / abs(sum(l)), 3) if l and sum(l) != 0 else None,
        "sumPct": round(sum(p), 2),
        "avgHold": round(sum(float(t.get("heldDays", 0)) for t in closed) / n, 2),
        "curLoseStreak": cur,
        "maxLoseStreak": max(st_k) if st_k else 0,
        "reasonMix": dict(reasons),
        "firstDate": closed[0].get("buyDate"), "lastSell": closed[-1].get("sellDate"),
    }


def dev_vs(ref, live):
    n = live["n"]; pB = ref["winRate"] / 100.0; aB = ref["avgPct"]; sd = ref["sdPct"]
    seW = math.sqrt(max(pB * (1 - pB), 1e-9) / n)
    seA = sd / math.sqrt(n)
    zW = (live["winRate"] / 100.0 - pB) / seW
    zA = (live["avgPct"] - aB) / seA
    return {
        "zWin": round(zW, 2), "zAvg": round(zA, 2),
        "pWin": round(_p2(zW), 3), "pAvg": round(_p2(zA), 3),
        "bandWin": [round(max(0.0, pB - 1.96 * seW) * 100, 1), round(min(1.0, pB + 1.96 * seW) * 100, 1)],
        "bandAvg": [round(aB - 1.96 * seA, 2), round(aB + 1.96 * seA, 2)],
        "seWinPp": round(seW * 100, 2), "seAvgPp": round(seA, 2),
    }


def build(ledger, ref, source_name="ledger-new.json"):
    live = live_stats(ledger.get("closed", []))
    bt5 = ref["refs"]["bt5"]; bt6 = ref["refs"]["bt6"]
    ds5 = dev_vs(bt5, live) if live["n"] else None
    ds6 = dev_vs(bt6, live) if live["n"] else None
    n = live["n"]

    if n == 0:
        verdict = {"code": "collect", "label": "样本累计中", "text": "已结清 0 笔，暂无法比对回测。"}
        streak = {"cur": 0, "max": bt5["maxLoseStreak"], "ge3": bt5["streakGe3"], "ge5": bt5["streakGe5"],
                  "text": "回测历史最长 %d 连亏（3 连亏 %d 次、5 连亏 %d 次）" % (
                      bt5["maxLoseStreak"], bt5["streakGe3"], bt5["streakGe5"])}
    else:
        m = max(abs(ds5["zWin"]), abs(ds5["zAvg"]))
        if n < 8:
            code, label = "collect", "样本累计中"
        elif m < 1.0:
            code, label = "ok", "贴合"
        elif m < 2.0:
            code, label = "watch", "观察"
        else:
            code, label = "divergent", "偏离"
        direct = "贴合回测" if code == "ok" else ("轻微偏离，属正常波动" if code == "watch" else "显著偏离，需核查")
        if code == "collect":
            verdict_text = "已结清 %d 笔（<8 笔不做偏离判定）：胜率 %.1f%%、单笔均 %+.2f%%。样本太小，一切波动都可能。回测同规则 95%% 波动带：胜率 %.0f%%~%.0f%%、单笔均 %+.1f%%~%+.1f%%。" % (
                n, live["winRate"], live["avgPct"], ds5["bandWin"][0], ds5["bandWin"][1], ds5["bandAvg"][0], ds5["bandAvg"][1])
        else:
            verdict_text = "%s：已结清 %d 笔，胜率 %.1f%%（回测 %.1f%% ± %.1fpp），单笔均 %+.2f%%（回测 %+.2f%% ± %.2f%%）→ z=%.2f / %.2f（|z|<1 贴合、1~2 观察、≥2 偏离）。" % (
                direct, n, live["winRate"], bt5["winRate"], 1.96 * ds5["seWinPp"], live["avgPct"], bt5["avgPct"],
                1.96 * ds5["seAvgPp"], ds5["zWin"], ds5["zAvg"])
        verdict = {"code": code, "label": label, "text": verdict_text}
        cur = live["curLoseStreak"]
        over = cur > bt5["maxLoseStreak"]
        st_txt = "当前连亏 %d 笔；回测历史最长 %d 连亏，3 连亏出现过 %d 次、5 连亏 %d 次（共 %d 笔）" % (
            cur, bt5["maxLoseStreak"], bt5["streakGe3"], bt5["streakGe5"], bt5["n"])
        if cur >= 1:
            st_txt += " → " + ("已超过回测历史最长连亏，值得核查" if over else "属回测正常范围")
        else:
            st_txt += "；当前不在连亏中"
        streak = {"cur": cur, "max": bt5["maxLoseStreak"], "ge3": bt5["streakGe3"], "ge5": bt5["streakGe5"],
                  "over": over, "text": st_txt}

    out = {
        "schema": 1,
        "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "source": source_name,
        "asOf": ledger.get("asOf"),
        "rule": ref.get("rule"),
        "live": live,
        "refs": {
            "bt5": {k: bt5[k] for k in ("label", "n", "winRate", "avgPct", "medPct", "sdPct", "avgWinPct",
                                        "avgLossPct", "profitFactor", "avgHold", "maxLoseStreak", "tagMix")},
            "bt6": {k: bt6[k] for k in ("label", "n", "winRate", "avgPct", "medPct", "sdPct", "avgWinPct",
                                        "avgLossPct", "profitFactor", "avgHold", "maxLoseStreak", "tagMix")},
        },
        "ref": bt5,          # 主要对照（含 byYear / streak）
        "dev": {"bt5": ds5, "bt6": ds6},
        "verdict": verdict,
        "streak": streak,
        "notes": [
            "实盘口径 = 本页账本（%s）已结清记录；不含未平仓浮动，不含费用（价差口径）。" % source_name,
            ref.get("caliber") or "回测口径 = 同一规则 10:30 冲高回落 7%/1%（2020-01-02~2026-10-21，1290 笔，含费用）。",
            "样本 <20 笔时统计力很弱：95% 波动带内随便波动都属正常，不能凭连亏判定策略失效。",
        ],
    }
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ledger", default=os.path.join(HERE, "espv1-daily", "data", "ledger-new.json"))
    ap.add_argument("--ref", default=os.path.join(HERE, "espv1-daily", "data", "fit-bt-ref.json"))
    ap.add_argument("--out", default=os.path.join(HERE, "espv1-daily", "data", "fit-new.json"))
    ap.add_argument("--force", action="store_true", help="内容无变化也重写（默认不写，避免每日空提交）")
    a = ap.parse_args()
    ledger = json.load(io.open(a.ledger, encoding="utf-8"))
    ref = json.load(io.open(a.ref, encoding="utf-8"))
    out = build(ledger, ref, os.path.basename(a.ledger))
    # 去抖：除 generatedAt 外完全一致就不落盘（否则账本没变也会每天改时间戳 → 空提交刷屏）
    if (not a.force) and os.path.exists(a.out):
        try:
            old = json.load(io.open(a.out, encoding="utf-8"))
            strip = lambda d: {k: v for k, v in d.items() if k != "generatedAt"}
            if strip(old) == strip(out):
                print("[fit] 内容无变化，保留原文件（不写盘）")
                v = old.get("verdict", {})
                print("[fit] 现状：n=%d -> %s" % (old.get("live", {}).get("n", 0), v.get("label", "")))
                return
        except Exception:
            pass
    json.dump(out, io.open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    v = out["verdict"]; s = out["streak"]; l = out["live"]
    print("[fit] n=%d win=%.1f%% avg=%+.2f%% -> %s | %s" % (l["n"], l["winRate"], l["avgPct"], v["label"], v["text"]))
    print("[fit] %s" % s["text"])
    print("[fit] saved", a.out)


if __name__ == "__main__":
    main()
