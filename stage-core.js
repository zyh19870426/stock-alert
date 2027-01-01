/* ============================================================
 *  A股持仓 · 趋势阶段引擎 + 信号有效性统计  stage-core.js
 * ============================================================
 *  单一真源说明：
 *    「趋势阶段判定」的算法核心（STAGE_META / STAGE_TIERS / 特征 / raw 阈值 / 历史回溯统计）
 *    全部在本文件；console.html 经 inject-core.js 注入后使用，控制台侧只保留
 *    stageStable（localStorage 防抖状态）与 stageOf（组装展示）两个薄封装。
 *    —— 阈值只在这里一份，实时判定与历史统计不会漂移。
 *
 *  判定口径（2026-09-22 定版；2026-09-25 迁移进 core；2026-09-26 增补「高位回落剔除」；
 *            2027-01-01 R2 增补「深跌回补」；
 *            ★ 2027-01-01 R3 纳入温度 / 压力位 / 支撑位 / 波动 / 中期位置，做状态内分档）：
 *
 *  【R3 · 2027-01-01】在 R2 六态之上加两层：
 *    ① 深跌定义收紧：必须是「短深 **且** 中期位置够低（c/MA120−1 ≤ −10%）」才算深跌反弹。
 *       全市场 2015-01~2026-10 · 5127 只 · 1080 万逐日样本 · 2 日防抖 · 日期对齐修正后：
 *         pullback 19.1%→11.8% 天数，20 日胜率 53.0%→**56.3%**，相对等权超额 +0.56%→**+1.03%**
 *         （训练 +0.71 / 验证 +1.35）；被迁出的 7.3% 样本超额 −0.21%（确实更差，归转势下跌）。
 *       ⚠️ aboveMa120 取不到（bar < 120）时**不算深跌** → 一律转势下跌（与研究口径一致）。
 *    ② 状态内分档（stageTier）：温度 / 压力位 / 支撑位 / 波动 / 中期位置 / 年内位置
 *       六个维度在**同一状态内**再分质量档，并给匹配断语。三分类汇总（2 日防抖）：
 *         可持有  6.4% 天数 · 20 日胜率 57.4% · 超额 **+1.81%**（训练 +1.61 / 验证 +1.98，12/12 年为正）
 *         观望   49.9% 天数 · 胜率 49.2% · 超额 +0.24%
 *         应规避 43.7% 天数 · 胜率 44.9% · 超额 **−0.54%** · 20 日内跌超 10% 概率 42.9%
 *       可持有 vs 应规避：超额差 **+2.35pp**（训练 +2.24 / 验证 +2.44）· 胜率差 +12.5pp · 尾部差 +9.1pp。
 *       （R2 无分档时，最好的 pullback 整态 +1.03%、最差的 down-shift 整态 −0.29%，极差 1.32pp；
 *         R3 分档后极差拉到 2.72pp —— 这就是"更精准"的量化含义。）
 *
 *  【R2 · 2027-01-01】破位分支按"跌得够不够深"二分（已被 R3 收紧取代，保留记录）：
 *      旧规则：回撤≥8% 且破位分≥2 → 破位分≥2 判转势下跌、否则健康回调
 *              ⟹ 实测"健康回调"超额 **−0.56%**（28.8% 天数，胜率 45.0%）、"转势下跌" **+0.49%**
 *                （47.7% 天数，胜率 49.8%）—— 方向反了：温和破位后并不跌，深跌后才反弹。
 *      R2：破位分支内，**深跌**（距 60 日高点回撤 ≥25% 或 20 日跌 ≥20%）→ 深跌反弹；其余 → 转势下跌。
 *
 *    ⚠️ 口径说明：标题里的"胜率"= 20 日后收盘上涨比例；"超额"= 该日 20 日收益 − 当日全市场等权 20 日均值；
 *       "尾部"= 未来 20 个交易日内最低价 ≤ −10% 的比例。
 *       ⚠️ 数据源不含已退市股票（有存活偏差，深跌类超额读数会偏乐观），且深跌反弹的 20 日内再跌超 10%
 *          概率仍有 36.5%（全市场 34.6%）—— 它是"不割在恐慌里"的依据，不是"重仓抄底"的依据。
 *       ⚠️ 温度/压力/支撑/波动全部只用「截至当日」的 K 线 + 成交量复算（无未来函数、无额外请求）；
 *          不依赖换手率与流通股本（库内没有），故与 chip-core 的筹码分布口径不同。
 *    破位分：跌破 MA60 / 距 60 日高点回撤 ≥15% / 20 日跌幅 ≥10%（各 1 分）
 *    过热分：20 日涨幅 ≥20% / 距 60 日低点涨幅 ≥30% / 换手 >3%（各 1 分）
 *    ddHi ≤ -8% 且破位项 ≥2 → 高位回落 或 非深跌 → 转势下跌；短深且 aboveMa120 ≤ -10% 且非高位回落 → 深跌反弹
 *    ★ 高位回落剔除（2026-09-26）：break 分支内若确认日 ret20 ≥15% 或 MA60 上方 ≥20%，
 *      直接判转势下跌（不给回调）。依据：300 只池（2024-01~2026-09）确认日画像，
 *      高位回落型深套>10% 概率 39.4% vs 普通回调 7.6%（5.2 倍）；
 *      2021-2023 全新样本独立确认（40.6%/9.2% 与 33.3%/4.5%，方向一致）。
 *      机制：暴涨后 MA60 失真，破位分确认天然滞后，高位回落即崩塌前段。
 *    upLo ≥ +15% 且过热项 ≥2 → 过热分满需 ? 见顶风险 : 差 1 项 ? 过热警戒 : 上涨中继
 *    其余 → trend（趋势运行中）
 *    ⚠️ 换手率取不到时过热分按可用项降级（2 项中 2 项也算见顶），与实时判定一致。
 *
 *  有效性统计口径（★ 2026-09-25 用户要求，每日收盘后自动重算记录）：
 *    信号「首次出现」= 稳定阶段切换进该状态的确认日（连续 STAGE_CONFIRM 天防抖）；
 *    「终止切换」= 稳定阶段切走到其它状态的当日；期间一律用收盘价。
 *      转势下跌：确认日收盘 → 终止切换日收盘 的累计涨跌幅、下跌概率
 *      健康回调：期间继续回调概率 / 平均回调幅度（最深收盘回撤）/ 终止时转入
 *                转势下跌的概率 / 期间收盘收复信号日收盘的概率
 *      过热警戒 / 见顶风险：确认日 → 终止切换日 的平均涨跌幅（附上涨占比）
 *    ⚠️ 历史换手率按 成交量(手)×10000/流通股本 近似（与东财 f168 同定义），
 *       无股本时 turn=NaN 走降级口径；历史末端尚未终止的阶段段不计入（终点未知）。
 * ============================================================ */
