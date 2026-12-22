# -*- coding: utf-8 -*-
"""个股温度恐贪指数（独立研究，不依赖 QMT / 线上策略）.

范式继承板块温度 sector_core.py：
  - 四因子各自转「历史分位」(0~100)，50% 扩展历史 + 50% 滚动250 混合
  - 四因子等权平均 -> 合成分再转一次分位（二次分位，让 80 分 = 历史 80% 分位）
  - 5 日平滑 + 五档分区；无未来函数；warmup 不足返回 None

个股化改造（与板块 ETF 的区别）：
  - 涨势：20 日收益 / 年化波动20（风险调整），一字涨停日标记 limitFlag
  - 相对强弱：60 日个股收益 - beta * 60 日「所属行业等权指数」收益（非沪深300）
  - 一年位置：250 日区间位置，只在有效 bar 上取窗口（跳过停牌/ST 段）
  - 成交热度：20 日内放量日按涨跌符号累计放量幅度；一字板日强制极端值
    （无量一字涨停 = 最强贪婪却零成交，纯放量口径会判成冷清 —— 002323 事件坑）

数据源：D:/quant/_qmt_store_2015.json（前复权、逐日剔 ST、'-' 为不可交易日）
        D:/mywork/stock-alert-cloud/board-members.json（东财行业成分）
"""
import json
import math
import bisect

STORE = r"D:/quant/_qmt_store_2015.json"
BOARD = r"D:/mywork/stock-alert-cloud/board-members.json"

WARMUP = 250
ROLL_WIN = 250
SPLIT_THR = 0.25        # 单日 |收益|>25% 视为异常（个股非除权跳空，前复权后不应出现）
LIMIT_UP_MAIN = 0.095   # 主板涨停判定阈值（前复权价，留 0.5% 容差）
LIMIT_UP_GEM = 0.19     # 创业/科创 20% 涨停

FACTOR_META = [
    ("momentum", "涨势", "20日收益 ÷ 年化波动20（风险调整）"),
    ("relative", "相对强弱", "60日对所属行业等权指数的残差动量"),
    ("position", "一年位置", "近250有效交易日的区间位置"),
    ("volume", "成交热度", "有方向放量；一字板强制极端情绪"),
]


# ---------------------------------------------------------------------------
# 基础工具（与 sector_core 同构）
# ---------------------------------------------------------------------------
def mean(xs):
    return sum(xs) / len(xs) if xs else 0.0


