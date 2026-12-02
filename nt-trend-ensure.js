/* nt-trend 兜底触发器（2026-12-02 新增）
 *
 * 为什么需要它：
 *   nt-trend-daily 自 2026-11-28 建立以来，**schedule 从未被 GitHub 触发过 0 次**
 *   （同仓 margin-risk / stock-monitor / nt-trbond 等 12 个 workflow 的 schedule 全部正常，
 *    唯独它一次都没有）⇒ 份额数据停在 11-30，页面看上去"没更新"，且没有任何报错。
 *   查不出 GitHub 内部调度原因，于是改成"寄生触发"：挂在**已验证能触发**的任务里，
 *   每次顺带探一次上交所披露日，发现比档案新就远程触发 nt-trend。幂等、可重复、失败不影响宿主。
 *
 * 判定口径（与 nt-trend.yml 的 Wait 步骤一致）：
 *   只比"数据自身的日期"（上交所 STAT_DATE vs nt-trend.json 的 meta.asOf），不看自然日，
 *   所以 CI 延迟到次日凌晨/节假日都不会误触发。
 *
 * 用法：node nt-trend-ensure.js   （需要环境变量 GH_TOKEN，权限 actions:write）
 */
'use strict';
const fs = require('fs');
const path = require('path');

const REPO = process.env.GITHUB_REPOSITORY || 'zyh19870426/stock-alert';
const TOKEN = process.env.GH_TOKEN || process.env.GITHUB_TOKEN || '';
const WF = 'nt-trend.yml';
const REF = process.env.GITHUB_REF_NAME || 'main';
const SSE = 'https://query.sse.com.cn/commonQuery.do?sqlId=COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L'
  + '&isPagination=true&pageHelp.pageSize=1&pageHelp.pageNo=1';

function readAsOf() {
  const p = path.join(__dirname, 'nt-trend.json');
  try {
    const j = JSON.parse(fs.readFileSync(p, 'utf8'));
    return (j.meta && j.meta.asOf) || j.asOf || '';
  } catch (e) {
    return '';
  }
}

async function sseLatest() {
  try {
    const r = await fetch(SSE, {
      headers: { 'User-Agent': 'Mozilla/5.0', Referer: 'http://www.sse.com.cn/' },
      signal: AbortSignal.timeout(25000)
    });
    const j = await r.json();
    const d = (j.pageHelp && j.pageHelp.data && j.pageHelp.data[0]) || {};
    return d.STAT_DATE || '';
  } catch (e) {
    console.log('⚠ 上交所探测失败（不触发）:', e.message);
    return '';
  }
}

(async () => {
  const asOf = readAsOf();
  const latest = await sseLatest();
  console.log('nt-trend 档案 asOf=' + (asOf || '无') + ' / 上交所最新披露=' + (latest || '无'));

  if (!latest || !asOf || latest <= asOf) {
    console.log('无需触发');
    return;
  }
  if (!TOKEN) {
    console.log('⚠ 已披露 ' + latest + ' 但缺 GH_TOKEN，无法远程触发');
    process.exit(1);
  }
  const r = await fetch('https://api.github.com/repos/' + REPO + '/actions/workflows/' + WF + '/dispatches', {
    method: 'POST',
    headers: {
      Authorization: 'Bearer ' + TOKEN,
      Accept: 'application/vnd.github+json',
      'X-GitHub-Api-Version': '2022-11-28'
    },
    body: JSON.stringify({ ref: REF })
  });
  if (r.status === 204) {
    console.log('✅ 已披露 ' + latest + ' > 档案 ' + asOf + '，已触发 ' + WF);
  } else {
    console.log('❌ 触发失败 HTTP ' + r.status + ' ' + (await r.text()).slice(0, 200));
    process.exit(1);
  }
})();
