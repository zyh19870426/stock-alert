# -*- coding: utf-8 -*-
"""ESP 板块过滤操作清单引擎（2026-12-31）
==============================================================================
定位：
  以「ESP 新版操作清单（冲高回落卖出版本，espv1_new_independent.py）」为基础，
  选股环节新增「板块涨停条件判定」（预注册规则 P1）：
     候选所属 L2 板块在选股日（数据日）的涨停家数 >= 7  →  跳过该候选，顺延下一名；
     阈值 7 来自 2026-12-31 14:10 盈利单/亏损单特征研究 + 15:00 2 槽引擎组合回测（P1），
     无新自由参数。其余参数（量比 1.5~10 降序、首板 lbc=1、成交额≥5000万、
     剔除 ST/退市、剔除机构票、创业板≤1只、slots=2）一律不动。

  卖出规则 = 与 ESP 新版完全一致：
     止损/回撤/跌停封死优先 → 冲高回落（T+1 起 10:30 后 5 分钟判定，最高涨幅≥7%
     且 5m 收盘 ≤ 最高×99% → 卖，下一根 5m 开盘价）→ 断板/到期。

板块涨停家数口径（与回测 T2 同源）：
  用引擎自己的日线涨停表（E.build_boards：收盘涨停，lbc>=1 含连板）按 L2 行业聚合；
  统计池 = 选股池（主板+创业板，60/00/30）+ 科创板（688/689，仅统计、不参与选股），
  含 ST、不含北交 —— 与 2026-12-31 回测数据（_qmt_store_20261230）同口径。
  行业映射：industry_l2.json（东财 EM2016，L2 中类，与 QMT 实盘观察字段同源）。
  科创板日线取不到时显式降级（kcMissing>0，plan.sectorDay.kcMissing 记录），不静默。

独立账本：
  espv1-daily/data/ledger-sec.json —— 首次从 ledger-new.json 复制（同起点、只读），
  之后独立滚动；espv1-daily/data/plan-sec.json 为对应清单。
  不写 plan.json / ledger.json / plan-new.json / ledger-new.json（其它引擎文件只读）。

用法：
  python espv1_sec_independent.py              # 刷新日线 + 算账本/清单
  python espv1_sec_independent.py --no-fetch   # 复用当日缓存（云端接在 ESP-V1 引擎后运行）
  python espv1_sec_independent.py --selftest   # 纯逻辑自测（无网络）
"""
import argparse
import copy
import datetime
import io
import json
import math
import os
import sys
import time
from collections import Counter

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import espv1_independent as E
import espv1_new_independent as N
from espv1_independent import (
    P, log, jsround, limit_pct, limit_up_cents, limit_down_cents,
    date_idx, _ledger_avail_c, weekdays_between, norm_sym,
)

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = E.DATA_DIR
PLAN_SEC = os.path.join(DATA_DIR, "plan-sec.json")
LEDGER_SEC = os.path.join(DATA_DIR, "ledger-sec.json")
LEDGER_NEW = os.path.join(DATA_DIR, "ledger-new.json")
LEDGER_V1 = os.path.join(DATA_DIR, "ledger.json")
IND_FILE = os.path.join(BASE, "industry_l2.json")

# ★预注册阈值（P1）：L2 板块涨停家数 >= 7 → 跳过该候选（顺延下一名）
SEC_ZT_THR = 7

