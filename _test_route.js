/* 本地单测：端点→域名路由 与 响应完整性校验（不联网，纯逻辑）
 * 覆盖的就是这次事故的两个要件：
 *   ① daykline 不能被"只回 1 根"的延时域名糊弄过去（静默丢 34 天历史）
 *   ② clist 不能被打到 502/ECONNRESET 的域名上去（白撞风控）
 * 跑法：node _test_route.js
 */
'use strict'
const F = require('./flow-daily.js')
let pass = 0, fail = 0
function eq(name, got, want) {
  const g = JSON.stringify(got), w = JSON.stringify(want)
  if (g === w) { pass++; console.log('  ✅ ' + name) }
  else { fail++; console.log('  ❌ ' + name + '\n     得到 ' + g + '\n     期望 ' + w) }
}
function throws(name, fn, kw) {
  try { fn(); fail++; console.log('  ❌ ' + name + '（本应抛错却通过了）') }
  catch (e) {
    if (kw && e.message.indexOf(kw) < 0) { fail++; console.log('  ❌ ' + name + '（错误信息不含「' + kw + '」：' + e.message + '）') }
    else { pass++; console.log('  ✅ ' + name + ' → ' + e.message) }
  }
}

const CLIST = 'https://push2delay.eastmoney.com/api/qt/clist/get?pn=1&pz=100&fid=f62&fs=m:90+t:2'
const DAY = 'https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get?lmt=35&klt=101&secid=90.BK1033'

console.log('== 1. 路由表：每个端点只在自己能用的域名上 ==')
eq('clist → push2delay 优先', F.routeOf(CLIST).hosts[0], 'push2delay.eastmoney.com')
eq('clist 的 kind', F.routeOf(CLIST).kind, 'clist')
eq('daykline 只有 push2his（禁止回退到延时域名）', F.routeOf(DAY).hosts, ['push2his.eastmoney.com'])
eq('daykline 的 kind', F.routeOf(DAY).kind, 'daykline')

console.log('== 2. 域名替换：能换、且不误伤 ==')
const H = u => String(u).replace(/^https?:\/\//, '').split('/')[0]
eq('换成 push2his', H(F.hostSwap(CLIST, 'push2his.eastmoney.com')), 'push2his.eastmoney.com')
eq('路径不变', F.hostSwap(CLIST, 'push2his.eastmoney.com').split('/').slice(3).join('/'), CLIST.split('/').slice(3).join('/'))
eq('换两次不叠域名', H(F.hostSwap(F.hostSwap(CLIST, 'push2.eastmoney.com'), 'push2delay.eastmoney.com')), 'push2delay.eastmoney.com')
eq('数字分片也能换（探针用）', H(F.hostSwap(CLIST, '17.push2.eastmoney.com')), '17.push2.eastmoney.com')

console.log('== 3. 响应校验：残缺必须报错，不许静默 ==')
const kl = n => ({ data: { klines: Array.from({ length: n }, (_, i) => '2026-12-0' + ((i % 9) + 1) + ',1.0') } })
eq('35 根 → 通过', F.emValidate('daykline', kl(35), DAY) && 'ok', 'ok')
eq('20 根（下限）→ 通过', F.emValidate('daykline', kl(20), DAY) && 'ok', 'ok')
throws('1 根（push2delay 的典型返回值）→ 报错', () => F.emValidate('daykline', kl(1), DAY), '截断')
throws('0 根 → 报错', () => F.emValidate('daykline', kl(0), DAY), '截断')
throws('无 klines 字段 → 报错', () => F.emValidate('daykline', { data: {} }, DAY), '无 klines')
throws('data 缺失 → 报错', () => F.emValidate('daykline', {}, DAY), '无 klines')

const cl = n => ({ data: { total: n, diff: Array.from({ length: n }, () => ({ f12: 'BK1' })) } })
eq('10 条 → 通过', F.emValidate('clist', cl(10), CLIST) && 'ok', 'ok')
throws('0 条 → 报错', () => F.emValidate('clist', cl(0), CLIST), '为空')
throws('无 diff → 报错', () => F.emValidate('clist', { data: { total: 100 } }, CLIST), '无 diff')

console.log('\n结果：' + pass + ' 通过 / ' + fail + ' 失败')
process.exit(fail ? 1 : 0)
