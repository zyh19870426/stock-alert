#!/usr/bin/env node
/* sector-trend-build.js — 板块涨跌幅走势 · 云端快照（2026-12-26 新增）
 *
 * 为什么需要：控制台「板块涨跌幅走势」页原来由浏览器直连同花顺行业K线 JSONP
 *   https://d.10jqka.com.cn/v6/line/48_<code>/01/<year>.js
 * 2026-12-26 实测同花顺加了 Referer 白名单：带自家域 Referer 返回 200 JS；
 *   无 Referer / 带本站 Referer 一律 403 HTML ⇒ 浏览器 ORB 拦截 ⇒ 整页无数据。
 * 浏览器无法伪造 Referer，所以改由 Actions 服务端（带同花顺自家 Referer）抓取，
 *   产出 sector-trend.json 提交到仓库根；页面多源按 meta.updated 取最新。
 *
 * 数据：同花顺 55 个行业指数（881xxx，与 console.html ST_GROUPS 一一对应）日K收盘价，
 *   口径与页面原直连完全一致（f[4]=收盘）。合并 last.js(140根，含当日盘中) + 年份文件。
 * 输出：{meta:{as_of,updated,fp,rows,codes}, dates:["YYYYMMDD"…升序], codes:{code:[close|null…]}}
 *   所有代码按统一交易日历对齐；缺失=null。只保留最近 MAX_ROWS 个交易日（5年档=1215）。
 * 幂等：meta.fp = 内容哈希；与既有文件相同则不重写（git diff 为空 ⇒ 不产生提交）。
 * 失败策略：任一代码取不到数据/最新日期落后全局最新 → 显式 exit 1，不写半成品。
 */
'use strict'
const http = require('http')
const https = require('https')
const fs = require('fs')
const path = require('path')
const crypto = require('crypto')

const OUT = path.join(__dirname, 'sector-trend.json')
const MAX_ROWS = 1240          // 5年档 ST.days=1215，留 25 根缓冲
const YEARS_BACK = 6           // 取 当前年 + 前 6 年 = 7 个年份文件（多取一年防年初跨年）
const CONCURRENCY = 1          // 同花顺对突发并发会 403（实测并发 6 立刻限流），串行慢一点更稳
const GAP_MS = 420             // 每次请求后间隔（≈1.2 req/s，全量约 6 分钟）
const BASE = process.env.SECTOR_TREND_BASE || 'https://d.10jqka.com.cn'   // 本地调试可指到回环代理
const UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
const REFERER = 'https://stock.10jqka.com.cn/'

/* 必须与 console.html ST_GROUPS 中出现过的代码集合一致（_tests/sector-trend-test.js 会校验） */
const CODES = [
  '881121', '881273', '881133', '881134', '881124', '881122', '881272', '881130', '881271', '881129',
  '881162', '881279', '881281', '881267', '881145', '881146', '881278', '881155', '881157', '881156',
  '881283', '881166', '881276', '881168', '881169', '881170', '881114', '881140', '881142', '881144',
  '881175', '881143', '881141', '881125', '881126', '881128', '881153', '881105', '881112', '881108',
  '881109', '881265', '881266', '881264', '881117', '881118', '881268', '881171', '881277', '881275',
  '881164', '881274', '881131', '881173', '881132'
]

function log(m) { console.log(new Date().toISOString().slice(11, 19) + ' ' + m) }
const sleep = ms => new Promise(r => setTimeout(r, ms))