/* ⚠️ 前导分号防御：本文件会被注入进 console.html 主脚本，若前一语句无分号结尾
 *   （如 var STAGE_CONFIRM = 2），ASI 会把它与本 IIFE 拼成 2(function...)() → 运行时炸。
 *   2026-09-25 线上事故根因，勿删分号。 */
;(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.StageCore = factory();
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  /* ---------------- K 线取值（兼容 normBars 对象与腾讯原始数组） ---------------- */
  function closeAt(bars, i) {
    var r = bars[i]; if (r == null) return NaN;
    if (typeof r === 'object' && !Array.isArray(r)) return Number(r.c != null ? r.c : r[2]);
    if (Array.isArray(r)) return Number(r[2]);
    return NaN;
  }
  function highAt(bars, i) {
    var r = bars[i]; if (r == null) return NaN;
    return Number((typeof r === 'object' && !Array.isArray(r)) ? r.h : r[3]);
  }
  function lowAt(bars, i) {
    var r = bars[i]; if (r == null) return NaN;
    return Number((typeof r === 'object' && !Array.isArray(r)) ? r.l : r[4]);
  }
  function volAt(bars, i) {
    var r = bars[i]; if (r == null) return NaN;
    return Number((typeof r === 'object' && !Array.isArray(r)) ? r.v : r[5]);
  }
  function dateAt(bars, i) {
    var r = bars[i]; if (r == null) return '';
    return String((typeof r === 'object' && !Array.isArray(r)) ? r.d : r[0]).slice(0, 10);
  }

  /* 规则版本：改判定阈值/分支必须升版本（胜率与文案都得按版本重算） */
  var RULE_VERSION = 'R3';

  /* ---------------- R3 分档阈值（唯一出处，改任何一个都要升 RULE_VERSION） ----------------
   * 全部来自全市场 2015-01~2026-10 训练集（<2022）定切点、验证集（≥2022）独立确认。 */
  var TIER = {
    deepAbove120: -0.10,     /* 深跌必要条件：c/MA120−1 ≤ −10%（中期位置够低） */
    /* pullback（深跌反弹） */
    pbStrongA120: -0.20,     /* 强：中期位置 ≤ −20% */
    pbStrongRes: 0.40,       /* 强：上方 60 日前高压力 ≥ +40%（套牢盘远） */
    pbWeakA120: -0.15,       /* 弱：中期位置 > −15% */
    pbWeakRes: 0.25,         /* 弱：上方压力 < +25%（套牢盘近） */
    pbColdTemp: 40,          /* 强档内再按温度分：<40 为"冷"（情绪未回暖） */
    /* top-risk / overheat（见顶风险 / 过热警戒） */
    hotHighRv: 0.55,         /* 高危：20 日年化波动 > 55% */
    hotHighSup: 0.35,        /* 高危：距下方 60 日前低支撑 > 35%（下方无垫） */
    hotLowRv: 0.40,          /* 低危：波动 ≤ 40% */
    hotLowSup: 0.30,         /* 低危：距支撑 ≤ 30% */
    /* up-cont（上涨中继） */
    upGoodRv: 0.35,          /* 强：波动 ≤ 35% */
    upGoodPos: 0.60,         /* 强：250 日区间位置 ≥ 60% */
    upBadRv: 0.40,           /* 弱：波动 > 40% */
    upBadPos: 0.40,          /* 弱：区间位置 < 40% */
    /* down-shift（转势下跌） */
    dnHighRv: 0.40,          /* 高危：波动 > 40% */
    dnLowRv: 0.30,           /* 低危：波动 ≤ 30% */
    dnLowAbove: -0.10,       /* 低危：已跌破 MA60 ≥ 10% */
    /* trend（趋势运行中）—— 只做波动提示，不分档 */
    trLowRv: 0.30
  };

  /* ---------------- 阶段元数据 ----------------
   * ★ 2027-01-01 R3：rate / a 文案全部按**全市场 2015-01~2026-10**（5127 只、1080 万逐日样本、
   *   2 日防抖、日期对齐修正后）的实测数字重写。口径：胜率 = 20 日后收盘上涨比例；
   *   超额 = 20 日收益 − 当日全市场等权 20 日均值；尾部 = 未来 20 日内最低价 ≤ −10% 的比例。
   *   基准（全体）：胜率 47.8%、超额 +0.00%、尾部 34.6%。
   *   ⚠️ trend 的训练 +1.71 / 验证 −0.07 不一致（2016-2017 牛市主导），故 trend 只给波动提示、不分档。 */
  var STAGE_META = {
    'up-cont':    { t: '上涨中继',  k: 'stk-hold', a: '涨幅与换手都还没到过热区 —— 拿住，别涨一点就跑',
                    rate: '全市场 11 年逐日统计（7.8% 天数）：20 日后上涨 46.1%、相对全市场等权 +0.25%、20 日内跌超 10% 概率 30.2%（基准 47.8% / +0.00% / 34.6%）—— 中性偏正，不是买入依据' },
    'overheat':   { t: '过热警戒',  k: 'stk-warn', a: '涨得急了 —— 可先减一半，剩下的设个止盈线',
                    rate: '全市场 11 年逐日统计（4.3% 天数）：20 日后上涨 44.0%、相对等权 −0.14%、20 日内跌超 10% 概率 45.9%（基准 34.6%）—— 整体接近市场，但内部分化极大，见下方分档' },
    'top-risk':   { t: '见顶风险',  k: 'stk-risk', a: '急涨与高换手同时出现 —— 落袋，别贪最后一段',
                    rate: '全市场 11 年逐日统计（3.4% 天数）：20 日后上涨 41.5%、相对等权 −1.35%、20 日内跌超 10% 概率 57.7%（基准 34.6%）—— 12 年里 11 年为负' },
    'pullback':   { t: '深跌反弹',  k: 'stk-warn', a: '跌得够深**且**中期位置够低（跌破 MA120 ≥10%）—— 别在恐慌里割；但 20 日内再跌超 10% 的概率 36.5%，也别一次重仓接，等资金回流确认',
                    rate: '全市场 11 年逐日统计（11.8% 天数）：20 日后上涨 56.3%、相对等权 +1.03%（训练 +0.71 / 验证 +1.35）、20 日内跌超 10% 概率 36.5% —— 12 年里 11 年为正' },
    'down-shift': { t: '转势下跌',  k: 'stk-risk', a: '关键结构已破、但还没跌到"短深+中期低位" —— 反弹性价比低：20 日后上涨 46.5%、相对等权 −0.29%，12 年 12 年为负；轻仓或离场，等跌够深再看',
                    rate: '全市场 11 年逐日统计（62.8% 天数）：20 日后上涨 46.5%、相对等权 −0.29%、20 日内跌超 10% 概率 34.8% —— 它是「跑输市场」的风险标记，不是「必大跌」的择时信号' },
    'trend':      { t: '趋势运行中', k: 'stk-flat', a: '没到关键位置 —— 按原计划持有，无需操作',
                    rate: '全市场 11 年逐日统计（9.9% 天数）：20 日后上涨 51.3%、相对等权 +0.92%（训练 +1.71 / 验证 −0.07，样本外不显著）、20 日内跌超 10% 概率 22.0%（基准 34.6%）—— 波动最小的一档' }
  };

  /* ---------------- R3 状态内分档断语 ----------------
   * 每个档位给 t（档位名）/ a（可执行断语）/ rate（该档实测）/ action（三分类归并）。
   * 数字口径同 STAGE_META（2 日防抖、相对全市场等权 20 日超额）。
   * ⚠️ action 不是"这一档好不好"，而是**三分类归并**的严格定义（对齐 _dim_r3prod.py，
   *    也就是 ACTION_META 里那三个数字的出处）：
   *      hold  = pullback/strong-cold ∪ up-cont/strong          → 6.4% 天数 · 胜率 57.4% · 超额 +1.81%
   *      avoid = (top-risk ∪ overheat)/high ∪ down-shift/high ∪ pullback/weak
   *                                                            → 43.7% 天数 · 胜率 44.9% · 超额 −0.54%
   *      watch = 其余全部                                       → 49.9% 天数 · 胜率 49.2% · 超额 +0.24%
   *    所以 top-risk/overheat 的"低危"档与 pullback 的"强·热"档虽然自身超额为正
   *    （+1.50% / +1.08% / +1.63%），但样本太少（4.1% / 27.4% / 8.8%），**没有**并入可持有 ——
   *    它们的断语仍然写"拿住 / 可分批接"，只是不计入"可持有"这一类的统计口径。
   *    k（配色）：hold 必 stk-hold、avoid 必 stk-risk（不允许"绿色却归应规避"）；
   *    watch 允许 stk-flat（中性）或 stk-warn（需留意但仍不动作）两种提醒强度。 */
  var STAGE_TIERS = {
    'pullback': {
      'strong-cold': { t: '强 · 位置够低 + 上方无压力 + 情绪冷', action: 'hold', k: 'stk-hold',
        a: '中期位置极低（跌破 MA120 ≥20%）、上方 60 日前高还远（≥40%，套牢盘稀）、情绪未回暖 —— 全市场统计里最好的一档，别在恐慌里割，分批接、先设止损',
        rate: '该档占深跌反弹 35.6%：20 日后上涨 62.7%、相对等权 +2.36%（训练 +1.74 / 验证 +3.02，12/12 年为正）、20 日内跌超 10% 概率 38.0%' },
      'strong-hot': { t: '强 · 位置够低 + 上方无压力 + 情绪已回暖', action: 'watch', k: 'stk-flat',
        a: '位置与压力结构都够好，只是情绪已开始转暖（温度 ≥40）—— 仍可分批接，但别追高，止损照设',
        rate: '该档占深跌反弹 8.8%：20 日后上涨 60.6%、相对等权 +1.63%（训练 +1.20 / 验证 +2.00）、20 日内跌超 10% 概率 30.7%' },
      'mid': { t: '中 · 跌够了但位置/压力结构一般', action: 'watch', k: 'stk-flat',
        a: '跌幅达标，但中期位置或上方压力只算中等 —— 不割但也不加仓，按原计划持有，等结构改善',
        rate: '该档占深跌反弹 32.6%：20 日后上涨 53.0%、相对等权 +0.41%（训练 +0.20 / 验证 +0.61）、20 日内跌超 10% 概率 35.9%' },
      'weak': { t: '弱 · 位置不够低 或 上方压力很近', action: 'avoid', k: 'stk-risk',
        a: '虽然短跌幅够深，但中期位置不够低（>−15%）或上方套牢盘很近（<25%）—— 统计上与"转势下跌"无差别，反弹先减，别当抄底机会',
        rate: '该档占深跌反弹 22.9%：20 日后上涨 49.6%、相对等权 −0.36%（训练 −0.42 / 验证 −0.30）、20 日内跌超 10% 概率 37.1% —— 12 年里 8 年为负' }
    },
    'top-risk': {
      'high': { t: '高危 · 波动放大 / 下方无支撑', action: 'avoid', k: 'stk-risk',
        a: '急涨高换手，且波动已放大（>55%）或距下方支撑很远（>35%，没有垫子）—— 落袋，别贪最后一段',
        rate: '该档占见顶风险 76.7%：20 日后上涨 39.5%、相对等权 −1.93%（训练 −2.53 / 验证 −1.26）、20 日内跌超 10% 概率 62.8%' },
      'mid': { t: '中危 · 结构尚未恶化', action: 'watch', k: 'stk-warn',
        a: '急涨高换手，但波动与下方支撑都还在中性区 —— 不输市场，可减一半、剩余设止盈线',
        rate: '该档占见顶风险 19.2%：20 日后上涨 47.1%、相对等权 +0.36%（训练 +0.04 / 验证 +0.79）、20 日内跌超 10% 概率 42.9%' },
      'low': { t: '低危 · 温和上攻（多为中继误判）', action: 'watch', k: 'stk-flat',
        a: '涨幅达标但波动温和（≤40%）且下方支撑很近（≤30%）—— 这种"温和见顶"多数是上涨中继被误判，拿住，只设移动止盈',
        rate: '该档占见顶风险 4.1%：20 日后上涨 53.4%、相对等权 +1.50%（训练 +1.71 / 验证 +1.16）、20 日内跌超 10% 概率 31.7%' }
    },
    'overheat': {
      'high': { t: '高危 · 波动放大 / 下方无支撑', action: 'avoid', k: 'stk-risk',
        a: '涨得急，且波动已放大或下方没有支撑垫 —— 先减一半，剩下的设止盈线',
        rate: '该档占过热警戒 34.8%：20 日后上涨 40.0%、相对等权 −1.25%（训练 −1.34 / 验证 −1.15）、20 日内跌超 10% 概率 56.6%' },
      'mid': { t: '中危 · 结构尚未恶化', action: 'watch', k: 'stk-warn',
        a: '涨得急但结构未恶化 —— 与市场持平，可减三分之一、剩余设止盈线',
        rate: '该档占过热警戒 37.9%：20 日后上涨 44.3%、相对等权 −0.01%（训练 −0.20 / 验证 +0.21）、20 日内跌超 10% 概率 44.9%' },
      'low': { t: '低危 · 温和上攻（多为中继误判）', action: 'watch', k: 'stk-flat',
        a: '涨幅达标但波动温和、支撑很近 —— 多数是正常上攻，不必减仓，只设移动止盈',
        rate: '该档占过热警戒 27.4%：20 日后上涨 48.7%、相对等权 +1.08%（训练 +0.80 / 验证 +1.31）、20 日内跌超 10% 概率 33.7%' }
    },
    'up-cont': {
      'strong': { t: '强 · 低波动 + 年内高位', action: 'hold', k: 'stk-hold',
        a: '波动收敛（≤35%）且站在 250 日区间高位（≥60%）—— 拿住，别涨一点就跑',
        rate: '该档占上涨中继 28.5%：20 日后上涨 47.4%、相对等权 +0.78%（训练 +1.30 / 验证 +0.43）、20 日内跌超 10% 概率 25.8%' },
      'mid': { t: '中 · 中性', action: 'watch', k: 'stk-flat',
        a: '涨幅与换手都没到过热区 —— 中性偏正，持有',
        rate: '该档占上涨中继 24.0%：20 日后上涨 47.3%、相对等权 +0.58%（训练 +0.72 / 验证 +0.44）、20 日内跌超 10% 概率 29.0%' },
      'weak': { t: '弱 · 波动偏大 或 位置偏低', action: 'watch', k: 'stk-warn',
        a: '虽未过热，但波动偏大（>40%）或位置偏低（<40%）—— 不算买入依据，别在这里加仓',
        rate: '该档占上涨中继 47.5%：20 日后上涨 44.7%、相对等权 −0.24%（训练 −0.10 / 验证 −0.39）、20 日内跌超 10% 概率 33.5%' }
    },
    'down-shift': {
      'high': { t: '高危 · 波动大 / 仍在 MA60 上方', action: 'avoid', k: 'stk-risk',
        a: '结构已破，且波动大（>40%）或股价仍在 MA60 上方（破位确认滞后）—— 轻仓或离场，反弹即减',
        rate: '该档占转势下跌 58.8%：20 日后上涨 45.1%、相对等权 −0.43%（训练 −0.46 / 验证 −0.40）、20 日内跌超 10% 概率 41.3%' },
      'mid': { t: '中危 · 波动不大', action: 'watch', k: 'stk-warn',
        a: '结构已破但波动不大 —— 小幅跑输市场，减仓观察，等跌够深再看',
        rate: '该档占转势下跌 38.7%：20 日后上涨 48.3%、相对等权 −0.10%（训练 −0.27 / 验证 +0.05）、20 日内跌超 10% 概率 25.2%' },
      'low': { t: '低危 · 已深跌到位 + 波动收敛', action: 'watch', k: 'stk-flat',
        a: '已跌破 MA60 ≥10% 且波动收敛 —— 与市场持平，不必恐慌杀跌，但也不加仓',
        rate: '该档占转势下跌 2.6%：20 日后上涨 51.7%、相对等权 +0.11%（训练 −0.06 / 验证 +0.26）、20 日内跌超 10% 概率 28.3%' }
    },
    'trend': {
      'low-vol': { t: '低波动', action: 'watch', k: 'stk-flat',
        a: '没到关键位置、波动收敛 —— 按原计划持有，无需操作',
        rate: '该档占趋势运行中 63.4%：20 日后上涨 48.1%、相对等权 +0.17%（训练 +0.17 / 验证 +0.17）、20 日内跌超 10% 概率仅 15.3%' },
      'high-vol': { t: '高波动', action: 'watch', k: 'stk-warn',
        a: '没到关键位置但波动偏大 —— 历史上这类"涨得比市场慢、跌得比市场快"，持有但别加仓',
        rate: '该档占趋势运行中 27.0%：20 日后上涨 55.6% 但相对等权 −0.54%（训练 −0.51 / 验证 −0.61）、20 日内跌超 10% 概率 32.9%' }
    }
  };

  /* ---------------- 特征：60 日高低 / MA60 / 20 日涨幅 / 换手（R2 基础）
   *                + R3 多维：MA120 位置 / 250 日区间位置 / 前高压力 / 前低支撑 /
   *                  20 日年化波动 / 方向放量热度 / 温度（窗口 120 滚动分位）
   *  opts.lite = true 时只算 raw 判定要用的字段（跳过 temp/pos250/heat20），供历史逐 bar 回溯用；
   *  ⚠️ lite 与完整版在 raw 判定上**完全一致**（raw 只用到 ddHi/upLo/ret20/aboveMa60/aboveMa120/turn）。
   *  ⚠️ 全部只用「截至 i 日」的数据，无未来函数；bar 不足时对应字段返回 NaN，由调用方降级。 */
  function stageFeatAt(bars, i, turn, opts) {
    if (!bars || i < 60 || i >= bars.length) return null;
    var lite = !!(opts && opts.lite);
    var c = closeAt(bars, i);
    if (!isFinite(c) || c <= 0) return null;
    var h60 = -Infinity, l60 = Infinity;
    for (var k = i - 59; k <= i; k++) {
      var a = highAt(bars, k), b = lowAt(bars, k);
      if (isFinite(a) && a > h60) h60 = a;
      if (isFinite(b) && b < l60) l60 = b;
    }
    var sum = 0, cnt = 0;
    for (var m2 = 0; m2 < 60; m2++) { var v = closeAt(bars, i - m2); if (isFinite(v)) { sum += v; cnt++ } }
    var ma60 = cnt ? sum / cnt : NaN;
    var c20 = closeAt(bars, i - 20);
    var f = {
      c: c, h60: h60, l60: l60, ma60: ma60,
      ddHi: (isFinite(h60) && h60 > 0) ? c / h60 - 1 : NaN,
      upLo: (isFinite(l60) && l60 > 0) ? c / l60 - 1 : NaN,
      ret20: (isFinite(c20) && c20 > 0) ? c / c20 - 1 : NaN,
      aboveMa60: (isFinite(ma60) && ma60 > 0) ? c / ma60 - 1 : NaN,
      turn: (typeof turn === 'number' && isFinite(turn) && turn > 0) ? turn : NaN,
      aboveMa120: NaN, pos250: NaN, resPh60: NaN, supPl60: NaN,
      rv20: NaN, heat20: NaN, temp: NaN
    };

    /* —— R3 ①：中期位置 c/MA120−1（需 i ≥ 119）—— raw 判定的深跌条件要用，lite 也算 */
    if (i >= 119) {
      var s120 = 0, n120 = 0;
      for (var j = 0; j < 120; j++) { var cv = closeAt(bars, i - j); if (isFinite(cv)) { s120 += cv; n120++ } }
      if (n120 === 120) { var ma120 = s120 / 120; if (ma120 > 0) f.aboveMa120 = c / ma120 - 1 }
    }

    /* —— R3 ②：前 60 日（**不含当日**）最高/最低 → 压力位 / 支撑位 —— */
    var ph = -Infinity, pl = Infinity;
    for (var p = i - 60; p <= i - 1; p++) {
      var hh = highAt(bars, p), ll = lowAt(bars, p);
      if (isFinite(hh) && hh > ph) ph = hh;
      if (isFinite(ll) && ll < pl) pl = ll;
    }
    if (isFinite(ph) && ph > 0) f.resPh60 = ph / c - 1;
    if (isFinite(pl) && pl > 0) f.supPl60 = 1 - pl / c;

    /* —— R3 ③：20 日年化波动（总体标准差 × √250；窗口 [i−19, i] 的日收益）—— */
    if (i >= 20) {
      var sr = 0, sr2 = 0, nr = 0;
      for (var t = i - 19; t <= i; t++) {
        var pa = closeAt(bars, t - 1), pb = closeAt(bars, t);
        if (!isFinite(pa) || pa <= 0 || !isFinite(pb)) continue;
        var rr = pb / pa - 1; sr += rr; sr2 += rr * rr; nr++;
      }
      if (nr === 20) {
        var mr = sr / 20;
        var vr = sr2 / 20 - mr * mr;
        f.rv20 = Math.sqrt(vr > 0 ? vr : 0) * Math.sqrt(250);
      }
    }
    if (lite) return f;

    /* —— R3 ④：250 日区间位置（收盘口径，需 i ≥ 249）—— */
    if (i >= 249) {
      var cmax = -Infinity, cmin = Infinity;
      for (var q = i - 249; q <= i; q++) {
        var qc = closeAt(bars, q);
        if (isFinite(qc)) { if (qc > cmax) cmax = qc; if (qc < cmin) cmin = qc }
      }
      if (isFinite(cmax) && isFinite(cmin) && cmax > cmin) f.pos250 = (c - cmin) / (cmax - cmin);
    }

    /* —— R3 ⑤：方向放量热度 heat20 = Σ(v·sign(r)) / Σv，窗口 [i−19, i] —— */
    if (i >= 20) {
      var sv = 0, av = 0, nv = 0;
      for (var u = i - 19; u <= i; u++) {
        var uv = volAt(bars, u), ua = closeAt(bars, u - 1), ub = closeAt(bars, u);
        var sg = 0;
        if (isFinite(ua) && ua > 0 && isFinite(ub)) sg = (ub > ua) ? 1 : ((ub < ua) ? -1 : 0);
        var x = (isFinite(uv) && uv > 0) ? uv : 0;
        sv += x * sg; av += x; nv++;
      }
      if (nv === 20 && av > 0) f.heat20 = sv / av;
    }

    /* —— R3 ⑥：温度（窗口 120）—— 动量 / 区间位置 / 方向放量热度 三个因子各自做
     *   120 日滚动分位（严格小于当前值的个数 / 120）后等权 ×100。
     *   ⚠️ 必须 i ≥ 368 才算：窗口左端 i−119 也要有 250 根历史，否则窗口内早期点的 pos250
     *   只能填 0.5（实测与真实温度差 30+ 分，会把强档冷/热判反）。bar 不足时 temp 留 NaN，
     *   stageTier 会返回 ready=false → 只显示阶段结论、不分档（宁可不说，不可说错）。
     *   与 250 日窗口温度的相关系数 0.946、覆盖率 94.4% vs 88.2%；console 拉 500 根日线，够用。 */
    if (i >= 368) {
      var W = 120, mom = new Array(W), pos = new Array(W), hea = new Array(W);
      for (var w = 0; w < W; w++) {
        var idx = i - (W - 1) + w;             /* 窗口左端 → 右端（当日） */
        var r20w = f.ret20, rvw = f.rv20;
        /* 窗口内每个点各自的 ret20 / rv20 / pos250 / heat20 */
        var cw = closeAt(bars, idx), c20w = closeAt(bars, idx - 20);
        r20w = (isFinite(cw) && isFinite(c20w) && c20w > 0) ? cw / c20w - 1 : NaN;
        var sw = 0, sw2 = 0, nw = 0;
        if (idx >= 20) {
          for (var z = idx - 19; z <= idx; z++) {
            var za = closeAt(bars, z - 1), zb = closeAt(bars, z);
            if (!isFinite(za) || za <= 0 || !isFinite(zb)) continue;
            var zr = zb / za - 1; sw += zr; sw2 += zr * zr; nw++;
          }
        }
        rvw = (nw === 20) ? Math.sqrt(Math.max(0, sw2 / 20 - (sw / 20) * (sw / 20))) * Math.sqrt(250) : NaN;
        var momv = (isFinite(r20w) && isFinite(rvw) && rvw > 1e-6) ? r20w / rvw : NaN;
        mom[w] = isFinite(momv) ? momv : 0;

        var pv = NaN;
        if (idx >= 249) {
          var mx = -Infinity, mn = Infinity;
          for (var y = idx - 249; y <= idx; y++) {
            var yc = closeAt(bars, y);
            if (isFinite(yc)) { if (yc > mx) mx = yc; if (yc < mn) mn = yc }
          }
          if (isFinite(mx) && isFinite(mn) && mx > mn) pv = (cw - mn) / (mx - mn);
        }
        pos[w] = isFinite(pv) ? pv : 0.5;

        var hv = NaN;
        if (idx >= 20) {
          var hsv = 0, hav = 0, hn = 0;
          for (var g = idx - 19; g <= idx; g++) {
            var gv = volAt(bars, g), ga = closeAt(bars, g - 1), gb = closeAt(bars, g);
            var gsg = 0;
            if (isFinite(ga) && ga > 0 && isFinite(gb)) gsg = (gb > ga) ? 1 : ((gb < ga) ? -1 : 0);
            var gx = (isFinite(gv) && gv > 0) ? gv : 0;
            hsv += gx * gsg; hav += gx; hn++;
          }
          if (hn === 20 && hav > 0) hv = hsv / hav;
        }
        hea[w] = isFinite(hv) ? hv : 0;
      }
      function pctRank(arr, cur) {
        var n = 0;
        for (var e = 0; e < arr.length; e++) if (arr[e] < cur) n++;
        return n / arr.length;
      }
      f.temp = (pctRank(mom, mom[W - 1]) + pctRank(pos, pos[W - 1]) + pctRank(hea, hea[W - 1])) / 3 * 100;
    }
    return f;
  }

  /* ---------------- raw 阶段判定（阈值唯一出处；顺带回传破位/过热分供展示） ---------------- */
  function stageRawFromFeat(f) {
    if (!f) return { raw: null, brkHit: 0, brkItems: 0, hotHit: 0, hotItems: 0 };
    var brkHit = 0, brkItems = 0;
    if (isFinite(f.aboveMa60)) { brkItems++; if (f.aboveMa60 < 0) brkHit++ }
    if (isFinite(f.ddHi)) { brkItems++; if (f.ddHi <= -0.15) brkHit++ }
    if (isFinite(f.ret20)) { brkItems++; if (f.ret20 <= -0.10) brkHit++ }
    var hotHit = 0, hotItems = 0;
    if (isFinite(f.ret20)) { hotItems++; if (f.ret20 >= 0.20) hotHit++ }
    if (isFinite(f.upLo)) { hotItems++; if (f.upLo >= 0.30) hotHit++ }
    if (isFinite(f.turn)) { hotItems++; if (f.turn > 3) hotHit++ }
    var raw = 'trend', highPos = false, deep = false;
    if (isFinite(f.ddHi) && f.ddHi <= -0.08 && brkItems >= 2) {
      /* ★ 高位回落剔除（2026-09-26）：确认日 ret20≥15% 或 MA60 上方≥20% 的"回调"
         实为崩塌前段（深套率 39.4% vs 7.6%，2021-2023 新鲜样本独立确认），划归转势下跌 */
      highPos = (isFinite(f.ret20) && f.ret20 >= 0.15) || (isFinite(f.aboveMa60) && f.aboveMa60 >= 0.20);
      /* ★ 深跌拆分（2027-01-01 R2）：破位分支里只有"跌得够深"（回撤≥25% 或 20 日跌≥20%）才给深跌反弹。
         ★ R3 收紧：还必须**中期位置够低**（c/MA120−1 ≤ −10%）。依据：全市场 11 年 2 日防抖 ——
         只看短深时 pullback 19.1% 天数 / 胜率 53.0% / 超额 +0.56%；加上中期低位条件后
         11.8% 天数 / 胜率 56.3% / 超额 +1.03%（训练 +0.71 / 验证 +1.35），被迁出的 7.3% 样本超额 −0.21%。
         ⚠️ aboveMa120 取不到（bar < 120）时**不算深跌** → 转势下跌（与研究口径一致）。 */
      var shortDeep = (isFinite(f.ddHi) && f.ddHi <= -0.25) || (isFinite(f.ret20) && f.ret20 <= -0.20);
      deep = shortDeep && isFinite(f.aboveMa120) && f.aboveMa120 <= TIER.deepAbove120;
      raw = (highPos || !deep) ? 'down-shift' : 'pullback';
    } else if (isFinite(f.upLo) && f.upLo >= 0.15 && hotItems >= 2) {
      var need = hotItems >= 3 ? 3 : 2;
      raw = (hotHit >= need) ? 'top-risk' : ((hotHit === need - 1) ? 'overheat' : 'up-cont');
    }
    return { raw: raw, brkHit: brkHit, brkItems: brkItems, hotHit: hotHit, hotItems: hotItems,
             highPos: !!highPos, deep: !!deep };
  }

  /* ---------------- R3 状态内分档 ----------------
   * 入参 f = stageFeatAt(...) 的完整特征（**不要**传 lite 版），key = 稳定态 key。
   * 返回 { tier, t, a, rate, action, k, ready, need }：
   *   ready=false 表示该状态分档所需的维度取不到（bar 不足），调用方应只显示阶段结论、不显示分档。
   * 分档只看维度相对值，不改阶段判定本身。 */
  function stageTier(f, key) {
    if (!f || !key) return null;
    var T = STAGE_TIERS[key];
    if (!T) return null;
    var tier = null, need = '';
    var rv = f.rv20, a120 = f.aboveMa120, res = f.resPh60, sup = f.supPl60,
        pos = f.pos250, ab60 = f.aboveMa60, temp = f.temp;
    function ok() { for (var i = 0; i < arguments.length; i++) if (!isFinite(arguments[i])) return false; return true }
    if (key === 'pullback') {
      need = 'MA120 位置 / 前高压力 / 温度（需 ≥370 根日线）';
      if (ok(a120, res, temp)) {
        var strong = (a120 <= TIER.pbStrongA120) && (res >= TIER.pbStrongRes);
        var weak = (a120 > TIER.pbWeakA120) || (res < TIER.pbWeakRes);
        if (strong) tier = (temp < TIER.pbColdTemp) ? 'strong-cold' : 'strong-hot';
        else if (weak) tier = 'weak';
        else tier = 'mid';
      }
    } else if (key === 'top-risk' || key === 'overheat') {
      need = '20 日波动 / 前低支撑（需 ≥61 根日线）';
      if (ok(rv, sup)) {
        if ((rv > TIER.hotHighRv) || (sup > TIER.hotHighSup)) tier = 'high';
        else if ((rv <= TIER.hotLowRv) && (sup <= TIER.hotLowSup)) tier = 'low';
        else tier = 'mid';
      }
    } else if (key === 'up-cont') {
      need = '20 日波动 / 250 日区间位置（需 ≥250 根日线）';
      if (ok(rv, pos)) {
        if ((rv <= TIER.upGoodRv) && (pos >= TIER.upGoodPos)) tier = 'strong';
        else if ((rv > TIER.upBadRv) || (pos < TIER.upBadPos)) tier = 'weak';
        else tier = 'mid';
      }
    } else if (key === 'down-shift') {
      need = '20 日波动 / MA60 位置（需 ≥61 根日线）';
      if (ok(rv, ab60)) {
        if ((rv > TIER.dnHighRv) || (ab60 > 0)) tier = 'high';
        else if ((rv <= TIER.dnLowRv) && (ab60 <= TIER.dnLowAbove)) tier = 'low';
        else tier = 'mid';
      }
    } else if (key === 'trend') {
      need = '20 日波动（需 ≥21 根日线）';
      if (ok(rv)) tier = (rv <= TIER.trLowRv) ? 'low-vol' : 'high-vol';
    }
    if (!tier) {
      return { tier: null, ready: false, need: need, action: null, k: null, t: '', a: '', rate: '' };
    }
    var m = T[tier];
    return { tier: tier, ready: true, need: '', action: m.action, k: m.k,
             t: m.t, a: m.a, rate: m.rate };
  }

  /* ---------------- R3 三分类归并（可持有 / 观望 / 应规避） ---------------- */
  var ACTION_META = {
    'hold':  { t: '可持有', k: 'stk-hold', rate: '全市场 11 年逐日统计（6.4% 天数）：20 日后上涨 57.4%、相对等权 +1.81%（训练 +1.61 / 验证 +1.98，12/12 年为正）、20 日内跌超 10% 概率 33.8%' },
    'watch': { t: '观望',   k: 'stk-flat', rate: '全市场 11 年逐日统计（49.9% 天数）：20 日后上涨 49.2%、相对等权 +0.24%、20 日内跌超 10% 概率 27.5%' },
    'avoid': { t: '应规避', k: 'stk-risk', rate: '全市场 11 年逐日统计（43.7% 天数）：20 日后上涨 44.9%、相对等权 −0.54%、20 日内跌超 10% 概率 42.9%' }
  };

  /* ---------------- 深跌提示层（不改判定） ----------------
   * ★ 2027-01-01 R3 文案按全市场 11 年样本改写：深跌反弹的 20 日超额 +1.03%、胜率 56.3%，
   *   但 20 日内再跌超 10% 概率仍有 36.5%（全市场 34.6%）。
   *   调用方拿 null 就不显示。 */
  function pullbackDepthWarn(ddHi) {
    if (!isFinite(ddHi)) return null;
    if (ddHi <= -0.20) return { level: 'deep', text: '本轮回撤已 ≥20%：全市场统计这类深跌（且中期位置够低）20 日后平均跑赢等权 +1.0%、56% 上涨，但 20 日内再跌超 10% 的概率仍有 36% —— 不割在恐慌里，也别一次重仓接，先设好止损位' };
    if (ddHi <= -0.16) return { level: 'mid', text: '本轮回撤较深（≥16%）：深调波动大 —— 不追高、分批接，先设好止损位' };
    return null;
  }

  /* ---------------- 历史回溯：阶段段（episodes）切分 ----------------
   * 与 console.stageStable 同一套防抖：首个 raw 直接确立；其后切换需连续 confirm 天。
   * 返回 [{key, s, e, next}]：s=确认日下标、e=终止切换日下标；末端未终止的不返回。
   * ⚠️ 这里用 stageFeatAt(..., {lite:true})：raw 判定所需字段与完整版一致，但跳过温度/区间位置，
   *    逐 bar 回溯（500 根 × N 只持仓）才跑得动。分档统计请另行用完整特征。 */
  function stageEpisodes(bars, opts) {
    opts = opts || {};
    var confirm = opts.confirm || 2;
    var turnAt = opts.turnAt || function () { return NaN };
    var eps = [];
    if (!bars || bars.length < 62) return eps;
    var key = null, pend = null, pendN = 0, epStart = -1;
    for (var i = 60; i < bars.length; i++) {
      var f = stageFeatAt(bars, i, turnAt(i), { lite: true });
      var raw = stageRawFromFeat(f).raw;
      if (raw == null) continue;
      if (key === null) { key = raw; pend = raw; pendN = 1; epStart = i; continue }
      if (raw !== pend) { pend = raw; pendN = 1 } else { pendN++ }
      if (raw !== key && pendN >= confirm) {
        eps.push({ key: key, s: epStart, e: i, next: raw });
        key = raw; pend = raw; pendN = 1; epStart = i;
      }
    }
    return eps;
  }

  /* ---------------- 单段结果度量（收盘价口径） ---------------- */
  function stageEpisodeOutcome(bars, ep) {
    var c0 = closeAt(bars, ep.s), cE = closeAt(bars, ep.e);
    if (!isFinite(c0) || c0 <= 0 || !isFinite(cE)) return null;
    var minR = Infinity, maxR = -Infinity;
    for (var t = ep.s; t <= ep.e; t++) {
      var r = closeAt(bars, t) / c0 - 1;
      if (isFinite(r)) { if (r < minR) minR = r; if (r > maxR) maxR = r }
    }
    return {
      key: ep.key, next: ep.next, days: ep.e - ep.s,
      ret: cE / c0 - 1,          /* 确认日收盘 → 终止切换日收盘 */
      minRet: minR, maxRet: maxR
    };
  }

  /* ---------------- 聚合：四类信号的有效性统计 ----------------
   * feeds: [{ bars, turnAt }]；返回 { 'down-shift': {...}, pullback: {...}, overheat: {...}, 'top-risk': {...} } */
  function stageStatsFromFeeds(feeds, opts) {
    opts = opts || {};
    var confirm = opts.confirm || 2;
    var byKey = { 'down-shift': [], 'pullback': [], 'overheat': [], 'top-risk': [] };
    var arr = feeds || [];
    for (var fi = 0; fi < arr.length; fi++) {
      var bars = arr[fi].bars;
      var eps = stageEpisodes(bars, { confirm: confirm, turnAt: arr[fi].turnAt });
      for (var ei = 0; ei < eps.length; ei++) {
        var oc = stageEpisodeOutcome(bars, eps[ei]);
        if (oc && byKey[oc.key]) byKey[oc.key].push(oc);
      }
    }
    function mean(a) { return a.length ? a.reduce(function (x, y) { return x + y }, 0) / a.length : NaN }
    function share(a, fn) { return a.length ? a.filter(fn).length / a.length : NaN }
    function pct(v) { return (v * 100).toFixed(1) + '%' }
    var out = {};
    for (var k in byKey) {
      var g = byKey[k];
      if (!g.length) { out[k] = { n: 0 }; continue }
      var base = {
        n: g.length,
        avgDays: mean(g.map(function (o) { return o.days }))
      };
      if (k === 'down-shift') {
        base.avgRet = mean(g.map(function (o) { return o.ret }));
        base.downProb = share(g, function (o) { return o.ret < 0 });
        base.text = '确认→终止切换平均累计涨跌幅 ' + pct(base.avgRet) + ' · 下跌概率 ' + pct(base.downProb);
      } else if (k === 'pullback') {
        base.pullProb = share(g, function (o) { return o.minRet < 0 });
        base.avgPull = mean(g.map(function (o) { return o.minRet }));
        base.toDownProb = share(g, function (o) { return o.next === 'down-shift' });
        base.recoverProb = share(g, function (o) { return o.maxRet >= 0 });
        base.text = '继续回调 ' + pct(base.pullProb) + ' · 平均回调 ' + pct(base.avgPull) +
          ' · 转为转势下跌 ' + pct(base.toDownProb) + ' · 收复信号日收盘 ' + pct(base.recoverProb);
      } else {
        base.avgRet = mean(g.map(function (o) { return o.ret }));
        base.upProb = share(g, function (o) { return o.ret >= 0 });
        base.text = '至阶段切换平均涨跌幅 ' + pct(base.avgRet) + '（上涨占比 ' + pct(base.upProb) + '）';
      }
      out[k] = base;
    }
    return out;
  }

  return {
    RULE_VERSION: RULE_VERSION,
    TIER: TIER,
    STAGE_META: STAGE_META,
    STAGE_TIERS: STAGE_TIERS,
    ACTION_META: ACTION_META,
    stageFeatAt: stageFeatAt,
    stageRawFromFeat: stageRawFromFeat,
    stageTier: stageTier,
    pullbackDepthWarn: pullbackDepthWarn,
    stageEpisodes: stageEpisodes,
    stageEpisodeOutcome: stageEpisodeOutcome,
    stageStatsFromFeeds: stageStatsFromFeeds
  };
});
