#!/usr/bin/env node
/* 资金流存档复算闸门（2026-12-07 重写）
 * ======================================
 * 背景一（触发不可靠）：cron 原写法只有 `10 8 * * 1-5`（北京 16:10 单点）。
 *   本仓 schedule 系统性延迟 4.5~14.5 小时（nt-hourly-sync.yml 有完整记录）：
 *   12-04 那次 cron 08:10Z 实际 16:55Z 才跑；12-07（周一）16:10 的这次到 20:00 仍未触发
 *   ⇒ 用户 20:00 打开「资金流向监控」，存档末日还是 12-04，页头报「数据滞后 4 天」。
 *   解法：workflow 改成「每小时触发」，由本闸门决定这一小时要不要真跑。
 *
 * 背景二（残缺档被当成已完成）：旧闸门只判断「该日是否已存在一条记录」。
 *   实测存档里有大量残缺日：11-02~11-05 行业仅 1 条、12-01 概念仅 13 条、
 *   12-04 行业 100 / 概念 97（正常满分约 200 / 160）。这些日子写进去就被视为"已完成"，
 *   当天再也不补，页面读到的就是残缺榜。
 *   解法：以「接口自证的应有条数」判完整度 —— 每档写入时把 total 记进 days[i].t，
 *   把两侧成功数记进 days[i].s；本闸门据此判断，不靠人为阈值，也不靠历史中位数
 *   （历史口径变过：10 月底 346/486，11 月起 200/160，用中位数会误判）。
 *
 * 判断顺序：
 *   ① 行情日 = 今天但未收盘（< 15:05）→ 跳过（绝不把盘中半截 f62 写成当日存档）
 *   ② 该行情日尚无记录 → 跑（迟到多久都能补上）
 *   ③ 已有记录且完整（ok=true）→ 跳过（幂等，不空跑、不重刷东财）
 *   ④ 已有记录但残缺 → 继续补，最多 MAX_ATTEMPTS 次/日（防坏掉的一天整夜空跑）
 *
 * 用法：
 *   node flow-gate.js            # 写 run=true/false + date=行情日 到 $GITHUB_OUTPUT
 *   node flow-gate.js --force    # 手动触发：强制跑
 * 退出码恒为 0（判断本身不算失败）；真失败由后续生成/断言步骤报红。
 */
'use strict'
const fs = require('fs')
const path = require('path')
const TD = require('./trade-day.js')

/* FLOW_DIR 仅供本地测试指向临时副本，线上不设即为脚本所在目录 */
const DIR = process.env.FLOW_DIR || __dirname
const HIST = path.join(DIR, 'flow-history.json')
const STAMP = path.join(DIR, 'flow-stamp.json')
const MAX_ATTEMPTS = 3    /* 同一行情日最多补 3 次；够覆盖"某轮被限流取少一截"的情形 */

function bjNow() {
  const d = new Date(Date.now() + 8 * 3600 * 1000)
  return { date: d.toISOString().slice(0, 10), hm: d.toISOString().slice(11, 16).replace(':', '') }
}

function readHist() {
  try { return JSON.parse(fs.readFileSync(HIST, 'utf8')) } catch (e) { return null }
}
function readStamp() {
  try { return JSON.parse(fs.readFileSync(STAMP, 'utf8')) || {} } catch (e) { return {} }
}

function emit(run, reason, date) {
  const out = process.env.GITHUB_OUTPUT
  if (out) {
    fs.appendFileSync(out, 'run=' + (run ? 'true' : 'false') + '\n')
    fs.appendFileSync(out, 'reason=' + reason + '\n')
    if (date) fs.appendFileSync(out, 'date=' + date + '\n')
  }
  console.log('[flow-gate] run=' + run + '（' + reason + '）')
}

