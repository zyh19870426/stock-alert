#!/usr/bin/env node
/* eslint-disable */
/**
 * A股恐贪指数 · 每日记录（公开数据独立复刻 v3）
 * 只使用截至当日的扩展历史分位，不使用全样本未来秩。
 * 用法：
 *   node fng.js             补齐新交易日；已存档日期保持不变
 *   node fng.js --backfill  按当前算法全量重算
 *   node fng.js --dry       只打印，不写文件
 *   node fng.js --report    打印最近15天
 *   node fng.js --no-push  不推送
 */
const fs = require('fs')
const path = require('path')
const core = require('./fng-core.js')
const push = require('./push.js')
const KS = require('./kline-source.js')

const DIR = __dirname
const HIST_PATH = path.join(DIR, 'fng-history.json')
const CONFIG_PATH = path.join(DIR, 'config.json')
const SYMBOLS = { hs300: 'sh000300', gz: 'sh000012', sh: 'sh000001', sz: 'sz399001', zz2000: 'sz399303' }
const FETCH_KLINE = 1600
const KEEP = 1100

async function fetchKline(symbol) {
  const j = await KS.fetchKlineJson(symbol, FETCH_KLINE)
  const node = j && j.data && j.data[symbol]
  const rows = node && (node.day || node.qfqday || node.qfq_day)
  if (!Array.isArray(rows) || !rows.length) throw new Error(symbol + ' K线无数据')
  const out = []
  for (const r of rows) {
    const d = String(r[0] || '').slice(0, 10)
    const c = Number(r[2]), v = Number(r[5])
    if (!/^\d{4}-\d{2}-\d{2}$/.test(d) || !isFinite(c) || !isFinite(v)) continue
    out.push({ d, c, v })
  }
  out.sort((a, b) => a.d.localeCompare(b.d))
  if (!out.length) throw new Error(symbol + ' K线字段异常')
  return out
}

async function fetchAll() {
  const entries = await Promise.all(Object.keys(SYMBOLS).map(async k => [k, await fetchKline(SYMBOLS[k])]))
  return Object.fromEntries(entries)
}

function loadHist() {
  try {
    const j = JSON.parse(fs.readFileSync(HIST_PATH, 'utf8'))
    if (j.v !== core.VERSION || j.algo !== core.ALGO) return { meta: j, series: [], raws: [] }
    const u = core.unpackSeries(j.days || [])
    return { meta: j, series: u.series, raws: u.raws }
  } catch (e) { return { meta: null, series: [], raws: [] } }
}

function buildFile(series, raws) {
  return {
    v: core.VERSION,
    algo: core.ALGO,
    name: 'A股恐贪指数（公开数据独立复刻）',
    note: '0-100，越大越贪婪；所有分位仅使用当日及以前数据，不使用全样本未来秩。',
    win: core.FACTOR_WIN,
    finalWin: core.FINAL_WIN,
    w: core.COMPONENTS.reduce((m, c) => (m[c.k] = c.w, m), {}),
    src: '沪深300/国债指数/上证/深证/国证2000公开日线；成交热度为指数成交字段代理',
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

  console.log('抓取五组公开指数日线 …')
  const data = await fetchAll()
  for (const k of Object.keys(SYMBOLS)) console.log('  ' + SYMBOLS[k] + ': ' + data[k].length + ' 天，' + data[k][0].d + ' ~ ' + data[k][data[k].length - 1].d)
  console.log('计算纯因果恐贪指数 …')
  const built = core.buildSeries(data)

  const frozen = {}
  if (!backfill) for (let i = 0; i < prev.series.length; i++) frozen[prev.series[i].d] = { v: prev.series[i].v, raw: prev.raws[i], parts: prev.series[i].parts, comp: prev.series[i].comp }
  const byDate = {}
  for (const s of built.series) byDate[s.d] = { v: s.v, raw: s.raw, parts: s.parts, comp: s.comp }
  for (const d in frozen) byDate[d] = frozen[d]
  const dates = Object.keys(byDate).sort()
  const keep = dates.length > KEEP ? dates.slice(dates.length - KEEP) : dates
  const series = keep.map(d => Object.assign({ d }, byDate[d]))
  const raws = series.map(s => s.raw)
  const newCount = backfill ? 0 : series.filter(s => !frozen[s.d]).length
  const last = series[series.length - 1]

  if (dry) {
    console.log('== dry 模式，不写文件 ==')
    console.log('  存档 ' + series.length + ' 天，新增 ' + newCount + ' 天；最新 ' + last.d + ' = ' + last.v.toFixed(2) + '（' + core.zone(last.v).text + '）')
    return
  }

  const out = buildFile(series, raws)
  const prevDays = prev.meta && prev.meta.days ? JSON.stringify(prev.meta.days) : ''
  if (JSON.stringify(out.days) === prevDays) {
    console.log('存档无变化：' + series.length + ' 天，最新 ' + last.d + ' = ' + last.v.toFixed(2) + '。')
    return
  }
  fs.writeFileSync(HIST_PATH, JSON.stringify(out), 'utf8')
  console.log('已写 fng-history.json：' + series.length + ' 天，' + keep[0] + ' ~ ' + last.d + '，最新 ' + last.v.toFixed(2) + '（' + core.zone(last.v).text + '）')
  if (!noPush && newCount > 0) {
    try { await maybeAlertExtreme(loadCfg(), series) } catch (e) { console.log('  提醒异常（存档已写入）：' + e.message) }
  }
}

if (require.main === module) main().catch(e => { console.error('出错: ' + (e && e.message ? e.message : e)); process.exit(1) })
module.exports = { fetchKline, fetchAll, loadHist, buildFile, extremeMessage, pulseMessage, maybeAlertExtreme, HIST_PATH, KEEP }
