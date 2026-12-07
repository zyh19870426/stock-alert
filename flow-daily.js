#!/usr/bin/env node
/* 板块资金流日更存档（2026-09-29；2026-09-30 加月度累计全量）
 * 作用：每交易日收盘后跑一次，把「行业板块全量 + 概念板块前 80」的当日主力净流入
 *       增量写入 flow-history.json（保留最近 60 个交易日）。
 *       2026-09-30 起追加 mon 字段：逐板块拉 daykline(35 天) 算「当月累计主力净额 +
 *       月内连续天数」全量存档——页面端主排序口径是当月累计（用户原话「抓的不是
 *       当日的 TOP，是当月累计的 TOP」），但云端日档只有逐日增量、算不出真月累计
 *       （电池技术 9 月真实 -806 亿，2 天日档却算出 +1.9 亿 → 板块从榜上消失）。
 * 页面（资金流向监控）直读这份存档作主数据源/兜底：
 *   https://raw.githubusercontent.com/zyh19870426/stock-alert/main/flow-history.json
 *
 * 用法：node flow-daily.js [--dry] [--nomon]
 *
 * 设计要点：
 *   - **交易日闸门**（2026-10-07）：非交易日直接退出、不写盘。cron 是 `1-5` 工作日制，
 *     不认 A 股节假日；否则假期每天都跑（超时浪费配额），侥幸跑通还会把上一交易日
 *     数据写成假期当天的条目（脏数据）。双信号取「或」防单接口滞后误跳过。
 *   - clist 4 请求（行业/概念 × 流入/流出侧，每交易日固定）+ daykline **增量回补**
 *     （只为「当月交易日没补全」的板块发请求，覆盖率对齐交易日历；稳态 0 请求）。
 *     GitHub Actions 的 IP 干净：push2his 板块日资金流从 Actions 可达
 *     （个股 clist 从 Actions 被 502 拒绝，板块级没问题——东财风控分级，2026-09-30 实测），
 *     但**高频会被限流**（2026-09-30 首跑 61/200 成功≈30%），所以失败的板块次日重试、逐日收敛。
 *   - f62 取万元整数、f3 存涨跌幅 bp，mon 存 [当月累计万元, 月内连续天数(±)]，
 *     控制存档体积（60 天约 150KB）
 *   - 幂等：days 里当天覆盖；mon = 当月日档直接求和（不发额外请求）
 *   - mon 段整体 try/catch：被限流卡死时不能让 mon 拖 cancel 掉整个 run，
 *     否则 commit 在其后的当日 days 增量也会丢
 */
'use strict'
const fs = require('fs')
const path = require('path')
const https = require('https')

const DIR = __dirname
const HIST_PATH = path.join(DIR, 'flow-history.json')
/* 当日存档「完整度印记」：{d, attempts, ok, nInd, nCon, expInd, expCon, sInd, sCon, at}
 * 由本脚本写盘成功后更新 ok/条数，由 flow-stamp.js --bump 在每次尝试后递增 attempts，
 * 由 flow-gate.js 读取判断「今天还要不要再补一次」。 */
const STAMP_PATH = path.join(DIR, 'flow-stamp.json')
const DRY = process.argv.includes('--dry')

/* ================= 当日存档合并与完整度判定（2026-12-07，纯函数、可单测）=================
 * mergeBoards：同一 BK 用新值，旧有新无的保留 —— 多轮补跑只增不减。
 *   为什么不整体替换：闸门现在会在当日残缺时当天再补（最多 3 次）。若后一轮少取一截就
 *   把当日记录整体替换，前面已取到的板块会被覆盖丢失，越补越差（11-02~11-05 行业仅 1 条、
 *   12-01 概念仅 13 条、12-04 行业 100/概念 97 就是这样留下的残缺档）。
 * covered：n 是否达到「接口自证的应有条数」的 90%，且两侧都成功过。
 *   基准 t 来自 clist 返回的 data.total（与 pz 上限取小），不是人为阈值，
 *   也不用历史中位数（历史口径变过：10 月底 346/486，11 月起 200/160，中位数会误判）。 */
function mergeBoards(a, b) {
  const o = {}
  if (a) for (const k of Object.keys(a)) o[k] = a[k]
  if (b) for (const k of Object.keys(b)) o[k] = b[k]
  return o
}
function boardsCovered(n, total, sides) {
  if (!total || !Number(total)) return false   /* 无基准 ⇒ 不可判定，按未达标处理（最多多跑 2 次） */
  return n >= Math.floor(Number(total) * 0.9) && Number(sides) >= 2
}
/* capSize：把存档裁到 maxBytes 以内（从最老的 days 开始丢），返回最终 JSON 与裁剪天数。
 * 为什么需要：flow-history.json 涨到 1.06MB 就越过 GitHub contents API 的单文件 1MB 上限，
 * 超过后该 API 只回 931 字节空壳（2026-12-07 实测）→ 页面「权威源」整条失效，只剩
 * jsDelivr 单源，CDN 一抖动/截断就整页「加载失败」。所以体积必须有硬上限。 */
function capSize(hist, maxBytes, minDays) {
  const floor = Math.max(1, Number(minDays) || 5)
  let body = JSON.stringify(hist)
  let trimmed = 0
  while (Buffer.byteLength(body) > maxBytes && hist.days.length > floor) {
    hist.days.shift()
    trimmed++
    body = JSON.stringify(hist)
  }
  return { body: body, trimmed: trimmed, bytes: Buffer.byteLength(body) }
}
const NOMON = process.argv.includes('--nomon')
const NOSTK = process.argv.includes('--nostk')   /* 跳过「板块→前5个股」段（调试用） */
/* ★ 2026-12-07 新增：--backfill
 * 一次性补齐历史缺口（days 里缺的交易日、mon 只覆盖当月的问题）。
 * 常规跑是"增量的"：当月交易日都已在 days 里就零请求 ⇒ 11-09~11-20 / 11-30 这些
 * 当月之外的缺口永远不会被补。--backfill 关掉增量判定，对每个板块都取一次 daykline
 * （一次请求回 35 天，35 天里所有缺失日期一并写回 days），并跳过 stk 段省预算。
 * 用法：node flow-daily.js --backfill --nostk */
const BACKFILL = process.argv.includes('--backfill')
/* ★ 2026-12-07：60 → 30。原值 60 天让 flow-history.json 长到 1.06MB，**越过 GitHub
 * contents API 的单文件 1MB 硬上限** —— 超过后该 API 只回 931 字节空壳（实测），
 * 页面「权威源」整条失效，只剩 jsDelivr 一个源；CDN 一抖动/截断就整页「加载失败」。
 * 页面只用 days 做「当月」遍历（月度累计另有 mon 字段），30 天足够。
 * 真正的护栏是下面的 MAX_BYTES 体积硬守卫，KEEP 只是正常水位。 */
const KEEP = 30
/* 体积上限：留出余量守住 1MB，确保 contents API / raw 两条通道始终可用 */
const MAX_BYTES = 900 * 1024
const UA = { 'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)', 'Referer': 'https://quote.eastmoney.com/' }
const MON_GAP_MS = 400   /* ★ 2026-10-09 由 250ms 提到 700ms：东财对高频是**直接断连**
                          *   （实测 ECONNRESET / UND_ERR_SOCKET / 502），250ms 连续打 589 个
                          *   必被掐 → 整个 run 卡到超时被 cancel，存档停在 09-30。
                          * ★ 2026-10-10 由 700ms 降到 400ms：700ms × 589 个 = 6.9 分钟纯等待，
                          *   加上单请求耗时必然超出 8 分钟预算 ⇒ 断档月永远补不齐。
                          *   400ms（2.5 请求/秒）仍是保守值，且 mon 预算同步提到 11 分钟。 */

