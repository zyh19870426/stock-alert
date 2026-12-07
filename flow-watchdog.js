#!/usr/bin/env node
/* 资金流存档看门狗（2026-12-07）
 * =================================
 * 解决什么：flow-daily 自身每小时触发 + 闸门判定之后，还剩一个洞 ——
 *   GitHub 对 schedule 的降级/停摆（本仓实测延迟 4.5~14.5h，也出现过整天不触发；
 *   仓库 60 天无活动还会自动停用 schedule）。**唯一的触发器要是没跑，谁都不会知道**，
 *   页面就一直停在旧数据（这次"好几天不更新"就是这么来的）。
 *
 * 做法：本看门狗是**独立 workflow、独立 cron**，不依赖 flow-daily 是否被触发：
 *   ① 复用 flow-gate.js 的判定（spawn 子进程读它的 run/date 输出），不重复实现逻辑；
 *   ② 闸门说"该跑"→ 先查 flow-daily 有没有在排队/运行（避免堆积），没有就用
 *      workflow_dispatch 拉一次（GITHUB_TOKEN 触发 workflow_dispatch 是官方允许的例外）；
 *   ③ 闸门说"不该跑"→ 仍做一次新鲜度硬校验，存档跟不上行情日就 exit 1 报红，
 *      让"停更"在仓库里留下红叉，而不是又一个 success 空跑。
 *
 * 用法：node flow-watchdog.js
 * 退出码：0 = 正常（或已成功拉起/已有任务在跑）；1 = 补不上或陈旧（必须报红）
 */
'use strict'
const fs = require('fs')
const os = require('os')
const path = require('path')
const { spawnSync } = require('child_process')

const TOKEN = process.env.GITHUB_TOKEN
const REPO = process.env.GITHUB_REPOSITORY
/* ⚠️ 必须是**文件名** flow.yml，不是 workflow 的 name（flow-daily）：REST API 的
 * /actions/workflows/{workflow_id}/... 只认文件名或数字 id，传 name 一律 404
 * （2026-12-07 本机实测踩到 —— 那样 watchdog 的"查是否在跑"永远失败，
 * 拉起分支根本走不通，等于这层兜底白写）。 */
const WF = 'flow.yml'
const DIR = __dirname

function log(s) { console.log('[watchdog] ' + s) }

/* ---------- ① 复用闸门判定，不复制逻辑 ---------- */
function gateVerdict() {
  const tmp = path.join(os.tmpdir(), 'flow-gate-' + Date.now() + '.out')
  try { fs.writeFileSync(tmp, '') } catch (e) { }
  const r = spawnSync(process.execPath, [path.join(DIR, 'flow-gate.js')], {
    cwd: DIR,
    env: Object.assign({}, process.env, { GITHUB_OUTPUT: tmp }),
    encoding: 'utf8',
    timeout: 120000
  })
  const out = (r.stdout || '') + (r.stderr || '')
  let kv = {}
  try {
    const txt = fs.readFileSync(tmp, 'utf8')
    txt.split(/\r?\n/).forEach(function (l) {
      const i = l.indexOf('=')
      if (i > 0) kv[l.slice(0, i)] = l.slice(i + 1)
    })
  } catch (e) { }
  try { fs.unlinkSync(tmp) } catch (e) { }
  if (out.trim()) console.log(out.trim())
  return { run: kv.run === 'true', date: kv.date || '', reason: kv.reason || '' }
}

/* ---------- ② GitHub API ---------- */
async function gh(method, sub, body) {
  if (!TOKEN || !REPO) throw new Error('缺少 GITHUB_TOKEN / GITHUB_REPOSITORY')
  const res = await fetch('https://api.github.com/repos/' + REPO + sub, {
    method: method,
    headers: {
      'Authorization': 'Bearer ' + TOKEN,
      'Accept': 'application/vnd.github+json',
      'User-Agent': 'flow-watchdog',
      'Content-Type': 'application/json'
    },
    body: body ? JSON.stringify(body) : undefined
  })
  if (!res.ok) throw new Error(method + ' ' + sub + ' → HTTP ' + res.status + ' ' + (await res.text()).slice(0, 200))
  try { return await res.json() } catch (e) { return null }
}

async function busy() {
  const j = await gh('GET', '/actions/workflows/' + WF + '/runs?per_page=3')
  const runs = (j && j.workflow_runs) || []
  return runs.filter(r => r.status === 'in_progress' || r.status === 'queued').length > 0
}

/* ---------- ③ 新鲜度 ---------- */
function freshnessOk() {
  const r = spawnSync(process.execPath, [path.join(DIR, 'check-freshness.js'), 'flow-history.json', 'days', '1'], {
    cwd: DIR, encoding: 'utf8', timeout: 180000
  })
  const out = ((r.stdout || '') + (r.stderr || '')).trim()
  if (out) console.log(out)
  return r.status === 0
}

;(async () => {
  const v = gateVerdict()
  log('闸门判定 run=' + v.run + '（' + (v.reason || '—') + '）')

  if (v.run) {
    if (await busy()) { log('flow-daily 已有排队/运行中的任务 → 不重复拉起'); process.exit(0) }
    await gh('POST', '/actions/workflows/' + WF + '/dispatches', { ref: 'main' })
    log('✅ 已拉起 flow-daily（workflow_dispatch, ref=main）')
    process.exit(0)
  }

  /* 闸门说不用跑（已完整 / 未收盘）→ 仍要确认存档没停 */
  if (freshnessOk()) { log('存档新鲜，无需动作'); process.exit(0) }
  log('❌ 闸门判定不用跑，但存档已跟不上行情日 → 报红（需要人看）')
  process.exit(1)
})().catch(e => {
  console.error('[watchdog] 失败: ' + (e && e.message ? e.message : e))
  process.exit(1)
})
