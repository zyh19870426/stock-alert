/* 杠杆周期复盘页 · 增量数据更新器（2026-11-28 新建）
 *
 * 背景：leverage-cycle.html 原为「手工生成静态内嵌 JSON」，无云端日更链路，
 *       数据停在 11-25（两融 11-24）。本脚本把数据抽成独立 leverage-history.json，
 *       页面运行时拉取（同域优先 + 云端兜底），内嵌数据保留作离线兜底。
 *
 * 数据源（均已实测 2026-11-28 可用）：
 *   · 指数日K：ifzq.gtimg.cn/appstock/app/kline/kline?param=sh000001,day,,,N
 *               （web.ifzq / push2his 均被拦或空；此路径实测 1400 条可用，末日 11-27）
 *   · 两融历史：datacenter-web RPTA_RZRQ_LSHJ（T+1，末日 11-26）
 *
 * 用法：node build-leverage-history.js
 *   输入 stock-alert-console/leverage-cycle.html 的内嵌 hist-data（骨架/历史事件）
 *   输出 stock-alert-console/leverage-history.json
 */
'use strict';
const https = require('https');
const fs = require('fs');
const path = require('path');

/* ★2026-12-01 路径守卫（与 nt-sector-build.js 原 bug 同型，提前根治）：
 *   原写法 path.resolve(__dirname,'..','stock-alert-console') 只在本地目录结构成立；
 *   云端仓库根没有该子目录 ⇒ 直接 ENOENT，且脚本会死在 writeFileSync 上而不是给出可读原因。
 *   现在：输入/输出都先取 __dirname（脚本同级，云端=仓库根恒存在），
 *   本地若存在 stock-alert-console 子目录则双写一份，供控制台页面同域读取。
 *   ★注意：云端 workflow 跑的是 leverage-history.js（另一支），本文件当前无调用方；
 *   守卫的目的不是让它云端可用，而是避免「哪天真被调用就静默炸/写错地方」。 */
const CONSOLE_ENV = process.env.CONSOLE_DIR || '';
const LOCAL_CONSOLE = path.resolve(__dirname, '..', 'stock-alert-console');
const CAND_DIRS = [CONSOLE_ENV, __dirname, LOCAL_CONSOLE].filter(Boolean);
const IN_DIR = CAND_DIRS.find(d => fs.existsSync(path.join(d, 'leverage-cycle.html')));
if (!IN_DIR) {
  console.error('FATAL 找不到 leverage-cycle.html（内嵌 hist-data 是骨架来源）。已查：' + CAND_DIRS.join(' / '));
  process.exit(1);
}
const HTML = path.join(IN_DIR, 'leverage-cycle.html');
/* 输出：与输入同目录（云端=仓库根，本地=stock-alert-console）；本地结构存在时再双写一次 */
const OUT_DIRS = [IN_DIR];
if (CONSOLE_ENV && !OUT_DIRS.includes(CONSOLE_ENV) && fs.existsSync(CONSOLE_ENV)) OUT_DIRS.push(CONSOLE_ENV);
else if (!CONSOLE_ENV && fs.existsSync(LOCAL_CONSOLE) && !OUT_DIRS.includes(LOCAL_CONSOLE)) OUT_DIRS.push(LOCAL_CONSOLE);
const OUT = path.join(OUT_DIRS[0], 'leverage-history.json');

function get(url, ref, gbK) {
  return new Promise((res, rej) => {
    const q = https.get(url, { timeout: 20000, headers: { 'User-Agent': 'Mozilla/5.0', 'Referer': ref || 'https://quote.eastmoney.com/' } }, r => {
      const c = []; r.on('data', d => c.push(d));
      r.on('end', () => {
        const b = Buffer.concat(c);
        res({ s: r.statusCode, body: gbK ? b.toString('binary') : b.toString('utf8') });
      });
    });
    q.on('error', rej); q.on('timeout', () => { q.destroy(); rej(new Error('timeout')); });
  });
}
function jget(url, ref) { return get(url, ref).then(r => { if (r.s !== 200) throw new Error('HTTP ' + r.s); return JSON.parse(r.body); }); }
const sleep = ms => new Promise(r => setTimeout(r, ms));

