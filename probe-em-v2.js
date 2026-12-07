#!/usr/bin/env node
/* 探针 v2：排查「push2his daykline 大量 socket hang up」到底是 限流 还是 IPv6/连接层。
 *
 * v1 的设计缺陷（自己先承认）：每次打同一个 secid=90.BK1033，被 CDN 边缘缓存命中，
 * 于是 18/18 全绿 —— 那测的是缓存，不是源站。v2 用**不同板块**、每个只打一次，逼源站。
 *
 * 三组对照，同一批板块码、同样节奏：
 *   A auto   ：Node 默认（autoSelectFamily，IPv6 优先回落 IPv4）
 *   B ipv4   ：family:4 强制 IPv4
 *   C agent  ：IPv4 + keep-alive 连接复用
 * 判定：若 B/C 明显高于 A ⇒ 问题在连接层（IPv6 黑洞），不在东财限流；
 *      若三者都低 ⇒ 真限流，只能降频/换接口域，换域名无解。
 *
 * 用法：GAP=400 N=20 node probe-em-v2.js
 */
'use strict'
const https = require('https')
const N = Number(process.env.N = process.env.N || 20)
const GAP = Number(process.env.GAP || 400)
const UA = {
  'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
  'Referer': 'https://quote.eastmoney.com/'
}
const sleep = ms => new Promise(r => setTimeout(r, ms))
const agent4 = new https.Agent({ keepAlive: true, maxSockets: 4, family: 4 })

/* 一批固定板块码（行业+概念混合），每个只请求一次 */
const CODES = ['BK0475', 'BK1036', 'BK0448', 'BK0459', 'BK1340', 'BK1201', 'BK1215', 'BK1591',
  'BK0433', 'BK0436', 'BK0437', 'BK0440', 'BK0451', 'BK0454', 'BK0456', 'BK0457', 'BK0458',
  'BK0464', 'BK0465', 'BK0471', 'BK0473', 'BK0474', 'BK0478', 'BK0481', 'BK0482', 'BK0484',
  'BK0486', 'BK0538', 'BK0539', 'BK0545', 'BK0546', 'BK0568', 'BK0574', 'BK0596', 'BK0610']

function once(mode, bk) {
  const path = '/api/qt/stock/fflow/daykline/get?lmt=35&klt=101&secid=90.' + bk +
    '&fields1=f1,f2,f3,f7&fields2=f51,f52&ut=b2884a393a59ad64002292a3e90d46a5'
  const opt = { host: 'push2his.eastmoney.com', path: path, headers: UA, timeout: 12000 }
  if (mode === 'ipv4') opt.family = 4
  if (mode === 'agent') { opt.agent = agent4; opt.family = 4 }
  return new Promise(res => {
    const t0 = Date.now()
    const req = https.get(opt, r => {
      let b = ''
      r.setEncoding('utf8')
      r.on('data', d => (b += d))
      r.on('end', () => {
        if (r.statusCode !== 200) return res({ ok: false, tag: 'HTTP' + r.statusCode, ms: Date.now() - t0 })
        try {
          const j = JSON.parse(b)
          const n = (j.data && j.data.klines || []).length
          res({ ok: n >= 20, tag: n >= 20 ? 'ok' + n : 'trunc' + n, ms: Date.now() - t0 })
        } catch (e) { res({ ok: false, tag: 'badJSON', ms: Date.now() - t0 }) }
      })
    })
    req.on('timeout', () => { req.destroy(); res({ ok: false, tag: 'TIMEOUT', ms: Date.now() - t0 }) })
    req.on('error', e => res({ ok: false, tag: 'ERR:' + (e.code || e.message), ms: Date.now() - t0 }))
  })
}

async function run(mode) {
  let ok = 0
  const tags = []
  const codes = CODES.slice(0, N)
  for (const bk of codes) {
    const r = await once(mode, bk)
    if (r.ok) ok++
    tags.push(r.tag)
    process.stdout.write(mode + ' ' + bk + ' ' + r.tag + '  ')
    await sleep(GAP)
  }
  console.log('')
  console.log('[' + mode + '] 成功 ' + ok + '/' + codes.length + '  序列：' + tags.join(','))
  return ok / codes.length
}

;(async () => {
  console.log('== push2his daykline · 不同板块（避免命中缓存）· GAP=' + GAP + ' N=' + N + ' ==')
  const a = await run('auto')
  await sleep(2000)
  const b = await run('ipv4')
  await sleep(2000)
  const c = await run('agent')
  console.log('\n=== 汇总 ===')
  console.log('A auto   成功率 ' + (a * 100).toFixed(0) + '%')
  console.log('B ipv4   成功率 ' + (b * 100).toFixed(0) + '%')
  console.log('C agent  成功率 ' + (c * 100).toFixed(0) + '%')
  agent4.destroy()
})()