function httpGetText(url, timeout) {
  return new Promise((res, rej) => {
    const isHttp = /^http:///////.test(url)
    const mod = isHttp ? http : https
    const req = mod.get(url, {
      timeout: timeout || 15000,
      family: 4,   /* runner 无 IPv6 */
      headers: { 'User-Agent': UA, Referer: REFERER, Accept: '*/*' }
    }, r => {
      if (r.statusCode !== 200) {
        r.resume()
        return rej(new Error('HTTP ' + r.statusCode + ' ' + url.replace(/^https?:\/\/[^/]+/, '')))
      }
      let b = ''
      r.setEncoding('utf8')
      r.on('data', c => { b += c })
      r.on('end', () => res(b))
    })
    req.on('timeout', () => { req.destroy(new Error('timeout ' + url.replace(/^https?:\/\/[^/]+/, ''))) })
    req.on('error', rej)
  })
}

/* 解析 JSONP：quotebridge_v6_line_48_xxx_01_last({...}) */
function parseJsonp(s) {
  const i = s.indexOf('('), j = s.lastIndexOf(')')
  if (i < 0 || j <= i) throw new Error('非 JSONP 响应')
  return JSON.parse(s.slice(i + 1, j))
}

/* data: "20260604,16771.899,17388.275,16749.909,17278.306,4228503000,...,0;..." → [{d, c}] */
function parseBars(data) {
  const out = []
  String(data || '').split(';').forEach(seg => {
    if (!seg) return
    const f = seg.split(',')
    const d = f[0]
    const c = parseFloat(f[4])
    if (!/^\d{8}$/.test(d) || !isFinite(c) || c <= 0) return
    out.push([d, c])
  })
  return out
}

async function fetchWithRetry(url, tries) {
  const n = tries || 3
  let lastErr
  for (let k = 0; k < n; k++) {
    try {
      const r = await httpGetText(url)
      if (GAP_MS) await sleep(GAP_MS)
      return r
    } catch (e) {
      lastErr = e
      if (k < n - 1) await sleep(/HTTP 403/.test(String(e && e.message)) ? [8000, 25000, 60000][Math.min(k, 2)] : 1500 * (k + 1))
    }
  }
  throw lastErr
}

async function mapLimit(items, limit, fn) {
  const out = new Array(items.length)
  let idx = 0
  async function worker() {
    while (true) {
      const i = idx++
      if (i >= items.length) return
      out[i] = await fn(items[i], i)
    }
  }
  const ws = []
  for (let k = 0; k < limit; k++) ws.push(worker())
  await Promise.all(ws)
  return out
}

async function fetchCode(code, years) {
  const map = new Map()
  /* 年份文件（历史整年），失败不影响其它年份（当年文件在年初可能为空） */
  for (const y of years) {
    const url = BASE + '/v6/line/48_' + code + '/01/' + y + '.js'
    try {
      const txt = await fetchWithRetry(url, 3)
      parseBars(parseJsonp(txt).data).forEach(([d, c]) => { map.set(d, c) })
    } catch (e) {
      /* 只有「最老的年份可能缺」容忍；当年文件失败则最终由 last.js 覆盖，仍无数据会报错 */
    }
  }
  /* last.js：最近 140 根，含当日盘中 bar，覆盖同年份文件同日期 */
  const url = BASE + '/v6/line/48_' + code + '/01/last.js'
  const txt = await fetchWithRetry(url, 4)
  parseBars(parseJsonp(txt).data).forEach(([d, c]) => { map.set(d, c) })
  return map
}

