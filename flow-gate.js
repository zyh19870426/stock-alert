#!/usr/bin/env node
/* 资金流存档复算闸门（2026-12-07）
 * ======================================
 * 背景（12-07 实测）：cron 只写 `10 8 * * 1-5`（北京 16:10 单点）。
 *   本仓 schedule 系统性延迟 4.5~14.5 小时（nt-hourly-sync.yml 有完整记录）：
 *   12-04 那次 cron 08:10Z 实际 16:55Z 才跑；12-07（周一）16:10 的这次到 20:00 仍未触发
 *   ⇒ 用户 20:00 打开「资金流向监控」，存档末日还是 12-04，页头报「数据滞后 4 天」。
 *
 * 做法：workflow 改成「每小时触发一次」，由本闸门决定这一小时要不要真跑：
 *   ① 行情日还没被存档 → 跑（迟到多久都能补上）
 *   ② 已存档 → 跳过（幂等，不空跑、不重刷东财接口）
 *   ③ 行情日就是今天但还没收盘（<15:05）→ 跳过（绝不把盘中半截 f62 写成当日存档）
 *
 * 用法：
 *   node flow-gate.js            # 写 run=true/false 到 $GITHUB_OUTPUT
 *   node flow-gate.js --force    # 手动触发：强制跑（跳过①②③判断）
 * 退出码恒为 0（判断本身不算失败）；真失败由后续生成/断言步骤报红。
 */
'use strict'
const fs = require('fs')
const path = require('path')
const TD = require('./trade-day.js')

const HIST = path.join(__dirname, 'flow-history.json')

function bjNow() {
  const d = new Date(Date.now() + 8 * 3600 * 1000)
  return { date: d.toISOString().slice(0, 10), hm: d.toISOString().slice(11, 16).replace(':', '') }
}

function archivedDays() {
  try {
    const j = JSON.parse(fs.readFileSync(HIST, 'utf8'))
    return (j.days || []).map(x => x && x.d).filter(Boolean)
  } catch (e) { return [] }
}

function emit(run, reason) {
  const out = process.env.GITHUB_OUTPUT
  if (out) {
    fs.appendFileSync(out, 'run=' + (run ? 'true' : 'false') + '\n')
    fs.appendFileSync(out, 'reason=' + reason + '\n')
  }
  console.log('[flow-gate] run=' + run + '（' + reason + '）')
}

;(async () => {
  const force = process.argv.includes('--force')
  if (force) return emit(true, '手动触发强制复算')

  const now = bjNow()
  let g
  try { g = await TD.gate(now.date) } catch (e) { g = { dates: [], lastCal: null, qDate: null } }

  const qDay = g.qDate ? (g.qDate.slice(0, 4) + '-' + g.qDate.slice(4, 6) + '-' + g.qDate.slice(6, 8)) : null
  const dataDay = (qDay && g.lastCal && qDay > g.lastCal) ? qDay : (g.lastCal || qDay || now.date)

  /* ③ 行情日=今天但未收盘 → 不写盘（避免半截数据） */
  if (dataDay === now.date && now.hm < '1505') {
    return emit(false, '今日未收盘（现在 ' + now.hm.slice(0, 2) + ':' + now.hm.slice(2) + '），15:05 后再复算')
  }

  /* ①② 已存档 → 跳过；否则跑 */
  const days = archivedDays()
  if (days.indexOf(dataDay) >= 0) {
    return emit(false, '行情日 ' + dataDay + ' 已存档（存档末日 ' + days[days.length - 1] + '），无需重跑')
  }
  emit(true, '行情日 ' + dataDay + ' 未存档（存档末日 ' + (days[days.length - 1] || '空') + '），需要复算')
})().catch(e => {
  /* 闸门自己出错时 fail-open：宁可多跑一次，也不要因为闸门异常让存档整天停更 */
  emit(true, '闸门异常（' + (e && e.message) + '）→ 照常跑')
})
