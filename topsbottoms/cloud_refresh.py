"""云端每日刷新（GitHub Actions）：全市场顶底判定 -> tb-market.json / tb-stocks.json。

与本地发布同一套规则代码（features / rules / service / export_web.payload_to_row），
差别只在取数：云端不依赖本地 1.2GB 缓存，直接并发抓
  · 新浪日线（不复权 × 复权因子 = 前复权，取最近约 1450 个自然日，足够算满 750 根窗口）
  · 东财 datacenter-web RPTA_WEB_RZRQ_GGMX（按交易日分页取全市场融资余额，最近 14 个交易日）
  · 腾讯批量报价（名称 + 盘面价，用于把复权价换算回可读价）

闸门（宁可不跑，不可用半截数据）在 tb_gate.py：
  盘中不刷 / 当日日线未定盘不刷 / 已是最新不重复刷（force 可跳过）。
产出直接覆盖仓库根目录 tb-market.json、tb-stocks.json（工作流随后 commit + purge jsDelivr）。

用法：
  python -m topsbottoms.cloud_refresh             # 正式刷新（受闸门约束）
  TB_LIMIT=40 python -m topsbottoms.cloud_refresh # 冒烟：只算前 40 只，不写正式文件，只落 tb-smoke-rows.json
  TB_FORCE=1 ... 跳过闸门
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

BJ = timezone(timedelta(hours=8))
HERE = Path(__file__).resolve().parent
BASE = Path(os.environ.get("TB_OUT_DIR") or HERE.parent).resolve()

try:
    import tb_gate
except Exception:  # noqa: BLE001
    sys.path.insert(0, str(HERE.parent / "cloud"))
    import tb_gate  # type: ignore

import pandas as pd  # noqa: E402

from . import datasource, service, export_web  # noqa: E402

DAYS_BACK = 1450      # 日线回看自然日（≥750 交易日，够算 3 年分位/52 周高低）
SINA_N = 1500
MARGIN_DATES = 14     # 最近多少个交易日（覆盖 T-1 与 T-6 即可，留余量）
WORKERS = 24


def log(*a):
    print(*a, flush=True)


def _now():
    return datetime.now(BJ)


def _index_days(n: int = 40) -> list[str]:
    """上证指数近 n 根日线的日期（升序）——当作交易日历用（新浪指数日线最稳）。"""
    url = ("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
           f"CN_MarketData.getKLineData?symbol=sh000001&scale=240&ma=no&datalen={n}")
    rows = json.loads(datasource._http(url, timeout=20, referer="https://finance.sina.com.cn/").decode("utf-8", "ignore"))
    return [str(r["day"])[:10] for r in rows if r.get("day")]


def _dc(params: dict) -> dict:
    url = "https://datacenter-web.eastmoney.com/api/data/v1/get?" + urllib.parse.urlencode(params)
    last = None
    for i in range(3):
        try:
            return json.loads(datasource._http(url, timeout=25, retries=2).decode("utf-8", "ignore"))
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.2 * (i + 1))
    raise last


def fetch_margin_map(dates: list[str]) -> dict:
    """按交易日抓全市场个股融资余额 -> {code: [(date, rzye), ...]}（升序）。"""
    out: dict[str, dict] = {}

    def one(d):
        m: dict[str, float] = {}
        for pn in range(1, 32):
            try:
                j = _dc({"reportName": "RPTA_WEB_RZRQ_GGMX", "columns": "SCODE,RZYE,DATE",
                         "filter": f"(DATE='{d}')", "pageSize": 500, "pageNumber": pn,
                         "sortColumns": "SCODE", "sortTypes": "1", "source": "WEB", "client": "WEB"})
            except Exception as e:  # noqa: BLE001
                log(f"  ⚠ 两融 {d} 第 {pn} 页失败：{str(e)[:80]}（停止该日分页）")
                break
            res = j.get("result") or {}
            rows = res.get("data") or []
            for x in rows:
                c = str(x.get("SCODE") or "").strip()
                try:
                    v = float(x.get("RZYE"))
                except Exception:  # noqa: BLE001
                    continue
                if c and v == v and v > 0:
                    m[c] = v
            if len(rows) < 500:
                break
            time.sleep(0.15)
        return d, m

    with ThreadPoolExecutor(max_workers=4) as ex:
        for d, m in ex.map(one, dates):
            out[d] = m
            log(f"  两融 {d}: {len(m)} 只")
    by_code: dict[str, list] = {}
    for d in sorted(out):
        for c, v in out[d].items():
            by_code.setdefault(c, []).append((d, v))
    return by_code


def _raw_df(code: str, kstart: str, kend: str, mrows: list):
    kl = datasource._sina_kline(code, kstart, kend, n=SINA_N)
    if mrows:
        m = pd.DataFrame(mrows, columns=["date", "rzye"])
        m["date"] = pd.to_datetime(m["date"])
        m["rzye"] = pd.to_numeric(m["rzye"], errors="coerce")
        m = m.drop_duplicates("date").sort_values("date")
        return kl.merge(m, on="date", how="left")
    kl = kl.copy()
    kl["rzye"] = float("nan")
    return kl


def main() -> int:
    now = _now()
    limit = int(os.environ.get("TB_LIMIT") or 0)
    force = os.environ.get("TB_FORCE", "") in ("1", "true", "True")
    no_write = os.environ.get("TB_NO_WRITE", "") in ("1", "true", "True") or limit > 0

    if not force and not limit:
        g = tb_gate.gate(BASE, force=False)
        if not g["do"]:
            log(f"闸门跳过：{g['reason']}  D={g.get('d')}  now={g.get('now')}  asof={g.get('asof')}")
            return 0
        d_index = g.get("d") or ""
    else:
        d_index = os.environ.get("TB_INDEX_D") or tb_gate.index_last_date()

    uni = Path(os.environ.get("TB_UNIVERSE") or (BASE / "tb-universe.txt"))
    codes = [x.strip().zfill(6) for x in uni.read_text(encoding="utf-8").splitlines() if x.strip()]
    if limit:
        codes = codes[:limit]
    log(f"刷新开始 {now.strftime('%Y-%m-%d %H:%M')} 北京  指数最新交易日 D={d_index}  股票池 {len(codes)} 只")

    # 1) 名称 + 盘面价（腾讯批量报价，每批 60 只）
    qm = datasource.quote_map(codes, force=True)
    names = {c: (qm.get(c) or {}).get("name", "") for c in codes}
    prices = {c: (qm.get(c) or {}).get("price") for c in codes}
    miss_name = sum(1 for c in codes if not names.get(c))
    log(f"报价表 {len(qm)}/{len(codes)}（无名称 {miss_name}）")
    if len(qm) < len(codes) * 0.95:
        log("FAIL 报价表覆盖率过低（腾讯批量报价异常）")
        return 3

    # 2) 两融（最近 MARGIN_DATES 个交易日；T 日盘后一般只有到 T-1 的明细，缺的日期就是空）
    days = _index_days(MARGIN_DATES + 4)
    mdates = [d for d in days if d < d_index or d == d_index][-MARGIN_DATES:]
    log(f"抓两融日期：{mdates[0]} .. {mdates[-1]}（{len(mdates)} 天）")
    t0 = time.time()
    margin_by_code = fetch_margin_map(mdates)
    log(f"两融完成 {time.time() - t0:.0f}s，覆盖 {len(margin_by_code)} 只")

    # 3) 全市场并发判定
    kstart = (now - timedelta(days=DAYS_BACK)).strftime("%Y-%m-%d")
    kend = now.strftime("%Y-%m-%d")
    rows, right, left, errs = [], [], [], []
    t0 = time.time()

    def work(code):
        try:
            raw = _raw_df(code, kstart, kend, margin_by_code.get(code) or [])
            px = prices.get(code)
            p = service.analyze(code, real_px=(px if px and px > 0 else None), raw=raw, names=names)
            row, sig, state = export_web.payload_to_row(p)
            return code, row, sig, state, None
        except Exception as e:  # noqa: BLE001
            return code, None, None, None, str(e)[:100]

    done = 0
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        for code, row, sig, state, err in ex.map(work, codes):
            done += 1
            if err:
                errs.append((code, err))
            else:
                rows.append(row)
                if sig:
                    (right if state == "右侧确认" else left).append(sig)
            if done % 500 == 0 or done == len(codes):
                log(f"  判定 {done}/{len(codes)}  {time.time() - t0:.0f}s  失败 {len(errs)}")

    if errs:
        log(f"失败 {len(errs)} 只：{errs[:6]}")
    if not rows:
        log("FAIL 全部失败，未写入")
        return 4

    counts = {"右侧确认": 0, "左侧试探": 0, "观察": 0, "非候选": 0, "数据不足": 0}
    for r in rows:
        counts[r[5]] = counts.get(r[5], 0) + 1
    asof = max(r[2] for r in rows)
    cov = sum(1 for r in rows if r[24] == asof) / len(rows)
    log(f"asof={asof} 覆盖（kline_last==asof）{cov * 100:.1f}%  分布 {counts}")

    if not limit:
        if d_index and asof != d_index:
            log(f"FAIL 判定日 {asof} != 指数最新交易日 {d_index}（个股日线尚未更新齐，等下一次调度重试）")
            return 5
        if cov < 0.90:
            log(f"FAIL 当日日线覆盖率 {cov * 100:.1f}% < 90%（数据没更新齐，不用半截数据）")
            return 6
        if len(errs) > max(3, int(0.005 * len(codes))):
            log(f"FAIL 失败只数 {len(errs)} 超过 0.5% 阈值")
            return 7

    right.sort(key=lambda s: (s[7] if s[7] is not None else 9, s[0]))
    left.sort(key=lambda s: (s[7] if s[7] is not None else 9, s[0]))
    rev = now.strftime("%Y%m%d%H%M")
    market = {"rev": rev, "asof": asof, "updated": now.strftime("%Y-%m-%d %H:%M"), "n": len(rows),
              "counts": counts, "right": right, "left": left}
    stocks = {"rev": rev, "asof": asof, "n": len(rows), "rows": rows}

    if no_write:
        dump = Path(os.environ.get("TB_DUMP") or (BASE / "tb-smoke-rows.json"))
        dump.write_text(json.dumps({"rev": rev, "asof": asof, "rows": rows}, ensure_ascii=False), encoding="utf-8", newline="\n")
        log(f"[冒烟/未写正式文件] 行数据已写 {dump}（{len(rows)} 行）right={len(right)} left={len(left)}")
        return 0

    mpath = BASE / "tb-market.json"
    spath = BASE / "tb-stocks.json"
    mpath.write_text(json.dumps(market, ensure_ascii=False, separators=(",", ":")), encoding="utf-8", newline="\n")
    spath.write_text(json.dumps(stocks, ensure_ascii=False, separators=(",", ":")), encoding="utf-8", newline="\n")
    log(f"写入 {mpath.name} {mpath.stat().st_size} B（right={len(right)} left={len(left)}） / {spath.name} {spath.stat().st_size} B")
    log(f"完成 {market['updated']}  asof={asof}  rev={rev}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
