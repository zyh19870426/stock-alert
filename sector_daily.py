# -*- coding: utf-8 -*-
"""板块温度·云端日更（GitHub Actions 专用，不依赖本地电脑）。

链路：BaoStock 公开 ETF 前复权日线 → sector_core v06 两因子+横截面校准 → sector-fng-data.json
      → 提交到 zyh19870426/stock-alert → 页面运行时多源取最新。

★ 2026-12-23：v05 影子口径经 8 天并行验证与横截面 IC 检验后扶正为主版本；
  v04 退为同色虚线对照（item["v04"] / meta.legacy），页面列表/排序/主曲线均用主口径。
★ 2026-12-25：v06 扶正（两因子：一年位置 60% + 有方向成交热度 40%；每因子 65% 自身
  历史混合分位 + 35% 当日横截面排名；合成后再做一次自身历史混合分位 + 5日平滑）。
  背景/自证见 sector_core.py v06 注释与 _tests/tmp_sf_v06_validate.py。
★ 算法全在 sector_core.py（calculate_sectors_v06），无未来函数：
  expanding_pct / rolling_pct 只吃截至当天的样本；横截面排名只用当日各板块因子值。
★ 数据异常显式报错（红灯），不静默放行。

用法：
  python sector_daily.py            # 正常跑；失败退出码非 0
  python sector_daily.py --dry      # 只打印，不写文件
"""
import argparse
import datetime
import json
import os
import statistics
import sys
from pathlib import Path

import baostock as bs

import sector_core as core

BASE = Path(__file__).resolve().parent
OUT_FILE = BASE / "sector-fng-data.json"
HS300_CACHE = BASE / "hs300_long.json"

DATA_START = "2018-01-01"     # 取数起点：给 expanding 分位足够历史
PAGE_DAYS = 900               # 页面展示窗口：最长看 2 年，留 2.5 年缓冲
# ★口径版本号：as_of 只表示"数据到哪天"，同一天可能因为改算法出现不同数值。
#   页面取多源时靠 (as_of, model) 双键比较，否则先到的旧算法数据会挡住后到的新算法数据
#   （实测 jsDelivr @main 缓存 12h，新旧口径同日期并存）。改算法必须递增这个号。
MODEL_REV = core.MAIN_MODEL       # v05 主口径（model 递增后页面会覆盖任何 v04 缓存）
LEGACY_MODEL = core.LEGACY_MODEL  # v04 退为对照虚线
# ★2026-12-10：原来固定从 2021-12-09 起（5 年 ≈ 2.9MB），页面周期选项最长只到 2 年，
#   多出来的历史纯属拖慢取数：墙内只能靠镜像（gh-proxy）转发，实测 2.9MB 要 18 秒，
#   窗口收到 2.5 年后约 0.9MB，同一个镜像 5~7 秒就能拿到。
MIN_BARS = 700                # ETF 有效历史下限
MIN_HS_BARS = 2000            # 沪深300 有效历史下限


def bj_now():
    return datetime.datetime.utcnow() + datetime.timedelta(hours=8)


def log(msg):
    print(msg, flush=True)


def login():
    lg = bs.login()
    if lg.error_code != "0":
        raise RuntimeError("BaoStock登录失败：%s" % lg.error_msg)


def fetch_etf(name, code, as_of):
    """BaoStock adjustflag=2 前复权；对齐本地分析版的行格式
    [date, open, volume(股), low, close, amount(元)]。"""
    bs_code = ("sh." if code.startswith("sh") else "sz.") + code[2:]
    rs = bs.query_history_k_data_plus(
        bs_code, "date,open,high,low,close,volume,amount",
        start_date=DATA_START, end_date=as_of,
        frequency="d", adjustflag="2",
    )
    if rs.error_code != "0":
        raise RuntimeError("行情获取失败：%s %s %s" % (name, code, rs.error_msg))
    rows = []
    while rs.next():
        row = rs.get_row_data()
        if len(row) < 7 or not row[4] or float(row[4]) <= 0:
            continue
        rows.append([
            row[0], float(row[1]), float(row[5]), float(row[3]),
            float(row[4]), float(row[6]) / 100.0,
        ])
    if len(rows) < MIN_BARS:
        raise RuntimeError("有效历史不足：%s %s，仅%d条" % (name, code, len(rows)))
    return rows


