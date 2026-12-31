# -*- coding: utf-8 -*-
"""云端产出体检 · ESP 板块过滤操作清单（plan-sec.json / ledger-sec.json）
规则：以冲高回落卖出版本为基础，选股新增 P1（L2 板块涨停家数 >= 7 跳过顺延）；
      闸门/环境与同日 ESP-V1 plan.json 一致；账本独立（ledger-sec.json）；数据异常一律红灯。
"""
import io
import json
import sys

BASE = "espv1-daily/data/plan.json"
SEC = "espv1-daily/data/plan-sec.json"
LED = "espv1-daily/data/ledger-sec.json"


def load(fp):
    return json.load(io.open(fp, encoding="utf-8"))


try:
    a = load(BASE)
    j = load(SEC)
    led = load(LED)
except Exception as e:
    print("::error::读不到板块过滤版产出: %r" % (e,))
    sys.exit(1)

g = j.get("gate") or {}
print("SEC dataDate=%s target=%s gate=%s zbMa=%s cands=%d skipped=%d pos=%d closed=%d generator=%s" % (
    j.get("dataDate"), j.get("targetDate"), "停手" if g.get("paused") else "放行", g.get("zbMa"),
    len(j.get("candidates") or []), len(j.get("sectorSkipped") or []),
    len(j.get("positions") or []), len(led.get("closed") or []), j.get("generator")))

ok = True
if j.get("schema") != 2:
    print("::error::schema 不是 2")
    ok = False
if j.get("generator") != "espv1_sec_independent.py":
    print("::error::generator 不是 espv1_sec_independent.py")
    ok = False
if j.get("dataDate") != a.get("dataDate") or j.get("targetDate") != a.get("targetDate"):
    print("::error::dataDate/targetDate 与 ESP-V1 不同步（sec=%s/%s espv1=%s/%s）" % (
        j.get("dataDate"), j.get("targetDate"), a.get("dataDate"), a.get("targetDate")))
    ok = False
ga = j.get("gate") or {}
gb = a.get("gate") or {}
_gate_ok = (ga.get("date") == gb.get("date") and bool(ga.get("paused")) == bool(gb.get("paused")))
for _k in ("zbMa", "premLag", "zbRateToday", "regToday"):
    _x, _y = ga.get(_k), gb.get(_k)
    if (_x is None) != (_y is None) or (_x is not None and abs(float(_x) - float(_y)) > 1e-6):
        _gate_ok = False
if not _gate_ok:
    print("::error::gate 与 ESP-V1 不一致（本地重算与 plan.json 的闸门字段差异）")
    ok = False
v = j.get("variant") or {}
if v.get("id") != "esp-sec-pull":
    print("::error::variant.id 不是 esp-sec-pull")
    ok = False
pp = (j.get("params") or {}).get("pull") or {}
if str(pp.get("T")) != "1030" or abs(float(pp.get("H", 0)) - 0.07) > 1e-9 or abs(float(pp.get("D", 0)) - 0.01) > 1e-9:
    print("::error::冲高回落参数异常 %s" % json.dumps(pp, ensure_ascii=False))
    ok = False
if (j.get("params") or {}).get("sectorZtThr") != 7:
    print("::error::板块涨停阈值不是 7：%r" % (j.get("params") or {}).get("sectorZtThr"))
    ok = False
sr = j.get("sectorRule") or {}
if sr.get("threshold") != 7:
    print("::error::sectorRule.threshold 不是 7")
    ok = False
sd = j.get("sectorDay") or {}
if sd.get("date") != j.get("dataDate"):
    print("::error::sectorDay.date(%s) 与 dataDate(%s) 不一致" % (sd.get("date"), j.get("dataDate")))
    ok = False

# ★规则自证：candidates 全部未触发板块过滤；sectorSkipped 全部触发（涨停家数 >= 7）
for c in (j.get("candidates") or []):
    if (c.get("secZt") or 0) >= 7:
        print("::error::candidates 里混入板块涨停>=7 的票：%s %s secZt=%s" % (c.get("code"), c.get("name"), c.get("secZt")))
        ok = False
        break
for c in (j.get("sectorSkipped") or []):
    if (c.get("secZt") or 0) < 7:
        print("::error::sectorSkipped 里混入未扩散的票：%s %s secZt=%s" % (c.get("code"), c.get("name"), c.get("secZt")))
        ok = False
        break
slots = int((j.get("params") or {}).get("slots") or 2)
if len(j.get("candidates") or []) > slots:
    print("::error::candidates 数量超过 slots")
    ok = False
if not g.get("paused") and not (j.get("lhbWindow") or {}).get("blocked"):
    kept = [c for c in (j.get("pickTrace") or []) if not c.get("secSkipped")]
    if (j.get("candidates") or []) != kept[:len(j.get("candidates") or [])]:
        print("::error::candidates 不是 pickTrace 保留项的前缀（顺延口径异常）")
        ok = False

if not isinstance(j.get("ledger"), dict):
    print("::error::plan-sec 缺少 ledger 字段")
    ok = False
else:
    lj = j["ledger"]
    if lj.get("asOf") != j.get("dataDate"):
        print("::error::plan-sec.ledger.asOf(%s) 与 dataDate(%s) 不一致" % (lj.get("asOf"), j.get("dataDate")))
        ok = False
    if lj.get("variant") != "sec-pull":
        print("::error::plan-sec.ledger.variant 不是 sec-pull")
        ok = False
if led.get("asOf") != j.get("dataDate"):
    print("::error::ledger-sec.asOf(%s) 与 dataDate(%s) 不一致" % (led.get("asOf"), j.get("dataDate")))
    ok = False
REASONS = {"止损", "回撤", "断板", "到期", "冲高回落"}
for c in (led.get("closed") or []):
    if c.get("reason") not in REASONS:
        print("::error::ledger-sec 卖出原因异常：%s %s" % (c.get("code"), c.get("reason")))
        ok = False
        break

if not ok:
    print("::error::板块过滤版产出体检未通过")
    sys.exit(1)
print("ASSERT SEC OK")