/* 用 days[i].t / .s 判完整度（与 flow-daily.js 的 covered 同一口径） */
function coveredOf(entry) {
  if (!entry) return { known: false, ok: false, desc: '无当日记录' }
  const t = entry.t || {}
  const s = entry.s || {}
  const nI = entry.ind ? Object.keys(entry.ind).length : 0
  const nC = entry.con ? Object.keys(entry.con).length : 0
  const expI = Number(t.ind) || 0
  const expC = Number(t.con) || 0
  const desc = '行业 ' + nI + '/' + (expI || '?') + '·' + (Number(s.ind) || 0) + '侧，概念 ' +
    nC + '/' + (expC || '?') + '·' + (Number(s.con) || 0) + '侧'
  if (!expI && !expC) return { known: false, ok: false, desc: desc + '（旧档无基准）' }
  const okOne = function (n, exp, side) {
    if (!exp) return false
    return n >= Math.floor(exp * 0.9) && Number(side) >= 2
  }
  return { known: true, ok: okOne(nI, expI, s.ind) && okOne(nC, expC, s.con), desc: desc }
}

;(async () => {
  const force = process.argv.includes('--force')
  const now = bjNow()
  if (force) return emit(true, '手动触发强制复算', now.date)

  let g
  try { g = await TD.gate(now.date) } catch (e) { g = { dates: [], lastCal: null, qDate: null } }

  const qDay = g.qDate ? (g.qDate.slice(0, 4) + '-' + g.qDate.slice(4, 6) + '-' + g.qDate.slice(6, 8)) : null
  const dataDay = (qDay && g.lastCal && qDay > g.lastCal) ? qDay : (g.lastCal || qDay || now.date)

  /* ① 行情日=今天但未收盘 → 不写盘（避免半截数据） */
  if (dataDay === now.date && now.hm < '1505') {
    return emit(false, '今日未收盘（现在 ' + now.hm.slice(0, 2) + ':' + now.hm.slice(2) + '），15:05 后再复算', dataDay)
  }

  const hist = readHist()
  const days = ((hist && hist.days) || []).filter(Boolean)
  const entry = days.filter(x => x && x.d === dataDay)[0] || null

  /* ② 尚未存档 → 跑 */
  if (!entry) {
    const last = days.length ? days[days.length - 1].d : '空'
    return emit(true, '行情日 ' + dataDay + ' 未存档（存档末日 ' + last + '），需要复算', dataDay)
  }

  /* ③④ 已存档 → 看完整度 */
  const cv = coveredOf(entry)
  if (!cv.known) {
    /* 旧格式（无 t/s）：让引擎跑一次以补上自证基准。只跑一次，stamp 写好后就按 ok 判。 */
    const st0 = readStamp()
    if (st0 && st0.d === dataDay && Number(st0.attempts) >= MAX_ATTEMPTS) {
      return emit(false, '已存档但无完整度基准，且今日已试满 ' + MAX_ATTEMPTS + ' 次 → 停手', dataDay)
    }
    return emit(true, '已存档但缺完整度基准（旧档）→ 跑一次补基准', dataDay)
  }
  if (cv.ok) return emit(false, '行情日 ' + dataDay + ' 已存档且完整（' + cv.desc + '），无需重跑', dataDay)

  const st = readStamp()
  const attempts = (st && st.d === dataDay) ? (Number(st.attempts) || 0) : 0
  if (attempts >= MAX_ATTEMPTS) {
    return emit(false, '行情日 ' + dataDay + ' 残缺（' + cv.desc + '）但今日已试满 ' + MAX_ATTEMPTS +
      ' 次 → 停手，明日（或修好数据源后）再补', dataDay)
  }
  return emit(true, '行情日 ' + dataDay + ' 残缺（' + cv.desc + '）→ 补第 ' + (attempts + 1) + '/' + MAX_ATTEMPTS + ' 次', dataDay)
})().catch(e => {
  /* 闸门自己出错时 fail-open：宁可多跑一次，也不要因为闸门异常让存档整天停更 */
  emit(true, '闸门异常（' + (e && e.message) + '）→ 照常跑', '')
})
