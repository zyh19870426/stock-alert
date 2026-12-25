# -*- coding: utf-8 -*-
"""板块温度算法核心（云端唯一真源）。

口径版本（MAIN_MODEL 当前 = v06-position-flow-mixed，2026-12-25 起）：
  v06（主）：一年位置 60% + 有方向成交热度 40%；每因子 65% 自身历史混合分位
             + 35% 当日横截面排名；合成后再做一次自身历史混合分位；5日平滑。
  v05（保留对拍）：四因子（20日风险调整动量/60日残差动量/一年位置/有方向成交热度）
             等权，各因子取其混合分位。
  v04（页面灰虚线对照）：四项扩展历史分位等权合成 + 合成二次扩展分位。
详见下方 v06 / v05 / v04 注释块。

★ 无未来函数：expanding_pct 每天只看截至当天的样本；position 只看 250 日窗口；
  v06 横截面排名只用当日各板块的因子值。
★ 不补造历史：warmup=250，预热不足一律 None。

★ 2026-12-10 修正两处已知污染（实测数据见 _tests/tmp_sector_fixcmp.py）：
  1) ETF 份额折算假跳空：1拆N / N合1 在交易所行情里就是价格突变，BaoStock 的
     adjustflag=2 只处理分红送配、不处理份额变动。实测 7 年里 8 个板块 13 个折算点
     （半导体 2021-03-29 / 2026-07-03、通信 2026-02-03 / 2026-07-06、银行 2025-07-07、
     煤炭 2021-12-27 / 2024-04-12 / 2024-12-24、地产 2024-08-12、白酒 2021-05-17 / 2021-12-31、
     消费 2021-06-25、医药 2021-06-28）。不修补则 position/momentum/波动率被一个
     -49%~-74% 或 +170% 的假跳空污染 20~250 个交易日，历史温度最大错 63 分
     （银行 2025-07-11），当期最大错 4.14 分（煤炭）。修法：单日 |收益|>25%
     （A股ETF单日涨跌幅上限 20%，不可能更大）判定为份额折算，把该点之前的价格与
     成交量按累积比例缩放，使序列连续。**只改序列连续性，不改任何阈值/权重。**
  2) 成交热度改用成交额（amount）而非成交量（volume）：份额拆分后"份数"口径变了，
     成交量名义翻倍，会让热度虚高 20 个交易日；成交额不受份额变动影响，且更贴近
     "资金关注度"。实测当期温度影响 ≤1.5 分。

取数在 sector_daily.py，本文件只做纯计算，便于对拍。
"""
import bisect
import math

WARMUP = 250
SPLIT_THR = 0.25   # 单日 |收益| 超过此值判定为份额折算（ETF 单日最大 20%）


