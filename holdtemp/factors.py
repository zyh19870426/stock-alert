# -*- coding: utf-8 -*-
"""候选因子库（独立研究）：在四因子基础上扩建，供 IC 筛选与组合搜索.

新增维度：
  - 长周期位置：3年(750日) / 5年(1250日) 区间位置
  - 均线状态：收盘相对 MA5/10/20/60 乖离、均线多头排列度
  - 放量修正：上涨放量(heat_up) / 下跌放量(panic_dn) 分离，
              避免"下跌放量"被计入过热（用户明确要求）
  - 波动：20日年化波动（高波动常伴顶部）

所有因子返回原始序列（与 bar 等长，None = 数据不足）；
由调用方按需 mixed_pct 转分位。全程无未来函数。
"""
import sys, math
from .core import (
    mean, stdev, rolling_mean, rolling_mean_valid, realized_vol,
    parse_stock, build_sector_series, load_real_amount, is_gem,
    SPLIT_THR, LIMIT_UP_MAIN, LIMIT_UP_GEM,
)

# 因子元信息：(key, 中文名, 预期方向[+1=因子高→未来收益高, -1=因子高→未来收益低])
FACTOR_INFO = {
    "mom20":   ("20日风险调整动量", +1),
    "rel60":   ("60日行业残差动量", +1),
    "pos1y":   ("一年区间位置",     +1),
    "pos3y":   ("三年区间位置",     +1),
    "pos5y":   ("五年区间位置",     +1),
    "heat_up": ("上涨放量强度",     +1),   # 上涨放量=贪婪（应预测未来走弱时取负）
    "panic_dn":("下跌放量强度",     +1),   # 下跌放量单独成因子，不混入过热
    "bias5":   ("价格相对MA5乖离",  +1),
    "bias20":  ("价格相对MA20乖离", +1),
    "bias60":  ("价格相对MA60乖离", +1),
    "ma_align":("均线多头排列度",   +1),
    "rv20":    ("20日年化波动率",   +1),
}

KEYS = list(FACTOR_INFO)


def rolling_position(cl, win):
    """过去 win 日的区间位置 (cl[t]-min)/(max-min)，窗口不足返回 None。"""
    n = len(cl); out = [None] * n
    for i in range(n):
        if i + 1 < win:
            continue
        w = cl[i - win + 1:i + 1]
        hi, lo = max(w), min(w)
        out[i] = (cl[i] - lo) / (hi - lo) if hi > lo else 0.5
    return out


def compute_raw(bar, sector_nav, real_amount=None, code=None, skip_relative=False):
    """返回 {factor_key: raw_series}，长度=len(bar['close'])。"""
    code = code or bar["code"]
    ds, cl, hi, lo, vol = bar["date"], bar["close"], bar["high"], bar["low"], bar["vol"]
    n = len(cl)
    rets = [None] * n
    for i in range(1, n):
        rets[i] = cl[i] / cl[i - 1] - 1 if cl[i - 1] else None

    amount = [((real_amount[i] if real_amount and real_amount[i] else cl[i] * vol[i]))
              for i in range(n)]
    amt20 = rolling_mean(amount, 20)
    rv = realized_vol(cl, 20)
    lim = LIMIT_UP_GEM if is_gem(code) else LIMIT_UP_MAIN

    # 均线
    ma5 = rolling_mean(cl, 5); ma10 = rolling_mean(cl, 10)
    ma20 = rolling_mean(cl, 20); ma60 = rolling_mean(cl, 60)

    # 行业日收益（相对强弱用）
    sec_ret = {}
    sd = sorted(sector_nav)
    for k in range(1, len(sd)):
        if sector_nav[sd[k - 1]] > 0:
            sec_ret[sd[k]] = sector_nav[sd[k]] / sector_nav[sd[k - 1]] - 1

    out = {k: [None] * n for k in KEYS}

    for i in range(1, n):
        # 一字板标记
        one_up = one_dn = False
        if hi[i] == lo[i] == cl[i] and rets[i] is not None:
            if lim <= rets[i] <= 0.21: one_up = True
            elif -0.21 <= rets[i] <= -lim: one_dn = True

        # 放量分解：只把上涨日的放量算作 heat，下跌日放量单独算 panic
        base = amt20[i]
        rk = rets[i]
        if base and rk is not None:
            ex = amount[i] / base - 1
            if ex > 0:
                if rk > 0:
                    out["heat_up"][i] = ex
                elif rk < 0:
                    out["panic_dn"][i] = ex
            if one_up:
                out["heat_up"][i] = 3.0   # 一字涨停=最强贪婪
            if one_dn:
                out["panic_dn"][i] = 3.0

    for i in range(20, n):
        if cl[i - 20] and rv[i]:
            r20 = cl[i] / cl[i - 20] - 1
            if abs(r20) < 3.0:
                out["mom20"][i] = r20 / (rv[i] / 100.0)
        out["rv20"][i] = rv[i]
        if ma5[i] and ma20[i] and ma60[i]:
            out["bias5"][i] = cl[i] / ma5[i] - 1
            out["bias20"][i] = cl[i] / ma20[i] - 1
            out["bias60"][i] = cl[i] / ma60[i] - 1
            # 多头排列度：MA5>MA10>MA20>MA60 的归一化打分 (-1..+1)
            align = ((ma5[i] - ma10[i]) + (ma10[i] - ma20[i]) + (ma20[i] - ma60[i]))
            out["ma_align"][i] = align / cl[i]

    for i in range(60, n) if not skip_relative else []:
        di, d60 = ds[i], ds[i - 60]
        if di in sector_nav and d60 in sector_nav and cl[i - 60]:
            r60 = cl[i] / cl[i - 60] - 1
            sr60 = sector_nav[di] / sector_nav[d60] - 1
            xs, ys = [], []
            for k in range(i - 59, i + 1):
                hk, rkv = sec_ret.get(ds[k]), rets[k]
                if hk is not None and rkv is not None and abs(rkv) < 0.5 and abs(hk) < 0.5:
                    xs.append(hk); ys.append(rkv)
            if len(xs) >= 30:
                mx, my = mean(xs), mean(ys)
                vx = sum((x - mx) ** 2 for x in xs)
                if vx > 0:
                    beta = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / vx
                    out["rel60"][i] = r60 - beta * sr60

    # 位置：用全部有效 bar（parse_stock 已跳过停牌/ST 段），逐日算
    pos1 = rolling_position(cl, 250)
    pos3 = rolling_position(cl, 750)
    pos5 = rolling_position(cl, 1250)
    for i in range(n):
        out["pos1y"][i] = pos1[i]
        out["pos3y"][i] = pos3[i]
        out["pos5y"][i] = pos5[i]

    # 把 heat_up / panic_dn 的散点转成"近20日强度"（对每日的 ex 求和再平滑）
    for key in ("heat_up", "panic_dn"):
        seq = out[key]
        sm = []
        for i in range(n):
            w = [x for x in seq[max(0, i - 19):i + 1] if x is not None]
            sm.append(sum(w) / 20.0 if w else None)
        out[key] = sm

    return out, {"date": ds, "close": cl}