# 回测参考（★2026-12-31 16:xx 更正口径）
#   本页引擎 = 冲高回落卖出 + P1 板块过滤；对照基准必须是「冲高回落版」= 424.76x
#   （2020-01-02~2026-10-21，2 槽 10 万，数据集 _qmt_store_2015.json + 5m 同源）
#   —— 此前误把「日线引擎（不含冲高回落）BASE 234.99x」标成冲高回落版基准，已更正。
#   日线引擎的 234.99x→337.85x（2026-12-30 数据集）只作「板块规则自身增量」的参考，
#   且换到同数据集 2020-01-02~2026-10-21 仅 244.66x→261.12x（+6.7%，回撤反而更高）。
BACKTEST_REF = {
    "label": "2槽引擎 10万 · 冲高回落版同数据集口径（2020-01-02~2026-10-21）",
    "rule": "P1：选股日所属 L2 板块涨停家数 ≥7 → 跳过该候选，顺延下一名",
    "base": {"label": "冲高回落版基准（T1030cont H7 D1）", "seg": "2020-01-02~2026-10-21",
             "finalX": 424.76, "returnPct": 42376.0, "maxDdPct": 28.68, "trades": 1290, "winRate": 47.52, "avgPnlPct": 1.38},
    "p1":   {"label": "冲高回落 + P1", "seg": "2020-01-02~2026-10-21",
             "finalX": 403.04, "returnPct": 40204.4, "maxDdPct": 35.64, "trades": 1290, "winRate": 48.0, "avgPnlPct": 1.375,
             "m5Miss": "191 对（基准 90 对）：P1 新换入票此前未抓 5m，少了冲高回落卖点 → 对 P1 偏低估约 8~14%（每触发一次平均 +0.78pp，每持仓日触发率 17.4%）；补 40 对后 422.94x / 403.53x，仍缺 51 vs 158 对"},
    "daily": {"label": "日线引擎（不含冲高回落）",
              "seg": "2020-01-02~2026-12-30", "baseX": 234.99, "baseDdPct": 46.94, "baseTrades": 1304,
              "p1X": 337.85, "p1DdPct": 39.37, "p1Trades": 1301,
              "seg2": "2020-01-02~2026-10-21（同冲高回落数据集）", "baseX2": 244.66, "baseDd2": 47.04, "p1X2": 261.12, "p1Dd2": 51.57},
    "caveat": "冲高回落版上 P1 未见增益：403.04x vs 基准 424.76x，且 5m 缺数对 P1 偏低估，修正后约与基准持平 → 只作影子观察，不作替换依据。日线引擎 234.99x→337.85x 是「不含冲高回落」口径，换到同数据集到 2026-10-21 仅 244.66x→261.12x（+6.7%，回撤 47.04→51.57）→ P1 增益对数据集/区间敏感。",
}


# ============================================================================
#  行业映射 / 科创板统计池
# ============================================================================
def load_l2():
    """{6位code: L2行业名}（industry_l2.json 值格式 'L1-L2-L3'）"""
    mp = {}
    if os.path.exists(IND_FILE):
        try:
            raw = json.load(io.open(IND_FILE, encoding="utf-8")) or {}
            for c, v in raw.items():
                ps = str(v).split("-")
                mp[str(c)[:6]] = ps[1] if len(ps) > 1 else ps[0]
        except Exception as e:
            log("[WARN] industry_l2.json 读取失败：%r" % e)
    return mp


def kc_pool():
    """科创板（688/689）股票列表 —— 仅用于板块涨停家数统计，不参与选股。"""
    fp = os.path.join(E.CACHE, "pool_kc.json")
    lst = None
    if os.path.exists(fp) and E._cache_fresh(fp):
        try:
            j = json.load(io.open(fp, encoding="utf-8"))
            if isinstance(j, list) and len(j) > 100:
                lst = j
        except Exception:
            pass
    if lst is None:
        try:
            sh = E.sina_node_list("sh_a")
            lst = [{"symbol": x["symbol"], "code": x["symbol"][2:], "name": x.get("name") or ""}
                   for x in sh if x["symbol"].startswith(("sh688", "sh689"))]
            if len(lst) > 100:
                with io.open(fp, "w", encoding="utf-8") as f:
                    json.dump(lst, f, ensure_ascii=False)
        except Exception as e:
            log("[WARN] 科创板列表取不到：%r（板块涨停家数降级为主板+创业板）" % e)
            lst = []
    return lst or []


def load_kc_stocks(kc, dates):
    """把科创板日线映射到选股池的统一日期轴（dates）——E.load_market 各自建日期轴会错位，
    这里显式按 dates 映射，保证 build_boards 的 lbc 与选股池同日对齐。返回 (stocks_kc, miss)。"""
    from concurrent.futures import ThreadPoolExecutor
    di = {d: i for i, d in enumerate(dates)}
    N = len(dates)
    got = {}

    def job(it):
        try:
            return it, E.sina_kline(it["symbol"])
        except Exception:
            return it, None

    with ThreadPoolExecutor(max_workers=8) as ex:
        for it, kl in ex.map(job, kc):
            if kl:
                got[it["symbol"]] = kl
    stocks = {}
    for sym, kl in got.items():
        code = sym[2:]
        c = [0] * N; o = [0] * N; h = [0] * N; l = [0] * N; v = [0.0] * N
        has = [False] * N
        for k in kl:
            t = di.get(k.get("day"))
            if t is None:
                continue
            o[t] = E.jsround(float(k["open"]) * 100)
            h[t] = E.jsround(float(k["high"]) * 100)
            l[t] = E.jsround(float(k["low"]) * 100)
            c[t] = E.jsround(float(k["close"]) * 100)
            v[t] = float(k.get("volume") or 0)
            has[t] = True
        stocks[code] = {"code": code, "sym": sym, "name": "", "c": c, "o": o, "h": h, "l": l,
                        "v": v, "has": has, "n": N}
    return stocks, len(kc) - len(got)


