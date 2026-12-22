# -*- coding: utf-8 -*-
"""增强温度：在四因子基础上按 IC 权重合成（口径同 build_web_data.calc_enhanced）。"""
from .core import mixed_pct, rolling_mean_valid
KEYS_PLACEHOLDER = None


ENH_W = {"pos5y": 1.0, "pos3y": 0.8, "pos1y": 0.6, "bias60": 0.8,
         "ma_align": 0.8, "rv20": 0.6, "heat_up": 0.3, "panic_dn": -0.2}


def calc_enhanced(raw):
    pct = {k: mixed_pct(raw[k]) for k in ENH_W}
    n = len(next(iter(raw.values())))
    comp = [None] * n
    for i in range(n):
        vals = [(pct[k][i], w) for k, w in ENH_W.items()]
        vals = [(v, w) for v, w in vals if v is not None]
        if vals:
            comp[i] = sum(v * w for v, w in vals) / sum(abs(w) for _, w in vals)
    score = mixed_pct(comp)
    return rolling_mean_valid(score, 5)

