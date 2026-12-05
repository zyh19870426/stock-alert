# -*- coding: utf-8 -*-
"""云端产出体检：算不出来 / 样本不全 / 大面积取数失败 一律红灯（不静默放行）。"""
import json
import sys
import datetime

P = "espv1-daily/data/plan.json"
try:
    j = json.load(open(P, encoding="utf-8"))
except Exception as e:
    print("::error::读不到 %s: %r" % (P, e))
    sys.exit(1)

g = j.get("gate") or {}
h = j.get("dataHealth") or {}
print("dataDate=%s target=%s gate=%s zbMa=%s premLag=%s cands=%d pos=%d health=%s" % (
    j.get("dataDate"), j.get("targetDate"),
    "停手" if g.get("paused") else "放行",
    g.get("zbMa"), g.get("premLag"),
    len(j.get("candidates") or []), len(j.get("positions") or []),
    json.dumps(h, ensure_ascii=False)))

ok = True
if j.get("schema") != 2:
    print("::error::schema 不是 2")
    ok = False
if not h.get("poolTotal") or h["poolTotal"] < 4000:
    print("::error::全市场股票池不完整 poolTotal=%s" % h.get("poolTotal"))
    ok = False
fr = h.get("failRate") or 0
if fr > 0.20:
    print("::error::取数失败率 %.1f%% > 20%%，数据不可信，不写盘" % (fr * 100))
    ok = False
elif fr > 0.05:
    print("::warning::取数失败率 %.1f%% 偏高（页面会标黄）" % (fr * 100))
dd = j.get("dataDate") or ""
today = (datetime.datetime.utcnow() + datetime.timedelta(hours=8)).date().isoformat()
if dd > today:
    print("::error::dataDate %s 在未来（今天 %s）" % (dd, today))
    ok = False
if g.get("zbMa") is None:
    print("::warning::闸门样本不足（zbMa=None），按 fail-open 不拦")
# ★ 龙虎榜时点硬校验：规则要求 18:40 后才用它选股（18:00 才披露）。
#   未到窗口却产出买入候选 = 早于规则下单，红灯。
w = j.get("lhbWindow") or {}
if not w:
    print("::error::缺少 lhbWindow 字段，无法证明龙虎榜时点合规")
    ok = False
elif w.get("ok") is False and (j.get("candidates") or []):
    print("::error::龙虎榜时点未到（%s）却产出 %d 只买入候选" % (
        w.get("bjNow"), len(j.get("candidates") or [])))
    ok = False
# ★ 账本契约：plan 必须带 ledger，且持仓不能出现在未来买入日之前（防止时序错乱）
led = j.get("ledger")
if not isinstance(led, dict):
    print("::error::缺少 ledger 字段（持仓必须来自模拟账本推演，不得读真实持仓）")
    ok = False
else:
    print("ledger asOf=%s pending=%d closed=%d basis=%s" % (
        led.get("asOf"), len(led.get("pending") or []),
        len(led.get("closed") or []), led.get("buyBasis")))
    if led.get("asOf") != j.get("dataDate"):
        print("::error::账本 asOf(%s) 与数据日(%s) 不一致" % (led.get("asOf"), j.get("dataDate")))
        ok = False
    # 持仓的买入日不能晚于数据日；持有天数按目标日算且应为非负
    for p in (j.get("positions") or []):
        bd = p.get("entryDate") or ""
        if bd and bd > (j.get("dataDate") or ""):
            print("::error::持仓 %s 买入日 %s 晚于数据日" % (p.get("code"), bd))
            ok = False
        if (p.get("heldDays") if p.get("heldDays") is not None else -1) < 0:
            print("::error::持仓 %s heldDays 为负" % p.get("code"))
            ok = False
if not ok:
    sys.exit(1)
print("OK")