# name: (code, category, ETF display name, scope note)
SECTORS = {
    "半导体": ("sh512480", "科技", "半导体ETF国联安", "中证全指半导体产品与设备，覆盖设计、制造、设备等。"),
    "人工智能": ("sz159819", "科技", "人工智能ETF易方达", "中证人工智能主题，不等于全部科技行业。"),
    "消费电子": ("sz159732", "科技", "消费电子ETF华夏", "国证消费电子主题，覆盖手机、PC等产业链。"),
    "计算机": ("sh512720", "科技", "计算机ETF国泰", "中证计算机主题，规模较小，价格信号可能有噪音。"),
    "软件": ("sh515230", "科技", "软件ETF国泰", "中证软件服务指数，与计算机板块有部分重叠。"),
    "通信": ("sh515880", "科技", "通信ETF国泰", "中证全指通信设备，不等于所有通信类公司。"),
    "机器人": ("sh562500", "科技", "机器人ETF华夏", "中证机器人主题，覆盖机器人产业链。"),
    "科创": ("sh588000", "科技", "科创50ETF华夏", "以科创50代表科创板整体，不是科创芯片单一行情。"),
    "锂电池": ("sz159755", "科技", "电池ETF广发", "没有完全对应的锂电池ETF，用电池主题代理，范围略宽。"),
    "光伏": ("sh515790", "科技", "光伏ETF华泰柏瑞", "中证光伏产业，覆盖硅料、硅片、电池、组件等。"),
    "新能源车": ("sh515030", "科技", "新能源车ETF华夏", "中证新能源汽车产业链，与汽车板块有重叠。"),
    "医药": ("sh512010", "医药", "医药ETF易方达", "沪深300医药卫生，不代表创新药或医疗器械单一线。"),
    "创新药": ("sz159992", "医药", "创新药ETF银华", "中证创新药产业主题，不等同于全部医药。"),
    "白酒": ("sh512690", "消费", "酒ETF鹏华", "以白酒为主，但包含少量其他酒类。"),
    "食品饮料": ("sh515170", "消费", "食品饮料ETF华夏", "中证细分食品饮料，与白酒有较高重叠。"),
    "消费": ("sz159928", "消费", "消费ETF汇添富", "中证主要消费，偏食品饮料、养殖等，不含全部可选消费。"),
    "汽车": ("sh516110", "消费", "汽车ETF国泰", "中证汽车主题，覆盖整车与零部件。"),
    "家电": ("sz159996", "消费", "家电ETF国泰", "中证全指家用电器，覆盖白色家电与部分小家电。"),
    "游戏传媒": ("sz159869", "消费", "游戏ETF华夏", "中证动漫游戏主题，偏游戏，不完全覆盖传媒全行业。"),
    "农业": ("sz159825", "消费", "农业ETF富国", "中证农业主题，覆盖种植、养殖、饲料等。"),
    "旅游": ("sz159766", "消费", "旅游ETF富国", "中证旅游主题，覆盖景区、酒店、免税等。"),
    "银行": ("sh512800", "金融地产", "银行ETF华宝", "中证银行指数。"),
    "券商": ("sh512880", "金融地产", "证券ETF国泰", "中证全指证券公司。"),
    "地产": ("sh512200", "金融地产", "房地产ETF南方", "中证800地产，覆盖房地产开发与相关服务。"),
    "有色": ("sh512400", "周期", "有色金属ETF南方", "包含铜、铝、黄金等，不只是黄金。"),
    "稀土": ("sh516150", "周期", "稀土ETF嘉实", "中证稀土产业，是有色金属中的细分主题。"),
    "煤炭": ("sh515220", "周期", "煤炭ETF国泰", "中证煤炭指数。"),
    "钢铁": ("sh515210", "周期", "钢铁ETF国泰", "中证钢铁指数。"),
    "化工": ("sh516020", "周期", "化工ETF华宝", "中证细分化工产业主题。"),
    "机械": ("sz159886", "周期", "机械ETF富国", "中证机械设备指数，覆盖通用及专用设备。"),
    "黄金股": ("sh517520", "周期", "黄金股ETF永赢", "黄金产业股票指数，是股票板块，不是实物黄金价格。"),
    "电力": ("sz159611", "基建公用", "电力ETF广发", "中证全指电力公用事业，偏发电与公用事业。"),
    "基建": ("sh516950", "基建公用", "基建ETF银华", "中证基建指数，覆盖建筑、工程机械等。"),
    "环保": ("sh512580", "基建公用", "环保ETF广发", "中证环保产业指数。"),
    "军工": ("sh512660", "基建公用", "军工ETF国泰", "中证军工指数。"),
}

FACTOR_META = [
    ("momentum", "涨势", "最近20天涨得多不多"),
    ("relative", "相对强弱", "比沪深300强还是弱"),
    ("position", "一年位置", "处在近一年高位还是低位"),
    ("volume", "成交热度", "成交额比平时活跃还是冷清"),
]
# 2026-12-10 v04：移除 calm（波动反向）因子。理由（自跑数据见 _tests/tmp_v04_v05.py）：
#   ①它与合成分相关仅 0.187，几乎不贡献信息；
#   ②方向会主动抹掉顶部信号——顶部恰恰是波动放大，而"波动小=高分"让板块在最该报警时减分；
#   ③移除后见顶识别准确度反而提升：见顶后剩余涨幅中位 8.2%→6.3%，领先天数 26→22 日。
# 波动率 realized_vol20 仍在返回结果中，供页面作为独立「波动风险」读数展示，不再进温度。

