# -*- coding: utf-8 -*-
"""09:30 后清理待买（2026-12-17 用户定案；2027-01-01 节假日与非交易日保护升级）
================================================================
规则：待买里的票，**真实交易日**早上 09:30 开盘后，无论当天是否有买入坑位，都要把待买清理掉，
等 18:40 后收盘重新选股的结果覆盖显示。

实现：只清展示用的 plan.json / plan-new.json / plan-sec.json -> candidates（页面「待买」读它），
      写入 pendingCleared 标记；**不动 ledger.pending** —— 账本日终滚入买入仍需要它。
幂等与防误清护栏（三道同时满足才清）：
  ① 今天是真实交易日（trade_calendar：静态周末/节假日表 + 腾讯行情时间戳核验）；节假日一律不清；
  ② 当前北京时间 >= 09:30；
  ③ 清单 targetDate == 今天（只清「今天开盘买入的这一批」；targetDate 在未来或过期的清单一律保留）。
"""
import datetime
import io
import json
import os
import sys
import trade_calendar as TC

PLANS = [
    "espv1-daily/data/plan.json",
    "espv1-daily/data/plan-new.json",
    "espv1-daily/data/plan-sec.json",
]
BJ = datetime.timezone(datetime.timedelta(hours=8))


def now_bj():
    return datetime.datetime.now(BJ)


def clear_one(PLAN, today, td, hm):
    if not os.path.exists(PLAN):
        print("[clear] 无 %s → 跳过" % PLAN)
        return 0
    try:
        j = json.load(io.open(PLAN, encoding="utf-8"))
    except Exception as e:
        print("::error::读不到 %s: %r" % (PLAN, e))
        return 1
    cands = j.get("candidates") or []
    if not cands:
        print("[clear] %s candidates 已为空（targetDate=%s）→ 无需清理" % (PLAN, td))
        return 0
    if not td or td != today:
        print("[clear] %s targetDate=%s ≠ 今天 %s（非今日批次）→ 保留不清" % (PLAN, td, today))
        return 0
    codes = [c.get("code") for c in cands]
    j["candidates"] = []
    j["pendingCleared"] = {
        "at": datetime.datetime.now(BJ).isoformat(timespec="seconds"),
        "date": today,
        "targetDate": td,
        "clearedCodes": codes,
        "reason": "真实交易日 09:30 开盘后待买清理（无论当天是否有买入坑位），等 18:40 后收盘重选",
    }
    j["generatedAt"] = datetime.datetime.now(BJ).isoformat(timespec="seconds")
    with io.open(PLAN, "w", encoding="utf-8", newline="\n") as f:
        json.dump(j, f, ensure_ascii=False, indent=1)
    print("[clear] 已清空 %s 待买 candidates：%s（targetDate=%s，dataDate=%s）" % (
        PLAN, ",".join(codes), td, j.get("dataDate")))
    return 0


def main(now=None):
    now = now or now_bj()
    today = now.date().isoformat()
    hm = now.strftime("%H%M")
    open_ok, why = TC.exchange_open_today(now)
    if not open_ok:
        print("[clear] 今天非真实交易日（北京 %s %s，%s）→ 跳过" % (today, hm, why))
        return 0
    if hm < "0930":
        print("[clear] 未到 09:30（北京 %s %s）→ 跳过" % (today, hm))
        return 0
    rc = 0
    for PLAN in PLANS:
        try:
            j = json.load(io.open(PLAN, encoding="utf-8")) if os.path.exists(PLAN) else None
        except Exception as e:
            print("::error::读不到 %s: %r" % (PLAN, e))
            rc = 1
            continue
        if j is None:
            print("[clear] 无 %s → 跳过" % PLAN)
            continue
        td = str(j.get("targetDate") or "")
        if clear_one(PLAN, today, td, hm):
            rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
