#!/usr/bin/env node
/* nt-trend-sync.js — nt-trend 数据的唯一构建入口（2026-12-02 定版）
 *
 * ===== 为什么要有这个文件 =====
 * nt-trend-daily 自 2026-11-28 建立后，GitHub 一次都没按 schedule 触发过它
 * （同仓另外 12 个 workflow 全部正常，disable/enable 重注册也无效，查不到内部原因）。
 * 第一版补救是"寄生 + 远程 dispatch"，但那条链路有 4 个静默失败点：
 *   宿主没被调度 → 探测网络失败 → dispatch 权限/接口失败 → 目标 workflow 没被调度。
 * 任何一环断掉，数据就静静停在旧日期，**而页面上看不出任何异常**。
 *
 * 本版把链路压成一段：三个 workflow（nt-trend / nt-trbond / leverage-history）
 * 各自直接调用本脚本，谁被调度到谁就把数据补齐，**不再有远程 dispatch**。
 *
 * ===== 同时解决"看不见" =====
 * 每次被调用（无论是否需要构建）都重写 nt-stamp.json，写入：
 *   checkedAt  本次核对时刻 —— 它停在两天前 = 整条链路死了（页面据此报警）
 *   checkOk    本次有没有成功问过上交所 —— false = 问不到，不等于没新数据
 *   sseLatest  上交所已披露的最新日 —— > asOf 就是确定的"落后"
 *   build      built / skipped / fail / sector-fail
 * 这样"数据没更新"被拆成三种可区分状态：没新披露（正常）/ 有新披露但没构建（故障）/ 没人去查（故障）。
 *
 * 用环境变量控制：NT_TREND_FORCE=1 强制构建（手工补数据用）。
 */
'use strict';
const fs = require('fs');
const path = require('path');
const https = require('https');
const { spawnSync } = require('child_process');

const DIR = __dirname;
const SSE = 'https://query.sse.com.cn/commonQuery.do?sqlId=COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L'
  + '&isPagination=true&pageHelp.pageSize=1&pageHelp.pageNo=1';

function log(m) { console.log(new Date().toISOString().slice(11, 19) + ' [sync] ' + m); }

function readTrend() {
  try {
    const j = JSON.parse(fs.readFileSync(path.join(DIR, 'nt-trend.json'), 'utf8'));
    return { asOf: (j.meta && j.meta.asOf) || '', generatedAt: (j.meta && j.meta.generatedAt) || '', days: (j.dates || []).length };
  } catch (e) {
    return { asOf: '', generatedAt: '', days: 0 };
  }
}

/* 探上交所最新披露日。失败必须能被区分出来（返回 ok:false），不能当成"没有新数据"。
 * ★2026-12-15：单次探测（25s）在一次 GitHub runner 网络抖动上就会把整轮同步判死
 *   （12-14 21:56 实测 checkErr="fetch failed"，之后 14 小时再无触发 ⇒ 数据停在 12-11）。
 *   改为同一轮内重试 3 次（间隔 3s/6s），并把底层 cause 带进 stamp 便于排查。 */
/* ★2026-12-15：查询上交所必须固定 IPv4（family:4）+ 同轮重试 3 次。
 *   实测 query.sse.com.cn 同时有 AAAA(2400:8200:...) 与 A(202.122.113.77)，而 GitHub runner 没有 IPv6：
 *   全局 fetch(undici) 先连 IPv6 ⇒ 每次 ~8s ETIMEDOUT（12-14 21:56 与 12-15 12:34 两次实测 checkErr=ETIMEDOUT），
 *   而同仓 build-nt-data.js / nt-trend-build.js 用 https.get（自动回退 IPv4）同一时段却能连通上交所。
 *   ⇒ 探测改用 https.get + family:4，不再让整条同步被 IPv6 黑洞判死。 */
function sseLatestOnce() {
  return new Promise((resolve) => {
    let done = false;
    const fin = (o) => { if (!done) { done = true; resolve(o); } };
    const req = https.get(SSE, {
      family: 4,
      headers: { 'User-Agent': 'Mozilla/5.0', Referer: 'http://www.sse.com.cn/' },
      timeout: 25000
    }, (res) => {
      if (res.statusCode !== 200) { res.resume(); return fin({ ok: false, err: 'HTTP ' + res.statusCode }); }
      const chunks = [];
      res.on('data', c => chunks.push(c));
      res.on('end', () => {
        try {
          const j = JSON.parse(Buffer.concat(chunks).toString('utf8'));
          const d = (j.pageHelp && j.pageHelp.data && j.pageHelp.data[0])
            || (j.result && j.result[0]) || {};
          const date = d.STAT_DATE || '';
          fin(date ? { ok: true, date } : { ok: false, err: '响应里没有 STAT_DATE' });
        } catch (e) { fin({ ok: false, err: '非JSON: ' + e.message }); }
      });
    });
    req.on('timeout', () => { req.destroy(); fin({ ok: false, err: '超时 25s' }); });
    req.on('error', (e) => fin({ ok: false, err: e.message + (e.code ? ' (' + e.code + ')' : '') }));
  });
}
async function sseLatest() {
  let last = null;
  for (let i = 1; i <= 3; i++) {
    last = await sseLatestOnce();
    if (last.ok) return last;
    if (i < 3) {
      log('⚠ 上交所探测第 ' + i + ' 次失败：' + last.err + '，' + (i * 3) + 's 后重试');
      await new Promise(res => setTimeout(res, i * 3000));
    }
  }
  return last;
}

