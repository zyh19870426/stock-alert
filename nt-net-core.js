/* 国家队/份额数据的网络层 · 单一真源（2026-12-01 新建）
 *
 * 背景（为什么要有这个文件）：
 *   首页 console.html 与详情页 nt-trend.html 原先各写一套「三源取最新 + 探针轮询 + 陈旧判定」，
 *   2026-11-30~12-01 已经因此出过两次同类事故：
 *     ① 探针只走 jsDelivr，@main 缓存 12h ⇒ 云端写出新数据页面永远拿旧 stamp，自动刷新形同虚设；
 *     ② 首页两张卡（国家队 / 每天的钱）共用 nt-trend.json，但只有一张接了探针 ⇒ 跨更新点时两卡日期不一致；
 *     ③ 首页两卡各自独立拉同一份文件 ⇒ 一次页面加载 6 个请求（3 源 × 2 卡）。
 *   根治办法：网络层只此一份，两页内经 _tests/inject-core.js 原样内联注入（单一真源 + 零运行期外链依赖）。
 *
 * 口径（改这里前先读）：
 *   · 数据文件三源并发：同域（最快，需带 sharecode）→ jsDelivr（可能滞后 12h）→ raw.githubusercontent
 *     （ACAO:*，缓存约 5 分钟）。按各源自带的 generatedAt 取最大者，**不按响应先后**。
 *   · 探针只读 nt-stamp.json（约 120B），绝不轮询上交所/新浪原始接口 —— 避免被交易所/供应商封 IP。
 *   · 探针 404 = 云端尚未生成过 stamp（首次过渡期），属「等待」不是「失败」，不能进退避。
 *   · 同一份数据在页面内只拉一次（单例缓存），多张卡共享同一个 Promise。
 *   · 失败不缓存，允许下次重试。
 */
