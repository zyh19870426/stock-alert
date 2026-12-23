#!/usr/bin/env node
/* eslint-disable */
/**
 * A股恐贪指数 · 每日记录（韭圈五因子等权 v4）
 * 主值直接采用韭圈官方恐贪值，五因子分位/原始值取官方公开接口；
 * 已存档历史日期冻结（不回改），仅追加新交易日与补齐当日因子。
 * 用法：
 *   node fng.js             补齐新交易日
 *   node fng.js --backfill  按官方历史全量重建（仅用于口径切换/修复）
 *   node fng.js --dry       只打印，不写文件
 *   node fng.js --report    打印最近15天
 *   node fng.js --no-push  不推送
 */
const fs = require('fs')
const path = require('path')
const core = require('./fng-core.js')
const push = require('./push.js')

const DIR = __dirname
const HIST_PATH = path.join(DIR, 'fng-history.json')
const CONFIG_PATH = path.join(DIR, 'config.json')
const OFFICIAL_URL = 'https://ai2.jiucaishuo.com/api/fear-greed'
const KEEP = 1600
const CLOSE_HM = '15:05'   // 北京时间收盘定盘闸门：盘中严禁写当日
const FACTOR_KEYS = ['volatility', 'bx', 'premium', 'wz', 'strength']
const MAX_DAILY_JUMP = 55  // 官方历史单日最大 |Δ|=50.25（2026-02-02），留安全余量

function bjClock() {
  const parts = new Intl.DateTimeFormat('en-GB', {
    timeZone: 'Asia/Shanghai', hourCycle: 'h23',
    year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit'
  }).formatToParts(new Date())
  const g = t => (parts.find(p => p.type === t) || {}).value || ''
  return { date: g('year') + '-' + g('month') + '-' + g('day'), hm: g('hour') + ':' + g('minute') }
}
function shouldSkipIntraday(clk, lastDataDay) {
  return clk.date === lastDataDay && clk.hm < CLOSE_HM
}

async function fetchOfficial() {
  const ctl = new AbortController()
  const timer = setTimeout(() => ctl.abort(), 20000)
  try {
    const r = await fetch(OFFICIAL_URL, {
      signal: ctl.signal,
      headers: { 'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)', 'Referer': 'https://funddb.cn/' }
    })
    if (!r.ok) throw new Error('官方接口 HTTP ' + r.status)
    return await r.json()
  } finally { clearTimeout(timer) }
}

function validateOfficial(j, clk) {
  if (!j || !/^\d{4}-\d{2}-\d{2}$/.test(j.date || '')) throw new Error('官方接口返回日期异常')
  if (j.date > clk.date) throw new Error('官方接口日期超前：' + j.date)
  if (typeof j.value !== 'number' || j.value < 0 || j.value > 100) throw new Error('官方恐贪值异常：' + j.value)
  if (!Array.isArray(j.history) || j.history.length < 100) throw new Error('官方历史序列异常')
  if (j.history[j.history.length - 1].date !== j.date || Math.abs(j.history[j.history.length - 1].value - j.value) > 0.01) {
    throw new Error('官方历史末条与主值不一致')
  }
  if (!Array.isArray(j.factors) || j.factors.length !== 5) throw new Error('官方因子数不是 5：' + (j.factors || []).length)
  for (const k of FACTOR_KEYS) {
    const f = j.factors.find(x => x.key === k)
    if (!f || !Array.isArray(f.series) || !f.series.length) throw new Error('官方因子缺失：' + k)
    const last = f.series[f.series.length - 1]
    if (last.date !== j.date || typeof last.pct_all !== 'number' || last.pct_all < 0 || last.pct_all > 100) {
      throw new Error('官方因子末条异常：' + k)
    }
  }
  const h = j.history
  const prev = h[h.length - 2]
  if (prev && Math.abs(j.value - prev.value) > MAX_DAILY_JUMP) {
    throw new Error('官方单日跳变超阈值：' + prev.value + ' → ' + j.value)
  }
  return true
}

function loadHist() {
  try {
    const j = JSON.parse(fs.readFileSync(HIST_PATH, 'utf8'))
    if (j.v !== core.VERSION || j.algo !== core.ALGO) return { meta: j, series: [], raws: [] }
    const u = core.unpackSeries(j.days || [])
    return { meta: j, series: u.series, raws: u.raws }
  } catch (e) { return { meta: null, series: [], raws: [] } }
}

