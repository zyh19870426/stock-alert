#!/usr/bin/env node
/* ============================================================
 * ESP-V1 云端每日信号（GitHub Actions，不依赖本地电脑）
 *
 * 定位：**兜底事实层**，不是实盘对账单。
 *   - 实盘（QMT）有数据的日子，页面一律用实盘真值
 *   - 实盘没同步的日子，页面显示本脚本算的「当日事实统计 + 首板候选」
 *
 * 能力边界（2026-12-02 实测钉死，不要试图越过）：
 *   1) 涨停家数、炸板家数、首板名单 —— 与东财涨停池交集 98%，可用
 *   2) 首板 5 日溢价 premLag —— 与实盘差 0.0~0.3pp，可用
 *   3) 10 日炸板率 zbMa —— 与实盘差 3~7pp，**不可用于放行/拦截判定**（只给参考值）
 *   4) 再封率 yz 的 80% 分位阈值 —— 与实盘差 2.5pp，**不可用于判定**
 *   原因：QMT 本体闸门建立在「整数分 + 已剔 ST」的私有库上，公开数据无法逐位复刻。
 *
 * 输入：espv1-daily/data/espv1-hist.json（历史序列，build-history.js 生成后每日追加）
 * 输出：espv1-daily/data/signal.json
 * 用法：node build-espv1-signal.js
 * ============================================================ */
'use strict'
const fs = require('fs')
const path = require('path')
const https = require('https')
const em = require('./em-resilient')

const DIR = path.join(__dirname, 'espv1-daily', 'data')
const HIST = path.join(DIR, 'espv1-hist.json')
const OUT = path.join(DIR, 'signal.json')
const KEEP = 340

/* ---------- 口径（与 build-history.js 同一份，改一处必须同步） ---------- */
function limitPct(code) {
  const c = String(code)
  if (c.slice(0, 3) === '300' || c.slice(0, 3) === '301' || c.slice(0, 3) === '302') return 0.20
  if (c.slice(0, 3) === '688' || c.slice(0, 3) === '689') return 0.20
  if (c[0] === '8' || c[0] === '4') return 0.30
  return 0.10
}
function jsround(x) { return Math.floor(x + 0.5) }
function limitUpCents(code, pc) { return jsround(pc * (1 + limitPct(code))) }
function isWeekend(d) { const w = new Date(d + 'T00:00:00Z').getUTCDay(); return w === 0 || w === 6 }

/* ---------- 东财日K（算 amtRatio / 首板溢价结算） ---------- */
const EM_HOSTS = ['push2test.eastmoney.com', 'push2test1.eastmoney.com', 'push2wtest.eastmoney.com',
  'push2delaytest.eastmoney.com', 'push2web.eastmoney.com', 'push2his.eastmoney.com']
function httpGet(url, ms) {
  return new Promise(res => {
    const rq = https.get(url, { timeout: ms || 12000, headers: { 'User-Agent': 'Mozilla/5.0', Referer: 'https://quote.eastmoney.com/' } }, s => {
      const c = []; s.on('data', d => c.push(d)); s.on('end', () => res(Buffer.concat(c).toString('utf8')))
    })
    rq.on('error', () => res(null))
    rq.setTimeout(ms || 12000, () => { rq.destroy(); res(null) })
  })
}
async function dayK(code, from, to) {
  const secid = (/^(6|9)/.test(code) ? '1.' : '0.') + code
  const q = '/api/qt/stock/kline/get?secid=' + secid +
    '&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57&klt=101&fqt=1&beg=' +
    from.replace(/-/g, '') + '&end=' + to.replace(/-/g, '')
  for (let a = 0; a < 2; a++) {
    for (const h of EM_HOSTS) {
      const t = await httpGet('https://' + h + q)
      try {
        const kl = (JSON.parse(t).data || {}).klines || []
        if (kl.length) return kl.map(line => {
          const f = line.split(',')
          return { d: f[0], o: +f[1], c: +f[2], h: +f[3], l: +f[4], v: +f[5], amt: +f[6] }
        })
      } catch (e) {}
    }
    await new Promise(r => setTimeout(r, 400))
  }
  return null
}
async function pool(items, n, fn) {
  let i = 0
  await Promise.all(new Array(n).fill(0).map(async () => { while (i < items.length) { const k = i++; await fn(items[k]) } }))
}

function dstr(off) {
  const t = new Date(Date.now() + 8 * 3600 * 1000 - (off || 0) * 86400000)
  return t.toISOString().slice(0, 10)
}

