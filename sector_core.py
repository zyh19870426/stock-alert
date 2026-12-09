# -*- coding: utf-8 -*-
"""板块温度算法核心（云端唯一真源）。

与本地分析版 `2026-12-09-18-38-30/板块恐贪计算.py` 的算法部分逐字一致：
五项因子（涨势/相对强弱/一年位置/成交热度/恐慌程度）各自按「截至当日的扩展历史分位」
计分，等权合成当日原始温度 0~100；主展示用 5 日算术平均（smooth5）。

★ 无未来函数：expanding_pct 每天只看截至当天的样本；position 只看 250 日窗口。
★ 不补造历史：warmup=250，预热不足一律 None。

取数在 sector_daily.py，本文件只做纯计算，便于对拍。
"""
import bisect
import math

WARMUP = 250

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
    ("volume", "成交热度", "成交比平时活跃还是冷清"),
    ("calm", "恐慌程度", "波动越小，温度越高"),
]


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


def calculate_sector(rows, hs_dates, hs_map):
    """rows: [[date, open, volume, low, close, amount], ...] 升序（BaoStock 整理格式）。"""
    dates = [r[0] for r in rows]
    closes = [r[4] for r in rows]
    volumes = [r[2] for r in rows]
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
    vol_ma20 = rolling_mean(volumes, 20)
    for i in range(20, n):
        momentum[i] = closes[i] / closes[i - 20] - 1
        if dates[i] in hs_ret20:
            relative[i] = momentum[i] - hs_ret20[dates[i]]
        window = closes[max(0, i - 249):i + 1]
        low, high = min(window), max(window)
        position[i] = (closes[i] - low) / (high - low) if high > low else 0.5
        volume_heat[i] = volumes[i] / vol_ma20[i] - 1 if vol_ma20[i] else 0.0
    rv = realized_vol(closes, 20)
    raw = {
        "momentum": momentum,
        "relative": relative,
        "position": position,
        "volume": volume_heat,
        "calm": [-x if x is not None else None for x in rv],
    }
    pct = {key: expanding_pct(values) for key, values in raw.items()}
    composite = [None] * n
    for i in range(n):
        vals = [pct[key][i] for key, _, _ in FACTOR_META]
        if all(v is not None for v in vals):
            composite[i] = mean(vals)
    legacy_score = expanding_pct(composite)
    smooth5 = rolling_mean_valid(composite, 5)
    return {
        "dates": dates, "score": composite, "smooth5": smooth5,
        "legacy_score": legacy_score, "close": closes,
        "return20": momentum, "relative20": relative,
        "position250": position, "volume_ratio": volume_heat,
        "realized_vol20": rv,
        "factors": {key: pct[key] for key, _, _ in FACTOR_META},
    }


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
