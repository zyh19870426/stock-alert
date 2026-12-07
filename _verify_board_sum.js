/* 口径验证（本机可跑，datacenter-web 不被封）：
 * 问题——「板块主力净流入」能不能由 datacenter-web 的
 *   Σ(成员股当日 PRIME_INFLOW) 算出来，与 push2 的板块 f62 等价？
 * 若能，palette 就只剩一个源（datacenter，另一套风控域），彻底不需要 push2his 的
 * 362 次 daykline（实测成功率仅 4%）。若不能，就必须老实承认做不到，不许蒙。
 *
 * 做法：取 2026-12-07 的存档板块榜（push2delay clist，可信）当基准，
 * 用 datacenter 的成分表 + 个股主力净额本地求和，逐板块比对。
 * 跑法：node _verify_board_sum.js [日期 YYYY-MM-DD]
 */
'use strict'
const https = require('https')
const fs = require('fs')
const UA = { 'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)', 'Referer': 'https://data.eastmoney.com/' }
const DATE = process.argv[2] || '2026-12-07'
const DC = 'https://datacenter-web.eastmoney.com/api/data/v1/get?'
const q = o => Object.keys(o).map(k => encodeURIComponent(k) + '=' + encodeURIComponent(o[k])).join('&')
const sleep = ms => new Promise(r => setTimeout(r, ms))

function get(url, ms) {
  return new Promise((res, rej) => {
    const req = https.get(url, { headers: UA, timeout: ms || 30000 }, r => {
      if (r.statusCode !== 200) { r.resume(); return rej(new Error('HTTP ' + r.statusCode)) }
      let b = ''
      r.setEncoding('utf8')
      r.on('data', d => (b += d))
      r.on('end', () => { try { res(JSON.parse(b)) } catch (e) { rej(new Error('非JSON')) } })
    })
    req.on('timeout', () => { req.destroy(); rej(new Error('超时')) })
    req.on('error', e => rej(e))
  })
}

async function members() {
  const map = {}, seen = {}
  let raw = 0, total = 0
  for (let pn = 1; pn <= 80; pn++) {
    const j = await get(DC + q({
      reportName: 'RPT_BOARD_CONSTITUENT', columns: 'BOARD_CODE_BK,SECURITY_CODE,IS_VALID',
      pageSize: 2000, pageNumber: pn, sortColumns: 'BOARD_CODE_BK,SECURITY_CODE', sortTypes: '1,1',
      source: 'WEB', client: 'WEB'
    }))
    const r = j && j.result, d = (r && r.data) || []
    if (!d.length) break
    total = Number(r.count) || 0
    for (const x of d) {
      raw++
      if (String(x.IS_VALID) !== '1') continue
      const k = x.BOARD_CODE_BK + '#' + x.SECURITY_CODE
      if (seen[k]) continue
      seen[k] = 1
      ;(map[x.BOARD_CODE_BK] = map[x.BOARD_CODE_BK] || []).push(x.SECURITY_CODE)
    }
    if (raw >= total) break
    await sleep(300)
  }
  console.log('成分：' + raw + '/' + total + ' 行，' + Object.keys(map).length + ' 个板块')
  return map
}

async function stockFlow(date) {
  const rows = {}
  let raw = 0, total = 0
  for (let pn = 1; pn <= 30; pn++) {
    const j = await get(DC + q({
      reportName: 'RPT_DMSK_TS_STOCKNEW', columns: 'SECURITY_CODE,PRIME_INFLOW',
      pageSize: 500, pageNumber: pn, filter: "(TRADE_DATE='" + date + "')",
      sortColumns: 'SECURITY_CODE', sortTypes: 1, source: 'WEB', client: 'WEB'
    }))
    const r = j && j.result, d = (r && r.data) || []
    if (!d.length) {
      if (pn === 1) return null
      break
    }
    total = Number(r.count) || 0
    for (const x of d) {
      raw++
      rows[x.SECURITY_CODE] = Number(x.PRIME_INFLOW) || 0
    }
    if (raw >= total) break
    await sleep(200)
  }
  console.log('个股主力（' + date + '）：' + raw + '/' + total + ' 只')
  return rows
}

;(async () => {
  const hist = JSON.parse(fs.readFileSync('./flow-history.json', 'utf8'))
  const day = hist.days.filter(d => d.d === DATE).pop()
  if (!day) throw new Error('存档里没有 ' + DATE)
  const mem = await members()
  const sf = await stockFlow(DATE)
  if (!sf) throw new Error(DATE + ' 的个股主力为空（可能非交易日或报表未出）')

  /* 板块求和（元 → 万元，与存档同单位） */
  const sum = {}
  for (const bk of Object.keys(mem)) {
    let s = 0, n = 0
    for (const cd of mem[bk]) { if (sf[cd] !== undefined) { s += sf[cd]; n++ } }
    sum[bk] = [Math.round(s / 1e4), n]
  }

  for (const [label, group, type] of [['行业', day.ind, 'ind'], ['概念', day.con, 'con']]) {
    const rows = []
    for (const bk of Object.keys(group)) {
      if (!sum[bk]) continue
      const arch = group[bk][1]                 /* 存档值：万元 */
      const calc = sum[bk][0]
      const diff = calc - arch
      rows.push({ bk, name: group[bk][0], arch, calc, diff, rel: arch ? Math.abs(diff) / Math.max(1, Math.abs(arch)) : null, n: sum[bk][1] })
    }
    rows.sort((a, b) => Math.abs(b.calc) - Math.abs(a.calc))
    const near = rows.filter(r => r.rel !== null && r.rel < 0.02).length
    const mid = rows.filter(r => r.rel !== null && r.rel < 0.10).length
    console.log('\n== ' + label + '：可比 ' + rows.length + ' 个板块（存档 ' + Object.keys(group).length + '）')
    console.log('   |差|<2% : ' + near + ' (' + (near * 100 / rows.length).toFixed(1) + '%)   <10% : ' +
      mid + ' (' + (mid * 100 / rows.length).toFixed(1) + '%)')
    console.log('   按金额最大的 8 个：')
    for (const r of rows.slice(0, 8)) {
      console.log('   ' + r.bk + ' ' + String(r.name).padEnd(8) + ' 存档 ' + String(r.arch).padStart(9) +
        ' 算得 ' + String(r.calc).padStart(9) + ' 差 ' + String(r.diff).padStart(9) +
        (r.rel === null ? '' : ' (' + (r.rel * 100).toFixed(1) + '%)') + ' 成分内 ' + r.n + ' 只')
    }
    const bad = rows.filter(r => Math.abs(r.arch) > 100000 && (r.rel === null || r.rel > 0.2))
    if (bad.length) {
      console.log('   偏差 >20% 且金额>10亿 的 ' + bad.length + ' 个（最多列 5）：')
      for (const r of bad.slice(0, 5)) console.log('   ' + r.bk + ' ' + r.name + ' 存档 ' + r.arch + ' 算得 ' + r.calc)
    }
  }
})().catch(e => { console.error('FATAL', e.message); process.exit(1) })
