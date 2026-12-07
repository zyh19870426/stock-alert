#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
CV4 v1.3 · 独立复算引擎（不依赖 QMT、不依赖本机开机）
=========================================================
用途：每个交易日收盘后，用公开行情接口重算 CV4 的全部判定，产出手机端可直接执行的
      操作清单（plan.json）：明日限价买单 / 明日必须卖出 / 持仓止盈价 / 观察池。

规则来源：`CV4-策略方案.json` v1.3（唯一参数源）+ QMT 端 `CV4.py`（v1.3 实盘实现）
本文件只做「同一套规则 + 独立数据源」，保证 规则与参数不走样；不承诺逐笔复现回测净值
（前复权算法与审计数据源不同，QMT 版文件头已写明同样的边界）。

六处判定（与 QMT 源码一一对应）：
  1) 股票池    冷清档：当日 250 日均额 < 全市场 33 分位；沪深300 通道独立纳入；
               剔除 688/689/4/8/920、ST/*ST、上市不足 300 交易日
  2) 1B 信号   close > MA60 且 MA60 > MA60[-20]，且为「首次转是」；close/120日最高 - 1 > -10%
  3) 闸门      沪深300 前一交易日 close > 前一日 MA60（数据不足按「关」）
  4) 回踩观察  触发后 10 个交易日内任意一日 low <= ref×0.98
  5) 限价入场  次日挂 ref×0.98×1.02（= ref×0.9996），全天有效；开盘低于挂价按开盘成交
  6) 出场      盘中 high >= entry×1.15 即卖（成交价 = max(1.15×entry, 开盘)）；
               满 90 个交易日 → 次日开盘卖；无止损、无移动止盈、无换仓

数据源（全部公开接口，无 token）：
  · 全市场名单/名称  → 新浪 Market_Center.getHQNodeData（hs_a 分页）
  · 前复权日线      → 腾讯 web.ifzq.gtimg.cn（qfq，330 根）
  · 日线兜底        → 东财 82.push2his（qfq）/ 新浪 quotes.sina.cn（云端实测稳定，ESP-V1 同源）
  · 沪深300 成分     → 新浪 hs300 节点（主）/ 东财 82.push2 BK0500（备）
  · 沪深300 指数     → 腾讯 sh000300（三源兜底，取数失败必须红灯，不放行）

用法：
  python cv4_independent.py                  # 全量拉取 + 复算 + 写 plan.json
  python cv4_independent.py --no-fetch       # 只用本地缓存（调试/复跑）
  python cv4_independent.py --sample 80      # 只算前 80 只（冒烟测试，不写生产）
"""

import os
import sys
import json
import time
import math
import datetime
import urllib.request
import urllib.error

# ---------------------------------------------------------------- 路径与常量
BASE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(BASE, "cache", "cv4_kline")
DATA_DIR = os.environ.get("CV4_DATA_DIR") or os.path.join(BASE, "cv4-daily", "data")
PLAN_OUT = os.path.join(DATA_DIR, "plan.json")
LEDGER_FILE = os.path.join(DATA_DIR, "cv4_ledger.json")

# 参数（唯一来源 = CV4-策略方案.json v1.3，不得擅改）
COLD_Q = 0.33
AMT_WIN = 250
MIN_BARS = 300
EXCLUDE = ("688", "689", "4", "8", "920")
MA_WIN = 60
SLOPE_LB = 20
HI_WIN = 120
DD_MAX = -10.0
PULLBACK = 2.0
WAIT = 10
BUY_BAND = 2.0
TP = 15.0
HOLD = 90
SLOTS = 12
LOT = 100
GATE_MA = 60
KLINE_N = MIN_BARS + 40

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")

STATS = {"fresh": 0, "cached": 0, "failed": 0, "poolTotal": 0}
# 数据源熔断（见 kline()）：连续网络失败计数 / 本轮已停用的源
SRC_DOWN = {}
SRC_DEAD = set()


def log(msg):
    print("[%s] %s" % (datetime.datetime.now().strftime("%H:%M:%S"), msg), flush=True)


# ---------------------------------------------------------------- HTTP
def http_json(url, headers=None, tries=3, timeout=20):
    hd = {"User-Agent": UA, "Accept": "*/*"}
    if headers:
        hd.update(headers)
    last = None
    for k in range(tries):
        try:
            req = urllib.request.Request(url, headers=hd)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
            if not raw:
                raise ValueError("empty body")
            return json.loads(raw.decode("utf-8", "replace"))
        except Exception as e:
            last = e
            time.sleep(0.4 * (k + 1))
    raise last


