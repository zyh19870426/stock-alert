#!/usr/bin/env node
/* 东财「多域名能否绕限流」实测 —— 在 GitHub Actions 出口 IP 上跑。
 *
 * 要回答的问题（只回答，不猜）：
 *   Q1 同一个接口（板块 daykline / 板块 clist）在 push2 / push2delay / push2his /
 *      push2ex / 数字分片(82.|17.|63.) 上，是不是**同一套风控**？
 *      —— 判定标准：# 连打 N 次，看各域名的失败序列是否同步。
 *   Q2 数字分片域名（82.push2…）返回的**是不是真实数据**（不是测试/冻结快照）？
 *      —— 判定标准：首条 kline 与参照域名逐字节一致。
 *   Q3 单域名烧到底要几次才挂？轮询换域名能把成功率拉上去吗？
 *
 * 用法：node probe-em-hosts.js
 *      ROUNDS=20 GAP=500 node probe-em-hosts.js
 */
'use strict'
const https = require('https')
const http = require('http')

const ROUNDS = Number(process.env.ROUNDS || 15)
const GAP = Number(process.env.GAP || 500)
const UA = {
  'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
  'Referer': 'https://quote.eastmoney.com/',
  'Accept': '*/*',
}
const UT = 'b2884a393a59ad64002292a3e90d46a5'
const sleep = ms => new Promise(r => setTimeout(r, ms))

const HOSTS = [
  'push2his.eastmoney.com',
  'push2.eastmoney.com',
  'push2delay.eastmoney.com',
  'push2ex.eastmoney.com',
  '82.push2.eastmoney.com',
  '17.push2.eastmoney.com',
  '63.push2.eastmoney.com',
]
/* 同一路径（板块 daykline，BK1033 = 半导体）在任意行情域名上应可互换 */
const PATH_DAY = '/api/qt/stock/fflow/daykline/get?lmt=35&klt=101&secid=90.BK1033&fields1=f1,f2,f3,f7&fields2=f51,f52,f53,f54,f55,f56&ut=' + UT
const PATH_LIST = '/api/qt/clist/get?pn=1&pz=10&po=1&np=1&fltt=2&invt=2&fid=f62&fs=m:90+t:2&fields=f12,f14,f62&ut=' + UT

function get(kind, host, path, ms) {
  const mod = kind === 'http' ? http : https
  return new Promise(resolve => {
    const t0 = Date.now()
    const req = mod.get({ host: host, path: path, headers: UA, timeout: ms || 12000 }, res => {
      let b = ''
      res.setEncoding('utf8')
      res.on('data', d => (b += d))
      res.on('end', () => {
        let ok = false, sig = '', n = 0
        if (res.statusCode === 200 && b) {
          try {
            const j = JSON.parse(b)
            const k = j && j.data && (j.data.klines || j.data.diff)
            if (k) { n = k.length; ok = true; sig = JSON.stringify(k[0] || k[0] === 0 ? k[0] : null) }
          } catch (e) { sig = '非JSON:' + b.slice(0, 30).replace(/\s+/g, ' ') }
        }
        resolve({ status: res.statusCode, ok: ok, n: n, sig: sig, ms: Date.now() - t0, kind: kind, host: host })
      })
    })
    req.on('timeout', () => { req.destroy(); resolve({ status: 'TIMEOUT', ok: false, n: 0, sig: '', ms: Date.now() - t0, kind: kind, host: host }) })
    req.on('error', e => resolve({ status: 'ERR:' + (e.code || e.message), ok: false, n: 0, sig: '', ms: Date.now() - t0, kind: kind, host: host }))
  })
}

const tag = r => (r.ok ? '200/' + r.n : String(r.status))
function line(r) { return tag(r).padEnd(22) }

