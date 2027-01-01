# -*- coding: utf-8 -*-
"""云端产出体检 · ESP 新版清单（plan-new.json / ledger-new.json）
规则：选股/闸门/环境必须与同日 ESP-V1 plan.json 完全一致（严格同步）；
      卖出账本独立（同一起点），新增「冲高回落」；数据异常一律红灯。
"""
import datetime
import io
import json
import sys

BASE = "espv1-daily/data/plan.json"
NEW = "espv1-daily/data/plan-new.json"
LED = "espv1-daily/data/ledger-new.json"

def load(fp):
    return json.load(io.open(fp, encoding="utf-8"))

try:
    a = load(BASE)
    j = load(NEW)
    led = load(LED)
except Exception as e:
    print("::error::读不到新版产出: %r" % (e,))
    sys.exit(1)

g = j.get("gate") or {}
h = j.get("dataHealth") or {}
print("NEW dataDate=%s target=%s gate=%s zbMa=%s cands=%d pos=%d ledgerClosed=%d generator=%s" % (
    j.get("dataDate"), j.get("targetDate"),
    "停手" if g.get("paused") else "放行", g.get("zbMa"),
    len(j.get("candidates") or []), len(j.get("positions") or []),
    len(led.get("closed") or []), j.get("generator")))

ok = True
if j.get("schema") != 2:
    print("::error::schema 不是 2")
    ok = False
if j.get("generator") != "espv1_new_independent.py":
    print("::error::generator 不是 espv1_new_independent.py")
    ok = False
if j.get("dataDate") != a.get("dataDate") or j.get("targetDate") != a.get("targetDate"):
    print("::error::dataDate/targetDate 与 ESP-V1 不同步（new=%s/%s espv1=%s/%s）" % (
        j.get("dataDate"), j.get("targetDate"), a.get("dataDate"), a.get("targetDate")))
    ok = False
# ★ 选股/闸门/环境必须逐字段一致（同一份 plan.json 复用）
if (j.get("candidates") or []) != (a.get("candidates") or []):
    print("::error::candidates 与 ESP-V1 不一致（不是同日复用）")
    ok = False
if (j.get("gate") or {}) != (a.get("gate") or {}):
    print("::error::gate 与 ESP-V1 不一致")
    ok = False
v = j.get("variant") or {}
pp = (j.get("params") or {}).get("pull") or {}
if v.get("id") != "esp-new-pull":
    print("::error::variant.id 不是 esp-new-pull")
    ok = False
if str(pp.get("T")) != "1030" or abs(float(pp.get("H", 0)) - 0.07) > 1e-9 or abs(float(pp.get("D", 0)) - 0.01) > 1e-9:
    print("::error::冲高回落参数异常 %s" % json.dumps(pp, ensure_ascii=False))
    ok = False
if not isinstance(j.get("ledger"), dict):
    print("::error::plan-new 缺少 ledger 字段")
    ok = False
else:
    lj = j["ledger"]
    if lj.get("asOf") != j.get("dataDate"):
        print("::error::plan-new.ledger.asOf(%s) 与 dataDate(%s) 不一致" % (lj.get("asOf"), j.get("dataDate")))
        ok = False
    if lj.get("variant") != "new-pull":
        print("::error::plan-new.ledger.variant 不是 new-pull")
        ok = False
# 独立账本文件
if led.get("asOf") != j.get("dataDate"):
    print("::error::ledger-new.asOf(%s) 与 dataDate(%s) 不一致" % (led.get("asOf"), j.get("dataDate")))
    ok = False
REASONS = {"止损", "回撤", "断板", "到期", "冲高回落"}
for c in (led.get("closed") or []):
    if c.get("reason") not in REASONS:
        print("::error::ledger-new 卖出原因异常：%s %s" % (c.get("code"), c.get("reason")))
        ok = False
        break
for p in (j.get("positions") or []):
    bd = p.get("entryDate") or ""
    if bd and bd > (j.get("dataDate") or ""):
        print("::error::持仓 %s 买入日 %s 晚于数据日" % (p.get("code"), bd))
        ok = False
    if (p.get("heldDays") if p.get("heldDays") is not None else -1) < 0:
        print("::error::持仓 %s heldDays 为负" % p.get("code"))
        ok = False
# 5m 数据健康：T+1 持仓（entryDate < dataDate）必须逐一有结论（ok 或 missing）
ph = j.get("pullHealth")
if not isinstance(ph, dict):
    print("::error::缺少 pullHealth 字段")
    ok = False
else:
    if ph.get("dataDay") != j.get("dataDate"):
        print("::error::pullHealth.dataDay 与 dataDate 不一致")
        ok = False
    # ★2027-01-01 修：pullHealth.need 是「数据日开盘前需做冲高回落判定的 T+1 仓位」，
    #   其中当日卖出离场的不会再出现在收盘 positions 里，原断言拿收盘剩余持仓比必然误报。
    #   正确期望 = 收盘仍持有的 T+1（entryDate < dataDate） ∪ 数据日卖出且买入日 < dataDate 的票。
    held_t1 = {p.get("code") for p in (j.get("positions") or [])
               if p.get("code") and str(p.get("entryDate") or "") < str(j.get("dataDate") or "")}
    sold_today_t1 = {c.get("code") for c in (led.get("closed") or [])
                     if c.get("code") and str(c.get("sellDate") or "") == str(j.get("dataDate") or "")
                     and str(c.get("buyDate") or "") < str(j.get("dataDate") or "")}
    need_held = held_t1 | sold_today_t1
    need = set(ph.get("need") or [])
    ok_codes = set(ph.get("ok") or [])
    miss_map = ph.get("missing") or {}
    if need != need_held:
        print("::error::pullHealth.need 与开盘前 T+1 仓位不一致（need=%s 应=%s）"
              % (",".join(sorted(need)), ",".join(sorted(need_held))))
        ok = False
    unseen = need_held - (ok_codes | set(miss_map.keys()))
    if unseen:
        print("::error::T+1 持仓缺少 5m 判定记录（pullHealth 未覆盖）：%s" % ",".join(sorted(unseen)))
        ok = False
    both = ok_codes & set(miss_map.keys())
    if both:
        print("::error::同一持仓同时出现在 ok 与 missing：%s" % ",".join(sorted(both)))
        ok = False
    if miss_map:
        print("::warning::5m 数据缺失（当日不触发冲高回落，已按原规则降级）：%s"
              % json.dumps(miss_map, ensure_ascii=False))
if not h.get("poolTotal") or h.get("poolTotal") < 4000:
    print("::error::股票池不完整 poolTotal=%s" % h.get("poolTotal"))
    ok = False
if (h.get("failRate") or 0) > 0.20:
    print("::error::取数失败率过高 %.1f%%" % ((h.get("failRate") or 0) * 100))
    ok = False
dd = j.get("dataDate") or ""
today = (datetime.datetime.utcnow() + datetime.timedelta(hours=8)).date().isoformat()
if dd > today:
    print("::error::dataDate %s 在未来（今天 %s）" % (dd, today))
    ok = False
w = j.get("lhbWindow") or {}
if w.get("ok") is False and (j.get("candidates") or []):
    print("::error::龙虎榜时点未到却产出候选")
    ok = False
if not ok:
    sys.exit(1)
print("OK")