def http_text(url, headers=None, tries=3, timeout=20):
    hd = {"User-Agent": UA}
    if headers:
        hd.update(headers)
    last = None
    for k in range(tries):
        try:
            req = urllib.request.Request(url, headers=hd)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:
            last = e
            time.sleep(0.4 * (k + 1))
    raise last


def curl_json(url, timeout=20):
    """用系统 curl 取 JSON —— 东财对 Python 的 TLS 指纹会直接断连，curl 正常。
    Windows 10+ 与 ubuntu-latest 均自带 curl；失败再退回 urllib。"""
    import subprocess
    try:
        r = subprocess.run(["curl", "-s", "--max-time", str(timeout),
                            "-H", "User-Agent: " + UA, url],
                           capture_output=True, timeout=timeout + 5)
        txt = (r.stdout or b"").decode("utf-8", "replace").strip()
        if txt:
            return json.loads(txt)
    except Exception:
        pass
    return http_json(url, tries=1, timeout=timeout)


# ---------------------------------------------------------------- 股票池
def sina_list(node, num=100):
    """新浪板块分页，返回 [{symbol,code,name,amount}]"""
    out, page = [], 1
    while page <= 80:
        url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
               "Market_Center.getHQNodeData?page=%d&num=%d&sort=symbol&asc=1&node=%s"
               "&symbol=&_s_r_a=page" % (page, num, node))
        # 页级重试：云端曾在第 9 页 SSL 握手超时后直接 break，池只剩 411 只被断言红灯
        txt, last_err = None, None
        for att in range(3):
            try:
                txt = http_text(url, tries=1, timeout=20)
                break
            except Exception as e:
                last_err = e
                if att < 2:
                    time.sleep(3 * (att + 1))       # 3s / 6s 退避
        if txt is None:
            log("  板块 %s 第 %d 页三次失败：%s（池不完整，断言会红灯，不放行）"
                % (node, page, last_err))
            break
        txt = txt.strip()
        if not txt or txt in ("[]", "null"):
            break
        try:
            rows = json.loads(txt)
        except Exception:
            break
        if not rows:
            break
        for r in rows:
            sym = str(r.get("symbol") or "")
            code = str(r.get("code") or sym[-6:])
            name = str(r.get("name") or "")
            try:
                amt = float(r.get("amount") or 0)
            except Exception:
                amt = 0.0
            out.append({"symbol": sym, "code": code, "name": name, "amount": amt})
        page += 1
    return out


def load_pool(force=False):
    """全A剔除 科创/北交 + ST（名称判定）"""
    cache = os.path.join(BASE, "cache", "cv4_pool.json")
    today = datetime.datetime.now().strftime("%Y-%m-%d")
    if not force and os.path.isfile(cache):
        try:
            j = json.load(open(cache, encoding="utf-8"))
            if j.get("date") == today and len(j.get("rows") or []) > 4000:
                return j["rows"]
        except Exception:
            pass
    rows = sina_list("hs_a")
    keep = []
    for r in rows:
        c = r["code"]
        if c[:3] in EXCLUDE or c[:1] in ("4", "8"):
            continue
        if "ST" in r["name"].upper():
            continue
        if not r["symbol"].startswith(("sh", "sz")):
            continue
        keep.append(r)
    os.makedirs(os.path.dirname(cache), exist_ok=True)
    json.dump({"date": today, "rows": keep}, open(cache, "w", encoding="utf-8"),
              ensure_ascii=False)
    log("股票池：全A %d 只（已剔除科创/北交/ST）" % len(keep))
    return keep


def load_hs300():
    """沪深300 成分：新浪 hs300 节点（与股票池同源，最稳）；失败退回东财镜像。"""
    try:
        rows = sina_list("hs300")
        out = {}
        for r in rows:
            c = r["code"]
            if c[:3] in EXCLUDE or c[:1] in ("4", "8"):
                continue
            out[c] = r["name"]
        if len(out) >= 250:
            return out
        log("  新浪 hs300 只拿到 %d 只，退回东财" % len(out))
    except Exception as e:
        log("  新浪 hs300 失败：%s" % e)

    hosts = ("https://82.push2.eastmoney.com", "https://push2delay.eastmoney.com")
    hdr = {"Referer": "https://quote.eastmoney.com/"}
    for h in hosts:
        out = {}
        try:
            for pn in range(1, 6):
                q = ("/api/qt/clist/get?pn=%d&pz=100&po=1&np=1&fltt=2&invt=2&fid=f3"
                     "&fs=b:BK0500&fields=f12,f14" % pn)
                j = http_json(h + q, headers=hdr, tries=2, timeout=15)
                data = j.get("data") or {}
                diff = data.get("diff") or []
                for d in diff:
                    if d.get("f12"):
                        out[str(d["f12"])] = str(d.get("f14") or "")
                total = int(data.get("total") or 0)
                if not diff or (total and len(out) >= total):
                    break
            if len(out) >= 250:
                return out
        except Exception as e:
            log("  成分源 %s 失败：%s" % (h, e))
    return {}


