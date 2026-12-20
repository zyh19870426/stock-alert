"""规则层：四道门（独立投票）+ 状态机。

阈值在这里一次性写死（预注册），回测与敏感性检验只允许整体替换字典里的值，
不允许在看过结果后逐个调。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

# ---- 预注册参数（来源：既有研究 + 常规风控，不看本轮回测结果修改）
PARAMS = {
    # 门1 位置：够便宜 + 跌透
    "pos_pct3y_max": 0.15,     # 三年价格分位 <= 15%
    "pos_dd52_max": -0.20,     # 距52周高点回撤 <= -20%
    # 门2 结构：止跌
    "need_no_newlow": True,    # 不再创20日新低
    "need_above_ma20": True,   # 收在20日线上
    # 门3 资金/情绪：缩量 或 两融周度去杠杆 2%~4%
    "vol_shrink_vr5": 0.70,
    "margin_del_min": -0.04,
    "margin_del_max": -0.02,
    # 门4 时间：位置层连续满足 >= 5 个交易日
    "time_days": 5,
    # ---- 顶部风险（仅作风险状态，不给卖出信号）
    "top_pct3y_min": 0.95,
    "top_near_high": -0.05,    # dd52 >= -5%
    "top_stall_vr": 1.5,       # 放量滞涨
    "top_bias20": 0.15,
    "top_r8w": 0.12,
}

MIN_BARS = 260  # 少于这个根数不出信号（数据不足）

# v2：诊断后修订。去掉"缩量"门（在个股日线上反向），资金门只保留两融去杠杆。
# v2 是在看过 v1 的分层结果后改的，因此 v2 的样本内结果不作数，必须用新样本外股票池验收。
PARAMS_V2 = {**PARAMS, "shrink_enabled": False, "margin_del_min": -1.0, "margin_del_max": -0.02}
PRESETS = {"v1": {**PARAMS, "shrink_enabled": True}, "v2": PARAMS_V2}


def apply_rules(d: pd.DataFrame, p: dict | None = None) -> pd.DataFrame:
    p = {**PARAMS, **(p or {})}
    d = d.copy()

    # 门1 位置
    g1 = (d["pct3y"] <= p["pos_pct3y_max"]) & (d["dd52"] <= p["pos_dd52_max"])
    d["g1"] = g1.fillna(False)

    # 门2 结构
    g2 = pd.Series(True, index=d.index)
    if p["need_no_newlow"]:
        g2 &= ~(d["newlow20"].fillna(True))
    if p["need_above_ma20"]:
        g2 &= (d["close"] > d["ma20"])
    d["g2"] = g2

    # 门3 资金/情绪：缩量（v1）或 两融周度去杠杆（v1/v2）
    shrink = (d["vr5"] < p["vol_shrink_vr5"]) if p.get("shrink_enabled", True) else pd.Series(False, index=d.index)
    delever = d["m5"].between(p["margin_del_min"], p["margin_del_max"])
    d["g3"] = (shrink.fillna(False) | delever.fillna(False))
    d["g3_shrink"] = shrink.fillna(False)
    d["g3_delever"] = delever.fillna(False)

    # 门4 时间：位置层连续满足天数
    d["cand_days"] = _run_length(d["g1"].values)
    d["g4"] = d["cand_days"] >= p["time_days"]

    # 数据不足：历史根数不够，一律不给状态
    d["enough"] = np.arange(len(d)) >= max(MIN_BARS, 250)

    right = d["g1"] & d["g2"] & d["g3"] & d["g4"] & d["enough"]
    left = d["g1"] & d["g3"] & (~d["g2"]) & d["enough"]
    watch = d["g1"] & (~left) & (~right) & d["enough"]

    st = np.where(right, "右侧确认", np.where(left, "左侧试探", np.where(watch, "观察", "非候选")))
    st = np.where(d["enough"], st, "数据不足")
    d["state"] = st

    # 信号布尔（用于回测）
    d["sig_right"] = right
    d["sig_left"] = left
    d["sig_any"] = right | left

    # 失效位：前20日最低（收盘跌破即原判定作废）
    d["invalid_price"] = d["low20_prev"]

    # ---- 顶部风险状态（不构成卖出信号）
    t_pos = (d["pct3y"] >= p["top_pct3y_min"]) | (d["dd52"] >= p["top_near_high"])
    t_stall = (d["vr"] >= p["top_stall_vr"]) & (d["ret1"] < 0.01)
    t_bias = d["bias20"] >= p["top_bias20"]
    t_mom = d["r8w"] >= p["top_r8w"]
    d["top_high"] = (t_pos & ((t_stall) | t_bias)).fillna(False) & d["enough"]
    d["top_mid"] = (t_pos & t_mom & (~d["top_high"])).fillna(False) & d["enough"]
    d["top_state"] = np.where(d["top_high"], "高",
                      np.where(d["top_mid"], "中",
                      np.where(d["enough"], "无", "数据不足")))
    return d


def _run_length(b: np.ndarray) -> np.ndarray:
    out = np.zeros(len(b), dtype=int)
    run = 0
    for i, x in enumerate(b):
        run = run + 1 if x else 0
        out[i] = run
    return out