async function main() {
  console.log('== 出口信息 ==')
  const ip = await get('https', 'api.github.com', '/meta', 12000).catch(() => null)
  console.log('ROUNDS=' + ROUNDS + ' GAP=' + GAP + 'ms  runner 出口探测结束')

  /* ---------- Phase 0：各域名单发一次，比对数据一致性 ---------- */
  console.log('\n== Phase 0 · 单发一致性（板块 daykline · BK1033）==')
  const base = {}
  for (const h of HOSTS) {
    const r = await get('https', h, PATH_DAY, 15000)
    base[h] = r
    console.log(('  ' + h).padEnd(32) + line(r) + ' n=' + r.n + ' ' + r.ms + 'ms  sig=' + (r.sig || '-').slice(0, 60))
    await sleep(GAP)
  }
  const ref = base['push2his.eastmoney.com']
  const refSig = ref && ref.ok ? ref.sig : null
  console.log('  —— 一致性：')
  for (const h of HOSTS) {
    const r = base[h]
    console.log('  ' + h.padEnd(28) + (r.ok ? (refSig && r.sig === refSig ? '✅ 与 push2his 完全一致' : '⚠️ 数据不一致（疑似测试/冻结快照）') : '❌ 不可用'))
  }

  /* ---------- Phase A：单域名烧穿（push2his，看第几次开始挂） ---------- */
  console.log('\n== Phase A · 单域名连打（push2his，' + ROUNDS + ' 次）==')
  const seqA = []
  for (let i = 0; i < ROUNDS; i++) {
    const r = await get('https', 'push2his.eastmoney.com', PATH_DAY, 12000)
    seqA.push(tag(r))
    process.stdout.write((i + 1) + ':' + tag(r) + '  ')
    await sleep(GAP)
  }
  const okA = seqA.filter(x => x.startsWith('200')).length
  console.log('\n  成功率 ' + okA + '/' + ROUNDS + '  序列：' + seqA.join(' | '))

  /* ---------- Phase B：轮询换域名（同节奏，看能否维持） ---------- */
  console.log('\n== Phase B · 轮询换域名（' + HOSTS.length + ' 域名 × ' + Math.ceil(ROUNDS / 2) + ' 轮）==')
  const statB = {}
  HOSTS.forEach(h => (statB[h] = { ok: 0, n: 0, codes: [] }))
  const roundsB = Math.ceil(ROUNDS / 2)
  for (let i = 0; i < roundsB; i++) {
    for (const h of HOSTS) {
      const r = await get('https', h, PATH_DAY, 12000)
      const s = statB[h]
      s.n++
      if (r.ok) s.ok++
      s.codes.push(r.ok ? 'ok' : String(r.status))
      process.stdout.write(h.split('.')[0] + ':' + tag(r) + '  ')
      await sleep(GAP)
    }
    process.stdout.write('\n')
  }
  console.log('  —— 分域名成功率：')
  for (const h of HOSTS) {
    const s = statB[h]
    console.log('  ' + h.padEnd(28) + s.ok + '/' + s.n + '   ' + s.codes.join(','))
  }
  const totB = HOSTS.reduce((a, h) => a + statB[h].n, 0)
  const okB = HOSTS.reduce((a, h) => a + statB[h].ok, 0)
  console.log('  轮询合计 ' + okB + '/' + totB)

  /* ---------- Phase C：板块 clist 在三域名上的可用性 ---------- */
  console.log('\n== Phase C · 板块 clist（m:90+t:2，每域名 3 次）==')
  for (const h of ['push2delay.eastmoney.com', 'push2.eastmoney.com', 'push2his.eastmoney.com']) {
    const seq = []
    for (let i = 0; i < 3; i++) {
      const r = await get('https', h, PATH_LIST, 12000)
      seq.push(tag(r))
      await sleep(GAP)
    }
    console.log('  ' + h.padEnd(28) + seq.join(' | '))
  }

  /* ---------- Phase D：http(80) 端口是否能绕 ---------- */
  console.log('\n== Phase D · http 明文（80 端口）==')
  for (const h of ['push2his.eastmoney.com', 'push2.eastmoney.com']) {
    const r = await get('http', h, PATH_DAY, 12000)
    console.log('  http://' + h.padEnd(26) + line(r) + r.ms + 'ms')
    await sleep(GAP)
  }

  console.log('\n== 结论所需摘要 ==')
  console.log('A单域名成功率=' + okA + '/' + ROUNDS + '  B轮询成功率=' + okB + '/' + totB)
}

main().catch(e => { console.error('FATAL', e); process.exit(1) })