# ---------------------------------------------------------------------------
# v05 主口径（2026-12-15 影子验证通过，2026-12-23 扶正）：
# 修正两处问题（全历史 35 板块横截面 IC 实测，见 _tests/tmp_sf_v05_study4.py）：
#   1) 因子重复：v04 的「涨势」与「相对强弱」横截面秩相关 0.949（同窗口减去常数项），
#      等于 20 日动量占两票。v05 改为：
#        momentum = 20日收益 / 年化波动20        （风险调整动量）
#        relative = 60日收益 - beta60*沪深300_60日 （残差动量，主吃相对信息，相关降到 0.49）
#   2) 成交热度不看方向：旧 volume=成交额/20日均额-1 会把放量下跌也算成"贪婪"。
#      v05 改为有方向的放量占比：20日窗口内，仅统计「成交额高于其20日均额」的放量日，
#      按当日涨跌符号分别累计放量幅度，volume = (放量上涨幅度 - 放量下跌幅度) / 总放量幅度。
#      放量上涨→接近 +1（热），放量下跌→接近 -1（恐慌，不是贪婪），缩量日不参与。
#   3) 分位窗口：因子分位与合成分位均改为 50% 扩展历史分位 + 50% 滚动 250 日分位。
# 全历史 20日横截面 IC：v04 +0.016 → v05 +0.047；60日 +0.011 → +0.054（无未来函数）。
# ---------------------------------------------------------------------------
# v06 定稿（2026-12-25）：两因子（一年位置 60% + 有方向成交热度 40%）+ 横截面校准
# 背景（2026-12-25 用户反馈"一大堆贪婪中性、没有区分度"）：
#   v05 在 12-23 / 12-24 各有 15/35 个板块 smooth5>=70（含 3~4 个 >=90），但全历史
#   分区占比 8.9/20.9/40.7/20.4/9.1 与设计一致 ⇒ 不是算错，是设计问题：
#   ① 三因子同源：v05 的 20日风险调整动量 / 60日残差动量 / 一年位置 横截面秩相关
#      全历史均值 0.48~0.59、12-24 当天 0.68~0.72，20日反弹被算了三票；
#   ② 纯纵向（只跟自己历史比）：普涨两周几乎所有板块的短周期因子同时处于自身历史
#      高位 ⇒ 集体标"贪婪"；12-24 全市场 32/35 近20日上涨，但 60日中位 -13.6%、
#      一年位置中位 18.6%，是低位反弹不是过热。
# v06 改法（只做减法和校准，不引入预测性拟合）：
#   1) 去掉 20日快动量与 60日残差动量，只留两个低相关因子：
#      一年位置（区间高位=贵，权重 60%）+ 有方向成交热度（放量上涨正/放量下跌负，
#      权重 40%）；二者全历史横截面日度秩相关仅 ~0.1（实测 0.07~0.12）。
#   2) 每个因子得分 = 65% 自身历史混合分位（50%扩展+50%滚动250）
#      + 35% 当日横截面排名（当日全部有效板块的 0~100 分位，不足20个不排名）。
#      横截面分量只回答"今天在同批板块里偏热还是偏冷"，解决普涨日集体贪婪。
#   3) 合成分再做一次自身历史混合分位 → 0~100 温度；5日平滑。分区语义不变。
#   4) 位置 60% 权重 ⇒ 低位板块很难被抬到贪婪（全历史贪婪样本中位置因子<30 的占比
#      8.0%→2.3%）；12-24 低位(原始位置<30%)却标贪婪的板块 8 个→2 个。
# 参数邻域稳健性（_tests/tmp_sf_v06_grid.py：pos 50%~70% × 横截面 0~50% 共 24 组）：
#   12-24 smooth5>=70 均 4~9 个（v05 为 15 个）；IC20 +0.053~+0.065、
#   IC60 +0.059~+0.074，全部不低于 v05（+0.045 / +0.059）；
#   全历史分区始终 ~[9~10, 20~21, 38~42, 20~21, 8.5~10]。
# 定稿参数（60/40 × 横35）实测（_tests/tmp_sf_v06_validate.py，raw 到 2026-12-24）：
#   12-24 >=70 15→7 个、均值 64.8→45.2；12-23 15→7 个、均值 64.4→46.0；
#   全历史分区 9.5/20.0/41.1/20.3/9.1；日均>=70 9.6；
#   普涨日(沪深300 20日>2%) >=70 均值 15.1→13.9；横截面 std 24.0→25.8；
#   横截面 IC20 +0.0452→+0.0608、IC60 +0.0594→+0.0678（重叠样本 t 值仅作参考）。
# ---------------------------------------------------------------------------
MAIN_MODEL = "v06-position-flow-mixed"      # 2026-12-25 起为主展示/排序口径
LEGACY_MODEL = "v04-four-factor-refix"      # 对照虚线（v04）
V05_MODEL = "v05-mixed-directional"         # 2026-12-23~12-24 上一版口径（保留函数供对拍）
SHADOW_MODEL = "v05-shadow-mixed-directional"  # 兼容旧引用
V06_FACTOR_META = [
    ("position", "一年位置", "处在近一年区间的高位还是低位（权重 60%；65% 自身历史分位 + 35% 当日板块排名）"),
    ("volume", "成交热度", "20日放量上涨计正、放量下跌计负，缩量不计（权重 40%；65% 自身历史分位 + 35% 当日板块排名）"),
]
V06_WEIGHTS = {"position": 0.60, "volume": 0.40}
V06_CROSS_WEIGHT = 0.35   # 每因子得分里"当日横截面排名"的权重（其余为自身历史混合分位）
V06_CROSS_MIN = 20        # 当日有效板块不足此数时不做横截面排名（只用自身历史分位）
SHADOW_FACTOR_META = [
    ("momentum", "涨势", "最近20日涨幅 ÷ 同期年化波动率（风险调整）"),
    ("relative", "相对强弱", "近60日相对沪深300的残差动量（扣除大盘β）"),
    ("position", "一年位置", "处在近一年高位还是低位"),
    ("volume", "成交热度", "20日放量上涨计正、放量下跌计负，缩量不计（有方向）"),
]
SHADOW_PCT_WINDOW = 250      # 滚动分位窗口（交易日）