# ============================================================================
#  板块涨停家数统计（选股日 = 数据日）
# ============================================================================
def sector_stats(boards_day, L2):
    """按 L2 聚合当日涨停家数/首板家数。返回 (sec_zt, sec_fb, n_zt, n_fb, unmapped)。"""
    sec_zt, sec_fb = Counter(), Counter()
    n_zt = n_fb = unmapped = 0
    for b in boards_day:
        n_zt += 1
        if b.get("lbc") == 1:
            n_fb += 1
        l2 = L2.get(b["code"])
        if not l2:
            unmapped += 1
            continue
        sec_zt[l2] += 1
        if b.get("lbc") == 1:
            sec_fb[l2] += 1
    return sec_zt, sec_fb, n_zt, n_fb, unmapped


# ============================================================================
#  选股：全量候选（与 E.pick 同口径，不截断到 slots）+ 板块过滤顺延
# ============================================================================
def pick_all(boards, end, held_codes, jigou_set):
    """与 E.pick 完全同口径，仅去掉 [:slots] 截断 —— 用于「跳过扩散候选后顺延下一名」。"""
    cands = []
    for b in boards[end]:
        if not (P["minLbc"] < b["lbc"] < P["maxLbc"]):
            continue
        if b["code"] in held_codes:
            continue
        if E.is_st_or_delist(b.get("name")):
            continue
        if P.get("excludeGem") and b["code"][:3] in ("300", "301", "302"):
            continue
        if P["boardFilter"] == "main" and b["code"][:2] not in ("60", "00", "30"):
            continue
        if P["minAmount"] > 0 and b["amount"] < P["minAmount"]:
            continue
        ar = b.get("amtRatio")
        if ar is None or ar < P["minAmtRatio"] or ar > P["maxAmtRatio"]:
            continue
        cands.append(b)
    cands.sort(key=lambda x: (-(x.get("amtRatio") or -1e18), -x["amount"]))
    if P["excludeLhbJigou"]:
        cands = [b for b in cands if b["code"] not in jigou_set]
    kept, g = [], 0
    for b in cands:
        if b["code"][:3] in ("300", "301", "302"):
            if g < P["maxGem"]:
                g += 1
                kept.append(b)
        else:
            kept.append(b)
    return kept


def cand_obj(b, stocks, jigou, L2, sec_zt, sec_fb, n_fb, thr):
    """候选对象（结构同 ESP 新版 cand_out，加板块字段）。"""
    s = stocks.get(b["code"])
    prev_c = b["prevClose"]
    lu_c = limit_up_cents(b["code"], prev_c)
    nm = (s.get("name") if s else "") or ""
    has_st = ("ST" in nm.upper() or "退" in nm)
    l2 = L2.get(b["code"]) or "?"
    z = int(sec_zt.get(l2, 0))
    f_ = int(sec_fb.get(l2, 0))
    return {
        "code": b["code"], "sym": s["sym"] if s else norm_sym(b["code"]), "name": nm,
        "amtRatio": round(b["amtRatio"], 4) if b.get("amtRatio") else None,
        "amount": b["amount"], "amountYi": round(b["amount"] / 1e8, 2),
        "lbc": b["lbc"], "close": round(b["close"] / 100.0, 2),
        "prevClose": round(prev_c / 100.0, 2), "limitUp": round(lu_c / 100.0, 2),
        "limitDown": round(limit_down_cents(b["code"], prev_c) / 100.0, 2),
        "limitPct": limit_pct(b["code"]) * 100, "jigou": b["code"] in jigou,
        "nameHasST": has_st,
        "limitUpIf5": round(jsround(prev_c * 1.05) / 100.0, 2) if has_st else None,
        "secName": l2, "secZt": z, "secFb": f_,
        "secFbShare": round(f_ / float(n_fb) * 100.0, 2) if n_fb else None,
        "secSkipped": bool(z >= thr),
    }


