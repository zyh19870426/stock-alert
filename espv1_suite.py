# -*- coding: utf-8 -*-
"""ESP-V1 三清单统一复算套件（V1 + 冲高回落新版 + 板块过滤版）
=================================================================
为什么必须统一跑：plan.json / plan-new.json / plan-sec.json 要求 dataDate/targetDate 同步，
任何只跑 V1 的通道（nt-hourly-sync、sector-fng 寄生兜底、plan-eod）如果只更新 V1，
会让 plan-new / plan-sec 留在旧数据日 → plan_gate 判定「未同步」→ 无限重跑 + 自唤醒风暴。

顺序：V1（刷新或复用缓存）→ 体检 V1 → 新版(--no-fetch 复用 plan.json 与日线缓存) → 体检新版
      → 板块版(--no-fetch) → 体检板块版。
全部成功才返回 0（并可由调用方写 ok=True 的 stamp），任一失败立即非零退出，不把半截结果标成功。
"""
import argparse
import os
import subprocess
import sys

BASE = os.path.dirname(os.path.abspath(__file__))


def run_step(args, tee_path=None):
    print("\n===== [suite] %s =====" % " ".join(args), flush=True)
    p = subprocess.run(args, cwd=BASE)
    if p.returncode != 0:
        print("::error::[suite] 步骤失败（exit=%d）：%s" % (p.returncode, " ".join(args)), flush=True)
        return False
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-fetch", action="store_true", help="V1 也不刷新日线（复用缓存重算）")
    ap.add_argument("--stamp", action="store_true", help="全部成功后写入 ok=True 的 stamp（失败不调用）")
    args = ap.parse_args()
    py = sys.executable

    steps = []
    v1 = [py, "espv1_independent.py"] + (["--no-fetch"] if args.no_fetch else [])
    steps.append(v1)
    steps.append([py, "assert-plan.py"])
    steps.append([py, "espv1_new_independent.py", "--no-fetch"])
    steps.append([py, "assert-plan-new.py"])
    steps.append([py, "espv1_sec_independent.py", "--no-fetch"])
    steps.append([py, "assert-plan-sec.py"])

    for st in steps:
        if not run_step(st):
            # 失败也记一次尝试（不推进 dataDate），防止无意义高频空转
            try:
                subprocess.run([py, "plan_gate.py", "--kind", "espv1", "--stamp"], cwd=BASE)
            except Exception:
                pass
            return 1

    if args.stamp:
        if not run_step([py, "plan_gate.py", "--kind", "espv1", "--stamp", "--ok"]):
            return 1
    print("\n[suite] V1 / 新版 / 板块版 三清单复算与体检全部通过", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
