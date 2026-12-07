#!/usr/bin/env node
/* 资金流存档「当日尝试次数」印记（2026-12-07）
 * ==========================================
 * 解决什么：flow-daily.js 自己失败时（东财全通道不可用 / 预算耗尽 / 断言不过）根本走不到
 *   「写 flow-stamp.json」那一步。若 attempts 只由引擎写，引擎一崩 attempts 就永远停在旧值
 *   ⇒ 闸门里「当天试满 3 次就停」形同虚设，坏掉的一天会每小时空跑一整夜（每次 15 分钟 runner）。
 *   所以 attempts 必须由 workflow 的 `if: always()` 步骤递增，与引擎成败无关。
 *
 * 用法：
 *   node flow-stamp.js --bump     # 本次尝试 +1（跨数据日自动归零重计）
 *   node flow-stamp.js --read     # 打印当前印记（调试）
 *
 * 与 flow-daily.js 共用同一个 flow-stamp.json；后者写盘成功时只更新 ok / 条数，
 * 不会清掉 attempts。字段：
 *   { d, attempts, ok, nInd, nCon, expInd, expCon, sInd, sCon, at }
 */
'use strict'
const fs = require('fs')
const path = require('path')

const STAMP_PATH = path.join(process.env.FLOW_DIR || __dirname, 'flow-stamp.json')

function bjDate() {
  return new Date(Date.now() + 8 * 3600 * 1000).toISOString().slice(0, 10)
}
function bjNow() {
  return new Date(Date.now() + 8 * 3600 * 1000).toISOString().slice(0, 19).replace('T', ' ') + ' +08'
}
function read() {
  try { return JSON.parse(fs.readFileSync(STAMP_PATH, 'utf8')) || {} } catch (e) { return {} }
}

const args = process.argv.slice(2)
const st = read()

if (args.indexOf('--read') >= 0) {
  console.log(JSON.stringify(st, null, 2))
  process.exit(0)
}

if (args.indexOf('--bump') >= 0) {
  /* 数据日：优先用闸门算出的行情日（GATE_DATE），否则用北京自然日。
   * 用行情日而非自然日，才能和 flow-daily 写的 st.d 对上（跨日调度时两者会差一天）。 */
  const d = process.env.GATE_DATE || st.d || bjDate()
  const same = st.d === d
  const next = {
    d: d,
    attempts: (same ? (Number(st.attempts) || 0) : 0) + 1,
    ok: same ? !!st.ok : false,
    nInd: same ? st.nInd : 0,
    nCon: same ? st.nCon : 0,
    expInd: same ? st.expInd : 0,
    expCon: same ? st.expCon : 0,
    sInd: same ? st.sInd : 0,
    sCon: same ? st.sCon : 0,
    at: bjNow()
  }
  fs.writeFileSync(STAMP_PATH, JSON.stringify(next))
  console.log('[flow-stamp] 数据日 ' + d + ' 第 ' + next.attempts + ' 次尝试已记录')
  process.exit(0)
}

console.error('用法: node flow-stamp.js --bump | --read')
process.exit(2)