(function (root, factory) {
  var api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  if (root) root.NTNet = api;
})(typeof window !== 'undefined' ? window : null, function () {
  'use strict';

  var DEFAULT_REPO = 'zyh19870426/stock-alert';
  /* 单源超时。★2026-12-01 实测（国内网络，headless Chrome 直连）：
     raw.githubusercontent.com 8 秒内无任何响应（挂死），jsDelivr 184ms、同域 101ms。
     原先 12s 且 Promise.all 等全部源 ⇒ 首屏白屏 12 秒。现改为「谁先到谁先渲染」
     （见 load 的 emit + 页面侧 watch），8s 只是兜底上限，不影响首屏速度。 */
  var TIMEOUT_MS = 8000;
  /* 探针超时：必须比取数更短。原先 fetchStampOne 是裸 fetch，没有超时，
     raw 挂死时 fetchStamp 永不 resolve ⇒ 两页状态行永久停在「正在检查…」。 */
  var STAMP_TIMEOUT = 4000;
  /* 陈旧阈值：asOf 落后今天超过 4 个自然日才标红。
     取 4 而非 3 的理由：周五数据在周一白天刚好落后 4 天属正常（当晚才出），
     写 3 会在每周一上午误报；周二 5 天才真异常。 */
  var STALE_LIMIT = 4;

  var repo = DEFAULT_REPO;
  var inflight = {};        /* name -> Promise，单例复用 */
  var watchers = {};        /* name -> [fn]，每份数据「第一份可用副本到达」时广播 */
  var _fetch = null;        /* 测试注入用 */

  function init(r) { if (r) repo = r; return api; }
  function setFetch(fn) { _fetch = fn; }
  function reset() { inflight = {}; }
  function resetAll() { inflight = {}; watchers = {}; }

  /* 订阅一份数据：任何一源拿到可用的、且 generatedAt 比已广播更新的副本就回调。
     存在的理由（2026-12-01）：三源并发里 raw 在国内会挂死 8 秒，若等 Promise.all
     才渲染，用户白屏 8-12 秒；而同一份文件的同域副本 101ms 就到了。改成「到一份画一次」，
     首屏从 12s 降到 ~0.1s，云端更新的数据后到会再画一次覆盖。 */
  function watch(name, fn) {
    (watchers[name] = watchers[name] || []).push(fn);
    return function () {
      var a = watchers[name] || [];
      var i = a.indexOf(fn);
      if (i >= 0) a.splice(i, 1);
    };
  }
  function emit(name, d) {
    var a = watchers[name] || [];
    for (var i = 0; i < a.length; i++) { try { a[i](d); } catch (e) {} }
  }

  function req(url, ms) {
    var f = _fetch || (typeof fetch === 'function' ? fetch : null);
    if (!f) return Promise.resolve(null);
    return new Promise(function (res) {
      var done = false, t = setTimeout(function () { if (!done) { done = true; res(null); } }, ms || TIMEOUT_MS);
      f(url, { cache: 'no-store' }).then(function (r) {
        if (!r.ok) throw new Error('HTTP ' + r.status);
        return r.json();
      }).then(function (d) { if (!done) { done = true; clearTimeout(t); res(d); } })
        .catch(function () { if (!done) { done = true; clearTimeout(t); res(null); } });
    });
  }

  /* 数据文件三源；同域优先（免跨域且最快） */
  function srcs(name) {
    return [
      name,
      'https://cdn.jsdelivr.net/gh/' + repo + '@main/' + name,
      'https://raw.githubusercontent.com/' + repo + '/main/' + name
    ];
  }
  /* 探针两源：raw 优先。jsDelivr 对 @main 最长缓存 12h，实测 purge 接口返回成功但内容不即时变，
     单走 CDN 会让「云端有新数据」这件事永远发现不了。raw 缓存约 5 分钟，足够。 */
  function stampSrcs() {
    return [
      'https://raw.githubusercontent.com/' + repo + '/main/nt-stamp.json',
      'https://cdn.jsdelivr.net/gh/' + repo + '@main/nt-stamp.json'
    ];
  }

  function genOf(d) { return (d && d.meta && d.meta.generatedAt) || (d && d.generatedAt) || ''; }

  /* 按 generatedAt 取最大者。★不要写 ok.sort((a,b)=>b>a?-1:1) —— 那个比较方向是反的，
     实测会把旧数据排在前面，曾导致探针拿旧 stamp 判「无更新」。 */
  function pickLatest(list, ok, genFn) {
    var g = genFn || genOf, best = null, bk = '';
    (list || []).forEach(function (d) {
      if (!d) return;
      if (ok && !ok(d)) return;
      var k = g(d) || '';
      if (best === null || k > bk) { best = d; bk = k; }
    });
    return best;
  }

  /* 单例加载一份数据文件：三源并发 → 取最新。
     · 无缓存时发起，并把 Promise 登记到 inflight ⇒ 同一页面上第二张卡（如首页「每天的钱」）
       直接复用，不再重复发 3 个请求（实测从 6 个降到 3 个）。
     · force=true 表示「绕过已有缓存重新拉」，但仍覆盖登记，保证后续非 force 调用者跟上新值。
     · 失败不缓存（delete），下次可重试。
     okFn 判定「这份数据可用吗」，防止把错误页/半成品当数据；要求放宽些（dates+basket 即可），
     各卡再按自己需要的字段二次校验。 */
  function load(name, okFn, force) {
    if (!force && inflight[name]) return inflight[name];
    var p = new Promise(function (resolve) {
      var list = srcs(name), left = list.length, best = null, bk = '', emitted = null;
      list.forEach(function (u) {
        req(u).then(function (d) {
          if (d && (!okFn || okFn(d))) {
            var k = genOf(d) || '';
            if (best === null || k > bk) {
              best = d; bk = k;
              /* 只在「这份比已经画过的更新」时广播，避免同域+CDN 同版本重复重绘 */
              if (k !== emitted) { emitted = k; emit(name, d); }
            }
          }
          if (--left === 0) {
            if (!best) { delete inflight[name]; resolve(null); }
            else resolve(best);
          }
        });
      });
    });
    inflight[name] = p;
    return p;
  }

  function fetchStampOne(u) {
    var f = _fetch || (typeof fetch === 'function' ? fetch : null);
    if (!f) return Promise.resolve(null);
    return new Promise(function (res) {
      var done = false;
      var t = setTimeout(function () { if (!done) { done = true; res(null); } }, STAMP_TIMEOUT);
      f(u, { cache: 'no-store' }).then(function (r) {
        if (r.status === 404) return { __pending: true };
        if (!r.ok) throw new Error('HTTP ' + r.status);
        return r.json();
      }).then(function (d) { if (!done) { done = true; clearTimeout(t); res(d || null); } })
        .catch(function () { if (!done) { done = true; clearTimeout(t); res(null); } });
    });
  }

  /* 探针：两源并发取 generatedAt 最大。404 且无有效 stamp ⇒ {__pending:true}（等待，不退避）；
     两源全挂 ⇒ 抛错（调用方走指数退避）。 */
  function fetchStamp() {
    return Promise.all(stampSrcs().map(fetchStampOne)).then(function (a) {
      var ok = [], pend = false;
      a.forEach(function (x) { if (x && x.generatedAt) ok.push(x); else if (x && x.__pending) pend = true; });
      if (ok.length) return pickLatest(ok, null, function (d) { return d.generatedAt; });
      if (pend) return { __pending: true };
      throw new Error('no stamp');
    });
  }

  function staleDays(asOf) {
    if (!asOf) return 0;
    var t = new Date(asOf + 'T00:00:00Z').getTime();
    if (isNaN(t)) return 0;
    return Math.floor((Date.now() - t) / 864e5);
  }
  function isStale(asOf) { return staleDays(asOf) > STALE_LIMIT; }

  /* 统一的陈旧告警文案，两页共用，避免各写一套阈值/措辞 */
  function staleMsg(asOf) {
    var ds = staleDays(asOf);
    if (ds <= STALE_LIMIT) return '';
    return '⚠ 数据已落后 ' + ds + ' 天（云端构建可能失败）· 截至 ' + (asOf || '');
  }

  /* 把 stamp 翻译成「页面该显示什么」，返回 {text, warn}。
   *
   * 优先级（这是 2026-12-01 事故的核心教训）：
   *   ① sseLatest > asOf —— 云端自己已经探到上交所新披露日，却没构建成功。
   *      这是**当天就能确定**的失败证据，不必再等「落后 4 个自然日」的宽松阈值
   *      （11-27 停到 12-01 只有 4 天，靠自然日阈值全程绿灯，事故拖了 3 天）。
   *   ② 自然日陈旧（>STALE_LIMIT）—— 兜底，覆盖 sseLatest 缺失（老 stamp）或交易所休市。
   *   ③ 正常。
   * 正常时返回空 text，由调用方显示自己的「正常」文案。 */
  function stampMsg(s) {
    if (!s) return { text: '', warn: false };
    var asOf = s.asOf || '';
    if (s.sseLatest && asOf && s.sseLatest > asOf) {
      return { text: '⚠ 上交所已披露 ' + s.sseLatest + '，云端仍停在 ' + asOf + '（构建未成功，等自动重试）', warn: true };
    }
    var m = staleMsg(asOf);
    return m ? { text: m, warn: true } : { text: '', warn: false };
  }

  var api = {
    init: init, setFetch: setFetch, reset: reset, srcs: srcs, stampSrcs: stampSrcs,
    req: req, pickLatest: pickLatest, genOf: genOf, load: load, fetchStamp: fetchStamp,
    watch: watch, resetAll: resetAll,
    staleDays: staleDays, isStale: isStale, staleMsg: staleMsg, stampMsg: stampMsg,
    STALE_LIMIT: STALE_LIMIT, TIMEOUT_MS: TIMEOUT_MS,
    get repo() { return repo; }
  };
  return api;
});
