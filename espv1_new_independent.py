# -*- coding: utf-8 -*-
"""ESP 新版操作清单引擎（2026-12-27）
==============================================================================
定位：
  与 ESP-V1 独立引擎（espv1_independent.py）完全共用同一套「股票池 / 日线 / 闸门 / 环境 / 选股」
  ——直接 import espv1_independent 调它的函数，不复制逻辑、不修改 ESP-V1 的任何文件与输出。
  唯一差异：卖出规则增加「冲高回落」分支（QMT 模拟盘 ESP.py 2026-12-26 20:10 版：
  10:30 起每根 5 分钟 K 线走完判一次；当日至今最高涨幅 >= 7%（相对昨收）
  且 该 5 分钟收盘 <= 当日至今最高 × (1 - 1%)  =>  卖出。
  卖价 = 触发 bar 的下一根 5m 开盘价（最后一根用收盘价）—— 与回测 wrapper run_rules.py 同口径）。
  该分支仅 T+1 起生效，且排在「止损 / 回撤 / 跌停封死」之后、「断板 / 到期」之前。

独立账本：
  espv1-daily/data/ledger-new.json —— 首次运行从 ESP-V1 的 ledger.json 复制一份（同一起点），
  之后独立滚动；espv1-daily/data/plan-new.json 为对应清单。
  不写 plan.json / ledger.json / positions.json（ESP-V1 的任何文件只读）。

5m 数据：
  新浪 quotes.sina.cn getKLineData scale=5 datalen=1023（每交易日 48 根，含 10:30 之后）。
  用当日日线收盘价与 5m 末根收盘价的比值做比例校正（前复权口径差异，同 run_rules.py）。
  数据缺失/不完整 => 当日不触发冲高回落（按 ESP-V1 原卖出规则），并在 plan.pullHealth/notes 显式记录。

用法：
  python espv1_new_independent.py              # 刷新日线 + 算新账本/清单
  python espv1_new_independent.py --no-fetch   # 复用当日缓存（云端接在 ESP-V1 引擎后运行用）
  python espv1_new_independent.py --selftest   # 纯逻辑自测（无网络）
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

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import espv1_independent as E
from espv1_independent import (
    P, log, jsround, limit_pct, limit_up_cents, limit_down_cents,
    date_idx, _ledger_avail_c, weekdays_between, norm_sym,
)

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = E.DATA_DIR
PLAN_NEW = os.path.join(DATA_DIR, "plan-new.json")
LEDGER_NEW = os.path.join(DATA_DIR, "ledger-new.json")

# ★冲高回落参数（QMT ESP.py 2026-12-26：QMT_PULL_T/H/D；改策略时同步）
PULL_T = "1030"      # 判定起点（5 分钟 K 线结束时刻 10:30 起）
PULL_H = 0.07        # 当日至今最高涨幅门槛（相对昨收）
PULL_D = 0.01        # 自当日最高回落门槛

SINA_M5 = ("https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
           "?symbol=%s&scale=5&ma=no&datalen=1023")


# ============================================================================
#  冲高回落判定（与回测 work/run_rules.py find_trigger 同口径）
# ============================================================================
def pull_trigger(bars, prev_c):
    """bars = 当日 5 分钟 K 线 [[hhmm, o, h, l, c], ...]（单位：分，已校正）。
    返回 {"bar": 触发bar, "dayHigh": 当日至今最高(分), "triggerPx": 卖价(分)} 或 None。
    条件：10:30 起；当日至今最高/昨收-1 >= 7%；该 bar 收盘 <= 当日至今最高×(1-1%)。
    卖价：触发 bar 的下一根 5m 开盘价（最后一根用其收盘价）。"""
    if not bars or not prev_c or prev_c <= 0:
        return None
    hi = 0.0
    n = len(bars)
    for i in range(n):
        hh, _o, h, _l, c = bars[i]
        if h > hi:
            hi = h
        if hh < PULL_T:
            continue
        if hi / float(prev_c) - 1.0 >= PULL_H - 1e-9 and c <= hi * (1.0 - PULL_D) + 1e-9:
            px = bars[i + 1][1] if i + 1 < n else bars[i][4]
            return {"bar": hh, "dayHigh": hi, "triggerPx": px}
    return None


def m5_fetch(sym, day):
    """新浪 5 分钟 K 线（取该日所有 bar）。返回 (rows, err)。"""
    j = E.http_json(SINA_M5 % sym, headers=E.UA, tries=3, timeout=20)
    if not isinstance(j, list) or not j:
        return None, "no_data"
    rows = []
    for b in j:
        d = str(b.get("day") or "")
        if d[:10] != day:
            continue
        try:
            rows.append([d[11:13] + d[14:16], float(b["open"]), float(b["high"]),
                         float(b["low"]), float(b["close"])])
        except Exception:
            continue
    if len(rows) < 40:
        return None, "bars=%d<40" % len(rows)
    return rows, None


def build_m5map(codes, day, stocks, dates, N):
    """{code: 当日 5m bars(分)} + 缺失明细 {code: reason}。"""
    m5map, miss = {}, {}
    ti = date_idx(dates, day)
    for code in codes:
        s = stocks.get(code)
        if not s:
            miss[code] = "no_daily"
            continue
        sym = s.get("sym") or norm_sym(code)
        rows, err = m5_fetch(sym, day)
        if not rows:
            miss[code] = err or "empty"
            continue
        dc = s["c"][ti] if (ti is not None and ti < N and s["has"][ti]) else 0
        last = rows[-1][4]
        ratio = (float(dc) / (last * 100.0)) if (dc and last > 0) else 1.0
        m5map[code] = [[r[0]] + [v * 100.0 * ratio for v in r[1:5]] for r in rows]
    return m5map, miss


# ============================================================================
#  账本（独立 ledger-new.json；首次从 ledger.json 复制）
# ============================================================================
def ledger_empty():
    return {"schema": 1, "asOf": "", "positions": [], "pending": [], "closed": []}


def load_ledger_new():
    if os.path.exists(LEDGER_NEW):
        try:
            j = json.load(io.open(LEDGER_NEW, encoding="utf-8"))
            if isinstance(j, dict) and isinstance(j.get("closed"), list):
                return j
            log("[WARN] ledger-new.json 结构异常，按首次重建")
        except Exception as e:
            log("[WARN] ledger-new.json 读取失败：%r，按首次重建" % e)
    # 首次：同一起点 —— 从 ESP-V1 当前账本复制（只读，不改 ledger.json）
    led = copy.deepcopy(E.load_ledger())
    if not led:
        led = ledger_empty()
    log("[初始化] 新账本复制 ESP-V1 当前账本（只读）：asOf=%s 持仓%d 待买%d 已结%d"
        % (led.get("asOf"), len(led.get("positions") or []),
           len(led.get("pending") or []), len(led.get("closed") or [])))
    return led


def save_ledger_new(led):
    os.makedirs(DATA_DIR, exist_ok=True)
    with io.open(LEDGER_NEW, "w", encoding="utf-8", newline="\n") as f:
        json.dump(led, f, ensure_ascii=False, indent=1)


def roll_ledger_new(led, cand_out, dates, stocks, N, today_str, target_str, init_cash, m5map=None):
    """把账本推进到数据日 today_str。
    1) pending 里 buyDate<=today 的按买入日开盘价买入；2) 持仓按当日收盘判定；
    3) 卖出移入 closed；4) 本次候选写入 pending（buyDate=target）。
    买入预算：动态复利（与 ESP-V1 同式）。
    ★新版差异：m5map={code: 当日 5 分钟 bars}；T+1 起 10:30 后「冲高回落」触发优先于断板/到期
      （止损/回撤/跌停封死仍优先，顺序同回测 wrapper）。
    return (positions_out, events)
    """
    events = []
    buy_date = today_str
    E.sanitize_pending(led, events)

    # ---- 1) 买入：上次 pending 中 buyDate <= 数据日的 ----
    still_pending = []
    held_codes = {p["code"] for p in led["positions"]}
    closed_buys = {(c["code"], c["buyDate"]) for c in led["closed"]}

    # ★2026-12-24 动态复利分配（与 QMT s3_auction_entry/_slot_budgets 同源）：
    #   n = min(空闲名额, 今日待买只数)；可用现金按 n 等分（向下取整到分），逐只递减排。
    #   遇一字板/无开盘价弃买时，只保留该只已分配额，不重新分配给其它票（与 QMT 一致）。
    due = [b for b in led["pending"]
           if (b.get("buyDate") or "") and (b.get("buyDate") or "") <= buy_date
           and b["code"] not in held_codes
           and (b["code"], b.get("buyDate") or "") not in closed_buys]
    free_slots = max(0, int(P["slots"]) - len(led["positions"]))
    n_alloc = min(free_slots, len(due))
    alloc_c = {}
    if n_alloc > 0:
        left_c = _ledger_avail_c(led, init_cash)
        for i, b in enumerate(due[:n_alloc]):
            b_c = int(left_c // (n_alloc - i))
            alloc_c[id(b)] = b_c
            left_c -= b_c
        log("     [分配] 动态复利：可用 %.2f 元 ÷ 待买 %d 只（空闲名额 %d）=> %s"
            % (_ledger_avail_c(led, init_cash) / 100.0, n_alloc, free_slots,
               " / ".join("%s %.2f元" % (b["code"], alloc_c[id(b)] / 100.0)
                          for b in due[:n_alloc])))

    for b in led["pending"]:
        bd = b.get("buyDate") or ""
        already = (b["code"] in held_codes) or ((b["code"], bd) in closed_buys)
        if not bd or bd > buy_date or already:
            if already:
                events.append("跳过重复买入 %s（已在持仓/历史）" % b["code"])
            else:
                still_pending.append(b)   # 还没到买入日，保留
            continue
        s = stocks.get(b["code"])
        ti = date_idx(dates, bd)
        # ★必须精确落在买入日 bar 上，严禁回退取上一交易日开盘价
        if ti is None or ti >= len(dates) or dates[ti] != bd:
            events.append("%s 买入日 %s 不在行情交易日序列，保留待买（不回退取价）" % (b["code"], bd))
            still_pending.append(b)
            continue
        op = None
        if s and ti is not None and ti < len(s["o"]) and s["has"][ti]:
            op = s["o"][ti]
        if not op or op <= 0:
            events.append("%s 买入日 %s 无开盘价，本次不买入（保留待买）" % (b["code"], bd))
            still_pending.append(b)
            continue
        # ★2026-12-08 用户定案：一字板弃买。开盘价=当日涨停价时实盘买不到，
        #   账本与页面必须同口径弃买，否则今天页面不买、明天账本补买，总收益会跳一笔。
        prev_c = (s["c"][ti - 1] if (s and ti is not None and ti >= 1 and s["has"][ti - 1]) else 0)
        lu_open = limit_up_cents(b["code"], prev_c)
        if lu_open > 0 and op >= lu_open - 1:
            events.append("弃买 %s %s：%s 开盘 %.2f = 涨停 %.2f（一字板买不到）"
                          % (b["code"], b.get("name") or "", bd, op / 100.0, lu_open / 100.0))
            continue
        cost = op / 100.0
        hi = op
        if s and ti is not None:
            seg = [s["h"][k] for k in range(ti, min(N, len(s["h"]))) if s["has"][k] and s["h"][k] > 0]
            if seg:
                hi = max(seg)
        if id(b) not in alloc_c:
            events.append("%s 名额已满（%d/%d），不买入" % (b["code"], len(led["positions"]),
                                                       int(P["slots"])))
            continue
        budget_c = alloc_c[id(b)]
        # ★2026-12-12：容量约束，与 QMT ESP.py _cap_by_pick_amount 同源。
        #   单笔买入金额 ≤ 选股日成交额 × capPct；缺 amount（旧清单）fail-open。
        eff_c = budget_c
        cap_hit = False
        _cap_pct = P.get("capPct") or 0
        _pick_amt = b.get("amount") or 0
        if _cap_pct > 0 and _pick_amt > 0:
            cap_c = int(math.floor(float(_pick_amt) * _cap_pct * 100))
            if cap_c < eff_c:
                eff_c = max(cap_c, 0)
                cap_hit = True
        shares = int(eff_c // (op * 100)) * 100 if op > 0 else 0
        if shares < 100:
            events.append("弃买 %s %s：预算 %.2f 元买不起 100 股（%.2f/股）"
                          % (b["code"], b.get("name") or "", eff_c / 100.0, cost))
            continue
        led["positions"].append({
            "code": b["code"], "name": b.get("name") or "",
            "buyDate": bd, "buyPrice": round(cost, 2), "cost": round(cost, 2),
            "shares": shares, "highWater": round(hi / 100.0, 2),
            "signalDate": b.get("signalDate") or "", "auto": True,
        })
        held_codes.add(b["code"])
        events.append("买入 %s %s：%s 开盘 %.2f × %d股（预算 %.2f%s，占 %.2f%%）" %
                      (b["code"], b.get("name") or "", bd, cost, shares,
                       eff_c / 100.0, "·容量限额截断" if cap_hit else "",
                       eff_c / 100.0 / max(budget_c / 100.0, 0.01) * 100))
    led["pending"] = still_pending

    # ---- 2) 持仓判定：以数据日 today_str 收盘价对齐 QMT 卖出顺序 ----
    keep = []
    ti = date_idx(dates, buy_date)
    for p in led["positions"]:
        code = p["code"]
        s = stocks.get(code)
        cost_c = jsround(float(p["cost"]) * 100)
        hw_c = jsround(float(p.get("highWater") or p["cost"]) * 100)
        stop_c = jsround(cost_c * (1 - P["stopLossPct"] / 100.0))
        trail_c = jsround(hw_c * (1 - P["trailPct"] / 100.0))
        held_days = weekdays_between(p.get("buyDate"), buy_date)
        if held_days is None:
            held_days = 0
        r = {"code": code, "name": p.get("name") or "", "buyDate": p.get("buyDate"),
             "cost": round(cost_c / 100.0, 2), "shares": p.get("shares", 0),
             "highWater": round(hw_c / 100.0, 2), "heldDays": held_days,
             "stop": round(stop_c / 100.0, 2), "trail": round(trail_c / 100.0, 2),
             "limitPct": limit_pct(code) * 100, "maxHoldDays": P["maxHoldDays"],
             "sellable": held_days >= 1, "source": "ledger"}
        reason = ""
        close_c = None
        sell_c = None          # ★成交价：止损/回撤按触发线价，跳空按开盘价，断板/到期按收盘价
        if s and ti is not None and ti < N and s["has"][ti]:
            close_c = s["c"][ti]
            open_c = s["o"][ti] if ti < len(s["o"]) else 0
            high_c = s["h"][ti] if ti < len(s["h"]) else 0
            low_c = s["l"][ti] if ti < len(s["l"]) else 0
            hw_before = hw_c    # ★回撤线用「昨日高水位」，当日新高另算日内回落（本体 trailIntraday）
            # 更新高水位（含当日最高），供下一交易日使用
            if high_c > hw_c:
                hw_c = high_c
                r["highWater"] = round(hw_c / 100.0, 2)
                # ★2026-12-10 修：高水位必须写回账本。原先只更新局部 hw_c 与输出 r，
                #   p["highWater"] 永远停在买入日的最高价 ⇒ 次日回撤线一成不变，
                #   持仓涨上去后的回撤保护形同虚设（华翔 12-08 高 19.18、12-09 高 21.00 未写入）。
                p["highWater"] = round(hw_c / 100.0, 2)
            trail_c = jsround(hw_before * (1 - P["trailPct"] / 100.0))
            r["trail"] = round(trail_c / 100.0, 2)
            prev_c = s["c"][ti - 1] if ti >= 1 and s["has"][ti - 1] else 0
            lu_c = limit_up_cents(code, prev_c)
            ld_c = limit_down_cents(code, prev_c)
            # ★严格照 ESP-V1 本体 exit_decision 顺序（不可调换）：
            #   ①开盘跌停封死→顺延 ②开盘跳空止损(按开盘价) ③开盘跳空回撤(按开盘价)
            #   ④盘中最低价触止损/回撤(按触发线价) ⑤日内创新高回落(按回落线价)
            #   ⑥断板 ⑦到期（⑥⑦按收盘价且需 held_days>=1）
            # ★2026-12-08 用户定案：跌停封死一律顺延，不限持有天数。
            if open_c and ld_c > 0 and open_c <= ld_c and abs(open_c - ld_c) <= 5:
                r["state"] = "limitdown"
                events.append("%s %s 开盘跌停封死（%.2f），今日卖不出，顺延下一交易日"
                              % (code, p.get("name") or "", open_c / 100.0))
            elif not (close_c <= ld_c and ld_c > 0 and abs(close_c - ld_c) <= 5):
                # 收盘也封死跌停 → 卖不出（覆盖盘中曾触线后跌停的边界）
                if open_c and stop_c and open_c <= stop_c:
                    reason, sell_c = "止损", open_c
                elif open_c and trail_c and open_c <= trail_c:
                    reason, sell_c = "回撤", open_c
                elif low_c and stop_c and low_c <= stop_c and low_c <= trail_c and trail_c > 0:
                    reason, sell_c = "止损", min(stop_c, trail_c)
                elif low_c and stop_c and low_c <= stop_c:
                    reason, sell_c = "止损", stop_c
                elif low_c and trail_c and low_c <= trail_c:
                    reason, sell_c = "回撤", trail_c
                # ★2026-12-10 修：原写法把「⑥断板 ⑦到期」接在上面的 elif 链末尾，一旦当日创新高
                #   （high_c > hw_before）就命中 trailIntraday 那一档，即使没跌破回落线也会
                #   **短路掉**⑥⑦ —— 结果「当天创过新高的票永远不判断板/到期」。
                #   实测：华翔股份 603112 持有 12-08→12-09（收 19.92、涨停 21.10）本该断板卖出，
                #   因 12-09 最高 21.00 创新高被吞，账本不卖、页面按实时行情却判卖 → 两边打架。
                #   改法：⑤ 只负责「跌破回落线」，不命中必须继续判⑥⑦（本体顺序不变）。
                if reason == "" and P.get("trailIntraday") and high_c > hw_before and trail_c > 0:
                    trail1_c = jsround(high_c * (1 - P["trailPct"] / 100.0))
                    if low_c and low_c <= trail1_c and trail1_c > trail_c:
                        reason, sell_c = "回撤", trail1_c
                if reason == "":
                    if held_days >= 1 and lu_c > 0 and abs(close_c - lu_c) <= 5:
                        r["state"] = "sealed"          # 收盘封板 → 继续持有
                    elif held_days >= 1 and lu_c > 0 and close_c < lu_c:
                        reason, sell_c = "断板", close_c
                    elif held_days >= P["maxHoldDays"]:
                        reason, sell_c = "到期", close_c
                    else:
                        r["state"] = "hold" if held_days >= 1 else "new"
                # ★2026-12-27 新版：冲高回落卖出（T+1 起 10:30 后 5 分钟判定；优先于断板/到期；
                #   止损/回撤/跌停封死仍优先 —— 与 QMT 模拟盘 ESP.py 2026-12-26 及回测 wrapper 同口径）
                if reason in ("", "断板", "到期") and held_days >= 1:
                    _bars = (m5map or {}).get(code)
                    _tr = pull_trigger(_bars, prev_c) if _bars else None
                    if _tr:
                        _px = _tr["triggerPx"]
                        if lu_c > 0:
                            _px = min(_px, lu_c)
                        if ld_c > 0:
                            _px = max(_px, ld_c)
                        reason, sell_c = "冲高回落", jsround(_px)
                        r["pullBar"] = _tr["bar"]
                        r["pullHigh"] = round(_tr["dayHigh"] / 100.0, 2)
                        r["state"] = "pull"
            else:
                r["state"] = "limitdown"
                events.append("%s %s 收盘跌停封死（%.2f），今日卖不出，顺延下一交易日"
                              % (code, p.get("name") or "", close_c / 100.0))
        else:
            r["state"] = "new" if held_days < 1 else "hold"   # 行情缺失不误判卖出
            events.append("%s 数据日无行情，保留持仓不误卖" % code)

        if reason:
            if sell_c is None:
                sell_c = close_c if close_c else cost_c
            pnl = (sell_c - cost_c) / cost_c * 100 if cost_c else 0
            sh = int(p.get("shares") or 0)
            # ★2026-12-08：账本必须带股数与盈亏金额，页面总收益才能精确累加
            #   （旧记录只有 pnlPct，页面只能按每只预算估算，会标"估算"）
            rec = {"code": code, "name": p.get("name") or "",
                   "buyDate": p.get("buyDate"), "sellDate": buy_date,
                   "buyPrice": round(cost_c / 100.0, 2), "sellPrice": round(sell_c / 100.0, 2),
                   "reason": reason, "pnlPct": round(pnl, 2), "heldDays": held_days,
                   "shares": sh, "pnlAmt": round((sell_c - cost_c) / 100.0 * sh, 2),
                   "auto": True}
            if reason == "冲高回落":
                rec["pullBar"] = r.get("pullBar")
                rec["pullHigh"] = r.get("pullHigh")
            key = (code, buy_date)
            if key not in {(c["code"], c["sellDate"]) for c in led["closed"]}:
                led["closed"].append(rec)
                events.append("卖出 %s %s：%s %.2f（%s，%+.2f%%，持有%d日）" %
                              (code, p.get("name") or "", buy_date, rec["sellPrice"],
                               reason, pnl, held_days))
        else:
            keep.append(p)
            r.setdefault("state", "hold")
    led["positions"] = keep

    # ---- 3) 本次候选写入 pending（下一交易日买入）----
    # ★2026-12-08 用户定案：「今天要选股，但不买入，因为有持仓」。
    #   本体 slots=2 是最多同时持有的仓位；持仓占满时空位=0，候选照常选出展示，
    #   但不能写进 pending 让下一交易日又买入（否则超仓买成 4 只）。
    #   空位按 slots - 当前持仓数算，候选只取前 empty 只。
    free_slots = max(0, int(P["slots"]) - len(led["positions"]))
    if cand_out and free_slots > 0:
        seen = {(b["code"], b.get("buyDate")) for b in led["pending"]}
        for c in cand_out[:free_slots]:
            if (c["code"], target_str) in seen:
                continue
            led["pending"].append({
                "code": c["code"], "name": c.get("name") or "",
                "signalDate": buy_date, "buyDate": target_str,
                "limitUp": c.get("limitUp"), "prevClose": c.get("prevClose"),
                "amtRatio": c.get("amtRatio"), "amount": c.get("amount"),
            })
    elif cand_out:
        events.append("持仓已满 %d/%d 只：今晚照常选出 %d 只候选，但不写入待买（不买入）"
                      % (len(led["positions"]), int(P["slots"]), len(cand_out)))
    led["asOf"] = buy_date

    # ---- 4) 产出页面用的 positions ----
    # ★ 关键时序：页面是给 targetDate（下一交易日）操作的，持有天数/可卖状态按 targetDate 算。
    #   账本在 dataDate 收盘判定（买入当天 held=0 不卖），到 targetDate 已 T+1 可卖。
    pos_out = []
    for p in led["positions"]:
        cost_c = jsround(float(p["cost"]) * 100)
        hw_c = jsround(float(p.get("highWater") or p["cost"]) * 100)
        stop_c = jsround(cost_c * (1 - P["stopLossPct"] / 100.0))
        trail_c = jsround(hw_c * (1 - P["trailPct"] / 100.0))
        held = weekdays_between(p.get("buyDate"), target_str)
        if held is None:
            held = weekdays_between(p.get("buyDate"), buy_date) or 0
        pos_out.append({
            "code": p["code"], "sym": norm_sym(p["code"]), "name": p.get("name") or "",
            "shares": int(p.get("shares") or 0),
            "cost": round(cost_c / 100.0, 2), "costC": cost_c,
            "highWater": round(hw_c / 100.0, 2), "highWaterC": hw_c,
            "entryDate": p.get("buyDate") or "",
            "heldDays": held, "sellable": held >= 1,
            "stop": round(stop_c / 100.0, 2), "stopC": stop_c,
            "trail": round(trail_c / 100.0, 2), "trailC": trail_c,
            "limitPct": limit_pct(p["code"]) * 100, "maxHoldDays": P["maxHoldDays"],
            "overdue": held >= P["maxHoldDays"], "source": "ledger",
        })
    pos_out.sort(key=lambda x: x["code"])
    return pos_out, events




# ============================================================================
#  选股/闸门/环境（仅在无法复用 ESP-V1 同日 plan.json 时兜底计；逻辑与 E.main 逐行一致）
# ============================================================================
def compute_common(pool, dates, stocks, N):
    log("[3/5] 涨停表 + 派生因子…")
    boards = E.build_boards(stocks, N)
    boards = E.enrich(boards, stocks)
    log("     末日(%s) 涨停/曾涨停 %d 只" % (dates[-1], len(boards[N - 1])))
    log("[4/5] 环境闸门…")
    gate = E.compute_gate(stocks, boards, dates, N)
    log("     %s  zbMa=%.4f  premLag=%+.4f  连续命中=%d/%d  再封率=%s  =>  %s"
        % (gate["date"], gate["zbMa"] or 0, gate["premLag"] or 0,
           gate["consecNow"], gate["needConsec"],
           ("%.4f" % gate["regToday"]) if gate.get("regToday") is not None else "—",
           "停手" if gate["paused"] else "放行"))
    log("[5/5] 选股…")
    held = {c for c in E.load_positions().keys()}
    held_bare = {c.split(".")[0] for c in held}
    lhb_in_window, bj_now = E.lhb_window_ok()
    lhb_blocked = ""
    if not lhb_in_window:
        jigou, lhb_ok = set(), False
        cands, excl, npass, excl_st = [], 0, 0, 0
        lhb_blocked = "未到 18:40 选股窗口（北京时间 %s）" % bj_now
    else:
        jigou, lhb_ok = E.lhb_jigou(dates[-1])
        if P["lhbFailClosed"] and not lhb_ok:
            cands, excl, npass, excl_st = [], 0, 0, 0
            lhb_blocked = "龙虎榜 %s 取不到（fail-closed）" % dates[-1]
        else:
            cands, excl, npass, excl_st = E.pick(boards, N - 1, held_bare, jigou)
    cand_out = []
    for b in cands:
        s = stocks.get(b["code"])
        prev_c = b["prevClose"]
        lu_c = limit_up_cents(b["code"], prev_c)
        nm = (s.get("name") if s else "") or ""
        has_st = ("ST" in nm.upper() or "退" in nm)
        cand_out.append({
            "code": b["code"], "sym": s["sym"] if s else norm_sym(b["code"]), "name": nm,
            "amtRatio": round(b["amtRatio"], 4) if b.get("amtRatio") else None,
            "amount": b["amount"], "amountYi": round(b["amount"] / 1e8, 2),
            "lbc": b["lbc"], "close": round(b["close"] / 100.0, 2),
            "prevClose": round(prev_c / 100.0, 2), "limitUp": round(lu_c / 100.0, 2),
            "limitDown": round(limit_down_cents(b["code"], prev_c) / 100.0, 2),
            "limitPct": limit_pct(b["code"]) * 100, "jigou": b["code"] in jigou,
            "nameHasST": has_st,
            "limitUpIf5": round(jsround(prev_c * 1.05) / 100.0, 2) if has_st else None,
        })
    if gate["paused"]:
        cand_out = []
    return gate, cand_out, lhb_blocked, lhb_in_window, bj_now


# ============================================================================
#  主流程
# ============================================================================
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-fetch", action="store_true", help="复用当日日线缓存（云端接在 ESP-V1 引擎后运行）")
    ap.add_argument("--out", default=PLAN_NEW)
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        return selftest()

    os.makedirs(E.CACHE, exist_ok=True)
    os.makedirs(DATA_DIR, exist_ok=True)
    t0 = time.time()
    log("== ESP 新版操作清单引擎（选股/闸门/环境同 ESP-V1；卖出增冲高回落）==")

    log("[1/5] 股票池…")
    pool = E.stock_pool()
    log("     %d 只（主板+创业板）" % len(pool))
    log("[2/5] 日线（新浪）%s…" % ("复用缓存" if args.no_fetch else "刷新"))
    dates, stocks, missing = E.load_market(pool, fetch=not args.no_fetch)
    N = len(dates)
    if N == 0:
        log("[FAIL] 没有可用日线数据")
        return 2
    total_pool = len(pool)
    log("     %d 只有效 / 缺 %d 只；交易日 %d 天：%s ~ %s"
        % (len(stocks), missing, N, dates[0], dates[-1]))

    today_str = dates[-1]
    last_d = datetime.date.fromisoformat(today_str)
    target = E.next_trade_date(last_d)
    target_str = target.isoformat()

    # ---------- 共用 ESP-V1 的选股/闸门/环境：优先复用同日 plan.json（保证严格同步） ----------
    old_plan = None
    try:
        if os.path.exists(E.PLAN_OUT):
            old_plan = json.load(io.open(E.PLAN_OUT, encoding="utf-8"))
    except Exception:
        old_plan = None
    same_day = bool(old_plan and str(old_plan.get("dataDate")) == today_str
                    and old_plan.get("candidates") is not None)
    if same_day:
        cand_out = old_plan.get("candidates") or []
        gate = old_plan.get("gate") or {}
        lhb_blocked = ""
        log("     选股/闸门/环境：复用同日 ESP-V1 清单（dataDate=%s，候选 %d 只）—— 严格同步"
            % (today_str, len(cand_out)))
    else:
        gate, cand_out, lhb_blocked, _liw, _bj = compute_common(pool, dates, stocks, N)
        log("     选股/闸门/环境：自行计算（%s）" % ("ESP-V1 清单非同日" if old_plan else "无旧清单"))

    # ---------- 新账本滚动（含冲高回落卖出） ----------
    led = load_ledger_new()
    # 5m 冲高回落判定只针对 T+1 持仓（buyDate < 今日）；当日新买入的 entryDate==今日 不参与
    pos_codes = [p.get("code") for p in (led.get("positions") or [])
                 if p.get("code") and str(p.get("buyDate") or p.get("entryDate") or "") < today_str]
    m5map, m5miss = {}, {}
    if pos_codes:
        m5map, m5miss = build_m5map(pos_codes, today_str, stocks, dates, N)
        log("     5m 冲高回落数据（%s）：取到 %d 只 / 缺 %d 只 %s"
            % (today_str, len(m5map), len(m5miss),
               ("· " + json.dumps(m5miss, ensure_ascii=False)) if m5miss else ""))
    init_cash = E.INIT_CASH
    positions, led_events = roll_ledger_new(led, cand_out, dates, stocks, N,
                                            today_str, target_str, init_cash, m5map=m5map)
    save_ledger_new(led)
    for ev in led_events:
        log("     [新账本] " + ev)

    # ---------- 组装 plan-new.json ----------
    base = copy.deepcopy(old_plan) if same_day else {}
    plan = dict(base)
    plan["schema"] = 2
    plan["generator"] = "espv1_new_independent.py"
    plan["generatedAt"] = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    plan["elapsedSec"] = round(time.time() - t0, 1)
    plan["dataDate"] = today_str
    plan["targetDate"] = target_str
    plan["today"] = datetime.date.today().isoformat()
    plan["variant"] = {
        "id": "esp-new-pull",
        "name": "ESP新版操作清单（含冲高回落卖出）",
        "sharedWithEspV1": "选股/闸门/环境/日线/龙虎榜完全共用（同日 plan.json 复用）",
        "exitDiff": "卖出新增「冲高回落」：T+1 起 10:30 后每 5 分钟判定，当日最高涨幅>=7% 且 5m收盘<=最高×99% → 卖（下一根5m开盘价）",
        "pull": {"T": PULL_T, "H": PULL_H, "D": PULL_D},
    }
    pj = dict(plan.get("params") or {
        "stopLossPct": P["stopLossPct"], "trailPct": P["trailPct"],
        "maxHoldDays": P["maxHoldDays"], "exitMode": P["exitMode"],
        "slots": P["slots"], "maxGem": P["maxGem"], "minAmtRatio": P["minAmtRatio"],
        "maxAmtRatio": P["maxAmtRatio"], "minAmount": P["minAmount"],
        "capPct": P.get("capPct"), "allocMode": "dynamic",
    })
    pj["pull"] = {"T": PULL_T, "H": PULL_H, "D": PULL_D}
    plan["params"] = pj
    if not same_day:
        plan["candidates"] = cand_out
        plan["gate"] = gate
        plan["lhbWindow"] = {"blocked": lhb_blocked, "ok": not lhb_blocked}
        plan["independence"] = {
            "kline": "sina", "quotePage": "sina(hq.sinajs.cn)", "lhb": "eastmoney",
            "positions": "sim ledger-new (待买成功买入推演, 成本=买入日开盘价)",
            "qmt": "not-used",
        }
        plan["qmtCompare"] = {"available": False, "note": "新版独立路径，不做 QMT 对比"}
        plan["dataHealth"] = {
            "fresh": E.STATS["fresh"], "fromCache": E.STATS["cache"], "failed": E.STATS["fail"],
            "poolTotal": total_pool, "failRate": round(E.STATS["fail"] / total_pool, 5) if total_pool else 0,
            "level": "ok" if (E.STATS["cache"] + E.STATS["fail"]) == 0 else "warn",
        }
    plan["positions"] = positions
    plan["ledger"] = {
        "asOf": led.get("asOf"),
        "pending": led.get("pending") or [],
        "closed": (led.get("closed") or [])[-20:],
        "events": led_events,
        "buyBasis": "买入日开盘价（假设待买全部成功买入）",
        "allocMode": "dynamic-compound",
        "initCash": round(init_cash, 2),
        "availCash": round(_ledger_avail_c(led, init_cash) / 100.0, 2),
        "budget": "可用资金 ÷ 待买只数（动态复利；容量限额除外全额买入）",
        "variant": "new-pull",
    }
    notes = list(plan.get("notes") or [])
    new_notes = [
        "★新版路径：选股/闸门/环境与 ESP-V1 完全同步；账本为独立副本，同一起点、从下一笔订单起独立滚动",
        "★卖出新增「冲高回落」：T+1 起 10:30 后每 5 分钟 K 线走完判一次，当日至今最高涨幅≥7% 且 5m收盘≤最高×99% → 卖出（成交=下一根5m开盘价）；止损/回撤/跌停封死优先，断板/到期次之",
    ]
    if m5miss:
        new_notes.append("★5m 数据缺失（当日不触发冲高回落，按原规则）：" + json.dumps(m5miss, ensure_ascii=False))
    # 去掉可能重复的旧「★新版」备注，避免重跑叠加
    notes = [n for n in notes if not str(n).startswith("★新版路径") and not str(n).startswith("★卖出新增") and not str(n).startswith("★5m 数据缺失")]
    plan["notes"] = new_notes + notes
    cal = dict(plan.get("caliber") or {})
    old_exit = cal.get("exit") or ("断板即出；持有满 %d 日卖出" % P["maxHoldDays"])
    if "冲高回落" not in old_exit:
        cal["exit"] = old_exit + "；★新版：T+1 起 10:30 后每 5 分钟，最高涨幅≥7% 且自最高回落≥1% → 冲高回落卖出"
    cal["pull"] = "10:30 起 / 最高涨幅≥7%（相对昨收）/ 自当日最高回落≥1%（5 分钟收盘）；卖价=下一根 5m 开盘价"
    plan["caliber"] = cal
    plan["pullHealth"] = {
        "dataDay": today_str,
        "need": sorted(pos_codes),     # 当日需做冲高回落判定的持仓（T+1 起；当日新买入不判）
        "ok": sorted(m5map.keys()),
        "missing": m5miss,            # 缺失时显式记录：当日不触发冲高回落（非静默）
    }

    # 护栏（与 E.main 同规则）：无候选且只是窗口未到 => 不覆盖已有含候选的新清单
    if not cand_out and lhb_blocked and os.path.exists(args.out):
        try:
            prev = json.load(io.open(args.out, encoding="utf-8"))
        except Exception:
            prev = None
        if prev and prev.get("candidates") and str(prev.get("dataDate")) >= today_str:
            log("[护栏] 本次因「%s」无候选；已有新版清单 dataDate=%s 含 %d 只候选，保留不覆盖。"
                % (lhb_blocked, prev.get("dataDate"), len(prev["candidates"])))
            return 0

    with io.open(args.out, "w", encoding="utf-8", newline="\n") as f:
        json.dump(plan, f, ensure_ascii=False, indent=1)

    log("")
    log("已生成 %s（生成器 espv1_new_independent.py）" % args.out)
    log("  数据日 %s → 目标交易日 %s" % (today_str, target_str))
    log("  闸门 %s  候选 %d 只  持仓 %d 只  已结 %d 笔  可用 %.2f 元"
        % ("停手" if gate.get("paused") else "放行", len(cand_out), len(positions),
           len(led.get("closed") or []), _ledger_avail_c(led, init_cash) / 100.0))
    for c in cand_out:
        log("    候选 %s %s 量比%.2f 额%.2f亿" % (c["code"], c.get("name") or "",
                                            c.get("amtRatio") or 0, c.get("amountYi") or 0))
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
    # 1) 10:30 前不触发（哪怕已从高点回落）
    b1 = [
        ["0935", 1000, 1020, 990, 1000],
        ["1025", 1000, 1090, 1050, 1060],   # 高点 1090 (+9%) 收盘 1060<=1079 但 <10:30 不判
        ["1035", 1060, 1070, 1055, 1068],   # 高点仍 1090，1068 <= 1079.1 → 触发
        ["1040", 1068, 1070, 1050, 1055],
    ]
    r = pull_trigger(b1, 1000)
    chk("10:30 前不判/10:35 触发", (r and r["bar"], r and r["triggerPx"]), ("1035", 1068))
    # 2) 涨幅 <7% 不触发
    b2 = [["1035", 1000, 1060, 1040, 1040], ["1040", 1040, 1050, 1030, 1040]]
    chk("高点涨幅<7% 不触发", pull_trigger(b2, 1000), None)
    # 3) 回落 <1% 不触发
    b3 = [["1035", 1000, 1080, 1065, 1069], ["1040", 1069, 1080, 1060, 1065]]
    # hi=1080, 1080*0.99=1069.2, c=1069 <= 1069.2 触发? 1069<=1069.2 是回落 1.02% -> 会触发；改 c=1070
    chk("回落幅度不足不触发", pull_trigger([["1035", 1000, 1080, 1070, 1072], ["1040", 1072, 1080, 1070, 1071]], 1000), None)
    # 4) 最后一根触发用其收盘价
    b4 = [["1430", 1000, 1080, 1070, 1075], ["1435", 1075, 1080, 1060, 1060]]
    r4 = pull_trigger(b4, 1000)
    chk("最后一根用收盘价", (r4 and r4["bar"], r4 and r4["triggerPx"]), ("1435", 1060))
    # 5) 触发用下一根开盘价
    b5 = [["1035", 1000, 1080, 1070, 1075], ["1040", 1005, 1010, 1000, 1002]]
    r5 = pull_trigger(b5, 1000)   # hi=1080(+8%), 1035 bar c=1075 > 1069.2 不触; 1040 c=1002 <= 1069.2 触 -> 下一根无→用1040收盘1002
    chk("回落后触发价=末根收盘", (r5 and r5["bar"], r5 and r5["triggerPx"]), ("1040", 1002))
    # 6) 含 09:35 第一根的最高价也参与「当日至今最高」
    b6 = [["0935", 1000, 1080, 1060, 1070], ["1035", 1070, 1070, 1050, 1050], ["1040", 1050, 1050, 1040, 1045]]
    r6 = pull_trigger(b6, 1000)   # 09:35 hi=1080; 1035 c=1050<=1069.2 → 触, px=下一根开盘1050
    chk("早盘高点计入", (r6 and r6["bar"], r6 and r6["triggerPx"]), ("1035", 1050))
    print("selftest: %d pass / %d fail" % (ok, bad))
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
