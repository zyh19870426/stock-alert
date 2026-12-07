#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
CV4 plan.json 契约校验（云端红灯闸门）
=========================================
原则：数据异常必须显式报状态，禁止静默放行。
任何一条不过 → exit 1，workflow 失败，页面继续显示上一份有效清单（旧的、但可信）。

判据：
  1  schema 必须是 3，strategy 必须是 CV4
  2  股票池完整：poolTotal >= 4000，沪深300 成分 >= 250
  3  取数失败率 <= 20%（5%~20% 只告警）
  4  数据日不能在未来；交易日 16:10 后跑的，数据日必须等于当天（否则=行情没更新）
  5  闸门字段齐全（open/benchPrevClose/benchMA60），缺字段即红灯
  6  买单契约：limit>0、shares 为整手且>0、forDate == targetDate
  7  持仓契约：entryPrice>0、tpPrice == entryPrice×1.15（±0.02）、heldDays>=0
  8  账本契约：ledger.asOf == dataDate；持仓数 <= slots
"""
import json
import sys
import os
import datetime

PLAN = "cv4-daily/data/plan.json"
SLOTS = 12
TP = 15.0


def main():
    try:
        j = json.load(open(PLAN, encoding="utf-8"))
    except Exception as e:
        print("::error::读不到 %s: %r" % (PLAN, e))
        return 1

    g = j.get("gate") or {}
    h = j.get("dataHealth") or {}
    print("dataDate=%s target=%s gate=%s buys=%d pos=%d watch=%d health=%s"
          % (j.get("dataDate"), j.get("targetDate"),
             "开" if g.get("open") else "关",
             len(j.get("buys") or []), len(j.get("positions") or []),
             len(j.get("watch") or []), json.dumps(h, ensure_ascii=False)))

    ok = True

    def bad(msg):
        nonlocal ok
        ok = False
        print("::error::" + msg)

    # 1
    if j.get("schema") != 3:
        bad("schema 不是 3（实际 %s）" % j.get("schema"))
    if j.get("strategy") != "CV4":
        bad("strategy 不是 CV4（实际 %s）" % j.get("strategy"))

    # 2
    if not h.get("poolTotal") or int(h["poolTotal"]) < 4000:
        bad("全市场股票池不完整 poolTotal=%s（<4000）" % h.get("poolTotal"))
    if not h.get("hs300") or int(h["hs300"]) < 250:
        bad("沪深300 成分不完整 hs300=%s（<250），第二通道会失效" % h.get("hs300"))

    # 3
    fr = float(h.get("failRate") or 0)
    if fr > 0.20:
        bad("取数失败率 %.1f%% > 20%%，数据不可信，不写盘" % (fr * 100))
    elif fr > 0.05:
        print("::warning::取数失败率 %.1f%% 偏高（页面会标黄）" % (fr * 100))

    # 4
    now = datetime.datetime.now()
    today = now.date().isoformat()
    dd = str(j.get("dataDate") or "")
    if not dd:
        bad("dataDate 为空")
    elif dd > today:
        bad("dataDate %s 在未来（今天 %s）" % (dd, today))
    elif now.weekday() < 5 and now.strftime("%H%M") >= "1610" and dd != today:
        bad("今天是交易日且已过 16:10，但 dataDate=%s 不是今天 → 行情未更新，清单不可用" % dd)

    # 5
    if g.get("benchPrevClose") is None or g.get("benchMA60") is None:
        bad("闸门字段缺失（benchPrevClose=%s benchMA60=%s）"
            % (g.get("benchPrevClose"), g.get("benchMA60")))

    # 6
    for b in j.get("buys") or []:
        c = b.get("code")
        if not b.get("limit") or float(b["limit"]) <= 0:
            bad("%s 挂单价无效：%s" % (c, b.get("limit")))
        sh = int(b.get("shares") or 0)
        if sh <= 0 or sh % 100:
            bad("%s 股数不是整手正整数：%s" % (c, sh))
        if b.get("forDate") != j.get("targetDate"):
            bad("%s 挂单日 %s ≠ 目标交易日 %s" % (c, b.get("forDate"), j.get("targetDate")))

    # 7
    for p in j.get("positions") or []:
        c = p.get("code")
        ep = float(p.get("entryPrice") or 0)
        tp = float(p.get("tpPrice") or 0)
        if ep <= 0:
            bad("%s 持仓成本无效：%s" % (c, p.get("entryPrice")))
        elif tp <= 0 or abs(tp - ep * (1 + TP / 100.0)) > 0.02:
            bad("%s 止盈价与成本不符：entry=%s tp=%s（应 %.3f）"
                % (c, ep, tp, ep * (1 + TP / 100.0)))
        if int(p.get("heldDays") or 0) < 0:
            bad("%s 持有天数为负：%s" % (c, p.get("heldDays")))

    # 8
    led = j.get("ledger") or {}
    if led.get("asOf") != dd:
        bad("账本 asOf=%s ≠ 数据日 %s" % (led.get("asOf"), dd))
    if int(led.get("positions") or 0) > SLOTS:
        bad("账本持仓 %s 只 > %d 档上限" % (led.get("positions"), SLOTS))

    if not ok:
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
