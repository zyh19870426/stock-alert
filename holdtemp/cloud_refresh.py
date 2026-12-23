# -*- coding: utf-8 -*-
"""持仓股温度 · 云端每日生成（GitHub Actions，不依赖任何本地电脑）。

与本地研究版 holding_temp.py 完全同口径，只是数据来源改为仓库内自带的数据包：
  - 历史底座：holdtemp/data/store_slim.json.gz（原 _qmt_store_2015.json 中当前持仓+行业抽样涉及的 307 只）
  - 真实成交额：holdtemp/data/amount_slim.json.gz（原 amount 矩阵的对应列，避免前复权价×量在除权日的阶跃）
  - 增量种子：holdtemp/data/cache_seed.json.gz（已到 2026-12-21 的增量日线，含 baostock 真实成交额）
  - 增量行情：腾讯前复权日线（web.ifzq.gtimg.cn）优先；腾讯在 GitHub runner 出口被拒（501）
    时自动切 BaoStock 前复权日线（adjustflag=2，与腾讯 qfq / 底座口径逐位对拍一致，且带真实成交额）。
    两者均不可用时才回退「收盘价×量」代理（与本地版兜底逻辑一致）
  - 持仓清单：仓库根 config.json -> holdings[]
  - 行业成分：仓库根 board-members.json

输出：仓库根 holding-temp.json；页面 holding-temp.html 会多源取最新（同域旧副本 → GitHub raw/jsDelivr）覆盖。
任何一只核心持仓都算不出来时不写文件并退出非 0（宁可不更新，不写半截数据）。
"""
from __future__ import annotations

import gzip
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DATA = HERE / "data"
sys.path.insert(0, str(ROOT))

from holdtemp.core import parse_stock, calculate_stock, mean  # noqa: E402
from holdtemp.factors import compute_raw  # noqa: E402
from holdtemp.enhanced import calc_enhanced  # noqa: E402

BJ = timezone(timedelta(hours=8))
MAX_PER_BK = 40
HS300 = "000300"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")
TX_HOSTS = ["https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
            "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/fqkline/get"]


def zone(v):
    if v is None:
        return "数据不足"
    return "极度恐惧" if v < 10 else "恐惧" if v < 30 else "中性" if v < 70 else "贪婪" if v < 90 else "极度贪婪"


def bs_code(code):
    if code == HS300:
        return "sh.000300"
    return ("sh." if code[0] in "56" else "sz." if code[0] in "0123" else "bj.") + code


def gz_json(path, default=None):
    if not path.exists():
        return default
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


