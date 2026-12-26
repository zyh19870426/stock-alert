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
 * ★增量模式（默认，已有 snapshot 时）：
 *   同花顺对单 IP 请求频率敏感（实测 ~1.2 req/s 连续抓 → 403；限流后连正确 Referer 也 403 一段时间）。
 *   因此日常只抓 55 个代码各 1 次 last.js（最近 140 根，含盘中当日 bar），合并进已有快照；
 *   全量历史只在首次/`--full` 时抓（55 代码 × 6 个年份文件 2021~2026 + last.js ≈ 385 请求），
 *   串行 3.2s 间隔（≈18 次/分）避开限流阈值，一次约 20~25 分钟。
 *   日常增量 55 请求 ≈ 3~4 分钟；幂等（meta.fp 相同不写盘、不产生提交）。
 *
 * 输出：{meta:{as_of,updated,src,rows,ncode,fp}, dates:["YYYYMMDD"…升序], codes:{code:[close|null…]}}
 *   - 所有代码按统一交易日历对齐；缺失=null；只保留最近 1240 个交易日（5年档=1215，留缓冲）。
 *   - 口径同原页面直连：同花顺行业指数日K收盘价（f[4]），不做任何复权/调整。
 * 失败策略：任一代码取不到数据 / 最新日期落后全局最新 / 根数不足 → exit 1，不写半成品。
 * 参数：--full（忽略现有快照，重抓年份文件重建）；--trading-window（工作日 09:05~16:25 外秒退，供 nt-hourly-sync 寄生用）。
 */
'use strict'
const http = require('http')
const https = require('https')
const fs = require('fs')
const path = require('path')
const crypto = require('crypto')

const OUT = path.join(__dirname, 'sector-trend.json')
const MAX_ROWS = 1240
const YEARS_BACK = 5           // 全量：当前年 + 前 5 年 = 6 个年份文件（2021~2026）
const GAP_MS = 3200            // 每次请求后间隔（≈18 次/分；实测 1.2 次/秒会被同花顺 403）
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
    const isHttp = url.slice(0, 7) === 'http://'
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

/* data: "20260604,16771.899,17388.275,16749.909,17278.306,4228503000,...,0;..." → [[d,c]]（f[4]=收盘） */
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
  const n = tries || 4
  let lastErr
  for (let k = 0; k < n; k++) {
    try {
      const r = await httpGetText(url)
      if (GAP_MS) await sleep(GAP_MS)
      return r
    } catch (e) {
      lastErr = e
      if (k < n - 1) {
        const msg = String(e && e.message)
        /* 403=限流（等更久）；502/超时=上游偶发（实测年份文件会偶发 502，2s 重试不够） */
        const waits = /HTTP 403/.test(msg) ? [15000, 30000, 60000, 90000] : [3000, 8000, 20000]
        const w = waits[Math.min(k, waits.length - 1)]
        log('  WARN ' + msg + ' → ' + (w / 1000) + 's 后重试(' + (k + 1) + '/' + (n - 1) + ')')
        await sleep(w)
      }
    }
  }
  throw lastErr
}

/* 抓一个代码：years 非空时合并年份文件（全量），否则仅 last.js（增量） */
async function fetchCode(code, years) {
  const map = new Map()
  let n403 = 0
  for (const y of years || []) {
    const url = BASE + '/v6/line/48_' + code + '/01/' + y + '.js'
    try {
      const txt = await fetchWithRetry(url, 4)
      parseBars(parseJsonp(txt).data).forEach(([d, c]) => { map.set(d, c) })
    } catch (e) {
      if (/403/.test(String(e && e.message))) n403++
      /* 年份文件缺失可容忍（last.js 兜最近 140 根，历史由既有快照保留）；全无数据会在主流程校验报错 */
    }
  }
  const url = BASE + '/v6/line/48_' + code + '/01/last.js'
  const txt = await fetchWithRetry(url, 4)
  parseBars(parseJsonp(txt).data).forEach(([d, c]) => { map.set(d, c) })
  return { map, n403 }
}

function loadOld() {
  try {
    const d = JSON.parse(fs.readFileSync(OUT, 'utf8'))
    if (d && Array.isArray(d.dates) && d.codes && d.dates.length >= 1000) return d
  } catch (e) {}
  return null
}