/* ★ 全局硬预算（2026-10-09）：workflow timeout 放宽到 30 分钟是止血，
 *   真正的修复是让脚本自己**在预算内收尾并写盘**。超过 13 分钟立刻停止一切回补，
 *   已拿到的 days 增量照常落盘，剩下的次日重试。 */
const RUN_T0 = Date.now()
const TOTAL_BUDGET_MS = 13 * 60 * 1000
function leftMs() { return TOTAL_BUDGET_MS - (Date.now() - RUN_T0) }
function outOfBudget() { return leftMs() <= 0 }

/* ---------- 网络层：端点 → 域名 路由（★ 2026-12-07 实测推翻「多域名可互换」）----------
 * 实测（Actions 出口，probe-em-hosts.js，2026-12-07 13:48，run 47834492084）：
 * **域名不可互换**。同一个路径换到别的域名上不是"换出口"，而是"换错误"：
 *   · clist（板块榜 fid=f62）   push2delay 3/3 → 200/10 ✅ | push2 502 | push2his ECONNRESET
 *   · fflow·daykline（板块历史） push2his 18/18 → 200/35 ✅ | push2delay 200 但**只回 1 根** | push2 302
 *   · push2ex 404；数字分片 82./17./63. 一律 302；http:80 同样被拒 ⇒ 都不是可用域名
 *   单域名 500ms 间隔连打 18 次 18/18 成功 ⇒ 这个频段根本不触发限流。
 *
 * ⇒ 旧实现「六通道盲目互换 + 全局记住最后成功的域名」有两个真实后果：
 *   ① clist 在 push2delay 成功后把 EM_CHAN 记成 push2delay，紧接着 daykline 也从 push2delay 起手，
 *      拿到**只有 1 根 K 线**的 200 —— 不报错，静默丢掉 34 天历史。于是断档日永远补不齐，
 *      当月累计退化成单日值（11-02~11-05「行业仅 1 条」正是这个机制）。
 *   ② 每条请求先撞 6 个无效组合 = 把请求量放大 6 倍去喂风控，这才是"限流"的放大器。
 * ⇒ 结论：按端点**固定域名**，不做跨端点互换；加**响应完整性校验**，残缺即报错不走静默；
 *   限流的真正解药是「请求数少 + 校验严 + 退避」，不是换域名。 */
const ROUTE = [
  /* 板块榜：只有 push2delay 可用；push2 留作兜底（风控策略可能恢复，代价仅一次请求） */
  { re: /\/api\/qt\/clist\/get/, hosts: ['push2delay.eastmoney.com', 'push2.eastmoney.com'], kind: 'clist' },
  /* 板块历史：只有 push2his 可用，任何"回退"都是往坑里跳 */
  { re: /fflow\/daykline\/get/, hosts: ['push2his.eastmoney.com'], kind: 'daykline' },
]
const ROUTE_DEFAULT = { hosts: ['push2delay.eastmoney.com'], kind: 'any' }
const wait = ms => new Promise(r => setTimeout(r, ms))