def next_day(dstr):
    return (datetime.strptime(dstr, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")


_BS_LOGIN = None
_BS_FALLBACK_NOTIFIED = False


def fetch_bs(code, start_date, end_date):
    """BaoStock 前复权日线（adjustflag=2，与腾讯 qfq 逐位对拍一致；vol=手，amount=元）。

    GitHub runner 出口对腾讯返回 HTTP 501 时作兜底；单次查询不限 640 根，
    且自带真实成交额（比腾讯的 0 代理更准确）。
    """
    global _BS_LOGIN
    import baostock as bs

    def _login():
        global _BS_LOGIN
        lg = bs.login()
        if lg.error_code != "0":
            raise RuntimeError("BaoStock登录失败：%s" % lg.error_msg)
        _BS_LOGIN = True

    if _BS_LOGIN is None:
        _login()
    rs = None
    for attempt in range(2):
        rs = bs.query_history_k_data_plus(
            bs_code(code), "date,open,high,low,close,volume,amount",
            start_date=start_date, end_date=end_date, frequency="d", adjustflag="2")
        if rs.error_code == "0":
            break
        # 长批量查询中 BaoStock 服务端可能踢掉登录态，重登后再试一次
        if attempt == 0 and ("未登录" in rs.error_msg or "login" in rs.error_msg.lower()):
            _BS_LOGIN = None
            _login()
            continue
        raise RuntimeError("BaoStock取数失败 %s: %s" % (code, rs.error_msg))
    ds, oo, cc, hh, ll, vv, aa = [], [], [], [], [], [], []
    while rs.next():
        row = rs.get_row_data()
        try:
            d_, o_, h_, l_, c_, vol_, amt_ = (row[0], float(row[1]), float(row[2]),
                                              float(row[3]), float(row[4]), float(row[5]), float(row[6]))
        except Exception:  # noqa: BLE001
            continue
        if c_ <= 0 or vol_ <= 0 or d_ < start_date or d_ > end_date:
            continue
        ds.append(d_); oo.append(o_); cc.append(c_); hh.append(h_)
        ll.append(l_); vv.append(vol_ / 100.0); aa.append(amt_)
    if not ds:
        return None
    return {"code": code, "date": ds, "open": oo, "close": cc, "high": hh,
            "low": ll, "vol": vv, "amount": aa, "src": "bs"}


def fetch_tx(code, start_date, end_date):
    """前复权日线：腾讯 qfq 优先，失败自动切 BaoStock adjustflag=2（量单位=手）。"""
    sym = bs_code(code).replace(".", "")
    last_err = None
    import time as _t
    for host in TX_HOSTS:
        for attempt in range(3):
            url = "%s?param=%s,day,%s,%s,640,qfq" % (host, sym, start_date, end_date)
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            try:
                with urllib.request.urlopen(req, timeout=20) as r:
                    j = json.loads(r.read().decode("utf-8", "ignore"))
            except Exception as e:  # noqa: BLE001
                last_err = e
                _t.sleep(0.6 + attempt * 1.2)
                continue
            node = (j.get("data") or {}).get(sym) or {}
            rows = node.get("qfqday") or node.get("day") or []
            ds, oo, cc, hh, ll, vv, aa = [], [], [], [], [], [], []
            for row in rows:
                try:
                    d_, o_, c_, h_, l_, v_ = (row[0], float(row[1]), float(row[2]),
                                              float(row[3]), float(row[4]), float(row[5]))
                except Exception:  # noqa: BLE001
                    continue
                if c_ <= 0 or d_ < start_date or d_ > end_date:
                    continue
                ds.append(d_); oo.append(o_); cc.append(c_); hh.append(h_)
                ll.append(l_); vv.append(v_); aa.append(0.0)
            if ds:
                return {"code": code, "date": ds, "open": oo, "close": cc, "high": hh,
                        "low": ll, "vol": vv, "amount": aa, "src": "tx"}
            break
    global _BS_FALLBACK_NOTIFIED
    if last_err and not _BS_FALLBACK_NOTIFIED:
        print("  腾讯日线失败（%s），切换 BaoStock 兜底" % last_err, flush=True)
        _BS_FALLBACK_NOTIFIED = True
    bs_err = None
    try:
        bs_data = fetch_bs(code, start_date, end_date)
    except Exception as e:  # noqa: BLE001
        bs_err = e
        bs_data = None
    if bs_data:
        return bs_data
    if last_err:
        raise RuntimeError("腾讯日线取数失败 %s: %s；BaoStock兜底亦失败: %s" % (code, last_err, bs_err))
    return None


def prev_day(dstr):
    return (datetime.strptime(dstr, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")


def fetch_full_tx(code, end_date, floor="2014-01-01"):
    """腾讯单次最多 640 根日线，按「最早日期-1天」向前翻页拼全历史。"""
    got = {}
    end = end_date
    for _ in range(20):
        new = fetch_tx(code, floor, end)
        if not new:
            break
        if new.get("src") == "bs":
            # BaoStock 单次不限 640 根，已一次取全，无需翻页
            return new
        added = 0
        for i, d in enumerate(new["date"]):
            if d in got:
                continue
            got[d] = (new["open"][i], new["close"][i], new["high"][i],
                      new["low"][i], new["vol"][i], new["amount"][i])
            added += 1
        if not added:
            break
        earliest = min(got)
        if earliest <= floor:
            break
        end = prev_day(earliest)
    if not got:
        return None
    ds = sorted(got)
    ks = list(zip(*[got[d] for d in ds]))
    return {"code": code, "date": ds, "open": list(ks[0]), "close": list(ks[1]),
            "high": list(ks[2]), "low": list(ks[3]), "vol": list(ks[4]), "amount": list(ks[5])}


def merge_bar(old, new):
    if not old:
        return new
    keys = ("open", "close", "high", "low", "vol", "amount")
    mp = {d: i for i, d in enumerate(old["date"])}
    out = {"date": list(old["date"])}
    for k in keys:
        out[k] = list(old.get(k, [0.0] * len(old["date"])))
    for j, d in enumerate(new["date"]):
        if d in mp:
            i = mp[d]
            for k in keys:
                out[k][i] = new[k][j]
        else:
            mp[d] = len(out["date"])
            out["date"].append(d)
            for k in keys:
                out[k].append(new[k][j])
    order = sorted(range(len(out["date"])), key=lambda i: out["date"][i])
    for k in out:
        out[k] = [out[k][i] for i in order]
    return out


def build_nav(bars, codes):
    rets_by_date = {}
    for cc in codes:
        b = bars.get(cc)
        if not b or len(b["close"]) < 2:
            continue
        cl, ds = b["close"], b["date"]
        for i in range(1, len(cl)):
            if not cl[i - 1]:
                continue
            r = cl[i] / cl[i - 1] - 1
            if abs(r) < 0.5:
                rets_by_date.setdefault(ds[i], []).append(r)
    nav, out = 1.0, {}
    for d in sorted(rets_by_date):
        nav *= (1 + mean(rets_by_date[d]))
        out[d] = nav
    return out


class AmountBook:
    """精简真实成交额矩阵：date(YYYYMMDD) × code -> 元。"""

    def __init__(self):
        raw = gz_json(DATA / "amount_slim.json.gz", {"dates": [], "codes": [], "amount": []}) or {}
        self.rows = {int(d): i for i, d in enumerate(raw.get("dates") or [])}
        self.cols = {c: raw["amount"][i] for i, c in enumerate(raw.get("codes") or [])}

    def series(self, bar):
        col = self.cols.get(bar.get("code"))
        out = []
        for d in bar["date"]:
            if col is None:
                out.append(None)
                continue
            row = self.rows.get(int(d.replace("-", "")))
            v = col[row] if row is not None else 0
            out.append(float(v) if v and v > 0 else None)
        return out


def make_get_bar(store, cache, store_codes, amount_book, end_date):
    missed = {}

    def get_bar(code):
        if code in missed:
            return missed[code]
        if code in store["st"]:
            base = parse_stock(store, code)
            inc = cache["inc"].get(code)
            last = inc["date"][-1] if inc and inc["date"] else base["date"][-1]
            if last < end_date:
                new = fetch_tx(code, next_day(last), end_date)
                if new:
                    inc = merge_bar(inc, new) if inc else new
            bar = merge_bar(base, inc) if inc else dict(base)
            bar["code"] = code
            ra = amount_book.series(bar)
            if inc:
                amap = {d: a for d, a in zip(inc["date"], inc["amount"]) if a and a > 0}
                for i, d in enumerate(bar["date"]):
                    if ra[i] is None and d in amap:
                        ra[i] = amap[d]
            return bar, ra
        # 不在精简底座：才出现的新持仓/新行业成分，整段翻页拉腾讯历史（无真实成交额历史的用代理）
        b = cache["full"].get(code)
        if not b or not b.get("date") or b["date"][-1] < end_date:
            one = fetch_full_tx(code, end_date)
            if one:
                b = merge_bar(b, one) if b else one
        if not b:
            missed[code] = (None, None)
            return None, None
        b["code"] = code
        ra = amount_book.series(b)
        return b, ra

    return get_bar


def main():
    t0 = time.time()
    now = datetime.now(BJ)
    today = now.strftime("%Y-%m-%d")
    # 盘中（<15:05）不允许把今天未定盘的 bar 当收盘值
    if now.hour * 60 + now.minute < 15 * 60 + 5:
        end_date = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    else:
        end_date = today

    store = gz_json(DATA / "store_slim.json.gz")
    if not store or not store.get("st"):
        print("缺少 holdtemp/data/store_slim.json.gz", file=sys.stderr)
        sys.exit(2)
    store_codes = set(json.loads((DATA / "store_codes.json").read_text(encoding="utf-8")))
    cache = gz_json(DATA / "cache_seed.json.gz", {"inc": {}, "full": {}}) or {"inc": {}, "full": {}}
    cache.setdefault("inc", {})
    cache.setdefault("full", {})
    amount_book = AmountBook()

    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    holdings = cfg.get("holdings") or []
    if not holdings:
        print("config.json 持仓为空，拒绝写出", file=sys.stderr)
        sys.exit(2)
    board = json.loads((ROOT / "board-members.json").read_text(encoding="utf-8"))
    mem = board["members"]
    bnames = {b["c"]: b["n"] for b in board["boards"]}
    code2bk = {}
    for bk, members in mem.items():
        for c in members:
            code2bk.setdefault(c, bk)
    print("持仓 %d 只，截止 %s（窗口截断至 %s）" % (len(holdings), today, end_date), flush=True)

    get_bar = make_get_bar(store, cache, store_codes, amount_book, end_date)
    hold_bars, all_bars = {}, {}
    for x in holdings:
        c = x["code"]
        hold_bars[c] = get_bar(c)
        if hold_bars[c][0]:
            all_bars[c] = hold_bars[c][0]
    # 收盘后首轮：个别持仓没拿到今日 bar 时（接口刚切换/尚未落定），隔 3 秒补拉一次；
    # 仍没有则视为停牌（正常保留其最后交易日），不会把盘中半截数据写进去。
    if end_date == today:
        stale = [c for c, (b, _) in hold_bars.items() if b and b["date"][-1] < today]
        if stale:
            time.sleep(3)
            for c in stale:
                nb, nr = get_bar(c)
                if nb and nb["date"][-1] > hold_bars[c][0]["date"][-1]:
                    hold_bars[c] = (nb, nr)
                    all_bars[c] = nb

    def sample_members(bk):
        ms = sorted(c for c in mem.get(bk, []) if c in store_codes)
        if len(ms) <= MAX_PER_BK:
            return ms
        step = len(ms) / MAX_PER_BK
        return [ms[int(k * step)] for k in range(MAX_PER_BK)]

    bk_samples = {}
    for x in holdings:
        c = x["code"]
        bk = code2bk.get(c)
        if bk and bk not in bk_samples:
            ms = sample_members(bk)
            bk_samples[bk] = ms
            for cc in ms:
                bb, _ = get_bar(cc)
                if bb:
                    all_bars[cc] = bb
    need_hs300 = any(not code2bk.get(x["code"]) for x in holdings)
    if need_hs300:
        hb, _ = get_bar(HS300)
        if hb:
            all_bars[HS300] = hb

    sec_map = {bk: build_nav(all_bars, ms) for bk, ms in bk_samples.items()}
    hs_nav = {}
    if need_hs300 and all_bars.get(HS300):
        hb = all_bars[HS300]
        if hb["close"] and hb["close"][0]:
            hs_nav = {hb["date"][i]: hb["close"][i] / hb["close"][0] for i in range(len(hb["close"]))}

    stocks, errors = [], []
    for x in holdings:
        c = x["code"]
        bar, ra = hold_bars.get(c, (None, None))
        if not bar or len(bar["close"]) < 250:
            errors.append(c)
            stocks.append({"code": c, "name": x.get("name", c), "err": "数据不足"})
            continue
        bk = code2bk.get(c)
        sec = sec_map.get(bk, {}) if bk else hs_nav
        core = calculate_stock(bar, sec, c, real_amount=ra)
        raw, meta = compute_raw(bar, sec, ra, c, skip_relative=True)
        enh = calc_enhanced(raw)

        li = len(bar["close"]) - 1
        temp = core["smooth5"][li]
        temp_prev = core["smooth5"][li - 1] if li >= 1 else None
        enh_v = enh[li]
        chg = (bar["close"][li] / bar["close"][li - 1] - 1) * 100 if bar["close"][li - 1] else None
        stocks.append({
            "code": c, "name": x.get("name", c),
            "industry": bnames.get(bk, "") if bk else "（无行业映射）",
            "date": bar["date"][li], "close": round(bar["close"][li], 2),
            "chg": None if chg is None else round(chg, 2),
            "temp": None if temp is None else round(temp, 1),
            "tempPrev": None if temp_prev is None else round(temp_prev, 1),
            "zone": zone(temp), "enh": None if enh_v is None else round(enh_v, 1),
            "enhZone": zone(enh_v),
        })
        print("  %s %s 温度 %s %s | 增强 %s | %s 收%.2f %s%%" % (
            c, x.get("name"), stocks[-1]["temp"], stocks[-1]["zone"], stocks[-1]["enh"],
            stocks[-1]["date"], stocks[-1]["close"], stocks[-1]["chg"]), flush=True)

    if errors:
        print("以下持仓算不出温度，拒绝写出：%s" % ",".join(errors), file=sys.stderr)
        sys.exit(1)

    datas = [s["date"] for s in stocks if s.get("date")]
    asof = max(datas) if datas else end_date
    if asof == today and now.hour * 60 + now.minute < 15 * 60 + 5:
        print("异常：盘中产出了今日 %s 的收盘值，拒绝写出" % today, file=sys.stderr)
        sys.exit(1)
    result = {"asOf": asof, "genAt": now.strftime("%Y-%m-%d %H:%M:%S"),
              "source": "github", "count": len(stocks), "stocks": stocks}
    tmp = ROOT / "holding-temp.json.tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(result, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, ROOT / "holding-temp.json")
    print("完成 %d 只, 耗时%.0fs -> holding-temp.json (asOf=%s)" % (len(stocks), time.time() - t0, asof), flush=True)


if __name__ == "__main__":
    main()