async function main() {
  const t0 = Date.now()
  /* 寄生在 nt-hourly-sync 里全天每小时被叫醒时用：只在北京时间工作日 09:05~16:25 真抓，其余秒退 */
  if (process.argv.includes('--trading-window')) {
    const bj = new Date(Date.now() + 8 * 3600e3)
    const dow = bj.getUTCDay(), hm = bj.getUTCHours() * 60 + bj.getUTCMinutes()
    if (dow === 0 || dow === 6 || hm < 9 * 60 + 5 || hm > 16 * 60 + 25) {
      log('窗口外（北京周' + dow + ' ' + String(bj.getUTCHours()).padStart(2, '0') + ':' + String(bj.getUTCMinutes()).padStart(2, '0') + '），跳过')
      return
    }
  }
  /* 年份范围：北京当前年往前 YEARS_BACK 年（错误年份文件抓空不影响，last.js 总有最近 140 根） */
  const y0 = new Date(Date.now() + 8 * 3600 * 1000).getUTCFullYear()
  const years = []
  for (let y = y0; y >= y0 - YEARS_BACK; y--) years.push(String(y))
  log('抓取 ' + CODES.length + ' 个行业指数 × ' + years.length + ' 个年份文件（' + years[years.length - 1] + '~' + years[0] + '，并发 ' + CONCURRENCY + '）…')

  const maps = await mapLimit(CODES, CONCURRENCY, async (code) => await fetchCode(code, years))

  /* 校验：每个代码都必须有数据，且最新日期等于全局最新（缺失/滞后直接失败） */
  let gMax = ''
  maps.forEach(m => { const ks = Array.from(m.keys()).sort(); if (ks.length && ks[ks.length - 1] > gMax) gMax = ks[ks.length - 1] })
  const bad = []
  maps.forEach((m, i) => {
    const ks = Array.from(m.keys()).sort()
    if (!ks.length) bad.push(CODES[i] + ':无数据')
    else if (ks[ks.length - 1] !== gMax) bad.push(CODES[i] + ':最新 ' + ks[ks.length - 1] + ' < ' + gMax)
    else if (ks.length < MAX_ROWS) bad.push(CODES[i] + ':仅 ' + ks.length + ' 根 < ' + MAX_ROWS)
  })
  if (bad.length) {
    console.error('FAIL 数据不完整：' + bad.slice(0, 12).join(' | ') + (bad.length > 12 ? ' …共' + bad.length + '项' : ''))
    process.exit(1)
  }

  /* 统一交易日历（并集升序）→ 裁到最近 MAX_ROWS 根 */
  const dset = new Set()
  maps.forEach(m => m.forEach((v, d) => dset.add(d)))
  let dates = Array.from(dset).sort()
  if (dates.length > MAX_ROWS) dates = dates.slice(dates.length - MAX_ROWS)
  const D = dates.length

  const codes = {}
  CODES.forEach((code, i) => {
    const m = maps[i]
    const arr = new Array(D)
    for (let k = 0; k < D; k++) {
      const v = m.get(dates[k])
      arr[k] = v === undefined ? null : Math.round(v * 100) / 100
    }
    codes[code] = arr
  })

  const payload = { dates: dates, codes: codes }
  const fp = crypto.createHash('md5').update(JSON.stringify(payload)).digest('hex')

  let old = null
  try { old = JSON.parse(fs.readFileSync(OUT, 'utf8')) } catch (e) {}
  if (old && old.meta && old.meta.fp === fp) {
    log('无变化（fp=' + fp.slice(0, 10) + '，as_of=' + gMax + '），跳过写盘')
    return
  }
  if (old && old.meta) log('变化：as_of ' + (old.meta.as_of || '?') + ' → ' + gMax + '，旧末行收盘变化/新 bar')

  const out = {
    meta: {
      as_of: gMax,
      updated: new Date().toISOString().replace(/\.\d+Z$/, 'Z'),
      src: '10jqka-industry-kline',
      rows: D,
      ncode: CODES.length,
      fp: fp
    },
    dates: dates,
    codes: codes
  }
  const tmp = OUT + '.tmp'
  fs.writeFileSync(tmp, JSON.stringify(out))
  fs.renameSync(tmp, OUT)
  const kb = (fs.statSync(OUT).size / 1024).toFixed(0)
  log('写入 ' + path.basename(OUT) + '：' + D + ' 交易日 ' + dates[0] + '~' + dates[D - 1] + '，' + kb + 'KB，用时 ' + ((Date.now() - t0) / 1000).toFixed(1) + 's')
}

main().catch(e => { console.error('FAIL ' + (e && e.stack || e)); process.exit(1) })
