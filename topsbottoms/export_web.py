"""把全市场判定结果导出为静态网页可用的 JSON（供 stock-alert-console/topsbottoms 使用）。

输出（紧凑字段，供前端 index.html 的 toPayload 还原成与本地判定同结构的 payload）：
  market.json  小型汇总：数据日、更新时间、五档计数、右侧确认/左侧试探名单（含名称代码）
  stocks.json  全市场 5031 只的完整判定所需数值（含 8 日轨迹），供任意名称/代码查询

用法：
  python -m topsbottoms.export_web                 # 全量导出并同步到控制台目录
  python -m topsbottoms.export_web --limit 50      # 只导前 N 只（调试）
  python -m topsbottoms.export_web --no-copy       # 只写 out/webdata
"""
from __future__ import annotations

import argparse
import json
import shutil
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pandas as pd

from . import service

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "out"
DEFAULT_DEST = Path("D:/mywork/stock-alert-console/topsbottoms/data")

STATE_IDX = {"右侧确认": 0, "左侧试探": 1, "观察": 2, "非候选": 3, "数据不足": 4}
TOP_IDX = {"无": 0, "中": 1, "高": 2, "数据不足": 3}


def _r(x, nd=6):
    if x is None:
        return None
    try:
        v = float(x)
    except Exception:  # noqa: BLE001
        return None
    if v != v or v in (float("inf"), float("-inf")):
        return None
    return v


def payload_to_row(p):
    """账号 payload -> (紧凑行, 信号行|None, 状态)。云端刷新复用同一转换。"""
    r = p.get("raw") or {}
    nl = r.get("newlow20")
    trail = [[t["date"][5:], _r(t["close"], 3), STATE_IDX.get(t["state"], 4), TOP_IDX.get(t["top"], 0)]
             for t in p.get("trail") or []]
    row = [
        p["code"], p["name"], p["asof"], round(float(p["close"]), 2), int(p["bars"]),
        p["state"], p["top_state"], (round(float(p["verdict"]["invalidation"]), 2)
                                     if p["verdict"].get("invalidation") is not None else None),
        _r(r.get("pct3y")), _r(r.get("dd52")), _r(r.get("vr5"), 4), _r(r.get("vr"), 4),
        _r(r.get("m5")), _r(r.get("bias20")), _r(r.get("r8w")), _r(r.get("ret1"), 5),
        _r(r.get("atr_rank"), 4), _r(r.get("ma20"), 3), int(r.get("cand_days") or 0),
        (1 if nl else 0) if nl is not None else -1,
        "".join("1" if g else "0" for g in (r.get("g") or [0, 0, 0, 0])),
        (1 if p.get("margin_missing") else 0), (1 if p.get("margin_stale") else 0),
        p.get("margin_last") or "", p.get("kline_last") or "",
        trail,
    ]
    sig = None
    if p["state"] in ("右侧确认", "左侧试探"):
        sig = [p["code"], p["name"], p["asof"], round(float(p["close"]), 2), p["state"], p["top_state"],
               (round(float(p["verdict"]["invalidation"]), 2)
                if p["verdict"].get("invalidation") is not None else None),
               _r(r.get("pct3y")), _r(r.get("dd52")), _r(r.get("m5"))]
    return row, sig, p["state"]


def _one(args):
    code, px = args
    try:
        p = service.analyze(code, real_px=(px if px and px > 0 else None))
    except Exception as e:  # noqa: BLE001
        return None, str(e)[:60]
    return payload_to_row(p), None


def build(limit: int | None = None):
    st = OUT / "status.csv"
    codes = [c.strip().zfill(6) for c in pd.read_csv(st, dtype={"code": str})["code"]]
    if limit:
        codes = codes[:limit]
    try:
        qm = service.datasource.quote_map(codes)
    except Exception:  # noqa: BLE001
        qm = {}
    jobs = [(c, (qm.get(c) or {}).get("price")) for c in codes]

    rows, right, left, errs = [], [], [], []
    t0 = time.time()
    with ProcessPoolExecutor(max_workers=6) as ex:
        for i, (res, err) in enumerate(ex.map(_one, jobs, chunksize=16)):
            if err:
                errs.append((codes[i], err))
            else:
                row, sig, state = res
                rows.append(row)
                if sig:
                    (right if state == "右侧确认" else left).append(sig)
            if (i + 1) % 500 == 0 or i == len(codes) - 1:
                print(f"  导出 {i + 1}/{len(codes)}  {time.time() - t0:.0f}s", flush=True)

    counts = {"右侧确认": 0, "左侧试探": 0, "观察": 0, "非候选": 0, "数据不足": 0}
    for r in rows:
        counts[r[5]] = counts.get(r[5], 0) + 1
    asof = max((r[2] for r in rows), default="")
    rev = time.strftime("%Y%m%d%H%M")
    right.sort(key=lambda s: (s[7] if s[7] is not None else 9, s[0]))
    left.sort(key=lambda s: (s[7] if s[7] is not None else 9, s[0]))
    market = {"rev": rev, "asof": asof, "updated": time.strftime("%Y-%m-%d %H:%M"), "n": len(rows),
              "counts": counts, "right": right, "left": left}
    stocks = {"rev": rev, "asof": asof, "n": len(rows), "rows": rows}
    return market, stocks, errs


def meta_payload() -> dict:
    try:
        return service.meta()
    except Exception:  # noqa: BLE001
        return {"pools": []}


def write(market, stocks, dest: Path | None):
    outdir = OUT / "webdata"
    outdir.mkdir(parents=True, exist_ok=True)
    (outdir / "market.json").write_text(json.dumps(market, ensure_ascii=False, separators=(",", ":")), encoding="utf-8", newline="\n")
    (outdir / "stocks.json").write_text(json.dumps(stocks, ensure_ascii=False, separators=(",", ":")), encoding="utf-8", newline="\n")
    (outdir / "meta.json").write_text(json.dumps(meta_payload(), ensure_ascii=False, separators=(",", ":")), encoding="utf-8", newline="\n")
    print(f"market.json {len((outdir / 'market.json').read_bytes())} B  right={len(market['right'])} left={len(market['left'])}")
    print(f"stocks.json {len((outdir / 'stocks.json').read_bytes())} B  rows={len(stocks['rows'])}")
    if dest is not None:
        dest.mkdir(parents=True, exist_ok=True)
        for f in ("market.json", "stocks.json", "meta.json"):
            shutil.copyfile(outdir / f, dest / f)
        print(f"已同步到 {dest}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int)
    ap.add_argument("--no-copy", action="store_true")
    ap.add_argument("--dest", default=str(DEFAULT_DEST))
    a = ap.parse_args()
    market, stocks, errs = build(a.limit)
    if errs:
        print(f"失败 {len(errs)} 只：", errs[:8])
    write(market, stocks, None if a.no_copy else Path(a.dest))
    print("完成", market["updated"], market["counts"])


if __name__ == "__main__":
    main()