def repair_splits(rows, thr=SPLIT_THR):
    """剔除 ETF 份额折算造成的假跳空。

    折算日（1拆N / N合1）交易所给的就是突变价格，前复权处理不了。
    做法：检测 |c_i/c_{i-1}-1| > thr，把 i 之前的所有价格除以累积比例、成交量乘以
    累积比例的倒数，使 i 处相邻收益≈0（误差=折算日真实涨跌，通常±2%）。
    成交额 amount 不动（不受份额变动影响）。
    返回 (修补后行列表, 折算点清单)。无折算时原样返回，逐位不变。
    """
    n = len(rows)
    factor, adj, splits = 1.0, [1.0] * n, []
    for i in range(1, n):
        c0, c1 = rows[i - 1][4], rows[i][4]
        if c0 and c1 and abs(c1 / c0 - 1) > thr:
            factor *= c1 / c0
            splits.append({"date": rows[i][0], "ratio": round(c1 / c0, 4)})
        adj[i] = factor
    if not splits:
        return rows, splits
    out = []
    for i, r in enumerate(rows):
        f = adj[i] or 1.0
        out.append([r[0], r[1] / f, r[2] / f if r[2] else r[2], r[3] / f, r[4] / f, r[5]])
    return out, splits


def mean(values):
    return sum(values) / len(values) if values else 0.0


def stdev(values):
    if len(values) < 2:
        return 0.0
    m = mean(values)
    return math.sqrt(sum((x - m) ** 2 for x in values) / (len(values) - 1))


def expanding_pct(values, warmup=WARMUP):
    """每天仅用截至当天的样本计算经验分位；前warmup天返回None。"""
    seen = []
    result = []
    for value in values:
        if value is None:
            result.append(None)
            continue
        bisect.insort(seen, value)
        if len(seen) < warmup:
            result.append(None)
        else:
            result.append(100.0 * (bisect.bisect_right(seen, value) / len(seen)))
    return result


