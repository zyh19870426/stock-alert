"""服务层：单只个股判定 + 断言（供网页与脚本共用）。

断言口径：
  - 底部四道门全开 -> 右侧确认（底部成立）
  - 位置+资金开、结构未开 -> 左侧试探（不是确认底）
  - 位置开但资金/时间未开 -> 观察（不是底部信号）
  - 位置门未过 -> 非候选（明确不是底部）
  - 数据不足 -> 拒绝判定
  - 顶部：只给风险状态（高/中/无），不构成卖出信号（样本外不显著）
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

import numpy as np
import pandas as pd

from . import datasource, features, rules

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "out"
START = "2014-01-01"
PRESET = "v2"
P = rules.PRESETS[PRESET]
MIN_BARS = rules.MIN_BARS

_cache: dict[str, tuple[float, dict]] = {}
_cache_lock = threading.Lock()
_names_cache: dict = {"ts": 0.0, "data": {}}
_names_lock = threading.Lock()


def _names() -> dict[str, str]:
    with _names_lock:
        if time.time() - _names_cache["ts"] > 600 or not _names_cache["data"]:
            try:
                _names_cache["data"] = datasource.stock_names()
            except Exception:  # noqa: BLE001
                pass
            _names_cache["ts"] = time.time()
        return _names_cache["data"]


def search(q: str, limit: int = 15) -> list[dict]:
    """按代码前缀 / 名称包含做联想。"""
    q = (q or "").strip()
    if not q:
        return []
    names = _names()
    hits = []
    for code, name in names.items():
        score = None
        if code == q:
            score = 0
        elif code.startswith(q):
            score = 1
        elif name == q:
            score = 2
        elif name.startswith(q):
            score = 3
        elif q in name:
            score = 4
        if score is not None:
            hits.append((score, code, name))
    hits.sort(key=lambda x: (x[0], x[1]))
    return [{"code": c, "name": n} for _, c, n in hits[:limit]]


def resolve(q: str) -> tuple[str | None, list[dict]]:
    """输入代码或名称 -> (唯一代码 | None, 候选列表)。"""
    q = (q or "").strip().replace(" ", "")
    if not q:
        return None, []
    raw = q.lower()
    for pre in ("sh.", "sz.", "bj.", "sh", "sz", "bj"):
        if raw.startswith(pre) and len(raw) > len(pre):
            raw = raw[len(pre):]
            break
    if raw.isdigit():
        if len(raw) == 6:
            return raw, []
        cand = search(raw)
        if len(cand) == 1:
            return cand[0]["code"], []
        return None, cand
    cand = search(q)
    if len(cand) == 1:
        return cand[0]["code"], []
    if not cand:
        # 允许直接输入别名式名称（不在名称表里但能精确命中时再兜底）
        return None, []
    return None, cand


def _f(x):
    try:
        v = float(x)
        return None if (np.isnan(v) or np.isinf(v)) else v
    except Exception:  # noqa: BLE001
        return None


def _pct(x, nd=1, sign=False):
    if x is None:
        return "—"
    s = f"{x * 100:+.{nd}f}%" if sign else f"{x * 100:.{nd}f}%"
    return s


def _num(x, nd=2):
    return "—" if x is None else f"{x:.{nd}f}"


def analyze(code: str, real_px: float | None = None, raw: pd.DataFrame | None = None,
            names: dict | None = None) -> dict:
    """real_px: 盘面真实价（批量导出时可传入，省掉逐只报价请求）；None 时现取。
    raw:    已取好的日线表（云端刷新用，跳过本地缓存读取）；names: 代码->名称表（同上）。"""
    code = str(code).strip()[-6:]
    if real_px is None:
        with _cache_lock:
            hit = _cache.get(code)
            if hit and time.time() - hit[0] < 600:
                return hit[1]

    if names is None:
        names = _names()
    if raw is None:
        raw = datasource.load(code, start=START, force=False)
    d = rules.apply_rules(features.build_features(raw), P)
    last = d.iloc[-1]

    rc = real_px if real_px is not None else datasource.real_close(code)
    scale = (rc / float(last["close"])) if (rc and float(last["close"]) > 0) else 1.0

    m_last = None
    margin_missing = True
    if "rzye" in raw.columns and raw["rzye"].notna().any():
        margin_missing = False
        m_last = str(raw.loc[raw["rzye"].notna(), "date"].max())[:10]
    k_last = str(last["date"])[:10]
    stale = bool(m_last is None or m_last < k_last)

    ev = {
        "pct3y": _f(last["pct3y"]), "dd52": _f(last["dd52"]),
        "vr5": _f(last["vr5"]), "vr": _f(last["vr"]),
        "m5": _f(last["m5"]), "bias20": _f(last["bias20"]),
        "r8w": _f(last["r8w"]), "ret1": _f(last["ret1"]),
        "atr_rank": _f(last["atr_rank"]),
        "newlow20": bool(last["newlow20"]) if pd.notna(last["newlow20"]) else None,
        "ma20": _f(last["ma20"] * scale),
        "cand_days": int(last["cand_days"]),
    }
    state = str(last["state"])
    top_state = str(last["top_state"])
    close = round(float(last["close"]) * scale, 2)
    inval = (round(float(last["invalid_price"]) * scale, 2)
             if pd.notna(last["invalid_price"]) else None)

    g1 = bool(last["g1"])
    g2 = bool(last["g2"])
    g3 = bool(last["g3"])
    g4 = bool(last["g4"])
    m5 = ev["m5"]

    # ---------- 四道门明细 ----------
    lower_fail = []
    if ev["pct3y"] is None or ev["pct3y"] > P["pos_pct3y_max"]:
        lower_fail.append(f"三年分位 {_pct(ev['pct3y'])}（需 ≤{P['pos_pct3y_max']:.0%}）")
    if ev["dd52"] is None or ev["dd52"] > P["pos_dd52_max"]:
        lower_fail.append(f"距52周高 {_pct(ev['dd52'], sign=True)}（需 ≤{P['pos_dd52_max']:.0%}）")

    g1_detail = (f"3年分位 {_pct(ev['pct3y'])}（≤{P['pos_pct3y_max']:.0%}）· "
                 f"距52周高 {_pct(ev['dd52'], sign=True)}（≤{P['pos_dd52_max']:.0%}）")

    g2_fail = []
    if P.get("need_no_newlow", True) and ev["newlow20"]:
        g2_fail.append("仍创20日新低")
    if P.get("need_above_ma20", True) and not (ev["bias20"] is not None and ev["bias20"] > 0):
        g2_fail.append(f"收盘未站上MA20（乖离 {_pct(ev['bias20'], sign=True)}）")
    g2_detail = ("未创20日新低 · 收盘站上MA20（乖离 %s）" % _pct(ev["bias20"], sign=True)
                 if g2 else "；".join(g2_fail))

    if margin_missing or m5 is None:
        g3_status = "missing"
        g3_detail = "两融数据缺失，资金门无法判定（按关闭处理，不给信号）"
    else:
        g3_status = "open" if g3 else "closed"
        if g3:
            g3_detail = f"两融余额5日 {_pct(m5, sign=True)} ≤ −2.0%（去杠杆中）"
        else:
            g3_detail = f"两融余额5日 {_pct(m5, sign=True)}（需 ≤ −2.0% 才开）"

    g4_detail = f"低位已连续 {ev['cand_days']} 个交易日（需 ≥{P['time_days']} 天）"

    gates = {
        "g1": {"label": "位置", "open": g1, "status": "open" if g1 else "closed",
               "detail": g1_detail, "rule": f"3年分位 ≤{P['pos_pct3y_max']:.0%} 且 距52周高 ≤{P['pos_dd52_max']:.0%}"},
        "g2": {"label": "结构", "open": g2, "status": "open" if g2 else "closed",
               "detail": g2_detail, "rule": "不创20日新低 且 收盘站上MA20"},
        "g3": {"label": "资金", "open": g3, "status": g3_status,
               "detail": g3_detail, "rule": "两融余额5日变化 ≤ −2%（T-1 数据）"},
        "g4": {"label": "时间", "open": g4, "status": "open" if g4 else "closed",
               "detail": g4_detail, "rule": f"低位状态连续 ≥{P['time_days']} 个交易日"},
    }

    # ---------- 断言 ----------
    inv_txt = f"失效位 {inval:.2f}" if inval is not None else "暂无失效位"
    if state == "右侧确认":
        tone, headline = "bottom", "底部成立 · 右侧确认"
        short = f"底部成立：四道门全开，{inv_txt}，收盘跌破即作废。"
        body = ("四道门同时打开——位置够低（三年低位区）、跌势止住（不创新低且站上20日线）、"
                "资金在接（两融余额5日内去杠杆 ≥2%）、低位已持续≥5个交易日。这是系统能给出的最强底部断言。")
        action = "信号完整。失效条件只有一条：收盘跌破失效位。"
    elif state == "左侧试探":
        tone, headline = "left", "左侧试探 · 未确认"
        short = f"只是左侧试探，不是确认底；{inv_txt}，跌破作废。"
        body = (f"位置门与资金门已开，但结构门未开（{'；'.join(g2_fail) or '结构未修复'}）。"
                "说明已经够便宜且有资金在接，但跌势还没止住——算左侧下注，不能当确认底。")
        action = "只算试探性证据；等结构门打开才升级为右侧确认。"
    elif state == "观察":
        tone, headline = "watch", "低位但未成底 · 观察"
        if g3_status == "missing":
            short = "位置够低，但两融数据缺失，资金门无法判定 → 只观察，不是信号。"
            body = ("位置门已开（已进入低位区），但拿不到两融明细：资金门无法判定，系统按关闭处理，"
                    "不会给出底部信号。该标的可能不是两融标的，或两融数据停更。")
        elif not g3:
            short = f"位置够了但资金没接（两融5日 {_pct(m5, sign=True)}）→ 只观察，不是底部信号。"
            body = ("位置门已开（够便宜），但资金门未开：融资余额5日变化没有达到 −2% 以下的去杠杆阈值，"
                    "看不到资金承接的迹象。"
                    + ("结构门也未开。" if not g2 else "结构门虽已开，但缺少资金确认。"))
        elif not g4:
            short = f"结构与资金已到，但低位只持续 {ev['cand_days']} 天（需≥5天）→ 继续观察。"
            body = (f"结构门与资金门都已打开，但低位状态仅连续 {ev['cand_days']} 个交易日，未达到 5 天时间门槛。"
                    "再等 1–2 天即可确认是否升级为右侧确认。")
        else:
            short = "位置已到低位，但四道门尚未全开 → 观察。"
            body = "位置门已开，其余条件尚未全部满足，只做观察。"
        action = "不做任何动作，等缺失的门打开。"
    elif state == "非候选":
        tone, headline = "none", "明确不是底部"
        why = "；".join(lower_fail) if lower_fail else "位置门未通过"
        short = f"不是底部：{why}。"
        body = (f"位置门未通过——{why}。不在低位区，后面的结构、资金、时间门都免谈。"
                "这不是“差点到”，而是明确不在候选范围。")
        action = "直接排除，不用再看其他条件。"
    else:  # 数据不足
        tone, headline = "nodata", "无法判定 · 数据不足"
        short = f"数据不足（仅 {len(d)} 根日线），拒绝给结论。"
        body = (f"有效交易数据只有 {len(d)} 根（要求 ≥{MIN_BARS} 根，约一年）。历史太短，"
                "位置分位、均线、量能都会失真，系统不给任何判定。")
        action = "等数据够了再看，不要勉强解读。"

    # ---------- 顶部风险明细 ----------
    t_pos = bool((ev["pct3y"] is not None and ev["pct3y"] >= P["top_pct3y_min"])
                 or (ev["dd52"] is not None and ev["dd52"] >= P["top_near_high"]))
    t_stall = bool((ev["vr"] is not None and ev["vr"] >= P["top_stall_vr"])
                   and (ev["ret1"] is not None and ev["ret1"] < 0.01))
    t_bias = bool(ev["bias20"] is not None and ev["bias20"] >= P["top_bias20"])
    t_mom = bool(ev["r8w"] is not None and ev["r8w"] >= P["top_r8w"])
    top_checks = [
        {"label": "位置极端", "hit": t_pos,
         "detail": f"3年分位 {_pct(ev['pct3y'])}（≥95%）或 距52周高 {_pct(ev['dd52'], sign=True)}（≥−5%）"},
        {"label": "放量滞涨", "hit": t_stall,
         "detail": f"当日量比 {_num(ev['vr'])}（≥1.5）且当日涨跌 {_pct(ev['ret1'], sign=True)}（<+1%）"},
        {"label": "乖离过大", "hit": t_bias,
         "detail": f"距MA20乖离 {_pct(ev['bias20'], sign=True)}（≥+15%）"},
        {"label": "8周动量过热", "hit": t_mom,
         "detail": f"8周涨幅 {_pct(ev['r8w'], sign=True)}（≥+12%）"},
    ]
    if top_state == "高":
        top_text = "顶部风险高：位置极端且出现放量滞涨或乖离过大。仅为风险提示，不是卖出信号。"
    elif top_state == "中":
        top_text = "顶部风险中：位置极端且8周动量过热。风险提示，不是卖出信号。"
    else:
        top_text = "顶部风险无：未到高位极端区。"
    if top_state == "数据不足":
        top_text = "顶部数据不足：历史太短，无法评估。"

    # ---------- 证据表 ----------
    evidence = [
        {"label": "三年价格分位", "text": _pct(ev["pct3y"]), "rule": f"≤ {P['pos_pct3y_max']:.0%}",
         "role": "位置门", "pass": (ev["pct3y"] is not None and ev["pct3y"] <= P["pos_pct3y_max"])},
        {"label": "距52周高点回撤", "text": _pct(ev["dd52"], sign=True),
         "rule": f"≤ {P['pos_dd52_max']:.0%}", "role": "位置门",
         "pass": (ev["dd52"] is not None and ev["dd52"] <= P["pos_dd52_max"])},
        {"label": "20日新低", "text": ("—" if ev["newlow20"] is None else ("创新低" if ev["newlow20"] else "未创新低")),
         "rule": "不得创20日新低", "role": "结构门", "pass": (ev["newlow20"] is False)},
        {"label": "收盘 vs MA20", "text": f"{_pct(ev['bias20'], sign=True)}（MA20 {_num(ev['ma20'])}）",
         "rule": "结构门需 >0；顶部风险门槛 ≥ +15%", "role": "结构门",
         "pass": (ev["bias20"] is not None and ev["bias20"] > 0)},
        {"label": "两融余额5日变化（T-1）", "text": ("缺失" if (margin_missing or ev["m5"] is None)
                                                    else _pct(ev["m5"], sign=True)),
         "rule": "≤ −2.0%（去杠杆）", "role": "资金门",
         "pass": (None if (margin_missing or ev["m5"] is None) else g3)},
        {"label": "低位连续交易日", "text": f"{ev['cand_days']} 天", "rule": f"≥ {P['time_days']} 天",
         "role": "时间门", "pass": g4},
        {"label": "5日/60日量能比", "text": _num(ev["vr5"]), "rule": "仅参考，不参与判定（v2 已剔除）",
         "role": "参考", "pass": None},
        {"label": "当日量比", "text": _num(ev["vr"]), "rule": "仅参考；顶部用 ≥1.5", "role": "参考", "pass": None},
        {"label": "8周动量", "text": _pct(ev["r8w"], sign=True), "rule": "顶部用 ≥ +12%", "role": "顶部",
         "pass": None},
        {"label": "波动率分位（ATR）", "text": _pct(ev["atr_rank"], nd=0), "rule": "仅参考", "role": "参考",
         "pass": None},
    ]

    trail = [{"date": str(r["date"])[:10], "close": round(float(r["close"]) * scale, 2),
              "state": str(r["state"]), "top": str(r["top_state"])}
             for _, r in d.tail(8).iterrows()]

    payload = {
        "code": code,
        "name": names.get(code, ""),
        "asof": k_last,
        "close": close,
        "bars": int(len(d)),
        "kline_last": k_last,
        "margin_last": m_last,
        "margin_stale": stale,
        "margin_missing": margin_missing,
        "state": state,
        "top_state": top_state,
        "verdict": {
            "tone": tone, "headline": headline, "short": short, "body": body,
            "action": action, "invalidation": inval,
        },
        "top": {"state": top_state, "text": top_text, "checks": top_checks},
        "gates": gates,
        "evidence": evidence,
        "trail": trail,
        "raw": {
            "pct3y": ev["pct3y"], "dd52": ev["dd52"], "vr5": ev["vr5"], "vr": ev["vr"],
            "m5": m5, "bias20": ev["bias20"], "r8w": ev["r8w"], "ret1": ev["ret1"],
            "atr_rank": ev["atr_rank"], "newlow20": ev["newlow20"], "ma20": ev["ma20"],
            "cand_days": ev["cand_days"], "g": [bool(g1), bool(g2), bool(g3), bool(g4)],
            "g3_status": g3_status,
        },
        "params": {
            "preset": PRESET,
            "pos_pct3y_max": P["pos_pct3y_max"], "pos_dd52_max": P["pos_dd52_max"],
            "margin_del_max": P["margin_del_max"], "time_days": P["time_days"],
            "min_bars": MIN_BARS,
        },
    }
    if real_px is None:
        with _cache_lock:
            _cache[code] = (time.time(), payload)
    return payload


def market() -> dict:
    """全市场进度与状态汇总（读 out/status.csv，由 status --all 生成）。"""
    allc = datasource.all_codes()
    cached = sum(1 for c in allc if datasource.is_cached(c, START))
    res: dict = {"total": len(allc), "cached": cached, "ready": False}
    p = OUT / "status.csv"
    if p.exists() and p.stat().st_size > 100:
        try:
            df = pd.read_csv(p, dtype={"code": str})
            df["code"] = df["code"].str.zfill(6)
            if len(df) > 100:
                res["ready"] = True
                res["n"] = int(len(df))
                res["updated"] = time.strftime("%Y-%m-%d %H:%M", time.localtime(p.stat().st_mtime))
                order = ["右侧确认", "左侧试探", "观察", "非候选", "数据不足", "错误"]
                vc = df["state"].value_counts()
                res["counts"] = {k: int(vc.get(k, 0)) for k in order}
                sig = df[df["state"].isin(["右侧确认", "左侧试探"])].copy()
                sig["_o"] = sig["state"].map({"右侧确认": 0, "左侧试探": 1})
                sig = sig.sort_values(["_o", "pct3y"]).head(80)
                res["signals"] = [
                    {"code": r["code"], "name": ("" if pd.isna(r.get("name")) else str(r.get("name"))),
                     "date": str(r.get("date")), "close": (None if pd.isna(r.get("close")) else float(r.get("close"))),
                     "state": r["state"], "top": ("" if pd.isna(r.get("top")) else str(r.get("top"))),
                     "pct3y": (None if pd.isna(r.get("pct3y")) else float(r.get("pct3y"))),
                     "dd52": (None if pd.isna(r.get("dd52")) else float(r.get("dd52"))),
                     "m5": (None if pd.isna(r.get("m5")) else float(r.get("m5")))}
                    for _, r in sig.iterrows()
                ]
        except Exception as e:  # noqa: BLE001
            res["error"] = str(e)[:120]
    return res


def _latest_trade_date() -> str | None:
    """取缓存里最新的交易日期（读最近修改的几个日线文件末行）。"""
    best = None
    try:
        fs = sorted(datasource.CACHE.glob("kline_*_qfq.csv"),
                    key=lambda p: p.stat().st_mtime, reverse=True)[:10]
        for f in fs:
            with open(f, "rb") as fh:
                fh.seek(0, 2)
                size = fh.tell()
                fh.seek(max(0, size - 500))
                tail = fh.read().decode("utf-8", "ignore").strip().splitlines()
            if not tail:
                continue
            d = tail[-1].split(",")[0][:10]
            if len(d) == 10 and d[4] == "-" and (best is None or d > best):
                best = d
    except Exception:  # noqa: BLE001
        pass
    return best


def meta() -> dict:
    """方法论与样本外验证数字（读 out/backtest_*.json）。"""
    import json
    out: dict = {"preset": PRESET, "asof": _latest_trade_date(), "params": {
        "pos_pct3y_max": P["pos_pct3y_max"], "pos_dd52_max": P["pos_dd52_max"],
        "margin_del_max": P["margin_del_max"], "time_days": P["time_days"], "min_bars": MIN_BARS}}
    pools = []
    for tag, label in [("v2_oos", "100 只样本外池"), ("v2_mkt150", "150 只全市场随机池")]:
        f = OUT / f"backtest_{tag}.json"
        if not f.exists():
            continue
        try:
            r = json.loads(f.read_text(encoding="utf-8"))
            s = r["signals"]["any"]
            pools.append({
                "label": label, "n_stocks": r["meta"].get("n_stocks"),
                "n_events": s["n_events"], "mean": s["mean"], "excess": s["excess_vs_all"],
                "t": s["t"], "p": s["perm_p"], "hit": s["hit_bottom_zone"],
                "base": s["base_bottom_zone"], "win": s["win"],
                "h60": r["horizons"]["h60"]["excess_vs_all"],
                "h120": r["horizons"]["h120"]["excess_vs_all"],
            })
        except Exception:  # noqa: BLE001
            continue
    out["pools"] = pools
    return out