# ============================================================================
#  账本（独立 ledger-sec.json；首次从 ledger-new.json 复制，同起点）
# ============================================================================
def load_ledger_sec():
    if os.path.exists(LEDGER_SEC):
        try:
            j = json.load(io.open(LEDGER_SEC, encoding="utf-8"))
            if isinstance(j, dict) and isinstance(j.get("closed"), list):
                return j
            log("[WARN] ledger-sec.json 结构异常，按首次重建")
        except Exception as e:
            log("[WARN] ledger-sec.json 读取失败：%r，按首次重建" % e)
    src = None
    for fp in (LEDGER_NEW, LEDGER_V1):
        if os.path.exists(fp):
            try:
                led = json.load(io.open(fp, encoding="utf-8"))
                if isinstance(led, dict) and isinstance(led.get("closed"), list):
                    src = fp
                    break
            except Exception:
                pass
    if src:
        led = copy.deepcopy(led)
        log("[初始化] 新账本复制 %s（只读，同起点）：asOf=%s 持仓%d 待买%d 已结%d"
            % (os.path.basename(src), led.get("asOf"), len(led.get("positions") or []),
               len(led.get("pending") or []), len(led.get("closed") or [])))
        led["startFrom"] = {"file": os.path.basename(src), "asOf": led.get("asOf"),
                            "note": "同起点复制：历史已结/持仓与来源账本一致；自本次数据日起按板块涨停过滤规则独立滚动"}
        return led
    return N.ledger_empty()


def save_ledger_sec(led):
    os.makedirs(DATA_DIR, exist_ok=True)
    with io.open(LEDGER_SEC, "w", encoding="utf-8", newline="\n") as f:
        json.dump(led, f, ensure_ascii=False, indent=1)