def stdev(xs):
    if len(xs) < 2:
        return 0.0
    m = mean(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def expanding_pct(values, warmup=WARMUP):
    seen, out = [], []
    for v in values:
        if v is None:
            out.append(None)
            continue
        bisect.insort(seen, v)
        out.append(None if len(seen) < warmup
                    else 100.0 * bisect.bisect_right(seen, v) / len(seen))
    return out


def rolling_pct(values, window=ROLL_WIN, warmup=WARMUP):
    seen, out = [], []
    for i, v in enumerate(values):
        if v is not None:
            bisect.insort(seen, v)
        if i - window >= 0:
            old = values[i - window]
            if old is not None:
                k = bisect.bisect_left(seen, old)
                if k < len(seen):
                    seen.pop(k)
        out.append(None if v is None or len(seen) < warmup
                   else 100.0 * bisect.bisect_right(seen, v) / len(seen))
    return out


def mixed_pct(values, warmup=WARMUP, window=ROLL_WIN):
    e = expanding_pct(values, warmup)
    r = rolling_pct(values, window, warmup)
    return [None if x is None or y is None else 0.5 * x + 0.5 * y
            for x, y in zip(e, r)]


def rolling_mean(values, window):
    out, running = [], 0.0
    for i, v in enumerate(values):
        running += v
        if i >= window:
            running -= values[i - window]
        out.append(running / min(i + 1, window))
    return out


def rolling_mean_valid(values, window):
    out = []
    for i in range(len(values)):
        s = [x for x in values[max(0, i - window + 1):i + 1] if x is not None]
        out.append(mean(s) if s else None)
    return out


def realized_vol(closes, window=20):
    rets = [None]
    for i in range(1, len(closes)):
        rets.append(closes[i] / closes[i - 1] - 1 if closes[i - 1] else None)
    out = [None] * len(closes)
    for i in range(window, len(closes)):
        s = [x for x in rets[i - window + 1:i + 1] if x is not None]
        out[i] = stdev(s) * math.sqrt(250) * 100 if len(s) >= window - 1 else None
    return out


def zone(v):
    if v is None:
        return "数据不足"
    if v < 10:
        return "极度恐惧"
    if v < 30:
        return "恐惧"
    if v < 70:
        return "中性"
    if v < 90:
        return "贪婪"
    return "极度贪婪"


def detect_peaks(score, thresh=75, span=5):
    out = []
    for i in range(span, len(score) - span):
        v = score[i]
        if v is None or v < thresh:
            continue
        left = [x for x in score[i - span:i] if x is not None]
        right = [x for x in score[i + 1:i + span + 1] if x is not None]
        if left and right and v > max(left) and v >= max(right):
            out.append(i)
    return out


def detect_peaks_v2(score, thresh=85, span=5, min_gap=20, confirm=0):
    """可调参的见顶信号（v2）。

    thresh  : 温度门槛
    span    : 局部极值左右窗口
    min_gap : 两次信号之间最少交易日（抑制同一波顶部反复报警）
    confirm : >0 时要求峰值后 confirm 日内温度回落 >= 5 点才确认
              （避免单日尖峰；会牺牲平均领先天数）
    注意：confirm 只看峰值之后的数据，属事后确认；用于实盘时信号日顺延到确认日。
    """
    raw = []
    for i in range(span, len(score) - span):
        v = score[i]
        if v is None or v < thresh:
            continue
        left = [x for x in score[i - span:i] if x is not None]
        right = [x for x in score[i + 1:i + span + 1] if x is not None]
        if left and right and v > max(left) and v >= max(right):
            raw.append(i)
    out = []
    for i in raw:
        if out and i - out[-1] < min_gap:
            continue
        sig_day = i
        if confirm > 0:
            future = [x for x in score[i + 1:i + 1 + confirm] if x is not None]
            if not future or score[i] - min(future) < 5.0:
                continue
            # 确认信息在 i+confirm 收盘后才有 —— 信号日必须顺延，杜绝前视偏差
            sig_day = i + confirm
        out.append(sig_day)
    return out


# ---------------------------------------------------------------------------
# 数据加载
# ---------------------------------------------------------------------------
def load_store(store=STORE):
    return json.load(open(store, encoding="utf-8"))


def load_board(board=BOARD):
    bm = json.load(open(board, encoding="utf-8"))
    return bm["members"], {b["c"]: b["n"] for b in bm["boards"]}


def is_gem(code):
    return code.startswith("30") or code.startswith("688")


def parse_stock(store, code, scale=100.0):
    """返回 (dates, open, close, high, low, vol) —— 仅有效 bar，价格单位: 元.

    store 的 st[code]['k'] 以 ';' 分隔，'o,c,h,l,v'（价格为分×100），'-' 为停牌/ST。
    """
    rec = store["st"].get(code)
    if rec is None:
        return None
    segs = rec["k"].split(";")
    d0 = rec["d0"]
    all_dates = store["dates"]
    ds, oo, cc, hh, ll, vv = [], [], [], [], [], []
    for j, seg in enumerate(segs):
        if seg == "-":
            continue
        p = seg.split(",")
        if len(p) != 5:
            continue
        o, c, h, l = [float(x) / scale for x in p[:4]]
        v = float(p[4])
        if c <= 0:
            continue
        ds.append(all_dates[d0 + j])
        oo.append(o); cc.append(c); hh.append(h); ll.append(l); vv.append(v)
    if not ds:
        return None
    return {"code": code, "date": ds, "open": oo, "close": cc,
            "high": hh, "low": ll, "vol": vv}


AMOUNT_MAT = r"D:/mywork/2026-11-18-11-25-43/data/mat"


_AM_CACHE = {}


def _amount_index(mat_dir):
    """矩阵索引只加载一次（60MB），供扩展池反复取列。"""
    import os
    if mat_dir in _AM_CACHE:
        return _AM_CACHE[mat_dir]
    if not os.path.exists(mat_dir):
        return None
    codes = json.load(open(mat_dir + "/codes.json", encoding="utf-8"))
    cmap = {str(x).split(".")[-1].zfill(6): i for i, x in enumerate(codes)}
    calmap = {int(x): i for i, x in enumerate(np_load(mat_dir + "/cal.npy"))}
    amat = np_load(mat_dir + "/amount.npy")
    _AM_CACHE[mat_dir] = (cmap, calmap, amat)
    return _AM_CACHE[mat_dir]


def load_real_amount(bar, mat_dir=AMOUNT_MAT):
    """按日期对齐抽真实成交额（元）；返回 (list, 覆盖率)。

    矩阵 codes.json / cal.npy / amount.npy 来自 baostock 日线，
    amount 是当日真实成交金额，不受前复权影响。
    缺失日返回 None，calculate_stock 内部回退到 收盘价×量 代理。
    """
    idx = _amount_index(mat_dir)
    if idx is None:
        return [None] * len(bar["date"]), 0.0
    cmap, calmap, amat = idx
    code = bar.get("code")
    if code not in cmap:
        return [None] * len(bar["date"]), 0.0
    col = cmap[code]
    out, hit = [], 0
    for d in bar["date"]:
        row = calmap.get(int(d.replace("-", "")))
        if row is None:
            out.append(None); continue
        v = float(amat[row, col])
        if v > 0:
            out.append(v); hit += 1
        else:
            out.append(None)
    return out, hit / len(out) if out else 0.0


def np_load(path):
    import numpy as np
    return np.load(path, allow_pickle=True)


def build_sector_series(store, members, board_codes):
    """用行业成分股（本地有数据的）等权合成日收益 -> 净值序列.

    返回 {date: cumulative_nav}。当日停牌/无数据的成分不参与当日平均。
    注意：成分表是 2026-11 快照，历史回测含幸存者偏差，原型阶段接受此近似。
    """
    codes = [c for c in members.get(board_codes, []) if c in store["st"]]
    if not codes:
        return {}
    rets_by_date = {}
    for c in codes:
        b = parse_stock(store, c)
        if not b or len(b["close"]) < 2:
            continue
        cl = b["close"]
        for i in range(1, len(cl)):
            r = cl[i] / cl[i - 1] - 1
            if abs(r) > SPLIT_THR:      # 异常跳空（复权未处理干净）不计入
                continue
            rets_by_date.setdefault(b["date"][i], []).append(r)
    dates = sorted(rets_by_date)
    nav, out = 1.0, {}
    for d in dates:
        r = mean(rets_by_date[d])
        if abs(r) > SPLIT_THR:
            r = 0.0
        nav *= (1 + r)
        out[d] = nav
    return out


# ---------------------------------------------------------------------------
# 核心计算
# ---------------------------------------------------------------------------
def calculate_stock(bar, sector_nav, code=None, warmup=WARMUP, real_amount=None):
    """bar: parse_stock 结果；sector_nav: {date: nav}。返回温度序列与因子分解.

    real_amount: 与 bar 等长、按日期对齐的真实成交额（元）；None 用 收盘价×量 代理。
                 传真实值时可消除前复权价×原始手数在除权日的复权因子阶跃。
    """
    code = code or bar.get("code")
    ds, cl, hi, lo, vol = bar["date"], bar["close"], bar["high"], bar["low"], bar["vol"]
    n = len(cl)
    rets = [None] * n
    for i in range(1, n):
        rets[i] = cl[i] / cl[i - 1] - 1 if cl[i - 1] else None

    # 真实成交额优先；缺失处回退 收盘价×量 代理
    proxy = [cl[i] * vol[i] for i in range(n)]
    amount = [(real_amount[i] if real_amount and real_amount[i] else proxy[i])
              for i in range(n)]
    amt_ma20 = rolling_mean(amount, 20)
    rv = realized_vol(cl, 20)
    lim_thr = LIMIT_UP_GEM if is_gem(code) else LIMIT_UP_MAIN

    momentum = [None] * n
    relative = [None] * n
    position = [None] * n
    volume = [None] * n
    limit_flags = [0] * n       # +1 一字涨停 / -1 一字跌停 / 0 普通

    # 行业日收益（按日期）
    sec_ret = {}
    sd = sorted(sector_nav)
    for k in range(1, len(sd)):
        d0, d1 = sd[k - 1], sd[k]
        if sector_nav[d0] > 0:
            sec_ret[d1] = sector_nav[d1] / sector_nav[d0] - 1

    for i in range(1, n):
        # 一字板标记（high==low==close 且涨幅达阈值）
        if hi[i] == lo[i] == cl[i] and rets[i] is not None:
            if rets[i] >= lim_thr and rets[i] <= 0.21:
                limit_flags[i] = 1
            elif rets[i] <= -lim_thr and rets[i] >= -0.21:
                limit_flags[i] = -1

    for i in range(20, n):
        # --- 涨势：风险调整动量 ---
        if cl[i - 20] and rv[i]:
            r20 = cl[i] / cl[i - 20] - 1
            if abs(r20) < 3.0:
                momentum[i] = r20 / (rv[i] / 100.0)

        # --- 一年位置：仅在有效 bar 窗口 ---
        w = cl[max(0, i - 249):i + 1]
        low, high = min(w), max(w)
        position[i] = (cl[i] - low) / (high - low) if high > low else 0.5

        # --- 成交热度：有方向放量 + 一字板强制 ---
        up_surge = dn_surge = 0.0
        for k in range(i - 19, i + 1):
            base = amt_ma20[k]
            rk = rets[k]
            if not base or rk is None:
                continue
            ex = amount[k] / base - 1
            if ex > 0:
                if rk > 0:
                    up_surge += ex
                elif rk < 0:
                    dn_surge += ex
        total = up_surge + dn_surge
        vol_heat = (up_surge - dn_surge) / total if total > 0 else 0.0
        if limit_flags[i] == 1:
            vol_heat = 1.0           # 无量一字涨停 = 最强贪婪
        elif limit_flags[i] == -1:
            vol_heat = -1.0          # 一字跌停 = 最强恐慌
        volume[i] = vol_heat

        # --- 相对强弱：60 日行业残差动量 ---
        if i >= 60:
            di, d60 = ds[i], ds[i - 60]
            if di in sector_nav and d60 in sector_nav and cl[i - 60]:
                r60 = cl[i] / cl[i - 60] - 1
                sr60 = sector_nav[di] / sector_nav[d60] - 1
                xs, ys = [], []
                for k in range(i - 59, i + 1):
                    hk = sec_ret.get(ds[k])
                    rk = rets[k]
                    if hk is not None and rk is not None and abs(rk) < 0.5 and abs(hk) < 0.5:
                        xs.append(hk); ys.append(rk)
                if len(xs) >= 30:
                    mx, my = mean(xs), mean(ys)
                    vx = sum((x - mx) ** 2 for x in xs)
                    if vx > 0:
                        beta = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / vx
                        relative[i] = r60 - beta * sr60

    raw = {"momentum": momentum, "relative": relative,
           "position": position, "volume": volume}
    pct = {k: mixed_pct(v) for k, v in raw.items()}
    comp = [None] * n
    for i in range(n):
        vals = [pct[k][i] for k, _, _ in FACTOR_META]
        if all(v is not None for v in vals):
            comp[i] = mean(vals)
    score = mixed_pct(comp)
    smooth5 = rolling_mean_valid(score, 5)
    return {
        "code": code, "date": ds, "close": cl,
        "score": score, "smooth5": smooth5,
        "factors": pct, "raw": raw, "limit_flags": limit_flags,
        "peaks": detect_peaks(smooth5),
        "real_amount": bool(real_amount),
    }


def last_valid(seq):
    for i in range(len(seq) - 1, -1, -1):
        if seq[i] is not None:
            return i, seq[i]
    return None, None