function routeOf(url) {
  for (const r of ROUTE) if (r.re.test(url)) return r
  return ROUTE_DEFAULT
}
function hostSwap(url, host) {
  return String(url).replace(/\/\/(?:[0-9]+\.)?push2(?:test|delay|his|ex)?\.eastmoney\.com\//, '//' + host + '/')
}

/* 响应完整性校验：东财对"打到不给力的域名"常常回 **200 + 残缺数据**，只看 statusCode
 * 会把脏数据当成功写进存档（这是最伤的一类 bug：跑绿了，数据是错的）。
 * 按端点各自定死最低要求：不满足就抛错 → 走重试/失败，绝不静默落盘。 */
function emValidate(kind, j, url) {
  if (!j || typeof j !== 'object') throw new Error('响应非对象')
  const d = j.data
  if (kind === 'clist') {
    const diff = d && d.diff
    if (!diff) throw new Error('clist 无 diff')
    const n = Array.isArray(diff) ? diff.length : Object.keys(diff).length
    if (n <= 0) throw new Error('clist diff 为空')
    return j
  }
  if (kind === 'daykline') {
    const kl = d && d.klines
    if (!Array.isArray(kl)) throw new Error('daykline 无 klines')
    /* lmt=35 的请求至少应有 20 根；只回 1 根 = 打到了"只给当日"的延时域名 */
    const m = /[?&]lmt=(\d+)/.exec(url)
    const lmt = m ? Number(m[1]) : 35
    const need = Math.min(lmt, 20)
    if (kl.length < need) throw new Error('daykline 被截断：只回 ' + kl.length + ' 根（应 ≥' + need + '）')
    return j
  }
  return j
}

function httpsGetJson(url, ms) {
  return new Promise((resolve, reject) => {
    const req = https.get(url, { headers: UA, timeout: ms || 15000 }, res => {
      if (res.statusCode !== 200) { res.resume(); reject(new Error('HTTP ' + res.statusCode)); return }
      let b = ''
      res.setEncoding('utf8')
      res.on('data', d => (b += d))
      res.on('end', () => { try { resolve(JSON.parse(b)) } catch (e) { reject(new Error('非 JSON：' + b.slice(0, 60))) } })
    })
    req.on('timeout', () => { req.destroy(); reject(new Error('超时')) })
    req.on('error', e => reject(new Error('请求失败: ' + (e && e.message ? e.message : e))))
  })
}
/* 非东财源（GitHub raw / jsDelivr）取 JSON：用 fetch 即可，与东财风控无关 */
async function fetchJson(url, ms) {
  const ctl = typeof AbortController !== 'undefined' ? new AbortController() : null
  const to = setTimeout(() => { try { ctl && ctl.abort() } catch (e) { } }, ms || 15000)
  try {
    const r = await fetch(url, { headers: UA, signal: ctl ? ctl.signal : undefined })
    if (!r.ok) throw new Error('HTTP ' + r.status)
    return await r.json()
  } finally { clearTimeout(to) }
}

/* 单次尝试：按端点路由取域名，命中即校验；失败换路由内的下一个域名（通常只有一个） */
async function emOnce(url, ms) {
  const r = routeOf(url)
  let lastErr = null
  for (const h of r.hosts) {
    try {
      const u = hostSwap(url, h)
      return emValidate(r.kind, await httpsGetJson(u, ms), u)
    } catch (e) { lastErr = e }
  }
  throw lastErr || new Error('东财接口不可用')
}

/* 带指数退避的重试（每次内部按端点路由试域名，失败只重试同一端点） */
async function getJSON(url, rounds) {
  const n = rounds === undefined ? 2 : rounds
  let lastErr = null
  for (let i = 0; i < n; i++) {
    try { return await emOnce(url, 15000) } catch (e) {
      lastErr = e
      if (outOfBudget()) break
      if (i < n - 1) await wait(3000 * Math.pow(2, i))   /* 3s / 6s */
    }
  }
  throw lastErr
}

/* daykline 单次（mon 回补用）：不做长退避，失败留给下一板块/次日，绝不把预算吃在等 */
async function getJSONFast(url) {
  try { return await emOnce(url, 12000) } catch (e) {
    if (outOfBudget()) throw e
    await wait(2000)
    return await emOnce(url, 12000)
  }
}

function bjToday() {
  return new Date(Date.now() + 8 * 3600 * 1000).toISOString().slice(0, 10)
}

/* ================= datacenter-web 通道（★ 2026-10-10 新增）=================
 * 解决什么问题：页面「点板块 → 主力净流入前 5 个股」原来靠
 *   push2.eastmoney.com/api/qt/clist/get?fs=b:BKxxxx&fid=f62
 * 这条**个股级 clist** 现在两头都被拒：
 *   · 用户出口（= 本机出口）：东财 **IP 级封禁** —— 实测连**板块级** clist 都直接拒连，
 *     「第一次就拒」是 IP 级封禁的判据（频率风控是「前几次 200、后段 502」）⇒
 *     降频 / 重试 / 换域名(push2/push2delay/push2his) / 等冷却 **全部无效**；
 *   · Actions 出口：实测同样被 502 拒（2026-09-30 记录：个股 clist 从 Actions 不可达，
 *     板块级 clist 正常 —— 东财风控分级）。
 * 已否掉的旁路：换源新浪（板块分级匹配率仅 13.8%，颗粒度差太远）、公开 CORS 中转（全挂：超时/401/429/503）。
 *
 * ★ 解法 = **换接口域**，不是换出口：`datacenter-web.eastmoney.com` 是另一套风控域
 *   （本机实测 http=200 可用），它有两个报表正好能把这件事拼出来：
 *     · RPT_BOARD_CONSTITUENT   板块 → 成分股（94,304 行；pageSize 2000 × 48 页，实测 ~40s）
 *     · RPT_DMSK_TS_STOCKNEW    全市场个股**当日**主力资金（5,200 只；pageSize 500 × 11 页，实测 ~6s）
 *   两者 join ⇒「板块 → 当日主力净流入前 5 个股」，写进 flow-history.json 的 stk 段；
 *   页面端**直接读档、东财请求数 = 0**，彻底绕开被封的 IP。
 * ⚠️ 口径：PRIME_INFLOW 单位 = 元，与 push2 的 f62「主力净流入（超大单+大单）」同义；
 *   本段**只做个股明细展示**，不参与任何排序、判定或信号（板块榜排序口径仍是 mon/当日 f62）。
 * ⚠️ 成本：每天多 59 个请求、间隔 450ms、实测无风控；仍受全局 13 分钟预算约束，
 *   预算到点即停并保留上一次的 stk 存档（宁可旧，不可脏）。
 * ⚠️ RPT_BOARD_CONSTITUENT 的 filter **不支持** BOARD_CODE_BK（实测 result=null），
 *   所以只能全量拉 48 页再本地取，不能只拉关心的 360 个板块。 */
const DC_BASE = 'https://datacenter-web.eastmoney.com/api/data/v1/get?'
const DC_GAP_MS = 450
const STK_TOP_N = 5
const PAGE_MEMBER = 2000   /* RPT_BOARD_CONSTITUENT pageSize：实测 2000 可用（pages=48） */
const PAGE_STKFLO = 500    /* RPT_DMSK_TS_STOCKNEW pageSize：实测硬上限 500（传 1000 也只回 500） */

function qstr(o) {
  return Object.keys(o).map(k => encodeURIComponent(k) + '=' + encodeURIComponent(o[k])).join('&')
}
/* datacenter-web 专用取数：与 push2 不同域，不走 emOnce 的六通道轮询（那是 push2 专用） */
async function dcGet(params, rounds, ms) {
  const url = DC_BASE + qstr(params)
  const n = rounds === undefined ? 3 : rounds
  let lastErr = null
  for (let i = 0; i < n; i++) {
    try { return await httpsGetJson(url, ms || 25000) } catch (e) {
      lastErr = e
      if (outOfBudget()) break
      if (i < n - 1) await wait(1200 * Math.pow(2, i))   /* 1.2s / 2.4s */
    }
  }
  throw lastErr || new Error('datacenter-web 不可用')
}

/* 板块 → 成分股（只留 IS_VALID=1；去重按「板块码#股票码」防分页边界重复） */
async function fetchBoardMembers() {
  const map = {}, seen = {}
  let raw = 0, total = 0, kept = 0
  for (let pn = 1; pn <= 80; pn++) {
    if (outOfBudget()) { console.log('⚠️ 板块成分：预算到点，已抓 ' + raw + '/' + (total || '?') + ' 行'); break }
    const j = await dcGet({
      reportName: 'RPT_BOARD_CONSTITUENT',
      columns: 'BOARD_CODE_BK,SECURITY_CODE,IS_VALID',
      pageSize: PAGE_MEMBER, pageNumber: pn,
      sortColumns: 'BOARD_CODE_BK,SECURITY_CODE', sortTypes: '1,1',
      source: 'WEB', client: 'WEB'
    })
    const r = j && j.result
    const d = (r && r.data) || []
    if (!d.length) break
    total = Number(r.count) || 0
    for (const x of d) {
      raw++
      if (String(x.IS_VALID) !== '1') continue
      const bk = x.BOARD_CODE_BK, cd = x.SECURITY_CODE
      if (!bk || !cd) continue
      const k = bk + '#' + cd
      if (seen[k]) continue
      seen[k] = 1
      if (!map[bk]) map[bk] = []
      map[bk].push(cd)
      kept++
    }
    if (total && raw >= total) break
    await wait(DC_GAP_MS)
  }
  console.log('板块成分：原始 ' + raw + '/' + (total || '?') + ' 行，保留 ' + kept +
    ' 条，板块 ' + Object.keys(map).length + ' 个')
  return map
}

/* 全市场个股当日主力资金。返回 { d: 实际交易日, rows: {代码: [名称, 主力净额万元, 涨跌幅bp, 收盘价]} }，
 * 该交易日无数据 → null（调用方换候选日期重试）。 */
async function fetchStockFlow(dateStr) {
  const rows = {}
  let raw = 0, total = 0
  for (let pn = 1; pn <= 30; pn++) {
    const j = await dcGet({
      reportName: 'RPT_DMSK_TS_STOCKNEW',
      columns: 'SECURITY_CODE,SECURITY_NAME_ABBR,PRIME_INFLOW,CLOSE_PRICE,CHANGE_RATE',
      pageSize: PAGE_STKFLO, pageNumber: pn,
      filter: "(TRADE_DATE='" + dateStr + "')",
      sortColumns: 'SECURITY_CODE', sortTypes: 1,
      source: 'WEB', client: 'WEB'
    })
    const r = j && j.result
    const d = (r && r.data) || []
    if (!d.length) break
    total = Number(r.count) || 0
    for (const x of d) {
      const chg = Number(x.CHANGE_RATE), pr = Number(x.CLOSE_PRICE)
      rows[x.SECURITY_CODE] = [
        String(x.SECURITY_NAME_ABBR || '').trim(),
        Math.round((Number(x.PRIME_INFLOW) || 0) / 1e4),        /* 元 → 万元（与 mon/days 同单位） */
        isFinite(chg) && x.CHANGE_RATE !== null ? Math.round(chg * 100) : null,   /* % → bp */
        isFinite(pr) && x.CLOSE_PRICE !== null ? pr : null
      ]
    }
    raw += d.length
    if (total && raw >= total) break
    if (outOfBudget()) break
    await wait(DC_GAP_MS)
  }
  if (!Object.keys(rows).length) return null
  console.log('个股资金 ' + dateStr + '：' + raw + '/' + (total || '?') + ' 只')
  return { d: dateStr, rows: rows }
}

/* ★ 纯函数（无网络，可单测）：板块成分 × 个股资金 → 每板块主力净流入前 N
 *   行格式 [代码, 名称, 主力净额万元, 涨跌幅bp, 收盘价]；只取 names 里的板块（页面可见全集）。
 *   排序键 = 主力净额（万元）降序；NaN 不进候选（fetchStockFlow 已把 null 转 null，此处 0 视为有效值）。 */
function topStocksForBoards(members, srows, names, topN) {
  const n = topN || STK_TOP_N
  const m = {}
  let nb = 0, ns = 0
  for (const bk of Object.keys(names)) {
    const cs = members[bk]
    if (!cs || !cs.length) continue
    const hits = []
    for (const c of cs) { const v = srows[c]; if (v) hits.push([c, v[0], v[1], v[2], v[3]]) }
    if (!hits.length) continue
    hits.sort((a, b) => b[2] - a[2])
    m[bk] = hits.slice(0, n)
    nb++; ns += m[bk].length
  }
  return { m: m, nb: nb, ns: ns }
}

/* ★ 纯函数（无网络，可单测）：板块成分 × 个股资金 → 每板块的**板块状态**
 *   返回 { BK: [涨家数, 跌家数, 平家数, 涨幅中位bp, 领涨股代码, 领涨股名, 领涨涨幅bp] }
 * 为什么要它（2026-10-10 用户报障「扩散度和核心没了」）：
 *   页面每行的「扩散 X%（涨 a/跌 b）」和「★核心」原来只来自**东财实时 clist 的 f104/f105/f106**。
 *   本机出口 IP 被东财封后，nUp/nDown 全为空 → flowBreadth 返回 NaN → 扩散度不显示、
 *   ★核心（要求扩散≥60%）也标不出来。而这个信息**用已经抓到手的两份数据就能算**：
 *   成分股名单（RPT_BOARD_CONSTITUENT）× 每只票当日涨跌幅（RPT_DMSK_TS_STOCKNEW）。
 *   ⇒ 零额外请求，且是收盘口径、不依赖东财实时。
 * 口径诚实说明：这是**本地按东财板块成分股当日涨跌幅自算**，不是东财官方家数；
 *   停牌/无成交的票不计入（东财官方口径可能不同），差异通常极小，但不得宣称与官方一致。 */
function boardStateFromMembers(members, srows, names) {
  const s = {}
  let nb = 0
  for (const bk of Object.keys(names)) {
    const cs = members[bk]
    if (!cs || !cs.length) continue
    let up = 0, dn = 0, fl = 0, best = null, nLead = 0
    const chgs = []
    for (const c of cs) {
      const v = srows[c]
      if (!v) continue
      const chg = v[2]                 /* bp；null = 当日无数据（停牌等）→ 不计入 */
      if (chg == null || !isFinite(chg)) continue
      if (chg > 0) up++; else if (chg < 0) dn++; else fl++
      chgs.push(chg)
      /* ⚠️ 比较的是 lead[2]（涨幅 bp），不是 lead[1]（名称）—— 拿字符串比数字恒为 false，
         会让"领涨股"永远停在第一个成分股上（写错过一次，靠单测抓出来）。 */
      if (!best || chg > best[2]) { best = [c, v[0], chg]; nLead = 1 }
      else if (chg === best[2]) nLead++
    }
    if (!chgs.length) continue
    /* ⚠️ 必须从 null 起挑：若把 lead 初值设成 best，lead[3]（净额）是 undefined，
       则 `v[1] > lead[3]` 恒为 false ⇒ 挑不出任何一个 → 并列规则形同虚设（写完即被单测抓出）。 */
    let lead = null
    if (nLead > 1) {
      /* ★ 2026-10-11（用户追问「领涨的对吗」）：并列时取谁**必须有确定性规则**。
       *   旧写法 `chg > lead[2]` 是严格大于 → 并列保留"先遇到的"，而成分表返回顺序不稳定
       *   ⇒ 结果不可复现，且与东财官方 f128 对不上（实测 2026-10-09 锂矿概念：
       *   科力远 600478 与 金圆股份 000546 同为 +9.91% 涨停，官方给科力远、旧算法随机给了一个）。
       *   规则（预注册、写死、不看结果调）：涨幅 bp 降序 → 主力净额万元 降序 → 代码 升序。
       *   "净额更大的那个领涨"比"表里先出现的"更可解释。 */
      for (const c of cs) {
        const v = srows[c]
        if (!v || v[2] !== best[2]) continue
        if (!lead || v[1] > lead[3] || (v[1] === lead[3] && c < lead[0])) lead = [c, v[0], v[2], v[1]]
      }
    }
    if (!lead) lead = best
    chgs.sort((a, b) => a - b)
    const med = chgs[chgs.length >> 1]
    /* 第 8 位 = 并列只数（1 = 唯一）。前端并列 >1 时如实标「(并列N只)」，不让人误以为只有一个龙头。 */
    s[bk] = [up, dn, fl, med, lead[0], lead[1], lead[2], nLead]
    nb++
  }
  return { s: s, nb: nb }
}

/* 组装 stk 段：{ d, m, s, nb, ns, nbs }（网络部分；两个 join 都走上面的纯函数）
 *   m = 每板块主力净流入前 5 个股；s = 每板块状态（涨跌家数 / 领涨股），供页面补扩散度与★核心。 */
async function buildBoardTopStocks(candDates, names) {
  const members = await fetchBoardMembers()
  if (!Object.keys(members).length) throw new Error('板块成分为空（datacenter-web 无返回）')
  let sf = null
  for (const dt of candDates) {
    if (!dt) continue
    sf = await fetchStockFlow(dt)
    if (sf) break
    console.log('⚠️ ' + dt + ' 无个股资金（未更新？）→ 换候选交易日')
    await wait(DC_GAP_MS)
  }
  if (!sf) throw new Error('候选交易日 ' + candDates.filter(Boolean).join('/') + ' 均无个股资金')
  const r = topStocksForBoards(members, sf.rows, names, STK_TOP_N)
  const st = boardStateFromMembers(members, sf.rows, names)
  return { d: sf.d, m: r.m, s: st.s, nb: r.nb, ns: r.ns, nbs: st.nb }
}

/* 自检模式（node flow-daily.js --stkcheck）：下载云端现有存档取 names，只跑 stk 段并打印，
 * 写/不写由 --dry 决定。用途 = 在不碰 push2（本机被封）的前提下验证这段链路。 */
async function stkCheck() {
  const urls = [
    'https://raw.githubusercontent.com/zyh19870426/stock-alert/main/flow-history.json',
    'https://cdn.jsdelivr.net/gh/zyh19870426/stock-alert@main/flow-history.json'
  ]
  let hist = null
  for (const u of urls) {
    try { hist = await fetchJson(u, 20000); if (hist && hist.days) break } catch (e) { hist = null }
  }
  if (!hist || !hist.names) throw new Error('云端存档取不到，无法 stk 自检')
  const t = bjToday()
  const cands = [t, hist.updated]
  if (hist.days.length) cands.push(hist.days[hist.days.length - 1].d)
  console.log('stk 自检：names ' + Object.keys(hist.names).length + ' 个板块，候选交易日 ' +
    cands.filter(Boolean).join(' / '))
  const stk = await buildBoardTopStocks(cands, hist.names)
  const kb = Math.round(JSON.stringify(stk.m).length / 1024)
  console.log('[stkcheck] 数据日 ' + stk.d + ' · ' + stk.nb + ' 板块 × 前 ' + STK_TOP_N +
    '（' + stk.ns + ' 行）· ' + kb + 'KB')
  console.log('[stkcheck] 板块状态 ' + stk.nbs + ' 个 · ' + Math.round(JSON.stringify(stk.s).length / 1024) + 'KB')
  const sample = ['BK1033', 'BK1036', 'BK0433'].filter(b => stk.m[b])
  for (const bk of sample) {
    const s = stk.s[bk] || []
    console.log('  ' + bk + ' ' + JSON.stringify(hist.names[bk][0]) + ': ' +
      stk.m[bk].map(x => x[1] + '(' + (x[2] / 1e4).toFixed(2) + '亿)').join(' '))
    if (s.length) console.log('     状态: 涨' + s[0] + '/跌' + s[1] + '/平' + s[2] + ' 扩散 ' +
      (s[0] / Math.max(1, s[0] + s[1] + s[2]) * 100).toFixed(1) + '% 中位涨幅 ' + (s[3] / 100).toFixed(2) +
      '% 领涨 ' + s[5] + '(' + (s[6] / 100).toFixed(2) + '%)' + (s[7] > 1 ? '（并列' + s[7] + '只）' : ''))
  }
  if (DRY) { console.log('[dry] 不写盘'); return }
  hist.stk = stk
  fs.writeFileSync(HIST_PATH, JSON.stringify(hist))
  console.log('已写 flow-history.json（含 stk 段）')
}

/* type: 2=行业板块 3=概念板块
 * 返回 { boards: {bk:[名称,f62万元,chgBp]}, total: 接口给出的板块总数, sides: 成功侧数(0~2), expect: 本脚本口径下的应有条数 }
 * ⚠️ 2026-10-09 重写：
 *   · 旧结论「必须走 push2delay」已作废 —— 三个域名共享风控，谁都会被掐；
 *   · 两侧（流入 po=1 / 流出 po=0）**独立容错**：只做成一侧也接受，
 *     否则一个 502 就让当日**整档**丢失（这正是 10-08/10-09 存档停在 09-30 的原因）；
 *   · 两侧都失败才抛错（真故障，需要暴露出来）。
 * ★ 2026-12-07：返回值补 total / sides / expect —— 让「这次到底取全了没有」有客观依据。
 *   旧实现只返回 boards，残缺与完整在数据里长得一样，于是 11-02~11-05（行业仅 1 条）、
 *   12-01（概念仅 13 条）、12-04（行业 100/概念 97）这些残缺档照样被当成"当日已存档"，
 *   当天再也不会补。expect = min(total, pz*2)：pz 每条侧最多回 pz 条（接口硬上限 100），
 *   两侧合起来最多 pz*2 条 —— 这是脚本口径下的满分，不需要人去拍阈值。 */
async function fetchBoards(type, pz, allPages) {
  const mk = function (po, pn) {
    return 'https://push2delay.eastmoney.com/api/qt/clist/get?pn=' + (pn || 1) + '&pz=' + pz +
      '&po=' + po + '&np=1&fltt=2&invt=2&fid=f62&fs=m:90+t:' + type +
      '&fields=f12,f14,f2,f3,f62&ut=b2884a393a59ad64002292a3e90d46a5'
  }
  const d1 = [], d0 = []
  let e1 = null, e0 = null
  let total = 0
  try {
    const j1 = await getJSON(mk(1, 1), 3)
    ;((j1 && j1.data && j1.data.diff) || []).forEach(x => d1.push(x))
    if (j1 && j1.data && Number(j1.data.total) > 0) total = Number(j1.data.total)
    /* ★ 2026-10-13：新增 allPages —— 接口 pz 硬上限 100，默认只取 pn=1 两侧 ⇒ 板块名只覆盖约 1/3
     * （东财实际 行业≈496 / 概念≈506），会让「板块两融占比」榜出现大批无名板块（BKxxxx）。
     * allPages=true 时按 total 翻页取满（≤20 页），仅 margin-sector 使用；flow-daily 默认 false 不受影响。 */
    if (allPages && j1 && j1.data && Number(j1.data.total) > pz) {
      const pages = Math.min(20, Math.ceil(Number(j1.data.total) / pz))
      for (let pn = 2; pn <= pages; pn++) {
        if (outOfBudget()) { console.log('⚠️ 预算到点，t=' + type + ' 板块名翻页停在第 ' + (pn - 1) + ' 页'); break }
        try {
          const jp = await getJSON(mk(1, pn), 3)
          ;((jp && jp.data && jp.data.diff) || []).forEach(x => d1.push(x))
        } catch (e) { console.log('⚠️ t=' + type + ' 第 ' + pn + ' 页失败：' + e.message + '（停止翻页）'); break }
        await wait(200)
      }
    }
  } catch (e) { e1 = e }
  if (!allPages && !outOfBudget()) {
    try {
      const j0 = await getJSON(mk(0, 1), 3)
      ;((j0 && j0.data && j0.data.diff) || []).forEach(x => d0.push(x))
    } catch (e) { e0 = e }
  }
  const diff = d1.concat(d0)
  if (!Array.isArray(diff) || !diff.length) {
    throw new Error('clist 两侧均失败（t=' + type + '）' +
      (e1 ? ' | 流入侧:' + e1.message : '') + (e0 ? ' | 流出侧:' + e0.message : ''))
  }
  if (e1 || e0) console.log('⚠️ t=' + type + ' 只取到一侧（' + (e1 ? '流入侧失败:' + e1.message : '') +
    (e0 ? '流出侧失败:' + e0.message : '') + '）→ 接受部分数据')
  const out = {}
  for (const d of diff) {
    if (!d.f12) continue
    out[String(d.f12)] = [
      String(d.f14 || '').trim(),
      Math.round((Number(d.f62) || 0) / 1e4),
      Math.round((Number(d.f3) || 0) * 100)
    ]
  }
  /* sides：流入/流出两侧各算一次成功（allPages 模式只有流入侧） */
  let sides = 0
  if (!e1) sides++
  if (!allPages && !e0) sides++
  return {
    boards: out,
    total: total,
    sides: sides,
    expect: allPages ? Math.max(total, Object.keys(out).length) : Math.min(total || pz * 2, pz * 2)
  }
}

/* 单板块 daykline(35 天) → 当月累计(元→万元取整) + 月内连续天数(±) */
async function fetchMonth(bk, monthPrefix) {
  const url = 'https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get?lmt=35&klt=101&secid=90.' + bk +
    '&fields1=f1,f2,f3,f7&fields2=f51,f52'
  const j = await getJSONFast(url)
  const kl = (j && j.data && j.data.klines) || []
  let cum = 0, has = false, streak = 0
  for (const line of kl) {
    const p = String(line).split(',')
    if (p.length < 2 || p[0].indexOf(monthPrefix) !== 0) continue
    const f = parseFloat(p[1])
    if (isFinite(f)) { cum += f; has = true }
  }
  for (let i = kl.length - 1; i >= 0; i--) {
    const p = String(kl[i]).split(',')
    if (p.length < 2 || p[0].indexOf(monthPrefix) !== 0) break
    const f = parseFloat(p[1])
    if (!isFinite(f)) break
    if (streak === 0) { if (f > 0) streak = 1; else if (f < 0) streak = -1; else break }
    else if (streak > 0) { if (f > 0) streak++; else break }
    else { if (f < 0) streak--; else break }
  }
  return has ? [Math.round(cum / 1e4), streak] : null
}

/* 交易日判定统一走 trade-day.js（单一真源）：日历（日线最新交易日）+ 实时行情时间戳
 * 双信号取「或」，避免任一接口滞后把真实交易日误判成非交易日 */
const TD = require('./trade-day.js')

/* ---------- 当月累计的两个纯函数（★ 2026-10-10 新增，可单测）----------
 * 为什么要把它们抽出来：旧实现**只把 daykline 用来"补 days"**，cum/streak 仍旧从 days 求和。
 * 于是 days 一旦断档（2026-10-08 那次 run 被 15 分钟超时 cancel 掉），当月就只剩 10-09 一天，
 * 「当月累计」退化成单日值、「月内连续天数」全塌成 ±1 —— 这正是用户看到的
 * 「流入都是连续 3 天的，现在变成 1 天」。daykline 一次就返回 35 天，信息本来就在手上。
 * 现在：daykline 的当月序列**直接**算 cum/streak/nCov，与 days 求和取"纳入天数更多"的那个。 */

/* 日期升序的 [{d:'YYYYMMDD', f:万元}] → 当月累计 / 月内连续天数(±) / 纳入交易日数 */
function monthFromSeq(seq, monthPrefix) {
  let cum = 0, has = false, n = 0
  for (const x of seq) {
    if (!x || String(x.d).indexOf(monthPrefix) !== 0) continue
    if (!isFinite(x.f)) continue
    cum += x.f; has = true; n++
  }
  let streak = 0
  for (let i = seq.length - 1; i >= 0; i--) {
    const x = seq[i]
    if (!x || String(x.d).indexOf(monthPrefix) !== 0) break
    const f = x.f
    if (!isFinite(f)) break
    if (streak === 0) { if (f > 0) streak = 1; else if (f < 0) streak = -1; else break }
    else if (streak > 0) { if (f > 0) streak++; else break }
    else { if (f < 0) streak--; else break }
  }
  return has ? [Math.round(cum), streak, n] : null
}

/* 东财 daykline（fields2=f51,f52）→ 日期升序序列，单位元→万元（与 days/mon 一致） */
function seqFromKlines(kl) {
  const seq = []
  for (const line of (kl || [])) {
    const p = String(line).split(',')
    if (p.length < 2) continue
    const f = parseFloat(p[1])
    if (!isFinite(f)) continue
    seq.push({ d: p[0], f: Math.round(f / 1e4) })
  }
  return seq
}

/* 日档 days（[名称, f62万元, chgBp]）→ 该板块的日期升序序列 */
function seqFromDays(days, type, bk) {
  const seq = []
  for (const d of (days || [])) {
    const g = type === 2 ? d.ind : d.con
    const v = g && g[bk]
    if (v && v.length >= 3 && isFinite(v[1])) seq.push({ d: d.d, f: v[1] })
  }
  return seq
}

/* mon = 当月累计 + 月内连续天数 + 纳入交易日数。
 * 增量架构不变（covered 的板块零请求）；区别是**请求到的 daykline 会直接被采用**，
 * 不再依赖 days 是否被补齐 ⇒ 断档月的数值立刻正确，回补只跑完一半也有意义（跑完的板块是对的）。
 * ★ push2his 对 Actions IP 高频限流（2026-09-30 首跑 61/200 成功、30% 成功率实测），
 *   所以：当天补不齐没关系，失败的板块次日重试，随每日 cron 逐日补齐；
 *   全部交易日已覆盖的板块零请求，稳态每天只发 4 个 clist。 */
async function buildMonthIncremental(names, type, monthPrefix, days, tradeDates, todayStr) {
  const mon = {}
  const monthTrade = (tradeDates || []).filter(d => d.indexOf(monthPrefix) === 0)
  const lastTradeDay = monthTrade.length ? monthTrade[monthTrade.length - 1] : todayStr
  let need = 0, ok = 0, direct = 0, bad = 0
  const t0 = Date.now()
  /* 回补预算 = min(全局剩余 − 90s 预留给写盘, 11 分钟)。
   * ★ 2026-10-10 由 8 分钟提到 11 分钟：589 个板块 × 400ms 间隔本身就是 3.9 分钟纯等待，
   *   加上单请求耗时，8 分钟不够跑完一整轮 ⇒ 断档月永远补不齐（用户看到连续天数塌成 ±1）。
   *   daykline 走 push2his，与 clist 是同一风控域但不同端点，400ms 仍属保守。 */
  const MON_BUDGET_MS = Math.max(0, Math.min(11 * 60 * 1000, leftMs() - 90000))
  for (const bk of Object.keys(names)) {
    /* ★ 2026-10-10：只处理属于本 type 的板块。
     * names[bk] = [名称, 2|3]（2=行业 3=概念），两趟回补各扫 524 个名字。
     * 不加这个闸门时，概念趟会为 268 个行业板块发 daykline（seqD 恒空 → covered 恒 false），
     * 每个板块被请求两次 ⇒ 1048 个请求 ≈ 7 分钟，正是「一轮跑不完、断档月永远补不齐」的原因之一。 */
    if (names[bk] && names[bk][1] && names[bk][1] !== type) continue
    const seqD = seqFromDays(days, type, bk)
    const have = {}
    for (const x of seqD) have[x.d] = 1
    /* 增量判定：当月全部「已过交易日」都在日档里 → 零请求（对齐交易日历，不用自然日） */
    const covered = monthTrade.length
      ? monthTrade.every(d => have[d])
      : seqD.length > 0
    let best = monthFromSeq(seqD, monthPrefix)
    /* ★ --backfill：跳过增量判定，每个板块都取一次，把 35 天窗口里所有缺口一次补齐 */
    if (!covered || BACKFILL) {
      need++
      if (Date.now() - t0 > MON_BUDGET_MS) { if (best) mon[bk] = best; continue }  /* 预算到点：用已有的，剩余次日再补 */
      try {
        const url = 'https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get?lmt=35&klt=101&secid=90.' + bk +
          '&fields1=f1,f2,f3,f7&fields2=f51,f52'
        const j = await getJSONFast(url)
        const kl = (j && j.data && j.data.klines) || []
        /* ① 直接用 daykline 的当月序列算 cum/streak（不依赖 days 是否补齐）——本段的核心修复 */
        const fromK = monthFromSeq(seqFromKlines(kl), monthPrefix)
        if (fromK && (!best || fromK[2] > best[2])) { best = fromK; direct++ }
        /* ② 顺带把日档缺的日期写回 days（保持 days 语义完整，供其它功能/交叉核对用） */
        let added = 0
        for (const line of kl) {
          const p = String(line).split(',')
          if (p.length < 2) continue
          /* 常规跑只写"当月"缺失日；--backfill 时写窗口内**所有**缺失日（11-09~11-20 这类
           * 跨月缺口只能靠它补，因为一次 daykline 就带 35 天，不要白不要） */
          if (!BACKFILL && p[0].indexOf(monthPrefix) !== 0) continue
          if (have[p[0]]) continue
          const f = Math.round((parseFloat(p[1]) || 0) / 1e4)
          let slot = days.find(x => x.d === p[0])
          if (!slot) { slot = { d: p[0], ind: {}, con: {} }; days.push(slot); days.sort((a, b) => a.d < b.d ? -1 : 1) }
          const g = type === 2 ? slot.ind : slot.con
          if (!g[bk]) { g[bk] = [String(names[bk] && names[bk][0] || bk), f, 0]; added++ }
        }
        ok++
        if (added) console.log('  · ' + bk + ' 回补 ' + added + ' 个缺失交易日')
      } catch (e) {
        /* 失败次日重试；但要**说话**——静默吞错正是"跑绿了数据却是残的"的来源 */
        bad++
        if (bad <= 3) console.log('  ✖ ' + bk + ' daykline 失败：' + e.message)
      }
      await new Promise(r => setTimeout(r, MON_GAP_MS))
    }
    if (best) mon[bk] = best
  }
  const cov = Object.keys(mon).map(k => mon[k][2]).sort((a, b) => a - b)
  const med = cov.length ? cov[cov.length >> 1] : 0
  console.log('mon(' + (type === 2 ? 'ind' : 'con') + '): 回补 ' + need + ' 板块（成功 ' + ok +
    '，失败 ' + bad + '，其中直接采信 daykline ' + direct + '），mon 条目 ' + Object.keys(mon).length +
    '，当月交易日 ' + monthTrade.length + ' 天（最新 ' + lastTradeDay + '），纳入天数中位 ' + med)
  return mon
}

async function main() {
  const bj = bjToday()
  /* 交易日闸门：非交易日直接退出（不写盘）——cron 是工作日制，不认 A 股节假日。
   * ★ 2026-11-23 根因修复：原代码用「北京自然日」当数据日 + 判定日，但 Actions 调度
   *   延迟常跨到次日凌晨（实测 11-20 的 run 在北京 11-21 00:55 才跑）：拿到 11-20 的
   *   行情/日历，判定日却是 11-21 ⇒ 误判「非交易日」跳过，存档从 11-06 起停更 17 天。
   *   改为以【行情数据日】为准：qDate(行情戳) 与 lastCal(日线日历) 取较新者，
   *   用它判定 + 写盘；任一信号存在即按该信号日判定，两个都没有才 fail-open。 */
  const g = await TD.gate()
  const tradeDates = g.dates
  const qDay = g.qDate ? (g.qDate.slice(0,4) + '-' + g.qDate.slice(4,6) + '-' + g.qDate.slice(6,8)) : null
  const dataDay = (qDay && g.lastCal && qDay > g.lastCal) ? qDay : (g.lastCal || qDay || bj)
  const hasSignal = !!(g.lastCal || qDay)
  const tradingOK = hasSignal ? (dataDay === g.lastCal || dataDay === qDay) : null
  if (tradingOK === false) {
    console.log('非交易日（交易日历最新 ' + (g.lastCal || '?') + '，行情时间戳 ' + (g.qDate || '?') +
      '，数据日 ' + dataDay + '）→ 跳过，不写盘')
    return
  }
  if (tradingOK === null) console.log('⚠️ 交易日历与行情时间戳都取不到（' + TD.describe(g) + '），按原有流程继续')
  const t = dataDay
  const monthPrefix = t.slice(0, 7)
  console.log('数据日 ' + t + '（北京自然日 ' + bj + '，行情戳 ' + (g.qDate || '?') + '，日历最新 ' + (g.lastCal || '?') + '）')
  /* 行业/概念独立容错：一侧全挂也保留另一侧，避免「一次 502 → 当日整档丢失」。
   * 两侧全挂才抛错（这是真故障，必须让 workflow 报红以便发现）。 */
  let ind = {}, con = {}, eInd = null, eCon = null
  let indR = null, conR = null
  try { indR = await fetchBoards(2, 100); ind = indR.boards } catch (e) { eInd = e }
  try { conR = await fetchBoards(3, 80); con = conR.boards } catch (e) { eCon = e }
  const nInd = Object.keys(ind).length
  const nCon = Object.keys(con).length
  /* 本脚本口径下的"满分条数"：min(接口 total, pz*2)。两侧中有一侧失败也算残缺。 */
  const expInd = indR ? indR.expect : 0
  const expCon = conR ? conR.expect : 0
  if (!nInd && !nCon) {
    throw new Error('行业+概念两侧均取不到数据' +
      (eInd ? ' | 行业:' + eInd.message : '') + (eCon ? ' | 概念:' + eCon.message : ''))
  }
  if (eInd || eCon) console.log('⚠️ 部分数据源失败 → 只写成功的一侧（' +
    (eInd ? '行业:' + eInd.message : '') + (eCon ? ' 概念:' + eCon.message : '') + '）')

  let hist = { names: {}, days: [] }
  let prevStk = null
  if (fs.existsSync(HIST_PATH)) {
    try {
      const prev = JSON.parse(fs.readFileSync(HIST_PATH, 'utf8'))
      if (prev && prev.days) {
        /* ★ 2026-10-10：stk（板块→前5个股）必须一并继承，否则本段失败时会丢上一次的存档 */
        hist = { names: prev.names || {}, days: prev.days, mon: prev.mon, stk: prev.stk }
        prevStk = prev.stk || null
      }
    } catch (e) { console.log('⚠️ 旧存档解析失败，重建：' + e.message) }
  }

  /* names 只增不改（板块名基本不变），days 里当天**按 BK 合并**（见下）
   * ★ 2026-12-07：原来这里写的是 hist.days[idx] = todayEntry（整体替换）。
   *   闸门现在会在当日存档残缺时当天继续补跑（最多 3 次），若后一轮整体替换，
   *   某轮少取一截就会把前面已取到的板块覆盖丢失 —— 越补越差。
   *   合并口径：同一 BK 用新值（同一交易日的快照，新值更新），旧有新无的保留。
   *   多轮只增不减，单调趋向完整。 */
  for (const bk of Object.keys(ind)) hist.names[bk] = [ind[bk][0], 2]
  for (const bk of Object.keys(con)) if (!hist.names[bk]) hist.names[bk] = [con[bk][0], 3]
  const idx = hist.days.findIndex(x => x.d === t)
  const prevEntry = idx >= 0 ? hist.days[idx] : null
  const mInd = mergeBoards(prevEntry && prevEntry.ind, ind)
  const mCon = mergeBoards(prevEntry && prevEntry.con, con)
  const prevT = (prevEntry && prevEntry.t) || {}
  const prevS = (prevEntry && prevEntry.s) || {}
  const todayEntry = {
    d: t,
    ind: mInd,
    con: mCon,
    /* t = 该交易日接口给出的应有条数（自证基准，闸门据此判"残缺"）
       s = 各类型成功侧数（2 = 流入/流出两侧都成；s<2 也算残缺） */
    t: {
      ind: Math.max(Number(prevT.ind) || 0, expInd),
      con: Math.max(Number(prevT.con) || 0, expCon)
    },
    s: {
      ind: Math.max(Number(prevS.ind) || 0, indR ? indR.sides : 0),
      con: Math.max(Number(prevS.con) || 0, conR ? conR.sides : 0)
    }
  }
  const addedInd = Object.keys(mInd).length - (prevEntry && prevEntry.ind ? Object.keys(prevEntry.ind).length : 0)
  const addedCon = Object.keys(mCon).length - (prevEntry && prevEntry.con ? Object.keys(prevEntry.con).length : 0)
  if (prevEntry) console.log('当日已有记录 → 合并（行业 ' + addedInd + '，概念 ' + addedCon + ' 条为本次新增）')
  if (idx >= 0) hist.days[idx] = todayEntry
  else hist.days.push(todayEntry)
  if (hist.days.length > KEEP) hist.days = hist.days.slice(-KEEP)

  /* ---- 板块 → 当日主力净流入前 5 个股（★ 2026-10-10 新增，见文件上半部说明）----
   * 放在 mon 回补**之前**：本段 ~50s 确定性完成，mon 是增量回补（部分完成也有价值）；
   * 顺序反过来会让 mon 把预算吃光、stk 当天落空。
   * 失败只降级（保留上次存档），绝不阻断日档写出。 */
  if (!NOSTK) {
    try {
      const cands = [t]
      if (tradeDates && tradeDates.length) cands.push(tradeDates[tradeDates.length - 1])
      console.log('开始抓「板块→前5个股」（datacenter-web，' + cands.filter(Boolean).join(' / ') + '）…')
      const stk = await buildBoardTopStocks(cands, hist.names)
      if (stk && stk.nb) {
        hist.stk = stk
        console.log('stk: ' + stk.nb + ' 板块 × 前 ' + STK_TOP_N + '（' + stk.ns + ' 行）+ 板块状态 ' +
          stk.nbs + ' 个，数据日 ' + stk.d + '，约 ' +
          Math.round((JSON.stringify(stk.m).length + JSON.stringify(stk.s).length) / 1024) + 'KB')
      } else {
        console.log('⚠️ stk 为空 → 保留上次存档')
        if (prevStk) hist.stk = prevStk
      }
    } catch (e) {
      console.log('⚠️ stk 生成失败（不阻断日档，保留上次）：' + e.message)
      if (prevStk) hist.stk = prevStk
    }
  }

  /* 月度累计（增量回补）：概念优先（用户关注度较高），行业随后；8 分钟预算线防超时。
   * ⚠️ mon 必须容错：mon 被限流卡死时不能 cancel 掉整个 run（否则当日 days 增量
   *    也丢——commit 在 mon 之后）。mon 失败 → 本日 mon 空缺，页面端浏览器
   *    daykline 兜底，次日 cron 重试。 */
  if (!NOMON) {
    try {
      console.log('开始月度累计增量回补（' + monthPrefix + '）…')
      hist.mon = { ind: {}, con: {}, month: monthPrefix }
      hist.mon.con = await buildMonthIncremental(hist.names, 3, monthPrefix, hist.days, tradeDates, t)
      hist.mon.ind = await buildMonthIncremental(hist.names, 2, monthPrefix, hist.days, tradeDates, t)
      /* ★ 当月「应有交易日数」：页面据此判断当月累计是否完整。
       * 每板块的纳入天数在 mon[bk][2]（nCov）；nCov < nTrade 就说明这个板块的月累计不完整，
       * 页面必须如实标注，不许再一律宣称「全月真值」。 */
      hist.mon.nTrade = (tradeDates || []).filter(d => d.indexOf(monthPrefix) === 0).length
    } catch (e) {
      console.log('⚠️ mon 回补失败（不阻断日档保存，次日重试）：' + e.message)
      delete hist.mon
    }
  }

  hist.updated = t
  /* 体积硬守卫：算在 stk / mon 都写完之后，否则低估体积。
   * 板块数暴涨（11-27 曾 318 行业 + 534 概念）时 KEEP=30 也可能顶到 1MB；
   * 宁可少几天历史，也不能让主档越过 1MB —— 那样 GitHub contents API（单文件上限 1MB）
   * 只回空壳，页面「权威源」整条失效，只剩 jsDelivr 单源。 */
  const capped = capSize(hist, MAX_BYTES, 5)
  const body = capped.body
  if (capped.trimmed) console.log('⚠️ 体积守卫：为守住 ' + Math.round(MAX_BYTES / 1024) + 'KB 再裁掉 ' +
    capped.trimmed + ' 天历史（现 ' + hist.days.length + ' 天，' + Math.round(capped.bytes / 1024) + 'KB）')
  const nMon = hist.mon ? (Object.keys(hist.mon.ind).length + Object.keys(hist.mon.con).length) : 0
  const nStk = hist.stk && hist.stk.m ? Object.keys(hist.stk.m).length : 0
  const mIndN = Object.keys(mInd).length, mConN = Object.keys(mCon).length
  const summary = t + '  行业 ' + nInd + '→' + mIndN + '(应 ' + todayEntry.t.ind + ') + 概念 ' +
    nCon + '→' + mConN + '(应 ' + todayEntry.t.con + ')  存档 ' + hist.days.length +
    ' 天  mon ' + nMon + '  stk ' + nStk + '板块@' + (hist.stk ? hist.stk.d : '—') +
    '  ' + Math.round(body.length / 1024) + 'KB'
  /* 「这一档到底全不全」：达到接口自证的应有条数且两侧都成功才算完整。
   * 闸门（flow-gate.js）读 flow-stamp.json 的 ok/attempts 决定当天还要不要再补。 */
  const ok = boardsCovered(mIndN, todayEntry.t.ind, todayEntry.s.ind) &&
             boardsCovered(mConN, todayEntry.t.con, todayEntry.s.con)
  if (DRY) {
    console.log('[dry] ' + summary + '  ok=' + ok)
    return
  }
  fs.writeFileSync(HIST_PATH, body)
  console.log('已写 flow-history.json：' + summary)
  try {
    let st = {}
    try { st = JSON.parse(fs.readFileSync(STAMP_PATH, 'utf8')) } catch (e) { }
    st = {
      d: t,
      attempts: (st && st.d === t && Number(st.attempts)) ? Number(st.attempts) : 0,
      ok: ok,
      nInd: mIndN, nCon: mConN,
      expInd: todayEntry.t.ind, expCon: todayEntry.t.con,
      sInd: todayEntry.s.ind, sCon: todayEntry.s.con,
      at: new Date(Date.now() + 8 * 3600 * 1000).toISOString().slice(0, 19).replace('T', ' ') + ' +08'
    }
    fs.writeFileSync(STAMP_PATH, JSON.stringify(st))
    console.log('stamp: ok=' + ok + '（行业 ' + st.nInd + '/' + st.expInd + '·' + st.sInd + '侧，概念 ' +
      st.nCon + '/' + st.expCon + '·' + st.sCon + '侧）')
  } catch (e) {
    console.log('⚠️ 写 flow-stamp.json 失败（不影响存档，闸门会按未达标多试几次）：' + e.message)
  }
}

/* 作为脚本运行才执行 main；被 require 时只导出（供 _tests 调用真实实现，不复制逻辑） */
if (require.main === module) {
  const entry = process.argv.includes('--stkcheck') ? stkCheck : main
  entry().catch(function (e) {
    console.error('flow-daily 失败: ' + (e && e.message ? e.message : e))
    process.exit(1)
  })
} else {
  module.exports = {
    mergeBoards: mergeBoards,
    boardsCovered: boardsCovered,
    capSize: capSize,
    topStocksForBoards: topStocksForBoards,
    boardStateFromMembers: boardStateFromMembers,
    monthFromSeq: monthFromSeq,
    seqFromKlines: seqFromKlines,
    seqFromDays: seqFromDays,
    /* ★ 2026-12-07：端点→域名 路由与响应校验，导出以便单测（这是"静默脏数据"的唯一闸门） */
    routeOf: routeOf,
    hostSwap: hostSwap,
    emValidate: emValidate,
    STK_TOP_N: STK_TOP_N,
    qstr: qstr,
    /* ★ 2026-10-10：板块成员 / 板块名 / datacenter-web 通道导出，供 margin-sector.js 复用（单一真源） */
    fetchBoardMembers: fetchBoardMembers,
    fetchBoards: fetchBoards,
    dcGet: dcGet
  }
}
