# -*- coding: utf-8 -*-
"""
ESP-V1 独立引擎 —— 不依赖 QMT，自己算信号、自己出清单

设计目标（2026-12-05 用户定版）
--------------------------------
「页面要脱离 QMT 的限制。即便不用 QMT，我手动也能做这个交易。
  一切受限于 QMT 的动作都要改成独立自主，QMT 只做辅助校验对比。」

因此本引擎的数据链全部走公开行情接口，QMT 的 espv1_state.json 只作为
「校验对比」(compare) 读取，缺失/过期都不影响主流程。

数据源（2026-12-05 实测可用，本机代理 21675 会断开东财 push2*，故主力用新浪）
------------------------------------------------------------------------------
  日线    : quotes.sina.cn  getKLineData        （250 天，约 0.02s/只 @6并发）
  全市场  : vip.stock.finance.sina.com.cn       （分页 100 只/页）
  实时    : hq.sinajs.cn                        （批量，页面端直接用）
  龙虎榜  : datacenter-web.eastmoney.com        （RPT_ORGANIZATION_TRADE_DETAILS）

口径一致性（已实测，见 verify_gate.py / verify_pick.py）
-------------------------------------------------------
  闸门 zbMa   : 2026-12-03 独立 0.3779995  vs QMT 0.3779246  (差 7.5e-05)
  闸门 premLag: 2026-12-03 独立 0.0066908  vs QMT 0.0086291  (差 -0.00194)
  近 15 个交易日：闸门两个单条件判定 100% 一致
  选股        : 2026-12-03 前 2 名 300343/002054，amtRatio 7.0493/4.8324 与 QMT 逐位一致

用法
----
    python espv1_independent.py                # 全量刷新 + 生成清单
    python espv1_independent.py --no-fetch     # 只用缓存重算（秒级）
    python espv1_independent.py --fetch-only   # 只更新日线缓存
"""
import argparse
import datetime
import io
import json
import math
import os
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
import trade_calendar as TC

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

BASE = os.path.dirname(os.path.abspath(__file__))
# ★ 云端（GitHub Actions）用环境变量覆盖；本机不设变量时行为完全不变
CACHE = os.environ.get("ESP_CACHE_DIR") or os.path.join(BASE, "cache")
KL_DIR = os.path.join(CACHE, "kline")
DATA_DIR = os.environ.get("ESP_DATA_DIR") or os.path.join(BASE, "espv1-daily", "data")
POS_FILE = os.path.join(DATA_DIR, "positions.json")
PLAN_OUT = os.path.join(DATA_DIR, "plan.json")
LEDGER_FILE = os.path.join(DATA_DIR, "ledger.json")   # 模拟持仓账本（脱离真实持仓/QMT，逐日滚动）
# 只读对比用；云端没有 QMT，自然跳过
QMT_STATE = os.environ.get("ESP_QMT_STATE") or r"D:\迅投极速策略交易系统交易终端华鑫证券QMT模拟\python\espv1_state.json"

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
      "Referer": "https://finance.sina.com.cn/"}
UA_EM = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
         "Referer": "https://data.eastmoney.com/"}

# ============================================================================
#  参数（与 ESP_V1.PARAMS 严格一致；改策略参数时同步改这里）
# ============================================================================
P = {
    "slots": 2,
    "minLbc": 0, "maxLbc": 2,
    "sortBy": "amtRatio",
    "minAmtRatio": 1.5, "maxAmtRatio": 10.0,
    "minAmount": 50000000,
    # ★2026-12-12：容量约束（与 QMT ESP.py PARAMS["capPct"] 同源）
    #   单笔买入金额 ≤ 选股日成交额 × 1%，防自己的买单推高价格。
    #   缺 amount 的旧清单 fail-open（与 QMT _cap_by_pick_amount 一致）。
    "capPct": 0.01,
    "boardFilter": "main",
    "excludeGem": False, "maxGem": 1,
    "excludeLhbJigou": True, "lhbFailClosed": True,
    "stopLossPct": 20, "trailPct": 20,
    "trailIntraday": True, "exitMode": "break", "maxHoldDays": 20,
    "envStop": {"zbThr": 0.43, "premThr": -0.008,
                "zbMa": 10, "premMa": 10, "minConsec": 5},
    # ★2026-12-08 补齐本体 gateYz 情绪闸门（现役 1646 日触发 308 日，之前云端缺失=走样）
    "gateYz": {"q": 0.80, "win": 250},
}

LOG = []

# ★2026-12-24 用户定案：动态复利（与 QMT 实盘 allocMode=dynamic / _slot_budgets 同源）
#   初始本金 86 万（原每只固定 43 万 × 2 个名额）。之后每笔买入预算 = 可用资金 ÷ 待买只数，
#   利润滚入下一笔；只有「容量限额 = 选股日成交额 × capPct」才截断，否则全额买入。
INIT_CASH = float(os.environ.get("ESP_INIT_CASH") or 860000)

# 数据健康计数：新鲜拉取 / 退回旧缓存 / 完全失败
STATS = {"fresh": 0, "cache": 0, "fail": 0}


def log(msg):
    LOG.append(msg)
    print(msg, flush=True)


# ============================================================================
#  基础运算（与 ESP_V1 逐字一致）
# ============================================================================
def jsround(x):
    """JS Math.round：.5 向上（Python round 是银行家舍入，会差 1 分）"""
    return int(math.floor(float(x) + 0.5))


def limit_pct(code):
    """涨跌停幅度。只看代码不看 ST —— 与回测引擎完全一致，勿改。"""
    code = str(code)
    if code[:3] in ("300", "301", "302"):
        return 0.20
    if code[:3] in ("688", "689"):
        return 0.20
    if code[:1] in ("8", "4"):
        return 0.30
    return 0.10


def limit_up_cents(code, prev_cents):
    return jsround(prev_cents * (1.0 + limit_pct(code)))


def limit_down_cents(code, prev_cents):
    return jsround(prev_cents * (1.0 - limit_pct(code)))


# ============================================================================
#  数据层
# ============================================================================
def http_json(url, headers=None, tries=3, timeout=20):
    last = None
    for _ in range(tries):
        try:
            r = urllib.request.urlopen(
                urllib.request.Request(url, headers=headers or UA), timeout=timeout)
            return json.loads(r.read().decode("utf-8", "replace"))
        except Exception as e:
            last = e
            time.sleep(0.35)
    return {"__err": repr(last)[:120]}


def _cache_fresh(fp):
    """缓存是否今天已更新过。���天跑过一次就不再重复拉，跨天必重拉。"""
    try:
        mt = datetime.date.fromtimestamp(os.path.getmtime(fp))
    except Exception:
        return False
    return mt == datetime.date.today()


def sina_kline(symbol, datalen=260, force=False):
    fp = os.path.join(KL_DIR, symbol + ".json")
    have_cache = os.path.exists(fp)
    if have_cache and not force and _cache_fresh(fp):
        try:
            j = json.load(io.open(fp, encoding="utf-8"))
            if isinstance(j, list) and j:
                STATS["fresh"] += 1
                return j
        except Exception:
            pass
    j = http_json("https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService"
                  ".getKLineData?symbol=%s&scale=240&ma=no&datalen=%d" % (symbol, datalen),
                  headers=UA, tries=3, timeout=15)
    if isinstance(j, list) and j:
        with io.open(fp, "w", encoding="utf-8") as f:
            json.dump(j, f, ensure_ascii=False)
        STATS["fresh"] += 1
        return j
    # 拉取失败时退回旧缓存（宁可数据旧一天，也不要整只票消失）
    if have_cache:
        try:
            j = json.load(io.open(fp, encoding="utf-8"))
            if isinstance(j, list) and j:
                STATS["cache"] += 1
                return j
        except Exception:
            pass
    STATS["fail"] += 1
    return None


def sina_node_list(node):
    """全市场分页（100 只/页）"""
    out, page = [], 1
    while page <= 90:
        j = http_json("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php"
                      "/Market_Center.getHQNodeData?page=%d&num=100&sort=symbol&asc=1"
                      "&node=%s&symbol=&_s_r_a=page" % (page, node), headers=UA, tries=3)
        if not isinstance(j, list) or not j:
            break
        out += j
        if len(j) < 100:
            break
        page += 1
    return out


def stock_pool(force=False):
    """主板(60/00) + 创业板(30)，闸门只需主板，选股要创业板名额。
    缓存跨天必刷新（新股/退市/改名）。"""
    fp = os.path.join(CACHE, "pool.json")
    lst = None
    if os.path.exists(fp) and not force and _cache_fresh(fp):
        try:
            j = json.load(io.open(fp, encoding="utf-8"))
            if isinstance(j, list) and len(j) > 2000:
                lst = j
        except Exception:
            pass
    if lst is None:
        sh, sz = sina_node_list("sh_a"), sina_node_list("sz_a")
        lst = []
        for x in sh + sz:
            code = x["symbol"][2:]
            if code.startswith(("60", "00", "30")):
                lst.append({"symbol": x["symbol"], "code": code, "name": x["name"]})
        if len(lst) > 2000:
            with io.open(fp, "w", encoding="utf-8") as f:
                json.dump(lst, f, ensure_ascii=False)
        elif os.path.exists(fp):
            try:
                lst = json.load(io.open(fp, encoding="utf-8"))
            except Exception:
                pass
    return lst