# ---------------------------------------------------------------- 日线
def _cache_path(sym):
    return os.path.join(CACHE, "%s.json" % sym)


def _now_hm():
    return datetime.datetime.now().strftime("%H:%M")


def _after_close():
    """15:05 之后才认为当日 K 线已完成"""
    return datetime.datetime.now().strftime("%H%M") >= "1505"


def _cache_ok(fp):
    """同日缓存有效；但「盘中写的当日缓存」在收盘后必须作废重取，避免用半根日线。"""
    try:
        m = datetime.datetime.fromtimestamp(os.path.getmtime(fp))
        nowd = datetime.datetime.now().strftime("%Y-%m-%d")
        if m.strftime("%Y-%m-%d") != nowd:
            return False
        if m.strftime("%H%M") < "1505" and _after_close():
            return False          # 盘中缓存、收盘后重取
        return True
    except Exception:
        return False


def _em_secid(sym):
    """sh600000 → 1.600000 / sz000001 → 0.000001"""
    code = sym[-6:]
    return ("1." if sym.startswith("sh") else "0.") + code


def em_kline(sym, count=KLINE_N):
    """东财前复权日线（82 镜像；fqt=1）→ [{d,o,h,l,c,v}]"""
    url = ("https://82.push2his.eastmoney.com/api/qt/stock/kline/get?secid=%s"
           "&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56"
           "&klt=101&fqt=1&end=20500101&lmt=%d" % (_em_secid(sym), count))
    j = curl_json(url, timeout=8)
    data = (j or {}).get("data") or {}
    rows = data.get("klines") or []
    bars = []
    for r in rows:
        f = str(r).split(",")
        if len(f) < 6:
            continue
        try:
            bars.append({"d": f[0][:10], "o": float(f[1]), "c": float(f[2]),
                         "h": float(f[3]), "l": float(f[4]), "v": float(f[5])})
        except Exception:
            continue
    if not bars:
        raise ValueError("em no bars")
    return bars


def tx_kline(sym, count=KLINE_N):
    """腾讯前复权日线（备用源）"""
    url = ("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
           "?param=%s,day,,,%d,qfq" % (sym, count))
    try:
        j = http_json(url, tries=1, timeout=6)
    except Exception:
        time.sleep(1.5)                     # 腾讯偶发限流（501），退避后再试一次
        j = http_json(url, tries=1, timeout=6)
    d = ((j or {}).get("data") or {}).get(sym) or {}
    arr = d.get("qfqday") or d.get("day") or []
    bars = []
    for row in arr:
        if len(row) < 6:
            continue
        try:
            bars.append({"d": str(row[0])[:10], "o": float(row[1]), "c": float(row[2]),
                         "h": float(row[3]), "l": float(row[4]), "v": float(row[5])})
        except Exception:
            continue
    if not bars:
        raise ValueError("tx no bars")
    return bars


def sina_kline(sym, count=KLINE_N):
    """新浪日线兜底源（ESP-V1 云端同通道，实测 4605 只 0 失败）。
    返回字段统一成 {d,o,h,l,c,v}；新浪 day/open/high/low/close/volume 为字符串。"""
    url = ("https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService"
           ".getKLineData?symbol=%s&scale=240&ma=no&datalen=%d" % (sym, count))
    j = http_json(url, tries=1, timeout=10)
    if not isinstance(j, list) or not j:
        raise ValueError("sina no bars")
    bars = []
    for r in j:
        try:
            # ★单位对齐：新浪 volume=股，腾讯/东财 qfq 的 v=手；不除 100 会让
            # close*volume（250日均额）差 100 倍，冷清档 q33 判定失真。
            bars.append({"d": str(r["day"])[:10], "o": float(r["open"]),
                         "c": float(r["close"]), "h": float(r["high"]),
                         "l": float(r["low"]), "v": float(r["volume"]) / 100.0})
        except Exception:
            continue
    if not bars:
        raise ValueError("sina no bars")
    return bars