def rolling_pct(values, window=SHADOW_PCT_WINDOW, warmup=WARMUP):
    """滚动窗口经验分位：只看截至当天的最近 window 个有效值（含当天），不补造历史。

    与 expanding_pct 的区别：扩展分位永远把上市以来所有样本等权，早期高波动年份会长期
    压着最新读数；滚动窗口更贴近"相对最近一年"的位置。用有序表维护窗口，O(n log w)。
    """
    seen = []
    out = []
    for i, v in enumerate(values):
        if v is not None:
            bisect.insort(seen, v)
        if i - window >= 0:
            old = values[i - window]
            if old is not None:
                k = bisect.bisect_left(seen, old)
                if k < len(seen):
                    seen.pop(k)
        if v is None or len(seen) < warmup:
            out.append(None)
        else:
            out.append(100.0 * bisect.bisect_right(seen, v) / len(seen))
    return out


def mixed_pct(values, warmup=WARMUP, window=SHADOW_PCT_WINDOW):
    """混合分位 = 50% 扩展历史分位 + 50% 滚动 window 日分位（两层都只用过去数据）。"""
    e = expanding_pct(values, warmup)
    r = rolling_pct(values, window, warmup)
    return [None if x is None or y is None else 0.5 * x + 0.5 * y for x, y in zip(e, r)]


def rolling_mean(values, window):
    result = []
    running = 0.0
    for i, value in enumerate(values):
        running += value
        if i >= window:
            running -= values[i - window]
        result.append(running / min(i + 1, window))
    return result


def rolling_mean_valid(values, window):
    """仅对有效值做滚动均值；前 warmup 个 None 不参与，也不向前填充。"""
    result = []
    for i, value in enumerate(values):
        sample = [x for x in values[max(0, i - window + 1):i + 1] if x is not None]
        result.append(mean(sample) if sample else None)
    return result


def realized_vol(closes, window=20):
    returns = [None]
    for i in range(1, len(closes)):
        returns.append(closes[i] / closes[i - 1] - 1)
    result = [None] * len(closes)
    for i in range(window, len(closes)):
        sample = returns[i - window + 1:i + 1]
        result[i] = stdev(sample) * math.sqrt(250) * 100
    return result


def calculate_sector(rows, hs_dates, hs_map, repair=True):
    """rows: [[date, open, volume, low, close, amount], ...] 升序（BaoStock 整理格式）。

    repair=True 时先剔除份额折算假跳空（见 repair_splits），再用调整后的价格序列
    计算；返回的 close_raw 始终是数据源原始收盘价，供页面展示真实价格。
    """
    raw_close = [r[4] for r in rows]
    splits = []
    if repair:
        rows, splits = repair_splits(rows)
    dates = [r[0] for r in rows]
    closes = [r[4] for r in rows]
    amounts = [r[5] for r in rows]   # 成交额：不受份额拆分影响
    n = len(rows)
    hs_ret20 = {
        d: hs_map[d] / hs_map[hs_dates[i - 20]] - 1
        for i, d in enumerate(hs_dates)
        if i >= 20 and d in hs_map and hs_dates[i - 20] in hs_map
    }
    momentum = [None] * n
    relative = [None] * n
    position = [None] * n
    volume_heat = [None] * n
    returns = [None] * n
    for i in range(1, n):
        returns[i] = closes[i] / closes[i - 1] - 1
    vol_ma20 = rolling_mean(amounts, 20)
    for i in range(20, n):
        momentum[i] = closes[i] / closes[i - 20] - 1
        if dates[i] in hs_ret20:
            relative[i] = momentum[i] - hs_ret20[dates[i]]
        window = closes[max(0, i - 249):i + 1]
        low, high = min(window), max(window)
        position[i] = (closes[i] - low) / (high - low) if high > low else 0.5
        volume_heat[i] = amounts[i] / vol_ma20[i] - 1 if vol_ma20[i] else 0.0
    rv = realized_vol(closes, 20)
    raw = {
        "momentum": momentum,
        "relative": relative,
        "position": position,
        "volume": volume_heat,
    }
    pct = {key: expanding_pct(values) for key, values in raw.items()}
    composite = [None] * n
    for i in range(n):
        vals = [pct[key][i] for key, _, _ in FACTOR_META]
        if all(v is not None for v in vals):
            composite[i] = mean(vals)
    # v04：合成分再做一次扩展历史分位（对齐恐贪指数 fng-core 的 FINAL_WIN 第二步）。
    # 依据：多个分位取平均后不服从均匀分布，实测 P5~P95 只到 21.7~78.1，中性区占 76.7%，
    # ≥90 历史出现率 0.0% ⇒ 页面上的 10/30/70/90 分区形同虚设。二次分位后
    # 实测分区占比 7.3/21.3/41.2/21.1/9.0%，才让"80 分"真正等于"历史 80% 分位"。
    score = expanding_pct(composite)
    smooth5 = rolling_mean_valid(score, 5)
    return {
        "dates": dates, "score": score, "smooth5": smooth5,
        "comp_raw": composite, "close": closes, "close_raw": raw_close,
        "splits": splits,
        "return20": momentum, "relative20": relative,
        "position250": position, "volume_ratio": volume_heat,
        "realized_vol20": rv,
        "factors": {key: pct[key] for key, _, _ in FACTOR_META},
    }


