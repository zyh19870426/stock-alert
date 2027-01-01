#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
复算闸门：决定「这一小时要不要真的跑重量级复算」
=================================================
背景（2026-12-07 实测）：
  本仓 GitHub Actions 的 schedule 系统性延迟 4.5~14.5 小时（见 nt-hourly-sync.yml 注释），
  espv1-plan / cv4-plan 原来只写两个固定时点，一旦被推迟，当天就错过收盘后的那份清单
  （12-07 实测：cv4-plan 0 次定时触发、8 次全是手动；espv1-plan 18:40 的 cron 拖到 02:51 才跑）。

做法：workflow 改「每小时触发一次」，真正的重量级复算由本闸门把关：
  ① 未到当天窗口（ESP 18:40 / CV4 15:05）→ 跳过
  ② 清单已是最新收盘日（stamp/plan 的 dataDate == latest_closed_day(now)）→ 跳过
     ★12-14 修：原来比的是「== 今天」，导致周一/周末的合法清单（dataDate=上周五）
       永远判不成立，每天重复跑、且 12-12 周六那次空清单得以覆盖正确清单。
  ③ 今天已尝试 3 次仍没拿到最新数据（非交易日 / 数据源异常）→ 跳过，不再空跑；
     ★12-14 加日终兜底：工作日 22:00 后无视该上限，一直试到 24:00（独立 workflow plan-eod.yml 驱动）
  ④ 其余情况才跑

这样无论 GitHub 把这次 schedule 推迟到几点，只要当天有一次落在窗口之后，就一定会补上；
窗口前被推迟到窗口后的那次也照样会跑（因为当天还没成功）。
不赌时点、不重复跑、不产生噪音。

用法：
    python plan_gate.py --kind espv1            # 写 run=true/false 到 $GITHUB_OUTPUT
    python plan_gate.py --kind cv4 --force      # 手动触发：强制跑
    python plan_gate.py --kind cv4 --stamp      # 复算成功、断言通过后调用：记一次尝试