# ============================================================================
#  主流程
# ============================================================================
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-fetch", action="store_true", help="复用当日日线缓存（云端接在 ESP-V1 引擎后运行）")
    ap.add_argument("--out", default=PLAN_SEC)
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        return selftest()

    os.makedirs(E.CACHE, exist_ok=True)
    os.makedirs(DATA_DIR, exist_ok=True)
    t0 = time.time()
    log("== ESP 板块过滤操作清单引擎（冲高回落卖出 + 选股 L2 板块涨停>=%d 跳过顺延）==" % SEC_ZT_THR)

    log("[1/6] 股票池…")
    pool = E.stock_pool()
    log("     %d 只（主板+创业板）" % len(pool))
    log("[2/6] 日线（新浪）%s…" % ("复用缓存" if args.no_fetch else "刷新"))
    dates, stocks, missing = E.load_market(pool, fetch=not args.no_fetch)
    Nn = len(dates)
    if Nn == 0:
        log("[FAIL] 没有可用日线数据")
        return 2
    total_pool = len(pool)
    log("     %d 只有效 / 缺 %d 只；交易日 %d 天：%s ~ %s"
        % (len(stocks), missing, Nn, dates[0], dates[-1]))

    today_str = dates[-1]
    last_d = datetime.date.fromisoformat(today_str)
    target = E.next_trade_date(last_d) or last_d
    target_str = target.isoformat()

    log("[3/6] 涨停表 + 派生因子 + 闸门…")
    boards = E.build_boards(stocks, Nn)
    boards = E.enrich(boards, stocks)
    gate = E.compute_gate(stocks, boards, dates, Nn)
    log("     %s  zbMa=%.4f  premLag=%+.4f  连续命中=%d/%d  =>  %s"
        % (gate["date"], gate["zbMa"] or 0, gate["premLag"] or 0,
           gate["consecNow"], gate["needConsec"], "停手" if gate["paused"] else "放行"))

    # ---------- 板块涨停家数（数据日）：选股池 + 科创板 688 ----------
    log("[4/6] 板块涨停家数（L2，选股池+科创板）…")
    L2 = load_l2()
    kc = kc_pool()
    kc_stocks, kc_missing, kc_dates_ok = {}, len(kc), False
    if kc:
        try:
            kc_stocks, kc_missing = load_kc_stocks(kc, dates)
            kc_dates_ok = bool(kc_stocks)
        except Exception as e:
            log("     [WARN] 科创板日线拉取失败：%r，统计降级为主板+创业板" % e)
    kc_boards_day = []
    if kc_stocks:
        kc_boards = E.build_boards(kc_stocks, Nn)
        kc_boards_day = kc_boards[Nn - 1]
    sec_zt, sec_fb, n_zt, n_fb, unmapped = sector_stats(boards[Nn - 1] + kc_boards_day, L2)
    log("     数据日 %s：涨停 %d 家（首板 %d）｜科创板涨停 %d 只（池 %d 只，缺 %d）｜L2 映射缺失 %d"
        % (today_str, n_zt, n_fb, len(kc_boards_day), len(kc), kc_missing, unmapped))
    top_l2 = sorted(sec_zt.items(), key=lambda kv: (-kv[1], kv[0]))[:12]
    log("     板块涨停 TOP：" + "  ".join("%s=%d" % (k, v) for k, v in top_l2))

    # ---------- 选股（全量候选 → 板块过滤 → 顺延） ----------
    log("[5/6] 选股（P1：L2 板块涨停>=%d 跳过顺延）…" % SEC_ZT_THR)
    held = {c for c in E.load_positions().keys()}
    held_bare = {c.split(".")[0] for c in held}
    led = load_ledger_sec()
    held_bare |= {p.get("code") for p in (led.get("positions") or []) if p.get("code")}

    lhb_in_window, bj_now = E.lhb_window_ok()
    lhb_blocked = ""
    jigou, full = set(), []
    if not lhb_in_window:
        lhb_blocked = "未到 18:40 选股窗口（北京时间 %s）" % bj_now
    else:
        jigou, lhb_ok = E.lhb_jigou(today_str)
        if P["lhbFailClosed"] and not lhb_ok:
            lhb_blocked = "龙虎榜 %s 取不到（fail-closed）" % today_str
        else:
            full = pick_all(boards, Nn - 1, held_bare, jigou)

    trace_all = [cand_obj(b, stocks, jigou, L2, sec_zt, sec_fb, n_fb, SEC_ZT_THR) for b in full]
    for i, c in enumerate(trace_all):
        c["rank"] = i + 1
    kept_all = [c for c in trace_all if not c["secSkipped"]]
    skipped = [c for c in trace_all if c["secSkipped"]]
    cand_out = kept_all[:P["slots"]] if not gate.get("paused") else []
    log("     合格候选 %d 只：保留 %d / 板块扩散跳过 %d" % (len(trace_all), len(kept_all), len(skipped)))
    for c in trace_all[:10]:
        log("       #%d %s %s 量比%.2f %s 板块涨停%d %s"
            % (c["rank"], c["code"], c["name"], c.get("amtRatio") or 0, c["secName"], c["secZt"],
               "跳过" if c["secSkipped"] else ("入选" if c in cand_out else "保留(名额外)")))

    # ---------- 账本滚动（冲高回落卖出，逻辑复用 espv1_new_independent.roll_ledger_new） ----------
    log("[6/6] 账本滚动（冲高回落卖出）…")
    pos_codes = [p.get("code") for p in (led.get("positions") or [])
                 if p.get("code") and str(p.get("buyDate") or p.get("entryDate") or "") < today_str]
    m5map, m5miss = {}, {}
    if pos_codes:
        m5map, m5miss = N.build_m5map(pos_codes, today_str, stocks, dates, Nn)
        log("     5m 冲高回落数据（%s）：取到 %d 只 / 缺 %d 只 %s"
            % (today_str, len(m5map), len(m5miss),
               ("· " + json.dumps(m5miss, ensure_ascii=False)) if m5miss else ""))
    init_cash = E.INIT_CASH
    positions, led_events = N.roll_ledger_new(led, cand_out, dates, stocks, Nn,
                                              today_str, target_str, init_cash, m5map=m5map)
    save_ledger_sec(led)
    for ev in led_events:
        log("     [板块账本] " + ev)

    # ---------- 组装 plan-sec.json ----------
    plan = {
        "schema": 2,
        "generator": "espv1_sec_independent.py",
        "generatedAt": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "elapsedSec": round(time.time() - t0, 1),
        "dataDate": today_str,
        "targetDate": target_str,
        "today": datetime.date.today().isoformat(),
        "independence": {
            "kline": "sina", "quotePage": "sina(hq.sinajs.cn)", "lhb": "eastmoney",
            "sector": "industry_l2.json(EM2016 L2) + 引擎日线涨停表(主板+创业板+科创板688)",
            "positions": "sim ledger-sec (待买成功买入推演, 成本=买入日开盘价)",
            "qmt": "not-used",
        },
        "lhbWindow": {"bjNow": bj_now, "ok": not lhb_blocked, "start": "18:40", "end": "23:59", "blocked": lhb_blocked},
        "dataHealth": {
            "fresh": E.STATS["fresh"], "fromCache": E.STATS["cache"], "failed": E.STATS["fail"],
            "poolTotal": total_pool,
            "failRate": round(E.STATS["fail"] / total_pool, 5) if total_pool else 0,
            "kcPool": len(kc), "kcMissing": kc_missing, "kcDatesOk": kc_dates_ok,
            "level": "ok" if (E.STATS["cache"] + E.STATS["fail"] + kc_missing) == 0 else "warn",
        },
        "params": {
            "stopLossPct": P["stopLossPct"], "trailPct": P["trailPct"],
            "maxHoldDays": P["maxHoldDays"], "exitMode": P["exitMode"],
            "slots": P["slots"], "maxGem": P["maxGem"], "minAmtRatio": P["minAmtRatio"],
            "maxAmtRatio": P["maxAmtRatio"], "minAmount": P["minAmount"],
            "capPct": P.get("capPct"), "allocMode": "dynamic",
            "pull": {"T": N.PULL_T, "H": N.PULL_H, "D": N.PULL_D},
            "sectorZtThr": SEC_ZT_THR,
        },
        "gate": gate,
        "candidates": cand_out,
        "candidatesAll": kept_all[:20],
        "sectorSkipped": skipped[:20],
        "pickTrace": trace_all[:15],
        "sectorRule": {
            "id": "P1", "name": "L2板块涨停≥%d 跳过顺延" % SEC_ZT_THR, "threshold": SEC_ZT_THR,
            "desc": "选股日（数据日）候选所属 L2 行业涨停家数 ≥ %d → 跳过该候选，按原量比降序顺延下一名" % SEC_ZT_THR,
            "l2Source": "industry_l2.json（东财 EM2016 L2 中类，与 QMT 实盘观察字段同源）",
            "ztSource": "引擎日线涨停表（收盘涨停 lbc>=1）：主板+创业板+科创板688/689，含 ST，不含北交",
            "sameAsBacktest": "与 2026-12-31 回测 T2 口径同源（_qmt_store 全市场日线涨停表按 L2 聚合）",
        },
        "sectorDay": {
            "date": today_str, "nZt": n_zt, "nFb": n_fb,
            "kcZt": len(kc_boards_day), "kcPool": len(kc), "kcMissing": kc_missing,
            "unmapped": unmapped,
            "top": [{"secName": k, "zt": v, "fb": int(sec_fb.get(k, 0))} for k, v in top_l2],
        },
        "backtestRef": BACKTEST_REF,
        "positions": positions,
        "ledger": {
            "asOf": led.get("asOf"),
            "pending": led.get("pending") or [],
            "closed": (led.get("closed") or [])[-20:],
            "events": led_events,
            "buyBasis": "买入日开盘价（假设待买全部成功买入）",
            "allocMode": "dynamic-compound",
            "initCash": round(init_cash, 2),
            "availCash": round(_ledger_avail_c(led, init_cash) / 100.0, 2),
            "budget": "可用资金 ÷ 待买只数（动态复利；容量限额除外全额买入）",
            "variant": "sec-pull",
            "startFrom": led.get("startFrom"),
        },
        "variant": {
            "id": "esp-sec-pull",
            "name": "ESP板块过滤操作清单（冲高回落卖出 + 板块涨停条件）",
            "base": "espv1_new_independent.py（冲高回落卖出版本）",
            "pickDiff": "选股新增 P1：候选所属 L2 板块涨停家数 ≥ %d → 跳过，顺延下一名" % SEC_ZT_THR,
            "exitDiff": "与冲高回落卖出版本完全一致（止损/回撤/跌停封死优先 → 冲高回落 → 断板/到期）",
            "pull": {"T": N.PULL_T, "H": N.PULL_H, "D": N.PULL_D},
        },
        "pullHealth": {
            "dataDay": today_str, "need": sorted(pos_codes),
            "ok": sorted(m5map.keys()), "missing": m5miss,
        },
        "caliber": {
            "stop": "止损 = 成本 × (1-20%)，jsround 到分",
            "trail": "回撤 = 高水位 × (1-20%)，高水位含当日最高价",
            "exit": "断板即出；持有满 20 日卖出；T+1 起 10:30 后每 5 分钟，最高涨幅≥7% 且自最高回落≥1% → 冲高回落卖出",
            "gate": "主板炸板率10日均≥43% 且 首板5日溢价(10日窗)≤-0.8% 且连续5日 → 次日不开新仓",
            "pick": "首板(lbc=1) + 剔除ST/退市 + 量比1.5~10.0 + 成交额≥5000万 + 剔除机构票 + 创业板≤1只；★板块过滤：所属 L2 板块涨停家数≥7 跳过顺延",
            "pull": "10:30 起 / 最高涨幅≥7%（相对昨收）/ 自当日最高回落≥1%（5 分钟收盘）；卖价=下一根 5m 开盘价",
            "sector": "L2 板块涨停家数 = 数据日收盘涨停家数（主板+创业板+科创板688，含ST，不含北交），按 industry_l2.json 聚合",
        },
        "notes": [
            "★板块过滤版：以冲高回落卖出版本为基础，选股新增 P1（L2 板块涨停家数≥%d 跳过顺延）；其余参数与卖出规则完全一致" % SEC_ZT_THR,
            "账本独立（ledger-sec.json）：首次从 ledger-new.json 同起点复制（历史已结/持仓一致），自本数据日起按板块规则独立滚动",
            "持仓为模拟账本推演（待买按买入日开盘价假设买入、逐日按规则滚动），与真实持仓/QMT 无关",
            "★P1 为影子盘观察规则（2026-12-31 回测：全段 337.85x/DD39.37% vs 基准 234.99x/DD46.94%，但分年 4 好 3 差、安慰剂仅排 13/13）——不直接替换生产，先观察 3~6 个月",
        ],
    }
    if m5miss:
        plan["notes"].append("★5m 数据缺失（当日不触发冲高回落，按原规则）：" + json.dumps(m5miss, ensure_ascii=False))
    if kc_missing or not kc_dates_ok:
        plan["notes"].append("★科创板日线缺失 %d 只（板块涨停家数口径降级为主板+创业板，见 dataHealth.kcMissing）" % kc_missing)

    # 护栏：无候选且只是窗口未到 => 不覆盖已有含候选的清单
    if not cand_out and lhb_blocked and os.path.exists(args.out):
        try:
            prev = json.load(io.open(args.out, encoding="utf-8"))
        except Exception:
            prev = None
        if prev and prev.get("candidates") and str(prev.get("dataDate")) >= today_str:
            log("[护栏] 本次因「%s」无候选；已有清单 dataDate=%s 含 %d 只候选，保留不覆盖。"
                % (lhb_blocked, prev.get("dataDate"), len(prev["candidates"])))
            return 0

    with io.open(args.out, "w", encoding="utf-8", newline="\n") as f:
        json.dump(plan, f, ensure_ascii=False, indent=1)

    log("")
    log("已生成 %s（生成器 espv1_sec_independent.py）" % args.out)
    log("  数据日 %s → 目标交易日 %s" % (today_str, target_str))
    log("  闸门 %s  候选 %d 只（板块跳过 %d 只）  持仓 %d 只  已结 %d 笔  可用 %.2f 元"
        % ("停手" if gate.get("paused") else "放行", len(cand_out), len(skipped), len(positions),
           len(led.get("closed") or []), _ledger_avail_c(led, init_cash) / 100.0))
    for c in cand_out:
        log("    候选 %s %s 量比%.2f 额%.2f亿 板块[%s]涨停%d家"
            % (c["code"], c.get("name") or "", c.get("amtRatio") or 0, c.get("amountYi") or 0,
               c.get("secName"), c.get("secZt") or 0))
    for p in positions:
        log("    持仓 %s %s %d股 成本%.2f 止损%.2f 回撤%.2f 高水位%.2f"
            % (p["code"], p.get("name") or "", p["shares"], p.get("cost") or 0,
               p.get("stop") or 0, p.get("trail") or 0, p.get("highWater") or 0))
    log("总耗时 %.1fs" % (time.time() - t0))
    return 0