;(async() => {
  const t0 = Date.now()

  /* ---------- 0. 三道闸门（2026-12-02 加，防止写出「假当天」数据） ----------
   * 这个脚本现在被 hourly workflow 每小时调一次，所以必须自己判断该不该算：
   *   A. 非交易日（周末/节假日）→ 快照是上一交易日的收盘，写进去会变成「今天」的假数据
   *   B. 当天还没收盘（北京 < 15:05）→ 盘中快照会写出 zt=50 这种半场数字，收盘变成 87
   *   C. 当天已经算过（signal.date 已 = 今天且生成于收盘后）→ 幂等跳过，避免每小时重复提交
   * 需要盘中/回溯强制算：ESP_SIGNAL_FORCE=1
   * 判定用 trade-day.js（唯一真源），拿不到状态时 fail-open 继续算（宁可多跑，不漏当天）。 */
  const FORCE = process.env.ESP_SIGNAL_FORCE === '1'
  if (!FORCE) {
    const TD = require('./trade-day.js')
    let g = null
    try { g = await TD.gate() } catch (e) { console.log('交易日判定失败（fail-open）:', e.message) }
    if (g && g.isTrading === false) {
      console.log('非交易日（' + TD.describe(g) + '），跳过，不写盘')
      return
    }
    const bj = new Date(Date.now() + 8 * 3600 * 1000)
    const hhmm = bj.getUTCHours() * 60 + bj.getUTCMinutes()
    if (hhmm < 15 * 60 + 5) {
      console.log('尚未收盘（北京 ' + bj.toISOString().slice(11, 16) + '），跳过')
      return
    }
    try {
      const prev = JSON.parse(fs.readFileSync(OUT, 'utf8'))
      if (prev && prev.date === dstr(0) && prev.generatedAt) {
        const pg = new Date(new Date(prev.generatedAt).getTime() + 8 * 3600 * 1000)
        const pgMin = pg.getUTCHours() * 60 + pg.getUTCMinutes()
        if (pgMin >= 15 * 60 + 5) {
          console.log('今日 ' + prev.date + ' 已于 ' + pg.toISOString().slice(11, 16) + ' 构建过，跳过')
          return
        }
      }
    } catch (e) { /* 没有旧文件 = 首次，继续 */ }
  }

  /* ---------- 1. 全市场快照（东财 clist，价格单位：分） ---------- */
  const r = await em.clistAll('m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23',
    'f2,f3,f5,f6,f12,f14,f15,f16,f17,f18')
  const all = r.list
  if (!all || all.length < 3000) throw new Error('快照不完整，只有 ' + (all || []).length + ' 条，拒绝写出')
  console.log('快照', all.length, '条 host=' + r.host, '用时', Date.now() - t0, 'ms')

  const today = dstr(0)
  let touch = 0, sealed = 0, broken = 0
  const ztList = [], brokenList = [], firstBoardRaw = []
  for (const x of all) {
    const code = String(x.f12 || '')
    if (!/^(60|00|30|68)/.test(code)) continue
    const pc = +x.f18, hi = +x.f15, cl = +x.f2
    if (!(pc > 0 && hi > 0 && cl > 0)) continue
    const pct = limitPct(code)
    const L = limitUpCents(code, pc)
    const ratio = cl / pc - 1
    const okSealed = Math.abs(cl - L) <= 1 && ratio <= pct + 0.006
    if (okSealed) ztList.push({ code, name: x.f14, amt: +x.f6, chg: ratio })
    if (code.startsWith('60') || code.startsWith('00')) {
      if (hi >= L - 1) { touch++; if (okSealed) sealed++; else { broken++; brokenList.push({ code, name: x.f14 }) } }
    }
  }
  const zb = touch ? broken / touch : null
  console.log('触板', touch, '封住', sealed, '炸板', broken, '炸板率', zb == null ? 'NA' : (zb * 100).toFixed(2) + '%')

  /* ---------- 2. 读历史序列 ---------- */
  let hist = { series: [] }
  try { hist = JSON.parse(fs.readFileSync(HIST, 'utf8')) } catch (e) { console.warn('历史序列缺失，将以今日为起点') }
  const series = (hist.series || []).filter(x => x.d < today)   // 去掉可能存在的当天旧值

  /* ---------- 3. 首板判定（用历史里最近一个交易日的涨停名单） ---------- */
  const lastZt = new Set((series.length ? series[series.length - 1].zt : []) || [])
  const firstBoards = ztList.filter(z => (z.code.startsWith('60') || z.code.startsWith('00')) && !lastZt.has(z.code))
  console.log('涨停', ztList.length, '其中主板首板', firstBoards.length)

  /* ---------- 4. 候选：首板 + 成交额 >= 5000 万 + amtRatio 1.5~10 + 按 amtRatio 降序 ---------- */
  const candidates = firstBoards.filter(z => z.amt >= 5e7)
  const withRatio = []
  await pool(candidates.slice(0, 60), 8, async c => {
    const bars = await dayK(c.code, dstr(12), today)
    if (!bars) return
    const clean = bars.filter(b => !isWeekend(b.d) && b.v > 0)
    if (clean.length < 3) return
    const now = clean[clean.length - 1]
    const prev = clean.slice(-6, -1)
    if (!prev.length) return
    const avg = prev.reduce((s, b) => s + b.c * b.v, 0) / prev.length
    if (!(avg > 0)) return
    c.amtRatio = +((now.c * now.v) / avg).toFixed(2)
  })
  for (const c of candidates) if (c.amtRatio != null) withRatio.push(c)
  const picks = withRatio
    .filter(c => c.amtRatio >= 1.5 && c.amtRatio <= 10)
    .sort((a, b) => b.amtRatio - a.amtRatio)
    .slice(0, 3)
    .map((c, i) => ({ rank: i + 1, code: c.code, name: c.name, amtRatio: c.amtRatio, amountWan: Math.round(c.amt / 1e4), chg: +(c.chg * 100).toFixed(2) }))

  /* ---------- 5. 再封率（昨日涨停 → 今日封住比例） ---------- */
  const todayZtSet = new Set(ztList.map(z => z.code))
  let yzHit = 0, yzTot = 0
  for (const code of lastZt) { yzTot++; if (todayZtSet.has(code)) yzHit++ }
  const yz = yzTot ? yzHit / yzTot : null

  /* ---------- 6. 参考闸门值（只做展示，不产生「买/不卖」结论） ---------- */
  const cur = { d: today, zb, prem: null, yz, zt: ztList.map(z => z.code) }
  const merged = series.concat([cur])
  function ma(arr) { const v = arr.filter(x => x != null); return v.length ? v.reduce((a, b) => a + b, 0) / v.length : null }
  const tail = merged.slice(-1)[0]
  const zbWin = merged.slice(-10).map(x => x.zb)
  const pmWin = merged.slice(-15, -5).map(x => x.prem)
  const yzWin = merged.slice(-250, -1).map(x => x.yz).filter(x => x != null).sort((a, b) => a - b)
  const yzThr = yzWin.length ? yzWin[Math.floor(yzWin.length * 0.8)] : null

  const signal = {
    generatedAt: new Date().toISOString(),
    date: today,
    source: 'cloud',
    host: r.host,
    universe: all.length,
    stats: {
      ztAll: ztList.length, ztMain: ztList.filter(z => /^(60|00)/.test(z.code)).length,
      touch, sealed, broken, zb
    },
    gateRef: {
      zbMa: ma(zbWin), premLag: ma(pmWin), yz, yzThr, yzSamples: yzWin.length,
      note: '云端复算：zbMa 与实盘差 3~7pp、yz 阈值差约 2.5pp，仅作参考，判定以 QMT 实盘为准'
    },
    picks,
    picksNote: picks.length ? '云端按首板+额≥5000万+量比1.5~10 筛出，QMT 实盘可能因龙虎榜/创业板限 1 只等条件不同而不同'
      : '云端未筛出符合条件的主板首板（成交额不足 5000 万或量比不在 1.5~10）',
    caliber: '涨停=收盘价达涨停价±1分；触板=最高价达涨停价±1分；炸板=触板未封；首板=今日封住且昨日未涨停；量比=今日(收×量)/前5日均值'
  }

  /* ---------- 7. 追加当日到历史序列并落盘 ---------- */
  const newSeries = merged.slice(-KEEP)
  fs.mkdirSync(DIR, { recursive: true })
  atomic(HIST, Object.assign({}, hist, { updatedAt: new Date().toISOString(), series: newSeries }))
  atomic(OUT, signal)
  console.log('OK signal.json  zt=' + signal.stats.ztAll + ' picks=' + picks.length +
    ' zbMa=' + (signal.gateRef.zbMa == null ? 'NA' : (signal.gateRef.zbMa * 100).toFixed(2) + '%') +
    ' 用时 ' + ((Date.now() - t0) / 1000).toFixed(1) + 's')
})().catch(e => { console.error('失败:', e.stack || e.message); process.exit(1) })

function atomic(file, obj) {
  const tmp = file + '.tmp'
  fs.writeFileSync(tmp, JSON.stringify(obj), 'utf8')
  fs.renameSync(tmp, file)
}