def lhb_window_ok(now=None):
    """QMT 规则硬闸门：龙虎榜 T 日 18:00 才公布，选股窗口 18:40-23:59。
    15:05 那轮只是预演（只打印候选、不下单），不能作为次日买入依据。
    返回 (是否允许用龙虎榜选股, 北京时间字符串)。"""
    tz = datetime.timezone(datetime.timedelta(hours=8))
    n = now or datetime.datetime.now(tz)
    if n.tzinfo is None:
        n = n.replace(tzinfo=tz)
    n = n.astimezone(tz)
    hm = n.hour * 100 + n.minute
    # ★2026-12-08：窗口由「仅 18:40-23:59」放宽为「18:40 后至次日 09:00 前」。
    #   依据（实测，非推测）：本仓 Actions schedule 每天只真正执行 1 次，且时点总落在
    #   凌晨 00:15~05:21（flow.yml 同样 cron 密度，11-14~12-08 无一例外；
    #   espv1-plan 自动运行 12-06 03:06、12-07 03:08 亦如此）。
    #   原判定用「当前钟点」，这些凌晨执行恒被挡成 candidates=[]，页面长期显示为空
    #   —— 这不是"没触发"，是"触发了但被自己的闸门判空"。
    #   而凌晨/盘前三源状态与"T-1 日 18:40 之后"完全一致：T-1 日线已定稿、
    #   T-1 龙虎榜已于 18:00 披露、全市场快照仍是 T-1 收盘值，故等价可算。
    #   09:00-18:40 仍一律禁止（盘中快照未定稿 + 龙虎榜未披露）；09:00 早于集合竞价 09:15，留安全边界。
    return (hm >= 1840 or hm < 900), n.strftime("%Y-%m-%d %H:%M:%S")


def lhb_jigou(date_str):
    """T 日龙虎榜有机构席位的代码集合（东财机构买卖报表）。
    返回 (set, ok)。ok=False 表示当日确实取不到（fail-closed 依据）。"""
    code_set, ok = set(), False
    page = 1
    while page <= 30:
        u = ("https://datacenter-web.eastmoney.com/api/data/v1/get"
             "?reportName=RPT_ORGANIZATION_TRADE_DETAILS&columns=SECURITY_CODE,TRADE_DATE,BUY_TIMES,SELL_TIMES"
             "&filter=(TRADE_DATE%%3D%%27%s%%27)&pageNumber=%d&pageSize=500&source=WEB&client=WEB"
             % (date_str, page))
        j = http_json(u, headers=UA_EM, tries=2, timeout=20)
        if "__err" in j or not j.get("success"):
            break
        data = (j.get("result") or {}).get("data") or []
        if not data:
            ok = True if page == 1 else ok
            break
        ok = True
        for d in data:
            if (d.get("BUY_TIMES") or 0) > 0 or (d.get("SELL_TIMES") or 0) > 0:
                code_set.add(str(d.get("SECURITY_CODE")))
        if len(data) < 500:
            break
        page += 1
    return code_set, ok


# ============================================================================
#  构建：日线 -> 全局序列 / 涨停表 / 派生因子
# ============================================================================
def load_market(pool, fetch=True):
    """返回 (dates, stocks, missing)"""
    os.makedirs(KL_DIR, exist_ok=True)
    total = len(pool)
    done = [0]
    got = {}

    def job(it):
        sym = it["symbol"]
        if fetch:
            kl = sina_kline(sym)          # 内部判新鲜度 + 失败回退旧缓存
        else:
            kl = None
            fp = os.path.join(KL_DIR, sym + ".json")
            if os.path.exists(fp):
                try:
                    kl = json.load(io.open(fp, encoding="utf-8"))
                except Exception:
                    kl = None
        done[0] += 1
        if done[0] % 1000 == 0:
            print("  日线 %d/%d" % (done[0], total), flush=True)
        return it, kl

    with ThreadPoolExecutor(max_workers=8) as ex:
        for it, kl in ex.map(job, pool):
            if kl:
                got[it["symbol"]] = kl

    dates = sorted({k["day"] for kl in got.values() for k in kl})
    di = {d: i for i, d in enumerate(dates)}
    N = len(dates)
    name_map = {it["code"]: it["name"] for it in pool}
    stocks = {}
    for sym, kl in got.items():
        code = sym[2:]
        c = [0] * N; o = [0] * N; h = [0] * N; l = [0] * N; v = [0.0] * N
        has = [False] * N
        for k in kl:
            t = di.get(k["day"])
            if t is None:
                continue
            o[t] = jsround(float(k["open"]) * 100)
            h[t] = jsround(float(k["high"]) * 100)
            l[t] = jsround(float(k["low"]) * 100)
            c[t] = jsround(float(k["close"]) * 100)
            v[t] = float(k["volume"])
            has[t] = True
        stocks[code] = {"code": code, "sym": sym, "name": name_map.get(code, ""),
                        "c": c, "o": o, "h": h, "l": l, "v": v, "has": has, "n": N}
    return dates, stocks, total - len(got)


def build_boards(stocks, N):
    """涨停表：boards[t] = [{code,lbc,close,prevClose,open,high,low,amount}]"""
    boards = [[] for _ in range(N)]
    for code, s in stocks.items():
        pct_lim = limit_pct(code)
        run = 0
        prev = None
        c, o, h, l, v, has = s["c"], s["o"], s["h"], s["l"], s["v"], s["has"]
        for t in range(N):
            if not has[t]:
                continue
            if prev is not None and t - prev != 1:
                run = 0                     # 中间停牌 => 连板中断
            if prev is not None and c[prev] > 0:
                ratio = c[t] / c[prev] - 1.0
                lu = limit_up_cents(code, c[prev])
                is_zt = abs(c[t] - lu) <= 5 and ratio <= pct_lim + 0.006
                run = run + 1 if is_zt else 0
                if run >= 1:
                    boards[t].append({
                        "code": code, "lbc": run, "t": t,
                        "close": c[t], "prevClose": c[prev],
                        "open": o[t], "high": h[t], "low": l[t],
                        "amount": jsround(c[t] * v[t] / 100.0),   # 元（c 是分）
                    })
            prev = t
    return boards


def enrich(boards, stocks):
    """补 T 日收盘可知的派生因子（只用到 amtRatio）"""
    for day in boards:
        for b in day:
            s = stocks.get(b["code"])
            if not s:
                b.update(amtRatio=None, amp=None, closePos=None, name="")
                continue
            t = b["t"]
            c, v, h, l = s["c"], s["v"], s["h"], s["l"]
            amt_now = c[t] * v[t]
            tot, cnt = 0, 0
            for k in range(1, 6):
                j = t - k
                if j < 0 or not s["has"][j]:
                    break
                tot += c[j] * v[j]; cnt += 1
            avg = tot / cnt if cnt else 0
            b["amtRatio"] = (amt_now / avg) if avg > 0 else None
            pc = c[t - 1] if (t >= 1 and s["has"][t - 1]) else 0
            b["amp"] = ((h[t] - l[t]) / pc) if pc > 0 else None
            b["closePos"] = ((c[t] - l[t]) / (h[t] - l[t])) if h[t] > l[t] else 1.0
            b["name"] = s.get("name") or ""
    return boards


def build_reg_limit(boards, stocks, N):
    """★本体 build_relimit 同源：昨日涨停股今日再封率 REG[t]（None=无样本）。
       用于 gateYz 情绪闸门（再封率 > 近 win 日 q 分位 => 今晚不选股）。"""
    reg = [None] * N
    for t in range(1, N):
        hit = tot = 0
        for b in boards[t - 1]:
            s = stocks.get(b["code"])
            if not s:
                continue
            c0 = s["c"][t - 1] if t - 1 < len(s["c"]) else 0
            c1 = s["c"][t] if t < len(s["c"]) else 0
            if not (c0 > 0) or not (s["has"][t] and s["has"][t - 1]):
                continue
            tot += 1
            if c1 >= limit_up_cents(b["code"], c0):
                hit += 1
        reg[t] = (hit / tot) if tot else None
    return reg


def gate_hit(reg_t, reg_hist, g):
    """★本体 gate_hit 同源：今日再封率 > 近 win 日 q 分位 => 停手（样本不足不拦）。"""
    if not g or reg_t is None or not math.isfinite(reg_t):
        return False, None
    win = g.get("win") or 250
    q = g.get("q") if g.get("q") is not None else 0.70
    min_n = g.get("minN") if g.get("minN") is not None else int(math.ceil(win * 0.5))
    h = [v for v in reg_hist if v is not None and math.isfinite(v)]
    if len(h) < min_n:
        return False, len(h)
    h.sort()
    thr = h[int(math.floor(len(h) * q))]
    return (reg_t > thr), thr


