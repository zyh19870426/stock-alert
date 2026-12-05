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
if not ok:
    sys.exit(1)
print("OK")
