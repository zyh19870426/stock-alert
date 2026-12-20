"""云端刷新闸门（纯标准库，不依赖 pandas）：决定这一次调度要不要真的重算。

规则（宁可不跑，不可用半截数据）：
  1. 用上证指数新浪日线的最后一根日期当作「最新交易日 D」。
  2. 北京 09:15~15:05 盘中一律不刷新（避免当天半截 K 线进判定）。
  3. D == 北京时间今天 且 现在早于 15:10 → 当天日线可能还没定盘，不刷。
  4. 已发布的 tb-market.json 的 asof >= D → 已经是最新，不重复算。
  5. force（手动触发 / 带 limit 的冒烟）跳过 2~4。

用法： python tb_gate.py            # 打印 do=true/false 与原因，退出码 0
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

BJ = timezone(timedelta(hours=8))
IDX_URL = ("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
           "CN_MarketData.getKLineData?symbol=sh000001&scale=240&ma=no&datalen=6")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0 Safari/537.36"


def bj_now() -> datetime:
    return datetime.now(BJ)


def index_last_date(timeout: int = 20) -> str:
    req = urllib.request.Request(IDX_URL, headers={"User-Agent": UA, "Referer": "https://finance.sina.com.cn/"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        rows = json.loads(r.read().decode("utf-8", "ignore"))
    if not rows or not isinstance(rows, list):
        raise RuntimeError("新浪指数日线返回空")
    return str(rows[-1].get("day") or "")[:10]


def existing_asof(base: Path) -> str:
    p = base / "tb-market.json"
    if not p.exists():
        return ""
    try:
        return str(json.loads(p.read_text(encoding="utf-8")).get("asof") or "")
    except Exception:  # noqa: BLE001
        return ""


def gate(base: Path | None = None, force: bool = False) -> dict:
    base = Path(base) if base else Path.cwd()
    now = bj_now()
    hhmm = now.strftime("%H%M")
    today = now.strftime("%Y-%m-%d")
    try:
        d = index_last_date()
    except Exception as e:  # noqa: BLE001
        return {"do": False, "reason": f"取指数日线失败：{e}", "d": "", "now": now.strftime("%Y-%m-%d %H:%M"), "asof": existing_asof(base)}
    asof = existing_asof(base)
    res = {"d": d, "now": now.strftime("%Y-%m-%d %H:%M"), "asof": asof}
    if force:
        res.update(do=True, reason="force")
    elif "0915" <= hhmm < "1505":
        res.update(do=False, reason="盘中不刷新")
    elif d == today and hhmm < "1510":
        res.update(do=False, reason="当日日线未定盘")
    elif asof and asof >= d:
        res.update(do=False, reason=f"已是最新（asof={asof}）")
    else:
        res.update(do=True, reason="需要刷新")
    return res


if __name__ == "__main__":
    force = os.environ.get("TB_FORCE", "") in ("1", "true", "True") or "--force" in sys.argv
    g = gate(force=force)
    print(f"闸门：do={'true' if g['do'] else 'false'}  {g['reason']}  D={g.get('d')}  now={g.get('now')}  asof={g.get('asof')}", file=sys.stderr)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as fh:
            fh.write(f"run={'true' if g['do'] else 'false'}\n")
            fh.write(f"d={g.get('d')}\n")
    else:
        print("true" if g["do"] else "false")
