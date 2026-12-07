/* 探测 datacenter RPT_DMSK_TS_STOCKNEW 对历史日期的支持范围 */
'use strict'
const https = require('https')
const UA = { 'User-Agent': 'Mozilla/5.0', 'Referer': 'https://data.eastmoney.com/' }
const DC = 'https://datacenter-web.eastmoney.com/api/data/v1/get?'
const q = o => Object.keys(o).map(k => encodeURIComponent(k) + '=' + encodeURIComponent(o[k])).join('&')
function get(d) {
  return new Promise(res => {
    const u = DC + q({
      reportName: 'RPT_DMSK_TS_STOCKNEW', columns: 'SECURITY_CODE', pageSize: 2, pageNumber: 1,
      filter: "(TRADE_DATE='" + d + "')", source: 'WEB', client: 'WEB'
    })
    https.get(u, { headers: UA, timeout: 20000 }, r => {
      let b = ''
      r.setEncoding('utf8')
      r.on('data', x => (b += x))
      r.on('end', () => {
        try {
          const j = JSON.parse(b)
          res(d + '  count=' + (j.result && j.result.count) + '  rows=' + ((j.result && j.result.data || []).length))
        } catch (e) { res(d + '  解析失败 ' + b.slice(0, 80)) }
      })
    }).on('error', e => res(d + '  ERR ' + e.message))
  })
}
;(async () => {
  for (const d of ['2026-12-07', '2026-12-04', '2026-12-03', '2026-12-02', '2026-12-01',
    '2026-11-27', '2026-11-20', '2026-11-09', '2026-11-06']) {
    console.log(await get(d))
    await new Promise(s => setTimeout(s, 400))
  }
})()
