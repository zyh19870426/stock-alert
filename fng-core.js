/* ============================================================
 *  A股恐贪指数 · 口径定义 fng-core.js（韭圈五因子等权 v4）
 * ============================================================
 *  2026-12-23 按用户授权切换为韭圈官方口径：
 *  五因子等权（各 20%），每因子相对其均值偏离程度映射为 0-100 分，
 *  50 为中立；主值直接采用韭圈官方恐贪值，不再使用 v3 估计权重。
 *  五因子（官方现行，杠杆率因延迟暂不纳入）：
 *    ① 指数波动：50ETF期权波动率（反向：波动低→贪婪）
 *    ② 避险天堂：股债回报差（沪深300近20日回报 − 国债净价指数回报）
 *    ③ 升贴水率：沪深300股指期货次月、10日平均、年化升贴水率
 *    ④ 两市成交额
 *    ⑤ 股价强度：创近一年新高个股数量占比
 *  存档 days 行（13 列）：
 *    [d, v, r_bx, r_wz, r_strength, r_volatility,
 *     p_bx, p_wz, p_strength, p_volatility, comp, p_premium, r_premium]
 *  p_* 为贪婪方向 0-100 分（volatility 已反向），r_* 为官方原始读数。
 * ============================================================ */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.FNGCore = factory();
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  var VERSION = 4;
  var ALGO = 'jiucaishuo-five-factor-equal-v4';
  var FACTOR_WIN = 250;
  var FINAL_WIN = 250;
  var ANN = 250;
  var RAW_SUM = 1;

  var COMPONENTS = [
    { k: 'volatility', name: '指数波动', w: 0.2, invert: false, desc: '50ETF期权波动率（波动越高越恐惧，分数已反向）' },
    { k: 'bx', name: '避险天堂·股债回报差', w: 0.2, invert: false, desc: '过去20交易日沪深300回报率 − 国债净价指数回报率' },
    { k: 'premium', name: '升贴水率', w: 0.2, invert: false, desc: '沪深300股指期货次月、10日平均年化升贴水率' },
    { k: 'wz', name: '两市成交额', w: 0.2, invert: false, desc: '两市成交额相对平均水平的偏离程度' },
    { k: 'strength', name: '股价强度', w: 0.2, invert: false, desc: '创近一年新高个股数量占比' }
  ];

  var ZONES = [
    { min: 90, lvl: 4, text: '极度贪婪', hint: '情绪处于历史高位，注意追高风险' },
    { min: 70, lvl: 3, text: '贪婪', hint: '市场情绪偏热，宜控制仓位与追涨' },
    { min: 30, lvl: 2, text: '中性', hint: '多空情绪相对均衡，指数本身不提供方向' },
    { min: 10, lvl: 1, text: '恐惧', hint: '市场情绪偏冷，可结合自身计划分批评估' },
    { min: -1, lvl: 0, text: '极度恐惧', hint: '情绪处于历史低位，不等于立即反转' }
  ];

  var PERIODS = [
    { k: '7d', name: '7天', n: 7 },
    { k: '30d', name: '30天', n: 30 },
    { k: '90d', name: '90天', n: 90 },
    { k: '6m', name: '6个月', n: 126 },
    { k: '1y', name: '1年', n: 252 },
    { k: '2y', name: '2年', n: 504 },
    { k: 'all', name: '全部', n: 0 }
  ];

  var EXTREME = { low: 10, high: 80 };
  var REMIND_EVERY = 5;
  var PULSE = { drop: 10, maxV: 30 };

  function validNum(x) { return x != null && typeof x === 'number' && isFinite(x); }
  function mean(a) { var s = 0; for (var i = 0; i < a.length; i++) s += a[i]; return a.length ? s / a.length : 0; }
  function stdev(a) {
    if (a.length < 2) return 0;
    var m = mean(a), s = 0;
    for (var i = 0; i < a.length; i++) { var d = a[i] - m; s += d * d; }
    return Math.sqrt(s / a.length);
  }
  function sampleStdev(a) {
    if (a.length < 2) return 0;
    var m = mean(a), s = 0;
    for (var i = 0; i < a.length; i++) { var d = a[i] - m; s += d * d; }
    return Math.sqrt(s / (a.length - 1));
  }
  function round2(x) { return Math.round((x + Number.EPSILON) * 100) / 100; }
  function round1(x) { return Math.round((x + Number.EPSILON) * 10) / 10; }

  /** 插入排序后返回右秩：等于当前值的样本也计入分子。只读历史，不读未来。 */
  function pctExpandingRight(values, warmup) {
    var seen = [], out = [];
    for (var i = 0; i < values.length; i++) {
      var v = values[i];
      if (!validNum(v)) { out.push(null); continue; }
      var lo = 0, hi = seen.length;
      while (lo < hi) { var mid = (lo + hi) >> 1; if (seen[mid] <= v) lo = mid + 1; else hi = mid; }
      seen.splice(lo, 0, v);
      out.push(seen.length >= (warmup || 1) ? 100 * (lo + 1) / seen.length : null);
    }
    return out;
  }

  function upperBound(a, v) {
    var lo = 0, hi = a.length;
    while (lo < hi) { var mid = (lo + hi) >> 1; if (a[mid] <= v) lo = mid + 1; else hi = mid; }
    return lo;
  }

  /** 将五个日期升序序列按交集对齐。 */
  function alignSeries(input) {
    var keys = ['hs300', 'gz', 'sh', 'sz', 'zz2000'];
    var maps = {}, sets = [];
    for (var k = 0; k < keys.length; k++) {
      var key = keys[k], map = {}, set = {}, rows = input[key] || [];
      for (var i = 0; i < rows.length; i++) {
        var r = rows[i], d = String(r.d || r.date || '').slice(0, 10);
        if (!d) continue;
        map[d] = r; set[d] = true;
      }
      maps[key] = map; sets.push(set);
    }
    var dates = Object.keys(sets[0]).filter(function (d) {
      for (var j = 1; j < sets.length; j++) if (!sets[j][d]) return false;
      return true;
    }).sort();
    var out = { dates: dates };
    for (var q = 0; q < keys.length; q++) {
      var name = keys[q], c = [], v = [];
      for (var x = 0; x < dates.length; x++) {
        var row = maps[name][dates[x]];
        c.push(Number(row.c != null ? row.c : row.close));
        v.push(Number(row.v != null ? row.v : (row.amount != null ? row.amount : row.volume)));
      }
      out[name] = { c: c, v: v };
    }
    return out;
  }

  /** 计算第 i 日的四个原始因子。 */
  function rawsAt(a, i) {
    var out = { bx: null, wz: null, strength: null, volatility: null };
    if (i >= 20) {
      out.bx = a.hs300.c[i] / a.hs300.c[i - 20] - a.gz.c[i] / a.gz.c[i - 20];
      var rets = [];
      for (var j = i - 19; j <= i; j++) rets.push(a.hs300.c[j] / a.hs300.c[j - 1] - 1);
      out.volatility = sampleStdev(rets) * Math.sqrt(ANN) * 100;
    }
    out.wz = a.sh.v[i] + a.sz.v[i];
    var sum = 0;
    // 当前值是否为最近120日新高：直接与窗口最大值比较。
    var mx = -Infinity;
    for (var q = Math.max(0, i - 119); q <= i; q++) if (a.zz2000.c[q] > mx) mx = a.zz2000.c[q];
    var isHigh = a.zz2000.c[i] >= mx - 1e-9 ? 1 : 0;
    for (var t = Math.max(0, i - 19); t <= i; t++) {
      var tm = -Infinity;
      for (var u = Math.max(0, t - 119); u <= t; u++) if (a.zz2000.c[u] > tm) tm = a.zz2000.c[u];
      sum += a.zz2000.c[t] >= tm - 1e-9 ? 1 : 0;
    }
    out.strength = sum / (i + 1 < 20 ? i + 1 : 20);
    return out;
  }

  /** 构建纯因果序列；返回的 raws 与 series 一一对应。 */
  function buildSeries(input) {
    var a = alignSeries(input), n = a.dates.length;
    var raws = [], rawCols = { bx: [], wz: [], strength: [], volatility: [] };
    for (var i = 0; i < n; i++) {
      var r = rawsAt(a, i); raws.push(r);
      for (var k in rawCols) rawCols[k].push(r[k]);
    }
    var pcts = {};
    for (var j = 0; j < COMPONENTS.length; j++) {
      var cp = COMPONENTS[j];
      pcts[cp.k] = pctExpandingRight(rawCols[cp.k], FACTOR_WIN);
      if (cp.invert) pcts[cp.k] = pcts[cp.k].map(function (x) { return x == null ? null : 100 - x; });
    }
    var comp = [];
    for (var x = 0; x < n; x++) {
      var total = 0, ok = true;
      for (var y = 0; y < COMPONENTS.length; y++) {
        var c = COMPONENTS[y], p = pcts[c.k][x];
        if (p == null) { ok = false; break; }
        total += c.w * p;
      }
      comp.push(ok ? total : null);
    }
    var score = pctExpandingRight(comp, FINAL_WIN);
    var series = [];
    for (var z = 0; z < n; z++) {
      if (score[z] == null) continue;
      var parts = {};
      for (var m = 0; m < COMPONENTS.length; m++) parts[COMPONENTS[m].k] = round1(pcts[COMPONENTS[m].k][z]);
      series.push({ d: a.dates[z], v: round2(score[z]), parts: parts, raw: raws[z], comp: comp[z] });
    }
    return { series: series, raws: series.map(function (s) { return s.raw; }), aligned: a };
  }

  function zone(v) {
    if (!validNum(v)) return { lvl: -1, text: '暂无数据', hint: '历史样本积累中' };
    for (var i = 0; i < ZONES.length; i++) if (v >= ZONES[i].min) return ZONES[i];
    return ZONES[ZONES.length - 1];
  }

  function slicePeriod(series, n) {
    var s = series || [], out = n > 0 ? s.slice(Math.max(0, s.length - n)) : s.slice(0);
    while (out.length && out[0].v == null) out.shift();
    return out;
  }

  function stats(series) {
    var vs = [];
    for (var i = 0; i < series.length; i++) if (validNum(series[i].v)) vs.push(series[i].v);
    if (!vs.length) return null;
    return { n: vs.length, cur: series[series.length - 1].v, max: Math.max.apply(null, vs), min: Math.min.apply(null, vs), avg: round1(mean(vs)) };
  }

  function sig(x) { return validNum(x) ? (x === 0 ? 0 : Number(x.toPrecision(6))) : null; }
  function num(x) { return (x == null || x === '') ? null : Number(x); }

  function packSeries(series, raws) {
    return series.map(function (s, i) {
      var r = raws[i] || s.raw || {}, p = s.parts || {};
      return [s.d, sig(s.v), sig(r.bx), sig(r.wz), sig(r.strength), sig(r.volatility),
        p.bx, p.wz, p.strength, p.volatility, sig(s.comp), p.premium, sig(r.premium)];
    });
  }

  function unpackSeries(arr) {
    var series = [], raws = [];
    for (var i = 0; i < (arr || []).length; i++) {
      var row = arr[i], v4 = row.length >= 13;
      var raw = v4
        ? { bx: num(row[2]), wz: num(row[3]), strength: num(row[4]), volatility: num(row[5]), premium: num(row[12]) }
        : { bx: num(row[2]), wz: num(row[3]), strength: num(row[4]), volatility: num(row[5]), premium: null };
      var parts = v4
        ? { bx: num(row[6]), wz: num(row[7]), strength: num(row[8]), volatility: num(row[9]), premium: num(row[11]) }
        : (row.length >= 10 ? { bx: num(row[6]), wz: num(row[7]), strength: num(row[8]), volatility: num(row[9]), premium: null } : null);
      raws.push(raw);
      series.push({ d: row[0], v: num(row[1]), raw: raw, parts: parts, comp: num(row[10]) });
    }
    return { series: series, raws: raws };
  }

  var ADVICE = [
    { view: '情绪处于历史低位。低位是区域，不等于当天立即反转。', do: ['按既定计划评估分批与仓位，不因单日读数追涨杀跌。', '复核持仓逻辑和风险承受能力。'], dont: ['不要把极度恐惧当作立即见底的保证。', '不要仅凭情绪指数满仓抄底。'] },
    { view: '情绪偏冷，但尚未进入极端区域。', do: ['结合趋势、估值和自身计划控制节奏。', '保留应对继续下跌的仓位空间。'], dont: ['不要因为一天转暖就放弃原有纪律。', '不要仅凭情绪分值增加杠杆。'] },
    { view: '多空情绪相对均衡，指数本身不提供方向。', do: ['按原定计划执行，重点看基本面和趋势。', '用规则管理仓位，而不是猜测短期涨跌。'], dont: ['不要在中性区频繁交易。', '不要把情绪读数当作独立买卖信号。'] },
    { view: '市场情绪偏热，注意追高与波动放大。', do: ['复核止盈和仓位上限。', '避免在情绪高位追加高风险仓位。'], dont: ['不要加杠杆追涨。', '不要忽视已有盈利的回撤风险。'] },
    { view: '情绪处于历史高位。高位可能持续，不等于马上反转。', do: ['检查持仓集中度和止盈纪律。', '为可能出现的波动预留现金与应对空间。'], dont: ['不要仅凭情绪读数做空或清仓。', '不要在极度贪婪区盲目追涨。'] }
  ];

  function adviceOf(v) {
    if (!validNum(v)) return null;
    var z = zone(v), a = ADVICE[z.lvl];
    return { lvl: z.lvl, zone: z.text, hint: z.hint, view: a.view, do: a.do.slice(), dont: a.dont.slice(), note: '本指数是公开行情因子的情绪读数，不是价格预测，也不构成投资建议。' };
  }

  function clampThr(v, dft) { return (v == null || isNaN(v)) ? dft : Number(v); }
  function extremeEvent(prevV, curV, opts) {
    opts = opts || {};
    if (!validNum(curV) || !validNum(prevV)) return null;
    var lo = clampThr(opts.low, EXTREME.low), hi = clampThr(opts.high, EXTREME.high);
    var nowLow = curV <= lo, nowHigh = curV >= hi, wasLow = prevV <= lo, wasHigh = prevV >= hi;
    var kind = null;
    if (nowLow && !wasLow) kind = 'enter-low';
    else if (nowHigh && !wasHigh) kind = 'enter-high';
    else if (wasLow && !nowLow) kind = 'leave-low';
    else if (wasHigh && !nowHigh) kind = 'leave-high';
    if (!kind) return null;
    var names = { 'enter-low': '进入极冷', 'enter-high': '进入极热', 'leave-low': '离开极冷', 'leave-high': '离开极热' };
    return { kind: kind, dir: kind.indexOf('low') >= 0 ? 'low' : 'high', title: names[kind], prev: prevV, cur: curV };
  }

  function extremeStreak(series, opts) {
    opts = opts || {};
    var lo = clampThr(opts.low, EXTREME.low), hi = clampThr(opts.high, EXTREME.high), n = 0;
    for (var i = (series || []).length - 1; i >= 0; i--) {
      var v = series[i].v;
      if (!validNum(v)) break;
      if (v <= lo || v >= hi) n++; else break;
    }
    return n;
  }
  function isReminderDay(streak) { return streak > 1 && streak % REMIND_EVERY === 0; }

  function pulseEvent(prevV, curV, opts) {
    opts = opts || {};
    if (!validNum(prevV) || !validNum(curV)) return null;
    var drop = clampThr(opts.drop, PULSE.drop), maxV = clampThr(opts.maxV, PULSE.maxV);
    var dd = prevV - curV;
    if (dd < drop || curV >= maxV) return null;
    return { kind: 'panic-pulse', title: '恐慌脉冲', drop: dd, prev: prevV, cur: curV };
  }

  return {
    VERSION: VERSION, ALGO: ALGO, FACTOR_WIN: FACTOR_WIN, FINAL_WIN: FINAL_WIN, ANN: ANN,
    COMPONENTS: COMPONENTS, ZONES: ZONES, PERIODS: PERIODS, WIN: FACTOR_WIN, MIN_WIN: FACTOR_WIN,
    pctExpandingRight: pctExpandingRight, alignSeries: alignSeries, rawsAt: rawsAt,
    buildSeries: buildSeries, zone: zone, slicePeriod: slicePeriod, stats: stats,
    packSeries: packSeries, unpackSeries: unpackSeries, sig: sig, validNum: validNum,
    adviceOf: adviceOf, EXTREME: EXTREME, REMIND_EVERY: REMIND_EVERY,
    extremeEvent: extremeEvent, extremeStreak: extremeStreak, isReminderDay: isReminderDay,
    PULSE: PULSE, pulseEvent: pulseEvent
  };
});