function buildFile(series, raws, officialDate) {
  return {
    v: core.VERSION,
    algo: core.ALGO,
    name: 'A股恐贪指数（韭圈五因子等权口径）',
    note: '0-100，越大越贪婪；主值与五因子分位来自韭圈公开接口，已存档历史日期冻结不回改。',
    w: core.COMPONENTS.reduce((m, c) => (m[c.k] = c.w, m), {}),
    src: '韭圈公开恐贪接口 /api/fear-greed（50ETF期权波动率、股债回报差、IF次月升贴水、两市成交额、创新高占比，等权）',
    officialDate,
    updated: new Date().toLocaleString('sv-SE', { timeZone: 'Asia/Shanghai' }).replace(' ', 'T') + '+08:00',
    days: core.packSeries(series, raws)
  }
}

function loadCfg() {
  try { return JSON.parse(fs.readFileSync(CONFIG_PATH, 'utf8')) } catch (e) { return {} }
}
function extremeOpts(cfg) { const a = (cfg && cfg.fngAlert) || {}; return { low: a.low, high: a.high } }

function extremeMessage(ev, cur, streak, day) {
  const adv = core.adviceOf(cur), z = core.zone(cur)
  const head = (day && day.d ? day.d + '  ' : '') + '恐贪 ' + cur.toFixed(1) + '（' + z.text + '）'
  if (ev && ev.kind === 'enter-low') return { title: '情绪进入极冷区：恐贪 ' + cur.toFixed(1), body: [head, '', adv.view, '', '注意：低位是区域，不等于当天立即反转。', '该做的：' + adv.do[0], '别做的：' + adv.dont[0]].join('\n') }
  if (ev && ev.kind === 'enter-high') return { title: '情绪进入极热区：恐贪 ' + cur.toFixed(1), body: [head, '', adv.view, '', '注意：高位也可能持续，不等于马上反转。', '该做的：' + adv.do[0], '别做的：' + adv.dont[0]].join('\n') }
  if (ev && ev.kind === 'leave-low') return { title: '情绪离开极冷区：恐贪 ' + cur.toFixed(1), body: [head, '', '读数已离开极冷区，仅表示情绪变化，不构成立即上涨的保证。', '按既定计划执行，避免单日追涨。'].join('\n') }
  if (ev && ev.kind === 'leave-high') return { title: '情绪离开极热区：恐贪 ' + cur.toFixed(1), body: [head, '', '读数已离开极热区，仅表示情绪变化，不构成立即下跌的保证。', '继续执行仓位与止盈纪律。'].join('\n') }
  const low = cur <= core.EXTREME.low
  return { title: (low ? '极冷区持续第 ' : '极热区持续第 ') + streak + ' 个交易日：恐贪 ' + cur.toFixed(1), body: [head, '', '情绪已在' + (low ? '极冷' : '极热') + '区连续 ' + streak + ' 个交易日。', '极端读数可能持续，请按既定规则管理仓位。'].join('\n') }
}

function pulseMessage(pe, day) {
  const head = (day && day.d ? day.d + '  ' : '') + '恐贪 ' + pe.prev.toFixed(1) + ' → ' + pe.cur.toFixed(1) + '（' + core.zone(pe.cur).text + '）'
  return { title: '恐慌脉冲：恐贪单日 -' + pe.drop.toFixed(1) + ' 分至 ' + pe.cur.toFixed(1), body: [head, '', '单日读数下降较多且仍处恐惧区。该提示只描述变化，不代表已见底。', '先复核趋势与风险，再按既定计划执行。'].join('\n') }
}

async function maybeAlertExtreme(cfg, series) {
  if (series.length < 2) return null
  const opts = extremeOpts(cfg), last = series[series.length - 1], prev = series[series.length - 2]
  const ev = core.extremeEvent(prev.v, last.v, opts), streak = core.extremeStreak(series, opts)
  let msg = null
  if (ev) msg = extremeMessage(ev, last.v, streak, last)
  else if (core.isReminderDay(streak)) msg = extremeMessage(null, last.v, streak, last)
  else if (!cfg.fngAlert || cfg.fngAlert.pulse !== false) {
    const pe = core.pulseEvent(prev.v, last.v)
    if (pe) msg = pulseMessage(pe, last)
  }
  if (!msg) return null
  const r = await push.push(cfg, msg.title, msg.body)
  if (!r.ok) { console.log('  提醒推送失败：' + r.errors.join(' / ')); return { pushed: false, errors: r.errors } }
  console.log('  已推送提醒（via ' + r.via + '）：' + msg.title)
  return { pushed: true, via: r.via, title: msg.title }
}