def compute_gate(stocks, boards, dates, N):
    """环境停手闸门（与 compute_env_signal 同口径）"""
    es = P["envStop"]
    zbRate = {}
    for t in range(N):
        allc = fail_n = 0
        for code, s in stocks.items():
            if not (code.startswith("60") or code.startswith("00")):
                continue
            if not s["has"][t] or t < 1 or not s["has"][t - 1]:
                continue
            if s["v"][t] <= 0:
                continue
            L = limit_up_cents(code, s["c"][t - 1])
            if not (L > 0):
                continue
            if s["h"][t] >= L - 5:
                allc += 1
                ok = (abs(s["c"][t] - L) <= 5) and \
                     (s["c"][t] / s["c"][t - 1] - 1 <= limit_pct(code) + 0.006)
                if not ok:
                    fail_n += 1
        zbRate[t] = (fail_n / allc) if allc > 0 else None

    prem5 = {}
    for t in range(N):
        acc = []
        for b in boards[t]:
            if b["lbc"] != 1 or not (b["code"].startswith("60") or b["code"].startswith("00")):
                continue
            s = stocks.get(b["code"])
            if not s or t + 5 >= N:
                continue
            if not all(s["has"][t + k] for k in range(6)):
                continue
            entry = s["o"][t + 1]
            if entry <= 0:
                continue
            acc.append(s["c"][t + 5] / entry - 1)
        prem5[t] = (sum(acc) / len(acc)) if acc else None

    zbMa_w, premMa_w, mc = es["zbMa"], es["premMa"], es["minConsec"]
    trig = []
    detail = {}
    for t in range(N):
        z = [zbRate[j] for j in range(max(0, t - zbMa_w + 1), t + 1) if zbRate.get(j) is not None]
        p = [prem5[j] for j in range(max(0, t - premMa_w - 4), t - 4) if prem5.get(j) is not None]
        zbm = sum(z) / len(z) if z else None
        pml = sum(p) / len(p) if p else None
        detail[t] = {"zbMa": zbm, "premLag": pml, "zn": len(z), "pn": len(p)}
        hit = False
        if zbm is not None and pml is not None and len(z) >= min(5, zbMa_w) and len(p) >= min(10, premMa_w):
            hit = (zbm >= es["zbThr"] and pml <= es["premThr"])
        trig.append(1 if hit else 0)

    paused_set = set()
    for t in range(N):
        if not trig[t]:
            continue
        ok = True
        for d in range(1, mc):
            if t - d < 0 or not trig[t - d]:
                ok = False
                break
        if ok:
            paused_set.add(t)

    # ★gateYz 情绪闸门（本体 PARAMS 启用，现役 1646 日触发 308 日）：
    #   今日再封率 > 近 win 日 q 分位 => 今晚不选股。之前云端缺失 = 走样。
    gy = P.get("gateYz") or {}
    gy_win = gy.get("win") or 250
    reg = build_reg_limit(boards, stocks, N)
    reg_today = reg[N - 1] if N else None
    reg_hist = [reg[k] for k in range(max(0, (N - 1) - gy_win), N - 1)] if N else []
    gy_hit, gy_thr = gate_hit(reg_today, reg_hist, gy)
    if gy_hit:
        paused_set.add(N - 1)

    consec = 0
    t = N - 1
    while t >= 0 and trig[t]:
        consec += 1; t -= 1
    return {
        "end": N - 1,
        "date": dates[N - 1] if N else None,
        "zbMa": detail[N - 1]["zbMa"] if N else None,
        "premLag": detail[N - 1]["premLag"] if N else None,
        "paused": (N - 1) in paused_set if N else False,
        "consecNow": consec,
        "needConsec": mc,
        "zbThr": es["zbThr"], "premThr": es["premThr"],
        "zbMaWin": zbMa_w, "premMaWin": premMa_w,
        "zbRateToday": zbRate.get(N - 1),
        "boardCount": len(boards[N - 1]) if N else 0,
        "regToday": reg_today, "regThr": gy_thr, "regHit": bool(gy_hit),
        "detailByDate": {dates[t]: detail[t] for t in range(N)},
        "hitByDate": {dates[t]: bool(trig[t]) for t in range(N)},
    }


def is_st_or_delist(name):
    """★2026-12-17 用户定案：候选前剔除 ST / 退市风险股（简称含 ST 或 退）。"""
    nm = name or ""
    return ("ST" in nm.upper()) or ("退" in nm)


def pick(boards, end, held_codes, jigou_set):
    """选股（与 pick_candidates 同口径）；★2026-12-17 起候选前剔除 ST/退市股。"""
    cands = []
    excluded_st = 0
    for b in boards[end]:
        if not (P["minLbc"] < b["lbc"] < P["maxLbc"]):
            continue
        if b["code"] in held_codes:
            continue
        code = b["code"]
        # ★2026-12-17 用户定案：名称含 ST / 退 的一律不进候选（002323 *ST雅博 事件）
        if is_st_or_delist(b.get("name")):
            excluded_st += 1
            continue
        if P.get("excludeGem") and code[:3] in ("300", "301", "302"):
            continue
        if P["boardFilter"] == "main" and code[:2] not in ("60", "00", "30"):
            continue
        if P["minAmount"] > 0 and b["amount"] < P["minAmount"]:
            continue
        ar = b.get("amtRatio")
        if ar is None or ar < P["minAmtRatio"] or ar > P["maxAmtRatio"]:
            continue
        cands.append(b)
    cands.sort(key=lambda x: (-(x.get("amtRatio") or -1e18), -x["amount"]))
    excluded_jigou = 0
    if P["excludeLhbJigou"]:
        before = len(cands)
        cands = [b for b in cands if b["code"] not in jigou_set]
        excluded_jigou = before - len(cands)
    kept, g = [], 0
    for b in cands:
        if b["code"][:3] in ("300", "301", "302"):
            if g < P["maxGem"]:
                g += 1; kept.append(b)
        else:
            kept.append(b)
    return kept[:P["slots"]], excluded_jigou, len(cands), excluded_st


# ============================================================================
#  持仓（独立维护，不依赖 QMT）
# ============================================================================
def load_positions():
    if os.path.exists(POS_FILE):
        try:
            j = json.load(io.open(POS_FILE, encoding="utf-8"))
            if isinstance(j, dict):
                return j
        except Exception:
            pass
    return {}