def calculate_sector_v05(rows, hs_dates, hs_map, repair=True):
    """v05 影子口径：因子去重 + 有方向成交热度 + 混合分位（与 v04 并行，不改 v04）。

    输入输出行序与 calculate_sector 完全一致；无未来函数：
      - 每个因子只用截至当天的价格/成交额/沪深300数据；
      - 分位只用当天及以前的样本（扩展全历史 + 滚动 250 日各半）。
    返回的 factors 是四个因子各自的 0~100 分位；score 是合成分再作混合分位的原始温度。
    """
    raw_close = [r[4] for r in rows]
    splits = []
    if repair:
        rows, splits = repair_splits(rows)
    dates = [r[0] for r in rows]
    closes = [r[4] for r in rows]
    amounts = [r[5] for r in rows]
    n = len(rows)

    hs_ret1 = {}
    hs_ret20 = {}
    hs_ret60 = {}
    for i, d in enumerate(hs_dates):
        if d not in hs_map:
            continue
        if i >= 1 and hs_dates[i - 1] in hs_map and hs_map[hs_dates[i - 1]]:
            hs_ret1[d] = hs_map[d] / hs_map[hs_dates[i - 1]] - 1
        if i >= 20 and hs_dates[i - 20] in hs_map and hs_map[hs_dates[i - 20]]:
            hs_ret20[d] = hs_map[d] / hs_map[hs_dates[i - 20]] - 1
        if i >= 60 and hs_dates[i - 60] in hs_map and hs_map[hs_dates[i - 60]]:
            hs_ret60[d] = hs_map[d] / hs_map[hs_dates[i - 60]] - 1

    returns = [None] * n
    for i in range(1, n):
        if closes[i - 1]:
            returns[i] = closes[i] / closes[i - 1] - 1
    vol20 = realized_vol(closes, 20)      # 年化波动率（百分数）
    amt_ma20 = rolling_mean(amounts, 20)  # 成交额 20 日均（成交额不受份额折算影响）

    momentum = [None] * n   # 20日风险调整动量
    relative = [None] * n   # 60日残差动量（对沪深300）
    position = [None] * n   # 一年区间位置
    volume_heat = [None] * n  # 有方向成交热度（放量上涨 - 放量下跌）
    for i in range(20, n):
        r20 = closes[i] / closes[i - 20] - 1 if closes[i - 20] else None
        if r20 is not None and vol20[i]:
            momentum[i] = r20 / (vol20[i] / 100.0)
        window = closes[max(0, i - 249):i + 1]
        low, high = min(window), max(window)
        position[i] = (closes[i] - low) / (high - low) if high > low else 0.5

        # 有方向成交热度：只看放量日（成交额 > 自身20日均额），按涨跌符号累计放量幅度
        up_surge = 0.0
        dn_surge = 0.0
        for k in range(i - 19, i + 1):
            base = amt_ma20[k]
            rk = returns[k]
            if not base or rk is None:
                continue
            ex = amounts[k] / base - 1
            if ex > 0:
                if rk > 0:
                    up_surge += ex
                elif rk < 0:
                    dn_surge += ex
        total_surge = up_surge + dn_surge
        volume_heat[i] = (up_surge - dn_surge) / total_surge if total_surge > 0 else 0.0

        # 60日相对沪深300残差动量：r60 - beta60 * hs_r60（beta 用近60日双方日收益回归）
        d = dates[i]
        if i >= 60 and d in hs_ret60 and closes[i - 60]:
            xs = []
            ys = []
            for k in range(i - 59, i + 1):
                rk = returns[k]
                hk = hs_ret1.get(dates[k])
                if rk is not None and hk is not None:
                    xs.append(hk)
                    ys.append(rk)
            if len(xs) >= 30:
                mx = sum(xs) / len(xs)
                my = sum(ys) / len(ys)
                vx = sum((x - mx) ** 2 for x in xs)
                if vx > 0:
                    beta = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / vx
                    relative[i] = (closes[i] / closes[i - 60] - 1) - beta * hs_ret60[d]

    raw = {
        "momentum": momentum,
        "relative": relative,
        "position": position,
        "volume": volume_heat,
    }
    pct = {key: mixed_pct(values) for key, values in raw.items()}
    composite = [None] * n
    for i in range(n):
        vals = [pct[key][i] for key, _, _ in SHADOW_FACTOR_META]
        if all(v is not None for v in vals):
            composite[i] = mean(vals)
    score = mixed_pct(composite)
    smooth5 = rolling_mean_valid(score, 5)
    return {
        "model": SHADOW_MODEL,
        "dates": dates,
        "score": score,
        "smooth5": smooth5,
        "comp_raw": composite,
        "close": closes,
        "close_raw": raw_close,
        "splits": splits,
        "factors": pct,
    }