/** 把官方因子分位整理成贪婪方向 0-100 分与原始读数 */
function factorMaps(j) {
  const parts = {}, raws = {}
  for (const f of j.factors) {
    for (const r of f.series) {
      if (!/^\d{4}-\d{2}-\d{2}$/.test(r.date || '')) continue
      if (!parts[r.date]) { parts[r.date] = {}; raws[r.date] = {} }
      parts[r.date][f.key] = f.key === 'volatility' ? (100 - r.pct_all) : r.pct_all
      raws[r.date][f.key] = r.value
    }
  }
  return { parts, raws }
}

async function main() {
  const backfill = process.argv.includes('--backfill')
  const dry = process.argv.includes('--dry')
  const onlyReport = process.argv.includes('--report')
  const noPush = process.argv.includes('--no-push')
  const prev = loadHist()

  if (onlyReport && prev.series.length) {
    console.log('最近 ' + Math.min(15, prev.series.length) + ' 个交易日：')
    for (const s of prev.series.slice(-15)) console.log('  ' + s.d + '  ' + (s.v == null ? '—' : s.v.toFixed(2)) + '  ' + core.zone(s.v).text)
    return
  }

  console.log('抓取韭圈官方恐贪接口 …')
  const j = await fetchOfficial()
  const clk = bjClock()
  validateOfficial(j, clk)
  console.log('  官方日期 ' + j.date + '，恐贪 ' + j.value + '（' + core.zone(j.value).text + '），历史 ' + j.history.length + ' 天，五因子各 ' + j.factors[0].series.length + ' 天')

  // 收盘闸门：官方日期是今天且未到 15:05 ⇒ 盘中，严禁写存档
  if (shouldSkipIntraday(clk, j.date)) {
    console.log('[gate] SKIP 盘中未定盘：dataDate=' + j.date + ' 北京现时 ' + clk.hm + ' < ' + CLOSE_HM + '，不写存档')
    return
  }

  const { parts, raws } = factorMaps(j)
  const oldByDate = {}
  for (let i = 0; i < prev.series.length; i++) oldByDate[prev.series[i].d] = { v: prev.series[i].v, parts: prev.series[i].parts, raw: prev.raws[i], comp: prev.series[i].comp }

  const byDate = {}
  for (const h of j.history) {
    const d = h.date, old = oldByDate[d]
    // 已存档历史日期冻结；仅新日期或「今天」允许写入/覆盖（官方可能修正当日初值）
    if (old && !backfill && d !== clk.date) {
      byDate[d] = { v: old.v, parts: parts[d] || old.parts, raw: raws[d] || old.raw, comp: old.comp }
    } else {
      const p = parts[d] || null, r = raws[d] || null
      const comp = p ? FACTOR_KEYS.reduce((s, k) => s + core.COMPONENTS.find(c => c.k === k).w * (p[k] == null ? 50 : p[k]), 0) : null
      byDate[d] = { v: h.value, parts: p, raw: r, comp }
    }
  }
  const dates = Object.keys(byDate).sort()
  const keep = dates.length > KEEP ? dates.slice(dates.length - KEEP) : dates
  const series = keep.map(d => Object.assign({ d }, byDate[d]))
  const outRaws = series.map(s => s.raw || {})
  const newDayCount = backfill ? 0 : series.filter(s => !oldByDate[s.d]).length
  const last = series[series.length - 1]

  if (dry) {
    console.log('== dry 模式，不写文件 ==')
    console.log('  存档 ' + series.length + ' 天，新增 ' + newDayCount + ' 天；最新 ' + last.d + ' = ' + last.v.toFixed(2) + '（' + core.zone(last.v).text + '）')
    return
  }

  const out = buildFile(series, outRaws, j.date)
  const prevDays = prev.meta && prev.meta.days ? JSON.stringify(prev.meta.days) : ''
  if (JSON.stringify(out.days) === prevDays) {
    console.log('存档无变化：' + series.length + ' 天，最新 ' + last.d + ' = ' + last.v.toFixed(2) + '。')
    return
  }
  fs.writeFileSync(HIST_PATH, JSON.stringify(out), 'utf8')
  console.log('已写 fng-history.json：' + series.length + ' 天，' + keep[0] + ' ~ ' + last.d + '，最新 ' + last.v.toFixed(2) + '（' + core.zone(last.v).text + '）')
  if (!noPush && newDayCount > 0) {
    try { await maybeAlertExtreme(loadCfg(), series) } catch (e) { console.log('  提醒异常（存档已写入）：' + e.message) }
  }
}

if (require.main === module) main().catch(e => { console.error('出错: ' + (e && e.message ? e.message : e)); process.exit(1) })
module.exports = { fetchOfficial, validateOfficial, factorMaps, loadHist, buildFile, extremeMessage, pulseMessage, maybeAlertExtreme, HIST_PATH, KEEP, bjClock, CLOSE_HM, shouldSkipIntraday }