async function main() {
  const t0 = Date.now()
  if (process.argv.includes('--trading-window')) {
    const bj = new Date(Date.now() + 8 * 3600e3)
    const dow = bj.getUTCDay(), hm = bj.getUTCHours() * 60 + bj.getUTCMinutes()
    if (dow === 0 || dow === 6 || hm < 9 * 60 + 5 || hm > 16 * 60 + 25) {
      log('窗口外（北京周' + dow + ' ' + String(bj.getUTCHours()).padStart(2, '0') + ':' + String(bj.getUTCMinutes()).padStart(2, '0') + '），跳过')
      return
    }
  }

  const old = loadOld()
  const FULL = process.argv.includes('--full') || !old
  const y0 = new Date(Date.now() + 8 * 3600 * 1000).getUTCFullYear()
  const years = []
  for (let y = y0; y >= y0 - YEARS_BACK; y--) years.push(String(y))
  log((FULL ? '全量' : '增量') + '：' + CODES.length + ' 个行业指数' + (FULL ? '（年份文件 ' + years[years.length - 1] + '~' + years[0] + ' + last.js，共约 ' + (CODES.length * (years.length + 1)) + ' 请求）' : '（仅 last.js 55 请求，合并既有快照 ' + old.dates.length + ' 天）') + '，请求间隔 ' + GAP_MS + 'ms')

  /* 既有快照底座：date → close */
  const baseMaps = {}
  if (!FULL) {
    const d0 = old.dates, D0 = d0.length
    CODES.forEach(code => {
      const arr = old.codes[code]
      const m = new Map()
      if (Array.isArray(arr)) for (let i = 0; i < D0; i++) if (arr[i] != null) m.set(d0[i], arr[i])
      baseMaps[code] = m
    })
  }

  /* ★自愈修复：既有快照里某代码出现「连续 ≥5 个交易日缺失」的内部空洞（多为某年文件上次抓取 403/超时被吞）
     ⇒ 自动补抓空洞所跨年份文件；开头缺失（指数成立前）不算。 */
  const repairMap = {}
  if (!FULL) {
    const d0 = old.dates
    CODES.forEach(code => {
      const arr = old.codes[code] || []
      const ys = new Set()
      let run = 0
      for (let i = 0; i <= arr.length; i++) {
        const isNull = i < arr.length && arr[i] == null
        if (isNull) run++
        else {
          if (run >= 5) for (let j = i - run; j < i; j++) ys.add(String(d0[j]).slice(0, 4))
          run = 0
        }
      }
      if (ys.size) repairMap[code] = Array.from(ys).sort()
    })
    const rk = Object.keys(repairMap)
    if (rk.length) log('检测到内部空洞：' + rk.map(c => c + '(' + repairMap[c].join(',') + ')').join(' ') + ' → 本轮补抓对应年份文件')
  }

  /* 串行抓取（限速）；逐代码打点便于发现限流 */
  const merged = {}
  let total403 = 0
  for (let i = 0; i < CODES.length; i++) {
    const code = CODES[i]
    const t1 = Date.now()
    const extra = FULL ? years : (repairMap[code] || [])
    const r = await fetchCode(code, extra)
    total403 += r.n403
    const m = baseMaps[code] || new Map()
    r.map.forEach((v, k) => m.set(k, v))
    merged[code] = m
    log('  [' + (i + 1) + '/' + CODES.length + '] ' + code + ' 合并后 ' + m.size + ' 根，用时 ' + ((Date.now() - t1) / 1000).toFixed(1) + 's' + (r.n403 ? '（年份403×' + r.n403 + '）' : ''))
  }
  if (total403) log('警告：过程中年份文件出现 403 共 ' + total403 + ' 次（已靠重试/下轮自愈修复）')

  /* 校验：每代码有数据且最新日期=全局最新；总根数足够 5 年档 */
  let gMax = ''
  CODES.forEach(c => { let mx = ''; merged[c].forEach((v, d) => { if (d > mx) mx = d }); if (mx > gMax) gMax = mx })
  const bad = []
  CODES.forEach(c => {
    const ks = Array.from(merged[c].keys()).sort()
    if (!ks.length) bad.push(c + ':无数据')
    else if (ks[ks.length - 1] !== gMax) bad.push(c + ':最新 ' + ks[ks.length - 1] + ' < ' + gMax)
  })
  const dset = new Set()
  CODES.forEach(c => merged[c].forEach((v, d) => dset.add(d)))
  const allDates = Array.from(dset).sort()
  if (allDates.length < 1215) bad.push('总交易日仅 ' + allDates.length + ' < 1215')
  /* 内部空洞校验：任一代码在「首个有值日之后」出现连续 ≥3 日缺失 → 视为年份文件缺失，拒绝写入（下轮自愈） */
  CODES.forEach(c => {
    let seen = false, run = 0
    for (const d of allDates) {
      const v = merged[c].get(d)
      if (v === undefined) { if (seen) run++ }
      else { seen = true; run = 0 }
      if (run >= 3) { bad.push(c + ':内部缺口 ' + run + '+ 日'); break }
    }
  })
  if (bad.length) {
    console.error('FAIL 数据不完整：' + bad.slice(0, 12).join(' | ') + (bad.length > 12 ? ' …共' + bad.length + '项' : ''))
    process.exit(1)
  }

  const dates = allDates.length > MAX_ROWS ? allDates.slice(allDates.length - MAX_ROWS) : allDates
  const D = dates.length
  const codes = {}
  CODES.forEach(c => {
    const m = merged[c], arr = new Array(D)
    for (let k = 0; k < D; k++) { const v = m.get(dates[k]); arr[k] = v === undefined ? null : Math.round(v * 100) / 100 }
    codes[c] = arr
  })

  const payload = { dates: dates, codes: codes }
  const fp = crypto.createHash('md5').update(JSON.stringify(payload)).digest('hex')
  if (old && old.meta && old.meta.fp === fp) {
    log('无变化（fp=' + fp.slice(0, 10) + '，as_of=' + gMax + '），跳过写盘；总耗时 ' + ((Date.now() - t0) / 1000).toFixed(0) + 's')
    return
  }
  if (old && old.meta) log('变化：as_of ' + (old.meta.as_of || '?') + ' → ' + gMax + '，最早日 ' + (old.dates[0] || '?') + ' → ' + dates[0])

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
  log('写入 ' + path.basename(OUT) + '：' + D + ' 交易日 ' + dates[0] + '~' + dates[D - 1] + '，' + (fs.statSync(OUT).size / 1024).toFixed(0) + 'KB，用时 ' + ((Date.now() - t0) / 1000).toFixed(1) + 's')
}

main().catch(e => { console.error('FAIL ' + (e && e.stack || e)); process.exit(1) })