/* 写 stamp —— 唯一允许写 nt-stamp.json 的地方。
 * 绝不在没有任何字段时写空对象（那会把有效 stamp 覆盖成 {}，页面彻底失去判断依据）。 */
function writeStamp(base, extra) {
  const st = Object.assign({}, base, extra);
  if (!st.asOf && !st.generatedAt && !st.checkedAt) {
    console.error('FAIL: stamp 无任何有效字段，拒绝写出');
    return null;
  }
  const p = path.join(DIR, 'nt-stamp.json');
  fs.writeFileSync(p, JSON.stringify(st));
  log('stamp → ' + JSON.stringify(st));
  return st;
}

function run(script, args) {
  log('▶ node ' + script + ' ' + (args || []).join(' '));
  const r = spawnSync(process.execPath, [path.join(DIR, script)].concat(args || []), {
    cwd: DIR, stdio: 'inherit', timeout: 15 * 60 * 1000
  });
  if (r.error) { log('✗ ' + script + ' 启动失败: ' + r.error.message); return false; }
  log((r.status === 0 ? '✓ ' : '✗ ') + script + ' exit=' + r.status);
  return r.status === 0;
}

(async () => {
  const before = readTrend();
  log('档案 asOf=' + (before.asOf || '无') + ' days=' + before.days);

  const sse = await sseLatest();
  if (!sse.ok) {
    log('⚠ 上交所探测失败：' + sse.err + '（本次不构建，但要留痕让页面能看见）');
  } else {
    log('上交所最新披露 ' + sse.date);
  }

  const force = process.env.NT_TREND_FORCE === '1';
  const need = force || (sse.ok && (!before.asOf || sse.date > before.asOf));

  /* 上一次"成功核对到上交所披露日"的时刻。
   * ★为什么必须单独记：checkedAt 每次都会刷新（哪怕探测失败），所以它只能证明"有人跑过"，
   *   证明不了"问到了"。若连续几天都问不到，只靠 checkedAt 会一路绿灯 —— 这正是要杜绝的静默失败。 */
  let prev = {};
  try { prev = JSON.parse(fs.readFileSync(path.join(DIR, 'nt-stamp.json'), 'utf8')); } catch (e) {}

  const stampBase = function () {
    const t = readTrend();
    const out = { generatedAt: t.generatedAt, asOf: t.asOf, days: t.days };
    if (sse.ok) out.sseLatest = sse.date; else if (prev.sseLatest) out.sseLatest = prev.sseLatest;
    out.checkedAt = new Date().toISOString();
    out.checkOk = !!sse.ok;
    out.lastOkAt = sse.ok ? out.checkedAt : (prev.lastOkAt || '');
    if (!sse.ok) out.checkErr = sse.err;
    return out;
  };

  if (!need) {
    const why = force ? '' : (sse.ok ? '已是最新披露日，无需构建' : '探测失败，无依据构建');
    log('跳过构建：' + why);
    writeStamp(stampBase(), { build: 'skipped' });
    return;
  }

  /* ---- 构建 ---- */
  const args = before.asOf ? [] : ['--full'];
  if (!run('nt-trend-build.js', args)) {
    writeStamp(stampBase(), { build: 'fail' });   // 档案保持旧值 + sseLatest 已更新 ⇒ 页面立刻能报「有新披露但没构建」
    console.error('FAIL: 份额构建失败');
    process.exit(1);
  }

  const after = readTrend();
  if (!after.asOf || (sse.ok && after.asOf < sse.date)) {
    writeStamp(stampBase(), { build: 'fail' });
    console.error('FAIL: 构建后 asOf=' + (after.asOf || '空') + '，仍未追上披露日 ' + (sse.date || '?'));
    process.exit(1);
  }
  log('份额构建完成 asOf=' + after.asOf + ' days=' + after.days);

  /* 板块敞口：依赖 nt-trend.json。失败不让份额数据白跑 —— 先写 stamp 再报错退出，
     宿主用 if: always() 保证仍然提交。 */
  let sectorOk = run('nt-sector-build.js');
  if (sectorOk) {
    try {
      const s = JSON.parse(fs.readFileSync(path.join(DIR, 'nt-sector.json'), 'utf8'));
      const t = JSON.parse(fs.readFileSync(path.join(DIR, 'nt-trend.json'), 'utf8'));
      if (!(s.boards.length > 50)) { log('✗ 板块敞口板块数不足 ' + s.boards.length); sectorOk = false; }
      else if (s.meta.asOf !== t.meta.asOf) { log('✗ 板块敞口日期 ' + s.meta.asOf + ' ≠ 份额 ' + t.meta.asOf); sectorOk = false; }
      else log('板块敞口 ' + s.meta.asOf + ' 板块数 ' + s.boards.length);
    } catch (e) { log('✗ 板块敞口读取失败: ' + e.message); sectorOk = false; }
  }

  writeStamp(stampBase(), { build: sectorOk ? 'built' : 'sector-fail' });

  /* 新鲜度硬校验（与原来 yml 里的口径一致）：防交易所接口静默冻结却写出一份"成功"的旧档 */
  const t = readTrend();
  if (sse.ok && t.asOf < sse.date) {
    console.error('FAIL: 上交所已披露 ' + sse.date + '，档案仍停在 ' + t.asOf);
    process.exit(1);
  }
  if (!sectorOk) { console.error('FAIL: 板块敞口未通过校验'); process.exit(1); }
})();
