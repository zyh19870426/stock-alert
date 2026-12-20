"""特征层。铁律：t 日收盘后的判定，只允许用 <= t 的数据。

每个特征都是对 '截至 t 的整段序列' 的窗口函数，窗口右端 = t。
不会出现 shift(-k)。回测标签单独放在 labels.py，绝不回流进特征。
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def build_features(df: pd.DataFrame) -> pd.DataFrame:
    d = df.copy()
    c, h, l, v = d["close"], d["high"], d["low"], d["volume"]

    # ---- 均线与结构
    d["ma20"] = c.rolling(20, min_periods=20).mean()
    d["ma60"] = c.rolling(60, min_periods=60).mean()
    d["low20_prev"] = l.rolling(20, min_periods=20).min().shift(1)
    d["newlow20"] = l <= d["low20_prev"]
    d["low20_min"] = l.rolling(20, min_periods=20).min()

    # ---- 位置（赔率）
    d["high252"] = h.rolling(252, min_periods=60).max()
    d["low252"] = l.rolling(252, min_periods=60).min()
    d["dd52"] = c / d["high252"] - 1.0          # 距52周高点回撤
    d["pct3y"] = c.rolling(750, min_periods=250).rank(pct=True)   # 三年价格分位

    # ---- 量能 / 波动
    d["vol_ma20"] = v.rolling(20, min_periods=20).mean()
    d["vr"] = v / d["vol_ma20"]                  # 当日量比
    d["vr5"] = v.rolling(5, min_periods=5).mean() / v.rolling(60, min_periods=60).mean()  # 5日量能/60日量能
    tr = pd.concat([(h - l), (h - c.shift(1)).abs(), (l - c.shift(1)).abs()], axis=1).max(axis=1)
    d["atr14"] = tr.rolling(14, min_periods=14).mean() / c
    d["atr_rank"] = d["atr14"].rolling(250, min_periods=120).rank(pct=True)

    # ---- 两融（若取到）
    # 保守处理：当日两融明细盘后才公布，收盘价上无法据此成交，
    # 因此统一滞后 1 个交易日再进信号（信号日 t 只看 t-1 的融资余额）。
    if "rzye" in d.columns:
        rz = d["rzye"].astype(float)
        d["m5"] = (rz / rz.shift(5) - 1.0).shift(1)       # 融资余额5日变化率（周度去杠杆），滞后1日
        d["m20"] = (rz / rz.shift(20) - 1.0).shift(1)
    else:
        d["m5"] = np.nan
        d["m20"] = np.nan

    # ---- 动量 / 乖离（顶部用）
    d["ret20"] = c / c.shift(20) - 1.0
    d["r8w"] = c / c.shift(40) - 1.0             # 8周动量
    d["bias20"] = c / d["ma20"] - 1.0
    d["ret1"] = c / c.shift(1) - 1.0

    return d