def kline(sym, count=KLINE_N, fetch=True):
    """日线：新浪 → 腾讯 → 东财 三源；先剔掉当日未完成的那根再落缓存。
    三源全失败才计入 failed，并打印每源错误（禁止静默失败）。

    ★2026-12-07 熔断：云端整轮 4400 只票，若某源（尤其是腾讯/东财）出口 IP 被限流，
      每只票都要空等 6~8 秒超时，一轮能跑 57 分钟（实测 3461s）甚至超时取消。
      这里按源计数：连续 25 次「网络类」失败就本轮停用该源；
      「无 K 线」（停牌/退市/新股）属个股问题，不计入熔断，避免误杀数据源。"""
    fp = _cache_path(sym)
    if os.path.isfile(fp) and (_cache_ok(fp) or not fetch):
        try:
            j = json.load(open(fp, encoding="utf-8"))
            if j.get("bars"):
                STATS["cached"] += 1
                return j
        except Exception:
            pass
    if not fetch:
        STATS["failed"] += 1
        return None

    today = datetime.datetime.now().strftime("%Y-%m-%d")
    errs = []
    # 新浪优先：ESP-V1 云端同通道 4605 只 0 失败 / 796s；腾讯/东财在云端出口 IP 上
    # 大面积握手超时，放前面会让每只票先耗满两次超时才轮到新浪（实测 run 卡死）。
    # 三源口径均为日线；CV4 引擎文件头已声明前复权算法差异边界，参数/规则不变。
    for src, fn in (("sina", sina_kline), ("tx", tx_kline), ("em", em_kline)):
        if src in SRC_DEAD:
            errs.append("%s:skipped" % src)
            continue
        try:
            bars = fn(sym, count)
            SRC_DOWN[src] = 0               # 任一成功即清零
            # 盘中取到的最后一根是未完成日线 → 剔除，避免用半根 bar 判信号
            if bars and bars[-1]["d"] == today and not _after_close():
                bars = bars[:-1]
            if not bars:
                raise ValueError("only-unfinished-bar")
            os.makedirs(CACHE, exist_ok=True)
            json.dump({"sym": sym, "bars": bars, "src": src},
                      open(fp, "w", encoding="utf-8"))
            STATS["fresh"] += 1
            return {"sym": sym, "bars": bars, "src": src}
        except Exception as e:
            errs.append("%s:%r" % (src, e))
            if not isinstance(e, ValueError):
                SRC_DOWN[src] = SRC_DOWN.get(src, 0) + 1
                if SRC_DOWN[src] >= 25 and src not in SRC_DEAD:
                    SRC_DEAD.add(src)
                    log("  ★ 数据源 %s 连续网络失败 %d 次 → 本轮停用（避免每只票空等超时）"
                        % (src, SRC_DOWN[src]))
            time.sleep(0.15)
    STATS["failed"] += 1
    log("  %s 三源全失败：%s" % (sym, " | ".join(errs)))
    # 失败退回旧缓存（并记入健康度）
    if os.path.isfile(fp):
        try:
            j = json.load(open(fp, encoding="utf-8"))
            if j.get("bars"):
                return j
        except Exception:
            pass
    return None


# ---------------------------------------------------------------- 指标
def features(bars):
    """算 av250 / MA60 / hi120 / 1B 火花 / 回撤，全部对齐 QMT 口径"""
    n = len(bars)
    if n < MIN_BARS:
        return None
    c = [b["c"] for b in bars]
    h = [b["h"] for b in bars]
    v = [b["v"] for b in bars]

    # av250：mean(close*volume)
    av_last = None
    run = 0.0
    for i in range(n):
        run += c[i] * v[i]
        if i >= AMT_WIN:
            run -= c[i - AMT_WIN] * v[i - AMT_WIN]
        if i == n - 1:
            av_last = run / AMT_WIN if (i >= AMT_WIN - 1 and AMT_WIN > 0) else None

    # MA60 序列（只留最近 SLOPE_LB+1 个够用）
    ma = [None] * n
    run = 0.0
    for i in range(n):
        run += c[i]
        if i >= MA_WIN:
            run -= c[i - MA_WIN]
        if i >= MA_WIN - 1:
            ma[i] = run / MA_WIN

    # hi120：滚动最高（含当日）
    hi = [None] * n
    from collections import deque
    dq = deque()
    for i in range(n):
        while dq and h[dq[-1]] <= h[i]:
            dq.pop()
        dq.append(i)
        while dq[0] < i - HI_WIN + 1:
            dq.popleft()
        hi[i] = h[dq[0]]

    i = n - 1
    if ma[i] is None or ma[i - SLOPE_LB] is None or not hi[i]:
        return None
    on = (c[i] > ma[i]) and (ma[i] > ma[i - SLOPE_LB])
    if i >= 1 and ma[i - 1] is not None and ma[i - 1 - SLOPE_LB] is not None:
        prev_on = (c[i - 1] > ma[i - 1]) and (ma[i - 1] > ma[i - 1 - SLOPE_LB])
    else:
        prev_on = False
    dd = (c[i] / hi[i] - 1.0) * 100.0
    return {"av": av_last, "dd": dd, "fire": bool(on and not prev_on),
            "close": c[i], "date": bars[i]["d"], "n": n}