def _v06_prepare(rows, repair=True):
    """v06 单板块预处理：返回日期/收盘/折算修补清单 与 两个因子的原始值序列。

    position   = (收盘 - 近250日最低) / (近250日最高 - 近250日最低)，0~1；
    volume     = 近20日"放量上涨幅度 - 放量下跌幅度" / 总放量幅度，-1~+1
                 （仅统计成交额高于自身20日均额的放量日；缩量日不参与）。
    """
    raw_close = [r[4] for r in rows]
    splits = []
    if repair:
        rows, splits = repair_splits(rows)
    dates = [r[0] for r in rows]
    closes = [r[4] for r in rows]
    amounts = [r[5] for r in rows]
    n = len(rows)

    returns = [None] * n
    for i in range(1, n):
        if closes[i - 1]:
            returns[i] = closes[i] / closes[i - 1] - 1
    amt_ma20 = rolling_mean(amounts, 20)   # 成交额 20 日均（成交额不受份额折算影响）

    position = [None] * n
    volume_heat = [None] * n
    for i in range(20, n):
        window = closes[max(0, i - 249):i + 1]
        low, high = min(window), max(window)
        position[i] = (closes[i] - low) / (high - low) if high > low else 0.5

        up_surge = 0.0
        dn_surge = 0.0
        for k in range(i - 19, i + 1):
            base = amt_ma20[k]
            rk = returns[k]
            if not base or rk is None:
                continue
            ex = amounts[k] / base - 1
            if ex > 0:
                if rk > 0:
                    up_surge += ex
                elif rk < 0:
                    dn_surge += ex
        total_surge = up_surge + dn_surge
        volume_heat[i] = (up_surge - dn_surge) / total_surge if total_surge > 0 else 0.0

    return {
        "dates": dates, "close": closes, "close_raw": raw_close, "splits": splits,
        "position": position, "volume": volume_heat,
    }


def _cross_percentile(values_by_name, min_n=V06_CROSS_MIN):
    """当日横截面百分位（0~100，同值取中位秩）；有效板块不足 min_n 个返回 {}。"""
    items = sorted((v, n) for n, v in values_by_name.items() if v is not None)
    k = len(items)
    if k < min_n:
        return {}
    out = {}
    i = 0
    while i < k:
        j = i
        while j + 1 < k and items[j + 1][0] == items[i][0]:
            j += 1
        pct = 100.0 * (i + j) / 2.0 / (k - 1)
        for q in range(i, j + 1):
            out[items[q][1]] = pct
        i = j + 1
    return out