def fetch_hs300(as_of):
    rs = bs.query_history_k_data_plus(
        "sh.000300", "date,close", start_date=DATA_START, end_date=as_of,
        frequency="d", adjustflag="2",
    )
    if rs.error_code != "0":
        raise RuntimeError("沪深300获取失败：%s" % rs.error_msg)
    rows = []
    while rs.next():
        row = rs.get_row_data()
        if row[1]:
            rows.append({"date": row[0], "close": float(row[1])})
    if len(rows) < MIN_HS_BARS:
        raise RuntimeError("沪深300历史不足：仅%d条" % len(rows))
    return rows


def is_trading_day(day):
    rs = bs.query_trade_dates(start_date=day, end_date=day)
    if rs.error_code != "0":
        raise RuntimeError("交易日历查询失败：%s" % rs.error_msg)
    while rs.next():
        row = rs.get_row_data()
        return row[1] == "1"
    return False


def calc_peak_lead(pairs):
    """按主口径现场统计见顶领先性（无未来函数，仅用已收盘历史）。

    pairs: [(dates, score, close_continuous), ...]
    温度局部见顶(>=75，前后各5日确认)后 60 个交易日内价格最高点的位置。
    """
    leads, gains, by_year = [], [], {}
    for dates, score, close in pairs:
        n = len(score)
        for pi in core.detect_peaks(score):
            best = pi
            for k in range(pi, min(n - 1, pi + 60) + 1):
                if close[k] is not None and close[best] is not None and close[k] > close[best]:
                    best = k
            leads.append(best - pi)
            if close[pi] and close[best]:
                gains.append((close[best] / close[pi] - 1) * 100)
            yr = dates[pi][:4]
            by_year.setdefault(yr, []).append(best - pi)
    if not leads:
        return {"threshold": 75, "n": 0}
    return {
        "threshold": 75,
        "median_days": statistics.median(leads),
        "share_not_yet_peaked": round(sum(1 for x in leads if x > 0) / len(leads), 3),
        "remain_gain_median": round(statistics.median(gains), 1) if gains else 0.0,
        "n": len(leads),
        "by_year_median": {y: statistics.median(v) for y, v in sorted(by_year.items())},
        "note": "按主口径全历史现场统计：温度局部见顶(>=75，前后各5日确认)后60个交易日内价格最高点的位置",
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true", help="只计算不写文件")
    args = ap.parse_args()

    now = bj_now()
    today = now.strftime("%Y-%m-%d")
    log("北京时间 %s（%s）" % (now.strftime("%Y-%m-%d %H:%M:%S"), today))

    login()
    try:
        trading = is_trading_day(today)

        # 数据日：以沪深300最新一根K线为准（比「今天」更可靠，遇停市/延迟不误判）
        hs_rows = fetch_hs300(today)
        as_of = hs_rows[-1]["date"]
        log("交易日=%s  数据日=%s  沪深300 %d 根" % (trading, as_of, len(hs_rows)))

        if trading and as_of != today and now.strftime("%H:%M") >= "15:05":
            raise RuntimeError(
                "数据源未更新：今天是交易日且已收盘，但沪深300最新只有 %s（应为 %s）" % (as_of, today)
            )

        hs_dates = [r["date"] for r in hs_rows]
        hs_map = {r["date"]: r["close"] for r in hs_rows}

        compact = {
            "meta": {
                "as_of": as_of,
                "model": MODEL_REV,
                "built_at": now.strftime("%Y-%m-%d %H:%M:%S"),
                "source": "BaoStock公开ETF及沪深300前复权日线",
                "method": "两因子：一年位置（权重60%）+ 有方向成交热度（权重40%）；每个因子按"
                          "65%自身历史混合分位（50%扩展历史分位+50%滚动250日分位）+ 35%当日横截面排名计分，"
                          "加权合成后同法再做一次自身历史混合分位得到0-100温度；主展示5日平滑；"
                          "每天仅使用当天及以前数据（横截面排名只用当日各板块因子值）",
                "weights": core.V06_WEIGHTS,
                "cross_weight": core.V06_CROSS_WEIGHT,
                "warmup": core.WARMUP,
                "pct_window": core.SHADOW_PCT_WINDOW,
                "pct_mix": "50%扩展历史分位 + 50%滚动250日分位",
                "smooth_window": 5,
                "legacy_method": "v03 五项因子(含波动反向calm)等权直接作温度、无二次分位，分区失真；"
                                 "v04 改四因子+二次分位，但「涨势」与「相对强弱」秩相关 0.973（20日动量占两票）、"
                                 "成交热度不分方向（放量下跌仍算热）；v05 修这两处后于 2026-12-23 扶正；"
                                 "v06（2026-12-25）再去掉同源的20日/60日动量，改为一年位置60%+有方向成交热度40%，"
                                 "并给每个因子加35%当日横截面排名：低位反弹不再被标贪婪、普涨日不再集体贪婪",
                "split_repair": {
                    "threshold": core.SPLIT_THR,
                    "note": "ETF份额折算(1拆N/N合1)在行情里是价格突变、前复权处理不了，"
                            "按单日|收益|>25%识别后做序列连续化；成交热度改用成交额(不受份额变动影响)",
                    "total": 0,
                },
                "factors": [{"key": k, "name": n, "desc": d} for k, n, d in core.V06_FACTOR_META],
                # v04 退为对照虚线（item["v04"]），只作图内对照，不参与列表排序
                "legacy": {
                    "model": LEGACY_MODEL,
                    "name": "v04 旧口径（对照虚线）",
                    "status": "legacy",
                    "method": "四项因子(涨势/相对强弱/一年位置/成交热度)各取扩展历史分位后等权合成，"
                              "合成分再做一次扩展历史分位；与 v05 相比动量重复计数、放量下跌也加热度",
                    "factors": [{"key": k, "name": n, "desc": d} for k, n, d in core.FACTOR_META],
                },
                # 见顶预警的实测依据：按主口径全历史现场统计（不用旧口径硬编码）
                "peak_lead": {},
            },
            "sectors": {},
        }
        total_splits = 0
        peak_pairs = []

        stale = []
        rows_map = {}
        for name, spec in core.SECTORS.items():
            code, category, etf_name, note = spec
            rows = fetch_etf(name, code, as_of)
            last_date = rows[-1][0]
            if last_date != as_of:
                gap = (datetime.date.fromisoformat(as_of) - datetime.date.fromisoformat(last_date)).days
                stale.append((name, code, last_date, gap))
                if gap > 5:
                    raise RuntimeError("行情严重滞后：%s %s 最新 %s，落后 %d 天" % (name, code, last_date, gap))
            rows_map[name] = rows

        # v06 需要当日横截面排名 ⇒ 先取齐 35 个板块的原始日线，再统一批量计算
        main_map = core.calculate_sectors_v06(rows_map, hs_dates, hs_map, repair=True)

        for name, spec in core.SECTORS.items():
            code, category, etf_name, note = spec
            rows = rows_map[name]
            legacy = core.calculate_sector(rows, hs_dates, hs_map)       # v04 对照
            main = main_map[name]                                        # v06 主口径
            page_start = (datetime.date.fromisoformat(as_of)
                          - datetime.timedelta(days=PAGE_DAYS)).isoformat()
            idx = [i for i, d in enumerate(main["dates"]) if d >= page_start and main["score"][i] is not None]
            item = {"code": code, "category": category, "etf_name": etf_name, "note": note}
            item["dates"] = [main["dates"][i] for i in idx]
            # close 用原始收盘价（页面展示真实价格）；温度用剔除折算跳空后的序列计算
            item["close"] = [round(main["close_raw"][i], 3) for i in idx]
            # 页面只显示 1 位小数，按 1 位存（原来存 4 位，纯浪费传输体积）
            for key in ("score", "smooth5"):
                item[key] = [round(main[key][i], 1) for i in idx]
            item["factors"] = {
                k: [round(main["factors"][k][i], 1) for i in idx] for k in main["factors"]
            }
            # v04 退为对照虚线：与顶层同一批日期对齐（预热略晚的前段填 None，页面折线会自动断开）
            item["v04"] = {
                "score": [round(legacy["score"][i], 1) if legacy["score"][i] is not None else None for i in idx],
                "smooth5": [round(legacy["smooth5"][i], 1) if legacy["smooth5"][i] is not None else None for i in idx],
                "factors": {
                    k: [round(legacy["factors"][k][i], 1) if legacy["factors"][k][i] is not None else None for i in idx]
                    for k in legacy["factors"]
                },
            }
            # 波动风险：独立读数，不再进温度（v04 已移除 calm 因子）
            item["vol20"] = [
                round(legacy["realized_vol20"][i], 1) if legacy["realized_vol20"][i] is not None else None
                for i in idx
            ]
            # 见顶标记：全部已确认的温度局部极大（≥75，需前后各 5 日，无未来函数）。
            # 2026-12-11：原来只写 peaks[-1]，导致页面每个板块只显示一个「峰」，
            # 看起来像"几年才见顶一次"；实际窗口内每板块有 5~34 个。改为全量写入。
            peaks = core.detect_peaks(main["score"])
            if peaks:
                item["peaks"] = [
                    {"date": main["dates"][pi], "temp": round(main["score"][pi], 1),
                     "daysAgo": len(main["dates"]) - 1 - pi}
                    for pi in peaks if main["dates"][pi] >= page_start
                ]
                pi = peaks[-1]   # peak 保留兼容：旧版页面只读这一个
                if main["dates"][pi] >= page_start:
                    item["peak"] = {
                        "date": main["dates"][pi],
                        "temp": round(main["score"][pi], 1),
                        "daysAgo": len(main["dates"]) - 1 - pi,
                    }
            if main["splits"]:
                item["splits"] = main["splits"]
                total_splits += len(main["splits"])
            compact["sectors"][name] = item
            peak_pairs.append((main["dates"], main["score"], main["close"]))
            if main["splits"]:
                log("%-6s 份额折算修补 %d 处：%s" % (
                    name, len(main["splits"]),
                    " ".join("%s(%.3f)" % (s["date"], s["ratio"]) for s in main["splits"])))
            log("%-6s %-8s v06平滑%5.1f 原始%5.1f %s  点%d  v04对照平滑%5s 原始%5s" % (
                name, code, main["smooth5"][-1], main["score"][-1],
                core.zone(main["smooth5"][-1]), len(idx),
                ("%.1f" % legacy["smooth5"][-1]) if legacy["smooth5"][-1] is not None else "预热",
                ("%.1f" % legacy["score"][-1]) if legacy["score"][-1] is not None else "预热"))
    finally:
        bs.logout()

    compact["meta"]["split_repair"]["total"] = total_splits
    compact["meta"]["peak_lead"] = calc_peak_lead(peak_pairs)
    log("见顶领先性（v06 全历史现场统计）：n=%d 中位领先=%s 日 未见顶占比=%.1f%% 剩余涨幅中位=%.1f%%" % (
        compact["meta"]["peak_lead"]["n"], compact["meta"]["peak_lead"].get("median_days"),
        compact["meta"]["peak_lead"].get("share_not_yet_peaked", 0) * 100,
        compact["meta"]["peak_lead"].get("remain_gain_median", 0)))
    if total_splits:
        log("份额折算修补合计 %d 处（涉及 %d 个板块）" % (
            total_splits, sum(1 for v in compact["sectors"].values() if v.get("splits"))))

    if stale:
        for name, code, last_date, gap in stale:
            log("::warning::%s %s 最新行情 %s 落后数据日 %d 天（可能停牌）" % (name, code, last_date, gap))

    # 新鲜度：不允许倒退，不允许比上一次存档更旧
    if OUT_FILE.exists():
        try:
            old = json.loads(OUT_FILE.read_text(encoding="utf-8"))
            old_as_of = (old.get("meta") or {}).get("as_of")
            if old_as_of and as_of < old_as_of:
                raise RuntimeError("数据倒退：本次 %s 早于已有存档 %s" % (as_of, old_as_of))
            if old_as_of == as_of and (old.get("meta") or {}).get("model") == MODEL_REV:
                old_body = json.dumps(old.get("sectors") or {}, sort_keys=True)
                new_body = json.dumps(compact["sectors"], sort_keys=True)
                if old_body == new_body:
                    log("数据日 %s 内容无变化 → 不重写文件（幂等）" % as_of)
                    return
        except RuntimeError:
            raise
        except Exception as exc:
            log("旧存档读取失败（忽略）：%s" % exc)

    text = json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
    if args.dry:
        log("DRY：%d 字节，%d 板块" % (len(text.encode("utf-8")), len(compact["sectors"])))
        return

    tmp = OUT_FILE.with_suffix(".json.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(str(tmp), str(OUT_FILE))
    log("已写入 %s（%d 字节，数据日 %s）" % (OUT_FILE.name, OUT_FILE.stat().st_size, as_of))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("::error::板块温度构建失败：%s" % exc, flush=True)
        sys.exit(1)