async function indexTail() {
  const j = await jget('https://ifzq.gtimg.cn/appstock/app/kline/kline?param=sh000001,day,,,1400');
  const rows = j && j.data && j.data.sh000001 && j.data.sh000001.day;
  if (!rows || rows.length < 2) throw new Error('指数日K为空');
  return rows.map(r => ({ d: r[0], c: Number(r[2]) })).filter(r => r.d && r.c > 0);
}
async function marginTail() {
  const u = 'https://datacenter-web.eastmoney.com/api/data/v1/get?reportName=RPTA_RZRQ_LSHJ&columns=DIM_DATE,RZYE,RZJME&source=WEB&client=WEB&sortColumns=DIM_DATE&sortTypes=-1&pageSize=10&pageNumber=1';
  const j = await jget(u, 'https://data.eastmoney.com/');
  const rows = j && j.result && j.result.data;
  if (!rows || !rows.length) throw new Error('两融历史为空');
  return rows.map(r => ({ d: r.DIM_DATE.slice(0, 10), rzye: Number(r.RZYE), rzjme: Number(r.RZJME) }));
}

(async () => {
  const html = fs.readFileSync(HTML, 'utf8');
  const m = html.match(/<script id="hist-data" type="application\/json">([\s\S]*?)<\/script>/);
  if (!m) throw new Error('未找到内嵌 hist-data');
  const base = JSON.parse(m[1]);

  const [idx, mg] = await Promise.all([indexTail(), marginTail()]);
  const mgMap = {}; mg.forEach(x => { mgMap[x.d] = x; });
  const lastSeries = base.series[base.series.length - 1];

  /* 增量追加：只取比内嵌末日更新的交易日。
     序列是「月内最后采样」，历史点不动，新数据以最新交易日为当前节点。 */
  const fresh = idx.filter(x => x.d > lastSeries.d);
  for (const x of fresh) {
    // 代理维保 = 180 × close / MA20(close)，MA20 用日K序列滚动
    const i = idx.findIndex(y => y.d === x.d);
    let wb = null;
    if (i >= 19) {
      let s = 0; for (let k = i - 19; k <= i; k++) s += idx[k].c;
      wb = +(180 * x.c / (s / 20)).toFixed(1);
    }
    const mm = mgMap[x.d];
    base.series.push({ d: x.d, c: x.c, wb: wb, rz: mm ? +(mm.rzye / 1e8).toFixed(0) : lastSeries.rz });
    await sleep(5);
  }

  const cur = base.series[base.series.length - 1];
  const lastMg = mg[0];
  base.current = {
    date: cur.d, close: cur.c, proxyWb: cur.wb,
    marginDate: lastMg.d, rzyeYi: +(lastMg.rzye / 1e8).toFixed(0),
    rzjmeYi: +(lastMg.rzjme / 1e8).toFixed(1),
    /* 真实维保来自 margin-risk.json 快照，非日更，保留原值并沿用其日期 */
    realWb: base.current.realWb, realN130: base.current.realN130,
    realN150: base.current.realN150, realSample: base.current.realSample,
    realDate: base.current.realDate
  };
  base.meta.generatedAt = new Date().toISOString();
  base.meta.indexRange = [base.meta.indexRange[0], cur.d];
  base.meta.marginRange = [base.meta.marginRange[0], lastMg.d];
  base.meta.seriesCount = base.series.length;
  base.meta.incremental = '日K=ifzq.gtimg.cn kline(kline 接口)，两融=datacenter-web RPTA_RZRQ_LSHJ；真实维保沿用 margin-risk.json 快照（非日更）';

  const txt = JSON.stringify(base);
  for (const d of OUT_DIRS) {
    const f = path.join(d, 'leverage-history.json');
    fs.writeFileSync(f, txt);
    console.log('写出', f, (fs.statSync(f).size / 1024).toFixed(0), 'KB');
  }
  console.log('序列', base.series.length, '末日', cur.d, '两融', lastMg.d, '当前维保', cur.wb);
})().catch(e => { console.error('FATAL', e); process.exit(1); });