def calculate_sectors_v06(rows_map, hs_dates=None, hs_map=None, repair=True):
    """v06 主口径（2026-12-25）：两因子 + 横截面校准，批量计算全部板块。

    rows_map: {板块名: rows}，rows 为升序 [date, open, volume, low, close, amount]。
    hs_dates / hs_map 仅为与 v05 调用签名对齐，v06 不使用沪深300（不扣β）。
    返回 {板块名: {... 与 calculate_sector_v05 相同结构的键 ...}}，model=MAIN_MODEL。

    计分链路（每个板块）：
      ① 两因子原始值 → 各自 mixed_pct（50%扩展历史分位 + 50%滚动250日分位）
      ② 因子得分 = (1-35%)×① + 35%×当日横截面百分位（只用当天已收盘的各板块因子值）
      ③ 合成 = 0.60×位置得分 + 0.40×成交热度得分
      ④ 温度 = mixed_pct(合成)；主展示 smooth5 = 温度 5 日均值
    无未来函数：因子只用截至当天的价格/成交额；自身历史分位只用当天及以前的样本；
    横截面排名只用当天各板块的因子值；warmup=250（不足为 None，不补造历史）。
    """
    keys = [k for k, _, _ in V06_FACTOR_META]
    pre = {name: _v06_prepare(rows, repair) for name, rows in rows_map.items()}
    ix = {name: {d: i for i, d in enumerate(p["dates"])} for name, p in pre.items()}

    # 当日横截面表：factor -> date -> {name: 0~100}
    cross = {k: {} for k in keys}
    all_dates = sorted(set(d for p in pre.values() for d in p["dates"]))
    for d in all_dates:
        for k in keys:
            vals = {}
            for name, p in pre.items():
                i = ix[name].get(d)
                if i is not None and p[k][i] is not None:
                    vals[name] = p[k][i]
            cp = _cross_percentile(vals)
            if cp:
                cross[k][d] = cp

    results = {}
    for name, p in pre.items():
        n = len(p["dates"])
        fac = {}
        for k in keys:
            lon = mixed_pct(p[k])
            table = cross[k]
            arr = [None] * n
            for i, d in enumerate(p["dates"]):
                v = lon[i]
                if v is None:
                    continue
                x = table.get(d, {}).get(name)
                arr[i] = (1.0 - V06_CROSS_WEIGHT) * v + V06_CROSS_WEIGHT * x if x is not None else v
            fac[k] = arr

        composite = [None] * n
        for i in range(n):
            vals = [fac[k][i] for k in keys]
            if all(v is not None for v in vals):
                composite[i] = sum(V06_WEIGHTS[k] * fac[k][i] for k in keys)
        score = mixed_pct(composite)
        smooth5 = rolling_mean_valid(score, 5)
        results[name] = {
            "model": MAIN_MODEL,
            "dates": p["dates"],
            "score": score,
            "smooth5": smooth5,
            "comp_raw": composite,
            "close": p["close"],
            "close_raw": p["close_raw"],
            "splits": p["splits"],
            "factors": fac,
        }
    return results


def detect_peaks(score, thresh=75, span=5):
    """已确认的温度局部极大点（见顶）。

    必须前后各有 span 个交易日才确认，末尾未满 span 的一律不判 ——
    这样只用当天及以前的数据，无未来函数；代价是见顶信号滞后 span 天。
    实测（367/764 次事件）：温度见顶平均领先价格见顶 22 个交易日，
    分年度无一滞后，是这套指标唯一稳定的前瞻性输出。
    """
    n = len(score)
    out = []
    for i in range(span, n - span):
        v = score[i]
        if v is None or v < thresh:
            continue
        left = [x for x in score[i - span:i] if x is not None]
        right = [x for x in score[i + 1:i + span + 1] if x is not None]
        if not left or not right:
            continue
        # 严格高于左侧、不低于右侧 ⇒ 平台期只记第一个点，避免重复报警
        if v > max(left) and v >= max(right):
            out.append(i)
    return out


def zone(value):
    if value is None:
        return "数据不足"
    if value < 10:
        return "极度恐惧"
    if value < 30:
        return "恐惧"
    if value < 70:
        return "中性"
    if value < 90:
        return "贪婪"
    return "极度贪婪"