def quantile_cold(values):
    if len(values) < 100:
        return None
    vals = sorted(values)
    return vals[int(len(vals) * COLD_Q)]


# ---------------------------------------------------------------- 闸门
def gate_state(index_bars):
    """沪深300：前一交易日 close > 前一日 MA60"""
    if not index_bars or len(index_bars) < GATE_MA + 2:
        return False, None, None
    c = [b["c"] for b in index_bars]
    ma = [None] * len(c)
    run = 0.0
    for i in range(len(c)):
        run += c[i]
        if i >= GATE_MA:
            run -= c[i - GATE_MA]
        if i >= GATE_MA - 1:
            ma[i] = run / GATE_MA
    prev = c[-2]
    m = ma[-2]
    if m is None:
        return False, prev, None
    return bool(prev > m), prev, m


# ---------------------------------------------------------------- 账本
def ledger_empty():
    return {"version": "1.0", "asOf": None, "watch": {}, "pendingBuy": {},
            "positions": [], "closed": [], "notes": []}


def load_ledger():
    if not os.path.isfile(LEDGER_FILE):
        return ledger_empty()
    try:
        j = json.load(open(LEDGER_FILE, encoding="utf-8"))
        base = ledger_empty()
        base.update(j or {})
        return base
    except Exception as e:
        log("账本损坏，按空账本处理：%s" % e)
        return ledger_empty()