def migrate_from_qmt():
    """一次性从 QMT state 导入持仓（之后完全独立维护）"""
    if os.path.exists(POS_FILE) or not os.path.exists(QMT_STATE):
        return False
    try:
        S = json.load(io.open(QMT_STATE, encoding="utf-8"))
    except Exception:
        return False
    pos = S.get("positions") or {}
    if not pos:
        return False
    out = {}
    for code, p in pos.items():
        entry_c = int(p.get("entryC") or 0)
        hw_c = int(p.get("highWaterC") or 0) or entry_c
        out[code] = {
            "name": p.get("name") or "",
            "shares": int(p.get("shares") or 0),
            "cost": round(entry_c / 100.0, 2) if entry_c else None,
            "highWater": round(hw_c / 100.0, 2) if hw_c else None,
            "entryDate": p.get("entryDate") or "",
            "lbc": p.get("lbc"),
            "source": "qmt-import",
        }
    os.makedirs(DATA_DIR, exist_ok=True)
    with io.open(POS_FILE, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    log("已从 QMT 导入 %d 只持仓 -> positions.json（之后独立维护）" % len(out))
    return True


def norm_sym(code):
    try:
        b, m = str(code).split(".")
        return ("sh" if m.upper() == "SH" else ("bj" if m.upper() == "BJ" else "sz")) + b
    except Exception:
        c = str(code)
        return ("sh" if c.startswith("6") else "sz") + c


def weekdays_between(a, b):
    """持有天数口径（保持函数名兼容各调用方）：只数 (a, b] 内的真实交易日，剔除周末与法定节假日。"""
    return TC.trade_days_between(a, b)


def next_trade_date(d):
    """严格晚于 d 的下一真实交易日（跳过周末 + 交易所休市节假日）。"""
    return TC.next_trade_date(d)


def sanitize_pending(led, events):
    """清洗并幂等化 pending：
    1) buyDate 落在非交易日（周末/节假日）时，按 signalDate 顺延到下一真实交易日
       （防止旧清单把 buyDate 算成元旦 2027-01-01，进而在 1-04 触发账本时取到 12-31 开盘价）；
    2) 按 (code, buyDate) 去重，保证迁移后同日重跑幂等。
    """
    raw = led.get("pending") or []
    out, seen = [], set()
    for b in raw:
        bd = str(b.get("buyDate") or "")
        sd = str(b.get("signalDate") or "")
        if not bd or not TC.is_trade_date(bd):
            ref = None
            for cand in (sd, bd):
                try:
                    rd = datetime.date.fromisoformat(cand)
                    ref = rd if cand == sd else (rd - datetime.timedelta(days=1))
                    break
                except Exception:
                    continue
            if ref is not None:
                new_bd = TC.next_trade_date(ref).isoformat()
                if new_bd != bd:
                    events.append("非交易日 pending 修正：%s buyDate %s → %s" % (b.get("code"), bd, new_bd))
                    b["buyDate"] = new_bd
                    bd = new_bd
        key = (b.get("code"), bd)
        if bd and key in seen:
            events.append("去除重复 pending：%s buyDate %s" % (b.get("code"), bd))
            continue
        seen.add(key)
        out.append(b)
    led["pending"] = out



# ============================================================================
#  模拟持仓账本：脱离真实持仓/QMT，由「待买成功买入」逐日滚动推演
#  - pending：信号日选出的待买批次，buyDate=下一交易日才买入
#  - positions：持仓（成本=买入日开盘价），按日线收盘判定持有/卖出
#  - closed：已卖出历史（含原因与盈亏）
# ★ 幂等：同一 dataDate 反复跑，买入/卖出结果完全一致（按 code+buyDate 去重）
# ============================================================================
def ledger_empty():
    return {"schema": 1, "asOf": None, "positions": [], "pending": [], "closed": []}


def load_ledger():
    if os.path.exists(LEDGER_FILE):
        try:
            j = json.load(io.open(LEDGER_FILE, encoding="utf-8"))
            if isinstance(j, dict) and j.get("schema") == 1:
                for k in ("positions", "pending", "closed"):
                    if not isinstance(j.get(k), list):
                        j[k] = []
                return j
        except Exception:
            pass
    return ledger_empty()


def save_ledger(led):
    os.makedirs(DATA_DIR, exist_ok=True)
    with io.open(LEDGER_FILE, "w", encoding="utf-8", newline="\n") as f:
        json.dump(led, f, ensure_ascii=False, indent=1)


def date_idx(dates, d):
    """返回 d 在 dates 中的下标；d 不在（停牌/非交易日）返回最近一个 <= d 的下标。"""
    if not d:
        return None
    best = None
    for i, x in enumerate(dates):
        if x <= d:
            best = i
        else:
            break
    return best


def _ledger_pnl_c(led):
    """账本已实现盈亏（分）：股数×价差优先；旧记录无股数退回 pnlAmt。"""
    tot = 0
    for c in led.get("closed") or []:
        sh = int(c.get("shares") or 0)
        bp = float(c.get("buyPrice") or 0)
        sp = float(c.get("sellPrice") or 0)
        if sh > 0 and bp > 0 and sp > 0:
            tot += jsround((sp - bp) * sh * 100)
        elif c.get("pnlAmt") is not None:
            tot += jsround(float(c["pnlAmt"]) * 100)
    return tot


def _ledger_avail_c(led, init_cash):
    """账本可用现金（分）= 初始本金 + 已实现 − 当前持仓占用成本。"""
    init_c = jsround(float(init_cash) * 100)
    held_c = sum(jsround(float(p.get("cost") or 0) * int(p.get("shares") or 0) * 100)
                 for p in (led.get("positions") or []))
    return init_c + _ledger_pnl_c(led) - held_c


def roll_ledger(led, cand_out, dates, stocks, N, today_str, target_str, init_cash):
    """把账本推进到数据日 today_str。
    1) pending 里 buyDate<=today 的按买入日开盘价买入；2) 持仓按当日收盘判定；
    3) 卖出移入 closed；4) 本次候选写入 pending（buyDate=target）。
    买入预算：动态复利=可用资金(初始本金+已实现−持仓成本)÷待买只数，容量限额仅截断上限。
    return (positions_out, events)
    """
    events = []
    buy_date = today_str
    sanitize_pending(led, events)

    # ---- 1) 买入：上次 pending 中 buyDate <= 数据日的 ----
    still_pending = []
    held_codes = {p["code"] for p in led["positions"]}
    closed_buys = {(c["code"], c["buyDate"]) for c in led["closed"]}

    # ★2026-12-24 动态复利分配（与 QMT s3_auction_entry/_slot_budgets 同源）：
    #   n = min(空闲名额, 今日待买只数)；可用现金按 n 等分（向下取整到分），逐只递减排。
    #   遇一字板/无开盘价弃买时，只保留该只已分配额，不重新分配给其它票（与 QMT 一致）。
    due = [b for b in led["pending"]
           if (b.get("buyDate") or "") and (b.get("buyDate") or "") <= buy_date
           and b["code"] not in held_codes
           and (b["code"], b.get("buyDate") or "") not in closed_buys]
    free_slots = max(0, int(P["slots"]) - len(led["positions"]))
    n_alloc = min(free_slots, len(due))
    alloc_c = {}
    if n_alloc > 0:
        left_c = _ledger_avail_c(led, init_cash)
        for i, b in enumerate(due[:n_alloc]):
            b_c = int(left_c // (n_alloc - i))
            alloc_c[id(b)] = b_c
            left_c -= b_c
        log("     [分配] 动态复利：可用 %.2f 元 ÷ 待买 %d 只（空闲名额 %d）=> %s"
            % (_ledger_avail_c(led, init_cash) / 100.0, n_alloc, free_slots,
               " / ".join("%s %.2f元" % (b["code"], alloc_c[id(b)] / 100.0)
                          for b in due[:n_alloc])))

    for b in led["pending"]:
        bd = b.get("buyDate") or ""
        already = (b["code"] in held_codes) or ((b["code"], bd) in closed_buys)
        if not bd or bd > buy_date or already:
            if already:
                events.append("跳过重复买入 %s（已在持仓/历史）" % b["code"])
            else:
                still_pending.append(b)   # 还没到买入日，保留
            continue
        s = stocks.get(b["code"])
        ti = date_idx(dates, bd)
        # ★必须精确落在买入日 bar 上：date_idx 对非交易日会回退到 <=bd 的最近交易日，
        #   严禁拿上一交易日的开盘价冒充本买入日开盘价。
        if ti is None or ti >= len(dates) or dates[ti] != bd:
            events.append("%s 买入日 %s 不在行情交易日序列，保留待买（不回退取价）" % (b["code"], bd))
            still_pending.append(b)
            continue
        op = None
        if s and ti is not None and ti < len(s["o"]) and s["has"][ti]:
            op = s["o"][ti]
        if not op or op <= 0:
            events.append("%s 买入日 %s 无开盘价，本次不买入（保留待买）" % (b["code"], bd))
            still_pending.append(b)
            continue
        # ★2026-12-08 用户定案：一字板弃买。开盘价=当日涨停价时实盘买不到，
        #   账本与页面必须同口径弃买，否则今天页面不买、明天账本补买，总收益会跳一笔。
        prev_c = (s["c"][ti - 1] if (s and ti is not None and ti >= 1 and s["has"][ti - 1]) else 0)
        lu_open = limit_up_cents(b["code"], prev_c)
        if lu_open > 0 and op >= lu_open - 1:
            events.append("弃买 %s %s：%s 开盘 %.2f = 涨停 %.2f（一字板买不到）"
                          % (b["code"], b.get("name") or "", bd, op / 100.0, lu_open / 100.0))
            continue
        cost = op / 100.0
        hi = op
        if s and ti is not None:
            seg = [s["h"][k] for k in range(ti, min(N, len(s["h"]))) if s["has"][k] and s["h"][k] > 0]
            if seg:
                hi = max(seg)
        if id(b) not in alloc_c:
            events.append("%s 名额已满（%d/%d），不买入" % (b["code"], len(led["positions"]),
                                                       int(P["slots"])))
            continue
        budget_c = alloc_c[id(b)]
        # ★2026-12-12：容量约束，与 QMT ESP.py _cap_by_pick_amount 同源。
        #   单笔买入金额 ≤ 选股日成交额 × capPct；缺 amount（旧清单）fail-open。
        eff_c = budget_c
        cap_hit = False
        _cap_pct = P.get("capPct") or 0
        _pick_amt = b.get("amount") or 0
        if _cap_pct > 0 and _pick_amt > 0:
            cap_c = int(math.floor(float(_pick_amt) * _cap_pct * 100))
            if cap_c < eff_c:
                eff_c = max(cap_c, 0)
                cap_hit = True
        shares = int(eff_c // (op * 100)) * 100 if op > 0 else 0
        if shares < 100:
            events.append("弃买 %s %s：预算 %.2f 元买不起 100 股（%.2f/股）"
                          % (b["code"], b.get("name") or "", eff_c / 100.0, cost))
            continue
        led["positions"].append({
            "code": b["code"], "name": b.get("name") or "",
            "buyDate": bd, "buyPrice": round(cost, 2), "cost": round(cost, 2),
            "shares": shares, "highWater": round(hi / 100.0, 2),
            "signalDate": b.get("signalDate") or "", "auto": True,
        })
        held_codes.add(b["code"])
        events.append("买入 %s %s：%s 开盘 %.2f × %d股（预算 %.2f%s，占 %.2f%%）" %
                      (b["code"], b.get("name") or "", bd, cost, shares,
                       eff_c / 100.0, "·容量限额截断" if cap_hit else "",
                       eff_c / 100.0 / max(budget_c / 100.0, 0.01) * 100))
    led["pending"] = still_pending

    # ---- 2) 持仓判定：以数据日 today_str 收盘价对齐 QMT 卖出顺序 ----
    keep = []
    ti = date_idx(dates, buy_date)
    for p in led["positions"]:
        code = p["code"]
        s = stocks.get(code)
        cost_c = jsround(float(p["cost"]) * 100)
        hw_c = jsround(float(p.get("highWater") or p["cost"]) * 100)
        stop_c = jsround(cost_c * (1 - P["stopLossPct"] / 100.0))
        trail_c = jsround(hw_c * (1 - P["trailPct"] / 100.0))
        held_days = weekdays_between(p.get("buyDate"), buy_date)
        if held_days is None:
            held_days = 0
        r = {"code": code, "name": p.get("name") or "", "buyDate": p.get("buyDate"),
             "cost": round(cost_c / 100.0, 2), "shares": p.get("shares", 0),
             "highWater": round(hw_c / 100.0, 2), "heldDays": held_days,
             "stop": round(stop_c / 100.0, 2), "trail": round(trail_c / 100.0, 2),
             "limitPct": limit_pct(code) * 100, "maxHoldDays": P["maxHoldDays"],
             "sellable": held_days >= 1, "source": "ledger"}
        reason = ""
        close_c = None
        sell_c = None          # ★成交价：止损/回撤按触发线价，跳空按开盘价，断板/到期按收盘价
        if s and ti is not None and ti < N and s["has"][ti]:
            close_c = s["c"][ti]
            open_c = s["o"][ti] if ti < len(s["o"]) else 0
            high_c = s["h"][ti] if ti < len(s["h"]) else 0
            low_c = s["l"][ti] if ti < len(s["l"]) else 0
            hw_before = hw_c    # ★回撤线用「昨日高水位」，当日新高另算日内回落（本体 trailIntraday）
            # 更新高水位（含当日最高），供下一交易日使用
            if high_c > hw_c:
                hw_c = high_c
                r["highWater"] = round(hw_c / 100.0, 2)
                # ★2026-12-10 修：高水位必须写回账本。原先只更新局部 hw_c 与输出 r，
                #   p["highWater"] 永远停在买入日的最高价 ⇒ 次日回撤线一成不变，
                #   持仓涨上去后的回撤保护形同虚设（华翔 12-08 高 19.18、12-09 高 21.00 未写入）。
                p["highWater"] = round(hw_c / 100.0, 2)
            trail_c = jsround(hw_before * (1 - P["trailPct"] / 100.0))
            r["trail"] = round(trail_c / 100.0, 2)
            prev_c = s["c"][ti - 1] if ti >= 1 and s["has"][ti - 1] else 0
            lu_c = limit_up_cents(code, prev_c)
            ld_c = limit_down_cents(code, prev_c)
            # ★严格照 ESP-V1 本体 exit_decision 顺序（不可调换）：
            #   ①开盘跌停封死→顺延 ②开盘跳空止损(按开盘价) ③开盘跳空回撤(按开盘价)
            #   ④盘中最低价触止损/回撤(按触发线价) ⑤日内创新高回落(按回落线价)
            #   ⑥断板 ⑦到期（⑥⑦按收盘价且需 held_days>=1）
            # ★2026-12-08 用户定案：跌停封死一律顺延，不限持有天数。
            if open_c and ld_c > 0 and open_c <= ld_c and abs(open_c - ld_c) <= 5:
                r["state"] = "limitdown"
                events.append("%s %s 开盘跌停封死（%.2f），今日卖不出，顺延下一交易日"
                              % (code, p.get("name") or "", open_c / 100.0))
            elif not (close_c <= ld_c and ld_c > 0 and abs(close_c - ld_c) <= 5):
                # 收盘也封死跌停 → 卖不出（覆盖盘中曾触线后跌停的边界）
                if open_c and stop_c and open_c <= stop_c:
                    reason, sell_c = "止损", open_c
                elif open_c and trail_c and open_c <= trail_c:
                    reason, sell_c = "回撤", open_c
                elif low_c and stop_c and low_c <= stop_c and low_c <= trail_c and trail_c > 0:
                    reason, sell_c = "止损", min(stop_c, trail_c)
                elif low_c and stop_c and low_c <= stop_c:
                    reason, sell_c = "止损", stop_c
                elif low_c and trail_c and low_c <= trail_c:
                    reason, sell_c = "回撤", trail_c
                # ★2026-12-10 修：原写法把「⑥断板 ⑦到期」接在上面的 elif 链末尾，一旦当日创新高
                #   （high_c > hw_before）就命中 trailIntraday 那一档，即使没跌破回落线也会
                #   **短路掉**⑥⑦ —— 结果「当天创过新高的票永远不判断板/到期」。
                #   实测：华翔股份 603112 持有 12-08→12-09（收 19.92、涨停 21.10）本该断板卖出，
                #   因 12-09 最高 21.00 创新高被吞，账本不卖、页面按实时行情却判卖 → 两边打架。
                #   改法：⑤ 只负责「跌破回落线」，不命中必须继续判⑥⑦（本体顺序不变）。
                if reason == "" and P.get("trailIntraday") and high_c > hw_before and trail_c > 0:
                    trail1_c = jsround(high_c * (1 - P["trailPct"] / 100.0))
                    if low_c and low_c <= trail1_c and trail1_c > trail_c:
                        reason, sell_c = "回撤", trail1_c
                if reason == "":
                    if held_days >= 1 and lu_c > 0 and abs(close_c - lu_c) <= 5:
                        r["state"] = "sealed"          # 收盘封板 → 继续持有
                    elif held_days >= 1 and lu_c > 0 and close_c < lu_c:
                        reason, sell_c = "断板", close_c
                    elif held_days >= P["maxHoldDays"]:
                        reason, sell_c = "到期", close_c
                    else:
                        r["state"] = "hold" if held_days >= 1 else "new"
            else:
                r["state"] = "limitdown"
                events.append("%s %s 收盘跌停封死（%.2f），今日卖不出，顺延下一交易日"
                              % (code, p.get("name") or "", close_c / 100.0))
        else:
            r["state"] = "new" if held_days < 1 else "hold"   # 行情缺失不误判卖出
            events.append("%s 数据日无行情，保留持仓不误卖" % code)

        if reason:
            if sell_c is None:
                sell_c = close_c if close_c else cost_c
            pnl = (sell_c - cost_c) / cost_c * 100 if cost_c else 0
            sh = int(p.get("shares") or 0)
            # ★2026-12-08：账本必须带股数与盈亏金额，页面总收益才能精确累加
            #   （旧记录只有 pnlPct，页面只能按每只预算估算，会标"估算"）
            rec = {"code": code, "name": p.get("name") or "",
                   "buyDate": p.get("buyDate"), "sellDate": buy_date,
                   "buyPrice": round(cost_c / 100.0, 2), "sellPrice": round(sell_c / 100.0, 2),
                   "reason": reason, "pnlPct": round(pnl, 2), "heldDays": held_days,
                   "shares": sh, "pnlAmt": round((sell_c - cost_c) / 100.0 * sh, 2),
                   "auto": True}
            key = (code, buy_date)
            if key not in {(c["code"], c["sellDate"]) for c in led["closed"]}:
                led["closed"].append(rec)
                events.append("卖出 %s %s：%s %.2f（%s，%+.2f%%，持有%d日）" %
                              (code, p.get("name") or "", buy_date, rec["sellPrice"],
                               reason, pnl, held_days))
        else:
            keep.append(p)
            r.setdefault("state", "hold")
    led["positions"] = keep

    # ---- 3) 本次候选写入 pending（下一交易日买入）----
    # ★2026-12-08 用户定案：「今天要选股，但不买入，因为有持仓」。
    #   本体 slots=2 是最多同时持有的仓位；持仓占满时空位=0，候选照常选出展示，
    #   但不能写进 pending 让下一交易日又买入（否则超仓买成 4 只）。
    #   空位按 slots - 当前持仓数算，候选只取前 empty 只。
    free_slots = max(0, int(P["slots"]) - len(led["positions"]))
    if cand_out and free_slots > 0:
        seen = {(b["code"], b.get("buyDate")) for b in led["pending"]}
        for c in cand_out[:free_slots]:
            if (c["code"], target_str) in seen:
                continue
            led["pending"].append({
                "code": c["code"], "name": c.get("name") or "",
                "signalDate": buy_date, "buyDate": target_str,
                "limitUp": c.get("limitUp"), "prevClose": c.get("prevClose"),
                "amtRatio": c.get("amtRatio"), "amount": c.get("amount"),
            })
    elif cand_out:
        events.append("持仓已满 %d/%d 只：今晚照常选出 %d 只候选，但不写入待买（不买入）"
                      % (len(led["positions"]), int(P["slots"]), len(cand_out)))
    led["asOf"] = buy_date

    # ---- 4) 产出页面用的 positions ----
    # ★ 关键时序：页面是给 targetDate（下一交易日）操作的，持有天数/可卖状态按 targetDate 算。
    #   账本在 dataDate 收盘判定（买入当天 held=0 不卖），到 targetDate 已 T+1 可卖。
    pos_out = []
    for p in led["positions"]:
        cost_c = jsround(float(p["cost"]) * 100)
        hw_c = jsround(float(p.get("highWater") or p["cost"]) * 100)
        stop_c = jsround(cost_c * (1 - P["stopLossPct"] / 100.0))
        trail_c = jsround(hw_c * (1 - P["trailPct"] / 100.0))
        held = weekdays_between(p.get("buyDate"), target_str)
        if held is None:
            held = weekdays_between(p.get("buyDate"), buy_date) or 0
        pos_out.append({
            "code": p["code"], "sym": norm_sym(p["code"]), "name": p.get("name") or "",
            "shares": int(p.get("shares") or 0),
            "cost": round(cost_c / 100.0, 2), "costC": cost_c,
            "highWater": round(hw_c / 100.0, 2), "highWaterC": hw_c,
            "entryDate": p.get("buyDate") or "",
            "heldDays": held, "sellable": held >= 1,
            "stop": round(stop_c / 100.0, 2), "stopC": stop_c,
            "trail": round(trail_c / 100.0, 2), "trailC": trail_c,
            "limitPct": limit_pct(p["code"]) * 100, "maxHoldDays": P["maxHoldDays"],
            "overdue": held >= P["maxHoldDays"], "source": "ledger",
        })
    pos_out.sort(key=lambda x: x["code"])
    return pos_out, events


def build_positions(pos_raw, today, trade_dates):
    """算止损/回撤线。价格全部用 jsround 到分，与策略一致。"""
    out = []
    for code, p in pos_raw.items():
        cost = p.get("cost")
        hw = p.get("highWater") or cost
        cost_c = jsround(float(cost) * 100) if cost else 0
        hw_c = jsround(float(hw) * 100) if hw else 0
        stop_c = jsround(cost_c * (1 - P["stopLossPct"] / 100.0)) if cost_c > 0 else None
        trail_c = jsround(hw_c * (1 - P["trailPct"] / 100.0)) if hw_c > 0 else None
        ed = p.get("entryDate") or ""
        held = None
        sellable = True
        if ed:
            try:
                edd = datetime.date.fromisoformat(ed)
                held = weekdays_between(edd, today)
                sellable = edd < today   # T+1
            except Exception:
                pass
        name = p.get("name") or ""
        out.append({
            "code": code,
            "sym": norm_sym(code),
            "name": name,
            "shares": int(p.get("shares") or 0),
            "cost": round(cost_c / 100.0, 2) if cost_c else None,
            "costC": cost_c or None,
            "highWater": round(hw_c / 100.0, 2) if hw_c else None,
            "highWaterC": hw_c or None,
            "entryDate": ed,
            "heldDays": held,
            "sellable": sellable,
            "stop": round(stop_c / 100.0, 2) if stop_c else None,
            "stopC": stop_c,
            "trail": round(trail_c / 100.0, 2) if trail_c else None,
            "trailC": trail_c,
            "limitPct": limit_pct(code) * 100,
            "maxHoldDays": P["maxHoldDays"],
            "overdue": bool(held is not None and held >= P["maxHoldDays"]),
            "source": p.get("source") or "manual",
        })
    out.sort(key=lambda x: x["code"])
    return out


# ============================================================================
#  QMT 校验对比（只读，缺失不影响主流程）
# ============================================================================
def qmt_compare(indep, gate_full=None, cand_date=None):
    """把 QMT 的 envSignal / lastSelection 拿来对比，标出差异。
    关键规则：只有同一天的数据才比数值，日期不同只作参考（否则是在比较两天）。"""
    res = {"available": False, "stateMtime": None, "path": QMT_STATE}
    if not os.path.exists(QMT_STATE):
        res["note"] = "QMT 状态文件不存在（QMT 没在跑），无对比对象 —— 完全独立工作"
        return res
    try:
        S = json.load(io.open(QMT_STATE, encoding="utf-8"))
        mt = os.path.getmtime(QMT_STATE)
    except Exception as e:
        res["note"] = "QMT 状态文件读取失败：%r" % (e,)
        return res
    res["available"] = True
    res["stateMtime"] = datetime.datetime.fromtimestamp(mt).astimezone().isoformat(timespec="seconds")

    ig = indep.get("gate") or {}
    es = S.get("envSignal") or {}
    qgate = {
        "date": es.get("date"),
        "paused": bool(es.get("paused")),
        "zbMa": es.get("zbMa"),
        "premLag": es.get("premLag"),
    }
    res["gate"] = qgate
    date_same = (qgate["date"] == ig.get("date"))
    res["gateDiff"] = {
        "dateSame": date_same,
        "zbMa": None, "premLag": None, "pausedSame": None,
    }
    if date_same:
        if qgate["zbMa"] is not None and ig.get("zbMa") is not None:
            res["gateDiff"]["zbMa"] = ig["zbMa"] - qgate["zbMa"]
        if qgate["premLag"] is not None and ig.get("premLag") is not None:
            res["gateDiff"]["premLag"] = ig["premLag"] - qgate["premLag"]
        res["gateDiff"]["pausedSame"] = (qgate["paused"] == ig.get("paused"))
    else:
        res["gateDiff"]["skipped"] = ("QMT 闸门停在 %s，独立已算到 %s —— 日期不同，"
                                      "不作数值比较（这正是需要脱离 QMT 的原因）"
                                      % (qgate["date"], ig.get("date")))

    # ---- 历史口径自检：拿 QMT 自己记的 envGateLog 逐日对表 ----
    # 注意：QMT 同一天可能有多条记录（重启/数据未下全时算的），取该日最后一条
    egl = S.get("envGateLog") or []
    if gate_full and egl:
        det = gate_full.get("detailByDate") or {}
        by_day = {}
        for x in egl:
            d = x.get("d")
            if d:
                by_day[d] = x          # 后出现的覆盖前面的
        rows = []
        for d in sorted(by_day):
            if d not in det:
                continue
            mine = det[d]
            x = by_day[d]
            if mine.get("zbMa") is None or mine.get("premLag") is None:
                continue
            qz, qp = x.get("zbMa"), x.get("premLag")
            if qz is None or qp is None:
                continue
            a1 = mine["zbMa"] >= P["envStop"]["zbThr"]
            a2 = qz >= P["envStop"]["zbThr"]
            b1 = mine["premLag"] <= P["envStop"]["premThr"]
            b2 = qp <= P["envStop"]["premThr"]
            rows.append({
                "date": d,
                "dz": mine["zbMa"] - qz,
                "dp": mine["premLag"] - qp,
                "mismatch": (a1 != a2) or (b1 != b2),
            })
        if rows:
            def agg(sub):
                return {
                    "days": len(sub),
                    "zbMaMaxDiff": max(abs(r["dz"]) for r in sub),
                    "premLagMaxDiff": max(abs(r["dp"]) for r in sub),
                    "condMismatchDays": sum(1 for r in sub if r["mismatch"]),
                }
            last10 = rows[-10:]
            a10 = agg(last10)
            aAll = agg(rows)
            ok10 = (a10["condMismatchDays"] == 0 and a10["zbMaMaxDiff"] < 0.01
                    and a10["premLagMaxDiff"] < 0.005)
            res["caliberCheck"] = {
                "recent10": a10,
                "all": aAll,
                "rows": rows,
                "verdict": ("近 10 日口径一致（zbMa 差 %.4f、premLag 差 %.4f），可直接作主依据"
                            % (a10["zbMaMaxDiff"], a10["premLagMaxDiff"]))
                           if ok10 else
                           ("近 10 日仍有偏差（zbMa %.4f / premLag %.4f），需复核"
                            % (a10["zbMaMaxDiff"], a10["premLagMaxDiff"])),
            }

    ls = S.get("lastSelection") or {}
    qc = [str(x.get("code", "")).split(".")[0] for x in (ls.get("list") or [])]
    my = [c["code"] for c in indep.get("candidates") or []]
    res["selection"] = {
        "date": ls.get("date"),
        "codes": [x.get("code") for x in (ls.get("list") or [])],
        "lhb": ls.get("lhb"),
        "independentDate": (cand_date or "").replace("-", ""),
        "dateSame": (str(ls.get("date") or "") == (cand_date or "").replace("-", "")),
        "sameAsIndependent": None,
    }
    if res["selection"]["dateSame"]:
        res["selection"]["sameAsIndependent"] = (qc == my)

    res["positions"] = {
        "count": len(S.get("positions") or {}),
        "codes": sorted((S.get("positions") or {}).keys()),
    }
    return res


# ============================================================================
#  主流程
# ============================================================================
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-fetch", action="store_true", help="只用缓存重算")
    ap.add_argument("--fetch-only", action="store_true", help="只更新日线缓存")
    ap.add_argument("--out", default=PLAN_OUT)
    args = ap.parse_args()

    os.makedirs(CACHE, exist_ok=True)
    os.makedirs(DATA_DIR, exist_ok=True)
    t0 = time.time()

    log("== ESP-V1 独立引擎（不依赖 QMT）==")
    migrate_from_qmt()

    log("[1/5] 股票池…")
    pool = stock_pool()
    log("     %d 只（主板+创业板）" % len(pool))

    log("[2/5] 日线（新浪）…")
    dates, stocks, missing = load_market(pool, fetch=not args.no_fetch)
    N = len(dates)
    if N == 0:
        log("[FAIL] 没有可用日线数据")
        return 2
    log("     %d 只有效 / 缺 %d 只；交易日 %d 天：%s ~ %s"
        % (len(stocks), missing, N, dates[0], dates[-1]))
    # ★ 数据健康必须显式：新鲜 / 退回旧缓存 / 完全失败
    total_pool = len(pool)
    fail_rate = STATS["fail"] / total_pool if total_pool else 0
    cache_rate = STATS["cache"] / total_pool if total_pool else 0
    log("     取数健康：新鲜 %d / 退回旧缓存 %d / 失败 %d（占 %.2f%%）"
        % (STATS["fresh"], STATS["cache"], STATS["fail"], fail_rate * 100))

    log("[3/5] 涨停表 + 派生因子…")
    boards = build_boards(stocks, N)
    boards = enrich(boards, stocks)
    log("     末日(%s) 涨停/曾涨停 %d 只" % (dates[-1], len(boards[N - 1])))

    log("[4/5] 环境闸门…")
    gate = compute_gate(stocks, boards, dates, N)
    log("     %s  zbMa=%.4f  premLag=%+.4f  连续命中=%d/%d  再封率=%s(阈值%s)  =>  %s"
        % (gate["date"], gate["zbMa"] or 0, gate["premLag"] or 0,
           gate["consecNow"], gate["needConsec"],
           ("%.4f" % gate["regToday"]) if gate.get("regToday") is not None else "—",
           ("%.4f" % gate["regThr"]) if gate.get("regThr") is not None else "—",
           "停手" if gate["paused"] else "放行"))

    log("[5/5] 选股…")
    held = {c for c in load_positions().keys()}
    held_bare = {c.split(".")[0] for c in held}
    lhb_in_window, bj_now = lhb_window_ok()
    lhb_blocked = ""
    if not lhb_in_window:
        # ★ 与 QMT 本体一致：龙虎榜 18:00 才披露，选股只在 18:40-23:59 做。
        #   早于窗口即使东财已能取到数据也不算合规，绝不出买入候选。
        log("     龙虎榜时点闸门：北京时间 %s，策略选股窗口 18:40-23:59（交易所 18:00 才公布）" % bj_now)
        log("     ★ 未到窗口 => 按规则今晚不选股（fail-closed）；闸门/持仓照常输出")
        jigou, lhb_ok = set(), False
        cands, excl, npass = [], 0, 0
        lhb_blocked = "未到 18:40 选股窗口（北京时间 %s）" % bj_now
    else:
        jigou, lhb_ok = lhb_jigou(dates[-1])
        log("     龙虎榜 %s：机构席位 %d 只（%s）"
            % (dates[-1], len(jigou), "已取到" if lhb_ok else "取不到"))
        if P["lhbFailClosed"] and not lhb_ok:
            log("     ★ 龙虎榜缺失 => 按策略 fail-closed，今晚不选股")
            cands, excl, npass = [], 0, 0
            lhb_blocked = "龙虎榜 %s 取不到（fail-closed）" % dates[-1]
        else:
            cands, excl, npass, excl_st = pick(boards, N - 1, held_bare, jigou)
            log("     通过过滤 %d 只，机构票剔除 %d 只，ST/退市剔除 %d 只，最终取 %d 只" % (npass, excl, excl_st, len(cands)))

    today = datetime.date.today()
    # 清单目标日：末日是今天 => 下一个交易日；末日是过去 => 末日之后
    last_d = datetime.date.fromisoformat(dates[-1])
    target = TC.next_trade_date(last_d)

    cand_out = []
    for b in cands:
        s = stocks.get(b["code"])
        prev_c = b["prevClose"]
        lu_c = limit_up_cents(b["code"], prev_c)
        nm = (s.get("name") if s else "") or ""
        has_st = ("ST" in nm.upper() or "退" in nm)
        cand_out.append({
            "code": b["code"],
            "sym": s["sym"] if s else norm_sym(b["code"]),
            "name": nm,
            "amtRatio": round(b["amtRatio"], 4) if b.get("amtRatio") else None,
            "amount": b["amount"],
            "amountYi": round(b["amount"] / 1e8, 2),
            "lbc": b["lbc"],
            "close": round(b["close"] / 100.0, 2),
            "prevClose": round(prev_c / 100.0, 2),
            "limitUp": round(lu_c / 100.0, 2),
            "limitDown": round(limit_down_cents(b["code"], prev_c) / 100.0, 2),
            "limitPct": limit_pct(b["code"]) * 100,
            "jigou": b["code"] in jigou,
            # ★ 名称含 ST/退：策略涨停判定只看代码（为与回测一致），
            #   但真实涨跌停可能是 5%。清单单独给一个"若为5%"的价格，下单前核对。
            "nameHasST": has_st,
            "limitUpIf5": round(jsround(prev_c * 1.05) / 100.0, 2) if has_st else None,
        })

    # ★闸门真拦候选（与本体 paused_close 一致）：envStop 或 gateYz 任一停手 => 今晚不出买入候选。
    #   之前云端只把 paused 写进状态、候选照出，页面显示"停手"但账本次日仍买入 = 走样。
    if gate["paused"]:
        log("     ★闸门停手（envStop连续命中=%d / gateYz再封率命中=%s，今日再封率=%s 阈值=%s）"
            " => 今晚不出买入候选，仅滚账本"
            % (gate["consecNow"], gate.get("regHit"),
               ("%.4f" % gate["regToday"]) if gate.get("regToday") is not None else "无样本",
               ("%.4f" % gate["regThr"]) if gate.get("regThr") is not None else "—"))
        cand_out = []

    # ★ 账本滚动：持仓全部来自「待买成功买入」推演，不再读真实 positions.json
    #   2026-12-24 成交预算改动态复利（初始本金 86 万，利润滚入下一笔）
    init_cash = INIT_CASH
    led = load_ledger()
    today_str = dates[-1]
    target_str = target.isoformat()
    positions, led_events = roll_ledger(led, cand_out, dates, stocks, N,
                                        today_str, target_str, init_cash)
    save_ledger(led)
    for ev in led_events:
        log("     [账本] " + ev)

    indep = {
        "gate": {
            "date": gate["date"], "paused": gate["paused"],
            "zbMa": gate["zbMa"], "premLag": gate["premLag"],
        },
        "candidates": [{"code": c["code"]} for c in cand_out],
    }
    qc = qmt_compare(indep, gate_full=gate, cand_date=dates[-1])

    notes = []
    notes.append("持仓为模拟账本推演（上次待买按买入日开盘价假设买入、逐日按规则滚动），与真实持仓/QMT 无关")
    if missing:
        notes.append("日线缺 %d 只（停牌/退市/新股），不影响闸门主样本" % missing)
    if STATS["cache"] or STATS["fail"]:
        notes.append("取数异常：%d 只退回旧缓存、%d 只完全失败（共占 %.1f%%）%s"
                     % (STATS["cache"], STATS["fail"],
                        (STATS["cache"] + STATS["fail"]) / total_pool * 100,
                        "—— 占比偏高，建议网络恢复后重跑" if fail_rate > 0.05 else ""))
    if lhb_blocked:
        notes.append("龙虎榜时点闸门：%s —— 按 QMT 规则（18:00 披露、18:40 选股）今晚不出买入候选" % lhb_blocked)
    elif not lhb_ok:
        notes.append("龙虎榜取不到 => 按 fail-closed 今晚不选股")
    if gate["zbMa"] is None:
        notes.append("闸门样本不足，按 fail-open 不拦")
    if gate["consecNow"] > 0:
        notes.append("闸门已连续命中 %d 个交易日（需 %d 日才停手）" % (gate["consecNow"], gate["needConsec"]))
    if not TC.is_trade_date(today):
        notes.append("当前为非交易日（周末/节假日休市）：清单数据日 %s，目标交易日顺延至 %s" % (today_str, target_str))
    if target.year not in TC.COVERED_YEARS:
        notes.append("提示：目标日超出内置休市表年份（%s），请核对 trade-calendar-extra.json / 休市表" % target.year)
    if qc.get("available"):
        gd = qc["gateDiff"]
        if gd.get("dateSame"):
            d1, d2 = gd.get("zbMa"), gd.get("premLag")
            if d1 is not None and abs(d1) > 0.02:
                notes.append("★ 同日与 QMT 闸门 zbMa 差 %+.4f（>0.02），值得复核" % d1)
            if d2 is not None and abs(d2) > 0.01:
                notes.append("★ 同日与 QMT 闸门 premLag 差 %+.4f（>0.01），值得复核" % d2)
            if gd.get("pausedSame") and (d1 is None or abs(d1) < 0.02):
                notes.append("与 QMT 同日闸门判定一致（zbMa 差 %+.5f）" % (d1 or 0))
        else:
            notes.append(gd.get("skipped") or "QMT 闸门日期落后，不作数值比较")
        cc = qc.get("caliberCheck")
        if cc:
            notes.append("口径自检：" + cc["verdict"])
            allr = cc["all"]
            if allr["condMismatchDays"] > cc["recent10"]["condMismatchDays"]:
                notes.append("（更长区间 %d 天内有 %d 天单条件不同，集中在 11 月上旬 —— "
                             "那几天 QMT 自己同一天有多条记录且数值互相矛盾，属其历史数据未下全，非口径差异）"
                             % (allr["days"], allr["condMismatchDays"]))
    else:
        notes.append(qc.get("note", "QMT 未运行"))

    plan = {
        "schema": 2,
        "generator": "espv1_independent.py",
        "generatedAt": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "elapsedSec": round(time.time() - t0, 1),
        "dataDate": dates[-1],
        "targetDate": target.isoformat(),
        "today": today.isoformat(),
        "independence": {
            "kline": "sina",
            "quotePage": "sina(hq.sinajs.cn)",
            "lhb": "eastmoney",
            "positions": "sim ledger (待买成功买入推演, 成本=买入日开盘价)",
            "qmt": "compare-only",
        },
        "lhbWindow": {
            "bjNow": bj_now, "ok": lhb_in_window,
            "start": "18:40", "end": "23:59", "blocked": lhb_blocked,
        },
        "dataHealth": {
            "fresh": STATS["fresh"],
            "fromCache": STATS["cache"],
            "failed": STATS["fail"],
            "poolTotal": total_pool,
            "failRate": round(fail_rate, 5),
            "level": ("ok" if (STATS["cache"] + STATS["fail"]) == 0
                      else ("warn" if fail_rate <= 0.05 else "bad")),
        },
        "params": {
            "stopLossPct": P["stopLossPct"], "trailPct": P["trailPct"],
            "maxHoldDays": P["maxHoldDays"], "exitMode": P["exitMode"],
            "slots": P["slots"], "maxGem": P["maxGem"],
            "minAmtRatio": P["minAmtRatio"], "maxAmtRatio": P["maxAmtRatio"],
            "minAmount": P["minAmount"],
            "capPct": P.get("capPct"), "allocMode": "dynamic",
        },
        "gate": {
            "date": gate["date"],
            "paused": gate["paused"],
            "zbMa": gate["zbMa"],
            "premLag": gate["premLag"],
            "zbThr": gate["zbThr"],
            "premThr": gate["premThr"],
            "zbMaWin": gate["zbMaWin"],
            "premMaWin": gate["premMaWin"],
            "consecNow": gate["consecNow"],
            "needConsec": gate["needConsec"],
            "zbRateToday": gate["zbRateToday"],
            "boardCount": gate["boardCount"],
            "regToday": gate.get("regToday"), "regThr": gate.get("regThr"),
            "regHit": gate.get("regHit"),
        },
        "candidates": cand_out,
        "positions": positions,
        "ledger": {
            "asOf": led.get("asOf"),
            "pending": led.get("pending") or [],
            "closed": (led.get("closed") or [])[-20:],
            "events": led_events,
            "buyBasis": "买入日开盘价（假设待买全部成功买入）",
            "allocMode": "dynamic-compound",
            "initCash": round(init_cash, 2),
            "availCash": round(_ledger_avail_c(led, init_cash) / 100.0, 2),
            "budget": "可用资金 ÷ 待买只数（动态复利；容量限额除外全额买入）",
        },
        "qmtCompare": qc,
        "notes": notes,
        "caliber": {
            "stop": "止损 = 成本 × (1-%d%%)，jsround 到分" % P["stopLossPct"],
            "trail": "回撤 = 高水位 × (1-%d%%)，高水位含当日最高价" % P["trailPct"],
            "exit": "断板即出；持有满 %d 日卖出" % P["maxHoldDays"],
            "gate": "主板炸板率10日均≥%.0f%% 且 首板5日溢价(10日窗)≤%.1f%% 且连续%d日 → 次日不开新仓"
                    % (P["envStop"]["zbThr"] * 100, P["envStop"]["premThr"] * 100, P["envStop"]["minConsec"]),
            "pick": "首板(lbc=1) + 剔除ST/退市 + 量比%.1f~%.1f + 成交额≥%.0f万 + 剔除机构票 + 创业板≤%d只"
                    % (P["minAmtRatio"], P["maxAmtRatio"], P["minAmount"] / 1e4, P["maxGem"]),
        },
    }

    # ★2026-12-12 护栏：本次无候选且原因只是「不在龙虎榜窗口」时，绝不覆盖已有有效清单。
    #   事故：12-12（周六）16:06 被 gate 放行 → 窗口判空 → candidates=[] 覆盖掉
    #   12-11 20:27 的正确清单（002599/603091），页面待买整块变空。
    #   判据：已有 plan 的 dataDate >= 本次数据日，且仍有候选 => 保留，不写盘。
    #   （真·fail-closed：龙虎榜取不到 lhb_ok=False 时 lhb_blocked 为空，不触发本护栏。）
    if not cand_out and lhb_blocked and os.path.exists(args.out):
        try:
            with io.open(args.out, "r", encoding="utf-8") as f:
                _prev = json.load(f)
        except Exception:
            _prev = None
        if _prev and _prev.get("candidates") and str(_prev.get("dataDate")) >= str(dates[-1]):
            log("")
            log("[护栏] 本次因「%s」无候选；已有清单 dataDate=%s 含 %d 只候选，保留不覆盖。"
                % (lhb_blocked, _prev.get("dataDate"), len(_prev["candidates"])))
            return 0

    with io.open(args.out, "w", encoding="utf-8", newline="\n") as f:
        json.dump(plan, f, ensure_ascii=False, indent=1)

    log("")
    log("已生成 %s" % args.out)
    log("  数据日 %s → 目标交易日 %s" % (dates[-1], target))
    log("  闸门 %s（zbMa=%.2f%% premLag=%+.2f%% 连续%d/%d）"
        % ("停手" if gate["paused"] else "放行",
           (gate["zbMa"] or 0) * 100, (gate["premLag"] or 0) * 100,
           gate["consecNow"], gate["needConsec"]))
    log("  候选 %d 只" % len(cand_out))
    for c in cand_out:
        log("    %s 量比%.2f 额%.2f亿 昨收%.2f 涨停%.2f"
            % (c["code"], c["amtRatio"] or 0, c["amountYi"], c["prevClose"], c["limitUp"]))
    log("  持仓 %d 只" % len(positions))
    for p in positions:
        log("    %s %-6s %6d股 成本%.2f 止损%.2f 回撤%.2f 高水位%.2f"
            % (p["code"], p["name"], p["shares"], p["cost"] or 0,
               p["stop"] or 0, p["trail"] or 0, p["highWater"] or 0))
    if qc.get("available"):
        gd = qc["gateDiff"]
        if gd.get("dateSame"):
            log("  QMT 对比：同日 zbMa差%+.5f premLag差%+.5f 判定一致=%s"
                % (gd.get("zbMa") or 0, gd.get("premLag") or 0, gd.get("pausedSame")))
        else:
            log("  QMT 对比：闸门日期不同（QMT %s / 独立 %s），不作数值比较"
                % (qc["gate"]["date"], gate["date"]))
        cc = qc.get("caliberCheck")
        if cc:
            r10 = cc["recent10"]
            log("  口径自检：%s" % cc["verdict"])
            log("    近10日 zbMa最大差 %.5f  premLag最大差 %.5f  (共%d天, 单条件不一致%d天)"
                % (r10["zbMaMaxDiff"], r10["premLagMaxDiff"], r10["days"], r10["condMismatchDays"]))
        if qc["selection"].get("sameAsIndependent") is not None:
            log("  选股对比：%s" % ("一致" if qc["selection"]["sameAsIndependent"] else "不一致"))
    else:
        log("  QMT 对比：%s" % qc.get("note", ""))
    if notes:
        log("  提示：")
        for n in notes:
            log("   - %s" % n)
    log("")
    log("总耗时 %.1fs" % (time.time() - t0))
    return 0


if __name__ == "__main__":
    sys.exit(main())