# ============================================================================
#  自测（无网络）
# ============================================================================
def selftest():
    ok = 0; bad = 0
    def chk(name, got, want):
        nonlocal ok, bad
        if got == want:
            ok += 1; print("  PASS %s" % name)
        else:
            bad += 1; print("  FAIL %s got=%r want=%r" % (name, got, want))

    # 1) 板块统计：zt 含连板、fb 只算首板、未映射单列
    L2 = {"600001": "A", "600002": "A", "600003": "A", "600004": "B", "600005": "B", "600006": "A"}
    day = [{"code": "600001", "lbc": 1}, {"code": "600002", "lbc": 1}, {"code": "600003", "lbc": 2},
           {"code": "600004", "lbc": 1}, {"code": "600005", "lbc": 1}, {"code": "600006", "lbc": 1},
           {"code": "600099", "lbc": 1}]
    zt, fb, n_zt, n_fb, unm = sector_stats(day, L2)
    chk("板块涨停家数 A=4/B=2", (zt["A"], zt["B"]), (4, 2))
    chk("首板家数 A=3/B=2", (fb["A"], fb["B"]), (3, 2))
    chk("全市场 n_zt/n_fb/unmapped", (n_zt, n_fb, unm), (7, 6, 1))

    # 2) pick_all：过滤/排序/顺延/板块跳过
    stocks = {}
    def mk(code, amtRatio, amount, lbc=1):
        return {"code": code, "lbc": lbc, "close": 1100, "prevClose": 1000, "open": 1000, "high": 1100,
                "low": 1000, "amount": amount, "amtRatio": amtRatio, "name": "测试" + code}
    boards_day = [mk("600001", 3.0, 8e7), mk("600002", 5.0, 9e7), mk("600003", 4.0, 1e8),
                  mk("300001", 6.0, 1e8), mk("300002", 7.0, 1e8), mk("600004", 2.0, 6e7),
                  mk("600005", 1.2, 1e8)]
    bd = [boards_day]
    full = pick_all(bd, 0, set(), set())
    chk("pick_all 排序(量比降序)+创业板只留1只",
        [b["code"] for b in full], ["300002", "600002", "600003", "600001", "600004"])
    chk("pick_all maxGem=1 只留1只创业板", sum(1 for b in full if b["code"].startswith("300")), 1)
    chk("pick_all 量比下限过滤(600005)", "600005" not in [b["code"] for b in full], True)

    L2b = {"300002": "热门", "600002": "热门", "600006": "热门",
           "600003": "普通", "600001": "普通", "600004": "普通"}
    zt2, fb2, n_zt2, n_fb2, _ = sector_stats(
        [{"code": "300002", "lbc": 1}, {"code": "600002", "lbc": 1}, {"code": "600006", "lbc": 2}], L2b)
    chk("热门板块涨停=3/首板=2/全市场=3", (zt2["热门"], fb2["热门"], n_zt2, n_fb2), (3, 2, 3, 2))
    tr = [cand_obj(b, stocks, set(), L2b, zt2, fb2, n_fb2, 7) for b in full]
    chk("阈值7 时无跳过", [c["secSkipped"] for c in tr], [False] * len(tr))
    tr2 = [cand_obj(b, stocks, set(), L2b, zt2, fb2, n_fb2, 3) for b in full]
    kept2 = [c for c in tr2 if not c["secSkipped"]]
    chk("阈值3 跳过热门 300002/600002", [c["code"] for c in tr2 if c["secSkipped"]], ["300002", "600002"])
    chk("顺延后第一名为 600003", kept2[0]["code"], "600003")
    chk("secFbShare = 板块首板/全市场首板", round(tr[0]["secFbShare"], 2), 100.0)

    # 3) 账本独立：不覆盖 ledger-new.json（只验证路径不同）
    chk("账本路径独立", LEDGER_SEC != LEDGER_NEW and PLAN_SEC != os.path.join(DATA_DIR, "plan-new.json"), True)

    print("selftest: %d pass / %d fail" % (ok, bad))
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