def save_ledger(led):
    os.makedirs(DATA_DIR, exist_ok=True)
    json.dump(led, open(LEDGER_FILE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


def next_trade_date(d, dates):
    """数据日 → 下一交易日（用指数日历；数据日不在日历里则取日历最后一天之后）"""
    if d in dates:
        i = dates.index(d)
        if i + 1 < len(dates):
            return dates[i + 1]
    # 日历只到数据日：按自然日推（跳过周末）
    dt = datetime.datetime.strptime(d, "%Y-%m-%d").date()
    for _ in range(10):
        dt += datetime.timedelta(days=1)
        if dt.weekday() < 5:
            return dt.isoformat()
    return d


def advance_trade_days(d, n, dates):
    if d in dates:
        i = dates.index(d)
        if i + n < len(dates):
            return dates[i + n]
        rest = n - (len(dates) - 1 - i)
        dt = datetime.datetime.strptime(dates[-1], "%Y-%m-%d").date()
        while rest > 0:
            dt += datetime.timedelta(days=1)
            if dt.weekday() < 5:
                rest -= 1
        return dt.isoformat()
    dt = datetime.datetime.strptime(d, "%Y-%m-%d").date()
    rest = n
    while rest > 0:
        dt += datetime.timedelta(days=1)
        if dt.weekday() < 5:
            rest -= 1
    return dt.isoformat()


def tdays_between(a, b, dates):
    if a in dates and b in dates:
        return dates.index(b) - dates.index(a)
    da = datetime.datetime.strptime(a, "%Y-%m-%d").date()
    db = datetime.datetime.strptime(b, "%Y-%m-%d").date()
    n, d = 0, da
    while d < db:
        d += datetime.timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    return n


# ---------------------------------------------------------------- 主复算
def run(fetch=True, sample=0, out=None):
    t0 = time.time()
    pool = load_pool(force=not fetch)
    STATS["poolTotal"] = len(pool)
    if sample:
        pool = pool[:sample]
        log("★ 冒烟模式：只算前 %d 只，结果不写生产文件" % sample)

    # 指数（交易日历 + 闸门）
    idx = kline("sh000300", count=KLINE_N, fetch=fetch)
    if not idx:
        raise SystemExit("沪深300 指数取数失败，无法确定交易日历")
    idx_bars = idx["bars"]
    dates = [b["d"] for b in idx_bars]
    D = dates[-1]
    T = next_trade_date(D, dates)
    log("数据日 %s → 目标交易日 %s（指数 %d 根）" % (D, T, len(dates)))

    go, bench_prev, bench_ma = gate_state(idx_bars)
    log("闸门：沪深300 前收 %.2f vs MA60 %.2f → %s"
        % (bench_prev or 0, bench_ma or 0, "开" if go else "关"))

    hs = load_hs300()
    log("沪深300 成分：%d 只" % len(hs))

    # 逐票取数 + 算指标
    import concurrent.futures as cf
    feats = {}
    bars_by_code = {}
    perc_code = {}
    for r in pool:
        perc_code[r["code"]] = r

    def work(r):
        j = kline(r["symbol"], fetch=fetch)
        if not j:
            return r["code"], None, None
        f = features(j["bars"])
        return r["code"], f, j["bars"]

    def sweep(todo, workers, tag):
        done = 0
        with cf.ThreadPoolExecutor(max_workers=workers) as ex:
            for code, f, bars in ex.map(work, todo):
                done += 1
                if f and bars:
                    feats[code] = f
                    bars_by_code[code] = bars
                if done % 1000 == 0:
                    log("  %s %d/%d（新取 %d / 缓存 %d / 失败 %d）"
                        % (tag, done, len(todo), STATS["fresh"],
                           STATS["cached"], STATS["failed"]))

    sweep(pool, 12, "取数进度")
    # 限流/超时都是瞬时的：失败票隔 25 秒再补取两轮，避免把「暂时取不到」当成「没有数据」
    for rnd in (1, 2):
        missing = [r for r in pool if r["code"] not in feats]
        if len(missing) <= 2:
            break
        log("  补取第 %d 轮：%d 只（等待 15s 让限流恢复）" % (rnd, len(missing)))
        time.sleep(15)
        sweep(missing, 4, "补取%d" % rnd)

    q33 = quantile_cold([f["av"] for f in feats.values() if f.get("av")])
    log("冷清分位线 q33 = %s（样本 %d 只）"
        % (("%.0f" % q33) if q33 else "NA", len(feats)))

    # 信号：1B 火花 + 双通道
    cold_sig, hs_sig = [], []
    for code, f in feats.items():
        if not f["fire"]:
            continue
        if not (f["dd"] > DD_MAX):
            continue
        rec = {"code": code, "name": perc_code.get(code, {}).get("name", ""),
               "refDate": f["date"], "refPrice": round(f["close"], 2), "dd": round(f["dd"], 2)}
        if f.get("av") and q33 and f["av"] < q33:
            cold_sig.append(rec)
        if code in hs:
            hs_sig.append(rec)
    cold_sig.sort(key=lambda x: x["code"])
    hs_sig.sort(key=lambda x: x["code"])
    log("信号：冷清通道 %d 个 / 沪深300 通道 %d 个" % (len(cold_sig), len(hs_sig)))

    led = load_ledger()
    budget_total = float(os.environ.get("CV4_CAPITAL") or 1000000)
    notes = []

    # ---------------- 1) 昨日挂单在今日成交判定
    pmap = {p["code"]: p for p in led["positions"]}
    kept_pending = {}
    for code, b in list(led["pendingBuy"].items()):
        for_date = b.get("forDate")
        if for_date and for_date > D:
            kept_pending[code] = b          # 还没到挂单日
            continue
        bars = bars_by_code.get(code)
        bi = {x["d"]: k for k, x in enumerate(bars or [])}
        i = bi.get(for_date)
        if i is None:
            notes.append("%s 挂单日 %s 无行情（停牌？）→ 作废" % (code, for_date))
            continue
        bar = bars[i]
        lim = float(b["limit"])
        if bar["o"] <= lim:
            fill, how = bar["o"], "开盘价成交"
        elif bar["l"] <= lim:
            fill, how = lim, "盘中触及成交"
        else:
            notes.append("%s %s 挂单未触及（最低 %.2f > 挂价 %.2f）→ 收盘撤单作废"
                         % (code, for_date, bar["l"], lim))
            continue
        if code in pmap:
            continue
        pos = {"code": code, "name": b.get("name", ""), "entryDate": for_date,
               "entryPrice": round(fill, 3), "shares": int(b.get("shares") or 0),
               "entryFactor": (fill / bar["c"]) if bar["c"] else 1.0,
               "src": b.get("channel", "signal")}
        led["positions"].append(pos)
        pmap[code] = pos
        notes.append("%s 已买入（%s %.2f）" % (code, how, fill))
    led["pendingBuy"] = kept_pending

    # ---------------- 2) 持仓：止盈 / 到期
    still, closed_now = [], []
    for p in led["positions"]:
        bars = bars_by_code.get(p["code"])
        if not bars:
            still.append(p)
            continue
        bi = {x["d"]: k for k, x in enumerate(bars)}
        ei = bi.get(p["entryDate"])
        if ei is None:
            still.append(p)
            continue
        # 每次重算 entry_front（前复权基准每日变，用不变因子换算）
        qfq_entry = bars[ei]["c"] * float(p.get("entryFactor") or 1.0)
        tp_price = qfq_entry * (1 + TP / 100.0)
        hit = None
        # ★T+1：买入当日不可卖，止盈从次日起判定（与 QMT 实盘一致；回测口径允许当日成交，
        #   手动执行必须遵守 T+1，否则会给出一条物理上做不到的指令）
        for k in range(ei + 1, len(bars)):
            if bars[k]["h"] >= tp_price:
                hit = (k, max(tp_price, bars[k]["o"]))
                break
        if hit:
            k, px = hit
            pnl = (px / qfq_entry - 1) * 100.0
            closed_now.append({"code": p["code"], "name": p.get("name", ""),
                               "entryDate": p["entryDate"], "exitDate": bars[k]["d"],
                               "entryPrice": round(qfq_entry, 2), "exitPrice": round(px, 2),
                               "reason": "止盈 +%d%%" % TP, "pnlPct": round(pnl, 2),
                               "heldDays": k - ei})
            continue
        di = bi.get(D)
        if di is None:
            still.append(p)
            continue
        age = di - ei
        p2 = dict(p)
        p2["heldDays"] = age
        p2["qfqEntry"] = round(qfq_entry, 3)
        p2["tpPrice"] = round(tp_price, 3)
        p2["lastClose"] = round(bars[di]["c"], 3)
        p2["floatPct"] = round((bars[di]["c"] / qfq_entry - 1) * 100.0, 2)
        p2["exitDue"] = age >= HOLD
        p2["daysLeft"] = max(0, HOLD - age)
        still.append(p2)
    led["positions"] = still
    led["closed"].extend(closed_now)
    if closed_now:
        log("平仓：%s" % ", ".join("%s(%s)" % (c["code"], c["reason"]) for c in closed_now))

    # ---------------- 3) 观察池：新信号入池 / 回踩判定 / 过期
    held = {p["code"] for p in led["positions"]}
    for rec in cold_sig + hs_sig:
        code = rec["code"]
        if code in held or code in led["watch"] or code in led["pendingBuy"]:
            continue
        led["watch"][code] = {"name": rec["name"], "refDate": rec["refDate"],
                              "trigDate": rec["refDate"],
                              "refPrice": rec["refPrice"],
                              "expireDate": advance_trade_days(rec["refDate"], WAIT, dates),
                              "channel": "cold" if rec in cold_sig else "hs300"}

    triggered = []
    for code in list(led["watch"].keys()):
        w = led["watch"][code]
        bars = bars_by_code.get(code)
        if not bars:
            continue
        bi = {x["d"]: k for k, x in enumerate(bars)}
        ri = bi.get(w["refDate"])
        if ri is None or not w.get("refPrice"):
            led["watch"].pop(code, None)
            notes.append("%s 触发日 %s 不在行情序列 → 移出观察" % (code, w["refDate"]))
            continue
        lim_trigger = w["refPrice"] * (1 - PULLBACK / 100.0)
        touched = False
        for k in range(ri, len(bars)):
            if bars[k]["l"] <= lim_trigger:
                touched = True
                break
        if touched:
            if not go:
                notes.append("%s 回踩触发但闸门【关】→ 机会作废" % code)
                led["watch"].pop(code, None)
                continue
            if len(led["positions"]) + len(led["pendingBuy"]) >= SLOTS:
                notes.append("%s 回踩触发但已满 %d 仓 → 丢弃（不换仓）" % (code, SLOTS))
                led["watch"].pop(code, None)
                continue
            limit_px = round(w["refPrice"] * (1 - PULLBACK / 100.0) * (1 + BUY_BAND / 100.0), 2)
            led["pendingBuy"][code] = {"name": w["name"], "refPrice": w["refPrice"],
                                       "limit": limit_px, "forDate": T,
                                       "channel": w.get("channel", "cold")}
            triggered.append(code)
            led["watch"].pop(code, None)
        else:
            if D >= w["expireDate"]:
                led["watch"].pop(code, None)
                notes.append("%s 观察 %d 日到期未回踩 → 作废" % (code, WAIT))
    if triggered:
        log("今日回踩触发 → 明日挂单：%s" % ", ".join(triggered))

    # ---------------- 4) 明日操作清单（股数按 总资金/SLOTS 等权）
    cash = budget_total - sum(float(p.get("entryPrice") or 0) * int(p.get("shares") or 0)
                              for p in led["positions"])
    per_slot = budget_total / SLOTS
    buys = []
    for code, b in sorted(led["pendingBuy"].items()):
        px = float(b["limit"])
        target = min(per_slot, max(cash, 0.0))
        shares = int(math.floor(target / max(px, 0.01) / LOT)) * LOT
        if shares < LOT:
            notes.append("%s 资金不足一手（挂价 %.2f）→ 跳过" % (code, px))
            continue
        b["shares"] = shares
        cash -= shares * px
        buys.append({"code": code, "name": b.get("name", ""), "refPrice": b["refPrice"],
                     "triggerPrice": round(b["refPrice"] * (1 - PULLBACK / 100.0), 2),
                     "limit": px, "shares": shares,
                     "amount": round(shares * px, 0),
                     "forDate": b["forDate"], "channel": b.get("channel", "cold")})

    # 卖出指令：到期次日开盘卖（止盈是盘中触及即卖，不需要等清单）
    sells = []
    pos_out = []
    for p in led["positions"]:
        item = {"code": p["code"], "name": p.get("name", ""), "shares": p.get("shares", 0),
                "entryDate": p["entryDate"], "entryPrice": p.get("qfqEntry") or p.get("entryPrice"),
                "tpPrice": p.get("tpPrice"), "lastClose": p.get("lastClose"),
                "floatPct": p.get("floatPct"), "heldDays": p.get("heldDays"),
                "daysLeft": p.get("daysLeft"), "maxHoldDays": HOLD,
                "overdue": bool(p.get("exitDue"))}
        pos_out.append(item)
        if p.get("exitDue"):
            sells.append({"code": p["code"], "name": p.get("name", ""),
                          "shares": p.get("shares", 0), "reason": "time",
                          "text": "满 %d 个交易日 · 明日开盘卖" % HOLD,
                          "price": p.get("lastClose")})

    watch_out = []
    for code, w in sorted(led["watch"].items()):
        left = tdays_between(D, w["expireDate"], dates) if w.get("expireDate") else None
        watch_out.append({"code": code, "name": w.get("name", ""),
                          "refDate": w["refDate"], "refPrice": w["refPrice"],
                          "triggerPrice": round(w["refPrice"] * (1 - PULLBACK / 100.0), 2),
                          "expireDate": w["expireDate"],
                          "daysLeft": left, "channel": w.get("channel")})

    fail_rate = (STATS["failed"] / float(STATS["poolTotal"])) if STATS["poolTotal"] else 0.0
    level = "fresh" if fail_rate <= 0.05 else ("degraded" if fail_rate <= 0.20 else "bad")

    led["asOf"] = D
    save_ledger(led)

    plan = {
        "schema": 3, "strategy": "CV4", "version": "1.3", "engine": "independent",
        "generatedAt": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "dataDate": D, "targetDate": T,
        "elapsedSec": round(time.time() - t0, 1),
        "gate": {"open": go, "benchPrevClose": round(bench_prev, 2) if bench_prev else None,
                 "benchMA60": round(bench_ma, 2) if bench_ma else None,
                 "note": "沪深300 前收 %s MA60 %s → %s"
                         % (("%.2f" % bench_prev) if bench_prev else "NA",
                            ("%.2f" % bench_ma) if bench_ma else "NA",
                            "开" if go else "关")},
        "params": {"slots": SLOTS, "tp": TP, "hold": HOLD, "pullback": PULLBACK,
                   "wait": WAIT, "buyBand": BUY_BAND, "coldQ": COLD_Q,
                   "capital": budget_total},
        "q33": q33,
        "dataHealth": {"poolTotal": STATS["poolTotal"], "scanned": len(feats),
                       "fresh": STATS["fresh"], "cached": STATS["cached"],
                       "failed": STATS["failed"], "failRate": round(fail_rate, 4),
                       "level": level, "hs300": len(hs)},
        "signals": {"cold": len(cold_sig), "hs300": len(hs_sig),
                    "list": (cold_sig + hs_sig)[:40]},
        "buys": buys, "sells": sells, "positions": pos_out,
        "watch": watch_out, "closed": led["closed"][-30:],
        "notes": notes[-25:],
        "ledger": {"asOf": led["asOf"], "positions": len(led["positions"]),
                   "pending": len(led["pendingBuy"]), "watch": len(led["watch"]),
                   "closed": len(led["closed"])},
    }
    target = out or (PLAN_OUT if not sample else os.path.join(BASE, "cache", "cv4_test_plan.json"))
    os.makedirs(os.path.dirname(target), exist_ok=True)
    json.dump(plan, open(target, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    log("写出 %s（%.1fs）" % (target, plan["elapsedSec"]))
    log("汇总：闸门%s / 待买 %d / 待卖 %d / 持仓 %d / 观察 %d / 失败率 %.2f%%"
        % ("开" if go else "关", len(buys), len(sells), len(pos_out), len(watch_out),
           fail_rate * 100))
    return plan


def main():
    fetch = "--no-fetch" not in sys.argv
    sample = 0
    out = None
    if "--sample" in sys.argv:
        sample = int(sys.argv[sys.argv.index("--sample") + 1])
    if "--out" in sys.argv:
        out = sys.argv[sys.argv.index("--out") + 1]
    run(fetch=fetch, sample=sample, out=out)


if __name__ == "__main__":
    main()
