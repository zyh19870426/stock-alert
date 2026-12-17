# -*- coding: utf-8 -*-
"""09:30 后清理待买（2026-12-17 用户定案）
================================================
规则：待买里的票，交易日早上 09:30 开盘后，无论当天是否有买入坑位，都要把待买清理掉，
等 18:40 后收盘重新选股的结果覆盖显示。

实现：只清展示用的 plan.json -> candidates（页面「待买」读它），写入 pendingCleared 标记；
      **不动 ledger.pending** —— 账本日终滚入买入仍需要它，清掉会让账本漏买。
幂等：candidates 已空 / targetDate 已是明天（收盘后新清单）/ 非交易日 / 未到 09:30 → 直接退出。
"""
import datetime
import io
import json
import os
import sys

PLAN = "espv1-daily/data/plan.json"
BJ = datetime.timezone(datetime.timedelta(hours=8))


def now_bj():
    return datetime.datetime.now(BJ)


def main():
    now = now_bj()
    today = now.date().isoformat()
    hm = now.strftime("%H%M")
    if now.weekday() >= 5 or hm < "0930":
        print("[clear] 非交易日或未到 09:30（北京 %s %s）→ 跳过" % (today, hm))
        return 0
    if not os.path.exists(PLAN):
        print("[clear] 无 %s → 跳过" % PLAN)
        return 0
    try:
        j = json.load(io.open(PLAN, encoding="utf-8"))
    except Exception as e:
        print("::error::读不到 %s: %r" % (PLAN, e))
        return 1

    td = str(j.get("targetDate") or "")
    cands = j.get("candidates") or []
    if td and td > today:
        print("[clear] 清单目标日 %s > 今天 %s（已是收盘后新清单）→ 跳过" % (td, today))
        return 0
    if not cands:
        print("[clear] candidates 已为空（targetDate=%s）→ 无需清理" % td)
        return 0

    codes = [c.get("code") for c in cands]
    j["candidates"] = []
    j["pendingCleared"] = {
        "at": now.isoformat(timespec="seconds"),
        "date": today,
        "targetDate": td,
        "clearedCodes": codes,
        "reason": "09:30 开盘后待买清理（无论当天是否有买入坑位），等 18:40 后收盘重选",
    }
    j["generatedAt"] = now.isoformat(timespec="seconds")
    with io.open(PLAN, "w", encoding="utf-8", newline="\n") as f:
        json.dump(j, f, ensure_ascii=False, indent=1)
    print("[clear] 已清空待买 candidates：%s（targetDate=%s，dataDate=%s）" % (
        ",".join(codes), td, j.get("dataDate")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