"""
import argparse
import datetime
import json
import os
import sys
import trade_calendar as TC


KINDS = {
    "espv1": {"plan": "espv1-daily/data/plan.json", "stamp": "espv1-daily/data/plan-stamp.json",
              "schema": 2, "window": "1840", "name": "ESP-V1",
              # ★2026-12-27：ESP 新版清单必须与 ESP-V1 同日同步产出（两页同数据更新）
              "new_plan": "espv1-daily/data/plan-new.json",
              "sec_plan": "espv1-daily/data/plan-sec.json"},
    "cv4":   {"plan": "cv4-daily/data/plan.json",   "stamp": "cv4-daily/data/plan-stamp.json",
              "schema": 3, "window": "1505", "name": "CV4"},
}
MAX_ATTEMPTS = 3
CLOSE_HM = "1505"   # 工作日收盘数据可得时点（与 KINDS 里 cv4 的 window 对齐）
EOD_HM = "2200"     # 日终兜底起点：此后无视 attempts 上限，一直试到 24:00


def latest_closed_day(now):
    """此刻「应该已可拿到日线」的最新交易日。

    为什么不能直接用 date.today()（12-14 实测暴露）：
      gate 原来判「成功」的条件是 stamp.dataDate == 今天。但非当日收盘后，
      最新可得日线本来就不是今天——
        · 周一 09:00 前：最新日线是上周五；
        · 周六/周日：仍是上周五。
      于是每到周一（以及整个周末），周一凌晨 dawn_ok 跑成功后，dataDate 仍是上周五，
      判据永远不成立 ⇒ 每 5 分钟重跑，直到 attempts 撞满 3 才停手。
      12-12（周六）那次空清单覆盖正确清单，入口也正是这条判据失灵。
    所以判据改成「stamp.dataDate 是否已是最新收盘日」。
    """
    return TC.latest_closed_day(now)


def _load(fp):
    try:
        return json.load(open(fp, encoding="utf-8"))
    except Exception:
        return None


def write_stamp(cfg, ok=True):
    plan = _load(cfg["plan"]) or {}
    today = datetime.date.today().isoformat()
    old = _load(cfg["stamp"]) or {}
    attempts = int(old.get("attempts") or 0) + 1 if old.get("date") == today else 1
    # ★2027-01-01 修：stamp.dataDate 只代表 V1 自身数据日，不再被未同步的 plan-new 拉低；
    #   三份清单是否同步由 decide 里的 newDataDate/secDataDate 检查独立把关。
    if ok:
        dd = plan.get("dataDate")
        nd = (_load(cfg["new_plan"]) or {}).get("dataDate") if cfg.get("new_plan") else None
        sd = (_load(cfg["sec_plan"]) or {}).get("dataDate") if cfg.get("sec_plan") else None
    else:
        # 失败尝试只累加 attempts，绝不推进 dataDate，防止引擎写出半截文件后体检失败却被当成成功
        dd = old.get("dataDate")
        nd = old.get("newDataDate")
        sd = old.get("secDataDate")
    st = {"date": today, "dataDate": dd,
          "newDataDate": nd, "secDataDate": sd,
          "generatedAt": plan.get("generatedAt"), "attempts": attempts,
          "at": datetime.datetime.now().isoformat(timespec="seconds")}
    os.makedirs(os.path.dirname(cfg["stamp"]), exist_ok=True)
    json.dump(st, open(cfg["stamp"], "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("[gate] 记录尝试：%s %s attempts=%d dataDate=%s"
          % (cfg["name"], today, attempts, st["dataDate"]))
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--kind", required=True, choices=sorted(KINDS))
    ap.add_argument("--force", action="store_true", help="忽略时点/已生成判断，强制复算")
    ap.add_argument("--stamp", action="store_true", help="记录本次尝试（默认仅记次数，需配合 --ok 才推进 dataDate）")
    ap.add_argument("--ok", action="store_true", help="与 --stamp 连用：表示复算+体检全部通过")
    ap.add_argument("--decide", action="store_true",
                    help="只往 stdout 打一行 RUN / SKIP（供寄生兜底 workflow 判断），不写 GITHUB_OUTPUT")
    args = ap.parse_args()

    cfg = KINDS[args.kind]
    if args.stamp:
        return write_stamp(cfg, ok=args.ok)

    now = datetime.datetime.now()                 # 时区由 workflow 的 TZ=Asia/Shanghai 决定
    today = now.date().isoformat()
    hm = now.strftime("%H%M")
    reason = None

    if not args.force:
        # ① 时点：必须等收盘数据/龙虎榜窗口；凌晨盘前（<09:00）ESP-V1 放行补跑
        # ★2026-12-08：仅 ESP-V1 在凌晨/盘前（<09:00）放行。实测本仓 schedule 每天只执行
        #   1 次且总落在凌晨 00:15~05:21；若仍按「未到 18:40 窗口」跳过就等于永远不复算
        #   （12-06 03:06、12-07 03:08 两次自动运行正是被这条挡掉，产物 candidates=0）。
        #   凌晨时 T-1 日线已定稿、T-1 龙虎榜已披露、快照仍是昨收值，与昨晚窗口后等价；
        #   espv1_independent.py 的 lhb_window_ok 已同步放宽。
        #   CV4 不放宽：其窗口 15:05 是"当日收盘即用"，凌晨跑会拿到上一日数据。
        # ★2026-12-12 修：去掉「周末不限」豁免。12-12（周六）16:06 被放行后，
        #   espv1_independent 的龙虎榜窗口（18:40）判空 => candidates=[]，
        #   把 12-11 20:27 生成的正确清单（002599/603091）覆盖成空，页面待买变空。
        #   周末/盘中的 09:00-18:40 与工作日同样禁止；20:00 后照常补跑（数据同 T-1，幂等）。
        dawn_ok = (args.kind == "espv1" and hm < "0900")
        # ★12-14：日终兜底。工作日 22:00 后不再因 attempts 上限放弃——本仓 schedule
        #   实测一天只落地 1~4 次，「试满 3 次停手」在「整天没落地到窗口之后」时等于当天无清单
        #   （12-10 cv4 唯一一次落地在北京 10:55 < 15:05，整天没出清单，次日 16:57 才补上）。
        #   周末不启用：没有新数据，放行只会空跑。
        # ★2026-12-17 用户定案：ESP-V1 在 18:40 窗口之后只要还没选出（dataDate 未到最新收盘日）
        #   就一直重试，不再用 attempts 上限提前停手（原来 22:00 才放开、等日终兜底）。
        #   CV4 维持原口径（22:00 起），不做联动改动。
        retry_from = cfg["window"] if args.kind == "espv1" else EOD_HM
        eod_ok = (hm >= retry_from and TC.is_trade_date(now.date()))
        if not dawn_ok and hm < cfg["window"]:
            reason = "未到 %s 窗口（现在 %s）" % (cfg["window"], now.strftime("%H:%M"))
        else:
            st = _load(cfg["stamp"]) or {}
            lc = latest_closed_day(now).isoformat()
            _new_ok = True
            if str(st.get("dataDate")) == lc:
                if cfg.get("new_plan"):
                    _nj = _load(cfg["new_plan"])
                    _new_ok = bool(_nj and str(_nj.get("dataDate")) == lc)
                    if not _new_ok:
                        print("[gate] stamp 最新但新版 plan-new 未同步 → 需要补跑")
                if _new_ok and cfg.get("sec_plan"):
                    _sj = _load(cfg["sec_plan"])
                    if not (_sj and str(_sj.get("dataDate")) == lc):
                        _new_ok = False
                        print("[gate] stamp 最新但板块版 plan-sec 未同步 → 需要补跑")
            if str(st.get("dataDate")) == lc and _new_ok:
                reason = "已是最新收盘日清单（stamp dataDate=%s）" % lc
            elif st.get("date") == today and int(st.get("attempts") or 0) >= MAX_ATTEMPTS \
                    and not eod_ok:
                reason = "今日已尝试 %d 次仍无最新数据（数据源异常/非交易日），停止重试" \
                         % int(st.get("attempts") or 0)
            # ② 兼容没有 stamp 的旧状态：plan 本身就是最新收盘日的产物才跳过
            if reason is None:
                j = _load(cfg["plan"])
                if j is not None and j.get("schema") != cfg["schema"]:
                    print("[gate] %s schema=%s ≠ %s → 需要跑"
                          % (cfg["plan"], j.get("schema"), cfg["schema"]))
                elif j is not None and str(j.get("dataDate")) == lc \
                        and str(j.get("generatedAt") or "")[:10] >= lc:
                    _nj2 = _load(cfg.get("new_plan")) if cfg.get("new_plan") else None
                    _sj2 = _load(cfg.get("sec_plan")) if cfg.get("sec_plan") else None
                    _sec_ok2 = (not cfg.get("sec_plan")) or bool(_sj2 and str(_sj2.get("dataDate")) == lc
                                                                and str(_sj2.get("generatedAt") or "")[:10] >= lc)
                    if not _sec_ok2:
                        reason = None
                        print("[gate] plan 已最新但板块版 plan-sec 未同步 → 需要补跑")
                    elif cfg.get("new_plan") and not (_nj2 and str(_nj2.get("dataDate")) == lc
                                                    and str(_nj2.get("generatedAt") or "")[:10] >= lc):
                        print("[gate] plan 已最新但新版 plan-new 未同步（dataDate=%s）→ 需要补跑"
                              % ((_nj2 or {}).get("dataDate")))
                    else:
                        reason = "plan 已含最新收盘日数据（dataDate=%s，生成于 %s），无需重跑" \
                                 % (j.get("dataDate"), j.get("generatedAt"))

    run = reason is None
    # ★2026-12-10：新增 --decide。寄生兜底 workflow（sector-fng.yml 末尾）用它决定要不要跑，
    #   必须只输出一行 RUN/SKIP，不能污染 GITHUB_OUTPUT（那里只有 espv1-plan 主 job 用）。
    if args.decide:
        print("RUN" if run else "SKIP")
        return 0
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write("run=%s\n" % ("true" if run else "false"))
            f.write("reason=%s\n" % (reason or "需要复算"))
    print("[gate] %s → run=%s（%s）" % (cfg["name"], run, reason or "需要复算"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
