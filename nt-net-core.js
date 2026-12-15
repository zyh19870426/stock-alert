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
 *   · 第四源「sha 通道」（2026-12-02 新增，治 12-01 事故）：jsDelivr 对 @main 缓存最长 12h，
 *     且 purge 接口实测返回成功但内容不变 ⇒ 云端当晚写出新数据，页面要等半天。改为先问
 *     api.github.com 拿 main 最新 commit sha（实测 875ms、可跨域、匿名 60 次/小时），
 *     再取 cdn.jsdelivr.net/gh/<repo>@<sha>/<file> —— 该 URL 从未被请求过，无缓存、直连回源。
 *     sha 本身缓存 60s，页面 5 分钟轮询一次 ⇒ 约 12 次/小时，远低于限额。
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
  /* sha 通道超时与缓存：取 sha 走 api.github.com（实测 875ms），给它 3s 够余量；
     缓存 60s 防止同一次页面加载里探针与取数各问一次。 */
  var SHA_TIMEOUT = 3000;
  var SHA_TTL = 60000;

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

  var shaCache = { sha: '', t: 0 };
  /* 取 main 最新 commit sha。失败/超时一律返回 ''（调用方当作「这条通道没有」跳过，不影响其他源）。 */
  function commitSha(force) {
    var now = Date.now();
    if (!force && shaCache.sha && now - shaCache.t < SHA_TTL) return Promise.resolve(shaCache.sha);
    var f = _fetch || (typeof fetch === 'function' ? fetch : null);
    if (!f) return Promise.resolve('');
    return new Promise(function (res) {
      var done = false;
      var t = setTimeout(function () { if (!done) { done = true; res(''); } }, SHA_TIMEOUT);
      f('https://api.github.com/repos/' + repo + '/commits/main', { cache: 'no-store' }).then(function (r) {
        if (!r.ok) throw new Error('HTTP ' + r.status);
        return r.json();
      }).then(function (d) {
        if (done) return;
        done = true; clearTimeout(t);
        var s = (d && d.sha) || '';
        if (s) { shaCache.sha = s; shaCache.t = Date.now(); }
        res(s);
      }).catch(function () { if (!done) { done = true; clearTimeout(t); res(''); } });
    });
  }
  /* sha 通道的 URL：拿不到 sha 就返回 null，表示该通道本次不可用。 */
  function shaUrl(name) {
    return commitSha().then(function (s) {
      return s ? 'https://cdn.jsdelivr.net/gh/' + repo + '@' + s + '/' + name : null;
    });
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
      var list = srcs(name), left = list.length + 1, best = null, bk = '', emitted = null;
      function handle(d) {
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
      }
      list.forEach(function (u) { req(u).then(handle); });
      /* 第四源：拿到最新 sha 再取同名文件（绕过 @main 的 12h 缓存）。拿不到 sha 就直接算这一源已结束。 */
      shaUrl(name).then(function (u) { return u ? req(u) : null; }).then(handle);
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

  /* 探针：三源并发（raw / CDN@main / CDN@最新sha）取 generatedAt 最大。
     ★2026-12-02 修「状态行停在『正在检查…』」：原先 Promise.all 等全部源，
       raw 在国内挂死 4s、sha 通道要串两跳（3s+4s）⇒ 状态行最长 7 秒才有结果。
       现改为：**第一个有效 stamp 到达后再收 1.2 秒**（让同样快的源把更晚的版本送上），
       然后立即返回其中的最大者；慢源不再阻塞。整体 5s 硬兜底。
     404 且无有效 stamp ⇒ {__pending:true}（等待，不退避）；全挂 ⇒ 抛错（调用方走指数退避）。 */
  function fetchStamp() {
    var jobs = stampSrcs().map(fetchStampOne);
    /* sha 通道：@main 被缓存 12h 时，只有它能在当天拿到新 stamp。拿不到 sha 就不发起请求。 */
    jobs.push(shaUrl('nt-stamp.json').then(function (u) { return u ? fetchStampOne(u) : null; }));
    return new Promise(function (resolve, reject) {
      var n = jobs.length, best = null, pend = false, settled = false, grace = null, hard = null;
      function finish() {
        if (settled) return;
        settled = true;
        if (grace) clearTimeout(grace);
        if (hard) clearTimeout(hard);
        if (best) resolve(best);
        else if (pend) resolve({ __pending: true });
        else reject(new Error('no stamp'));
      }
      function got(x) {
        if (settled) return;
        if (x && x.generatedAt) {
          if (!best || x.generatedAt > best.generatedAt) best = x;
          /* 首份有效结果到达 ⇒ 再等 2.5s 收其他源（CDN@main 约 200ms、sha 通道命中 60s 缓存时约 1s），
             然后定稿。raw 在国内挂死 4s 会被跳过；但它能通时也在 1s 内到，不影响取最大。 */
          if (!grace) grace = setTimeout(finish, 2500);
        } else if (x && x.__pending) pend = true;
        if (--n === 0) finish();
      }
      jobs.forEach(function (p) { p.then(got, function () { got(null); }); });
      hard = setTimeout(finish, 5000);
    });
  }

  function staleDays(asOf, nowMs) {
    if (!asOf) return 0;
    var t = new Date(asOf + 'T00:00:00Z').getTime();
    if (isNaN(t)) return 0;
    return Math.floor(((nowMs || Date.now()) - t) / 864e5);
  }
  function isStale(asOf, nowMs) { return staleDays(asOf, nowMs) > STALE_LIMIT; }

  /* 统一的陈旧告警文案，两页共用，避免各写一套阈值/措辞 */
  function staleMsg(asOf, nowMs) {
    var ds = staleDays(asOf, nowMs);
    if (ds <= STALE_LIMIT) return '';
    return '⚠ 数据已落后 ' + ds + ' 天（云端构建可能失败）· 截至 ' + (asOf || '');
  }

  /* 应已拿到的最新交易日：北京时区「今天」之前最近的一个工作日（不含今天）。
     口径：份额在 T 日盘后披露（常到晚间），所以不要求「当天」；但到了第二天，
     前一个交易日的数据就应当已经在档案里（周一 00:00 应已含上周五）。
     ★2026-12-15 新增：12-15 12:00 线上 asOf=12-11（周五），stamp 四条旧判据全未触发：
       sseLatest 也是 12-11、checkOk=false 只 22h（<48h）、checkedAt 22h（<48h）、
       staleDays=4（未 >4）⇒ 页面显示「正常」，实际缺 12-14 一整个交易日。
     节假日无日历会误报——文案带「如遇休市可忽略」，只报警不阻断。 */
  function expectedLatestDay(nowMs) {
    var b = new Date((nowMs || Date.now()) + 8 * 3600e3);
    var d = new Date(Date.UTC(b.getUTCFullYear(), b.getUTCMonth(), b.getUTCDate()));
    do { d.setUTCDate(d.getUTCDate() - 1); } while (d.getUTCDay() === 0 || d.getUTCDay() === 6);
    return d.toISOString().slice(0, 10);
  }

  /* 把 stamp 翻译成「页面该显示什么」，返回 {text, warn}。
   *
   * 这段是整个监控台「不静默」的最后一道闸。四条判据按确定性排序：
   *   ① sseLatest > asOf —— 云端自己已经探到上交所新披露日，却没构建成功。
   *      这是**当天就能确定**的失败证据，不必等「落后 4 个自然日」
   *      （11-27 停到 12-01 只有 4 天，靠自然日阈值全程绿灯，事故拖了 3 天）。
   *   ② lastOkAt 陈旧 —— 连续多久没成功问过上交所。checkedAt 每次都会刷新（哪怕问失败），
   *      只看它会一路绿灯，所以必须单独看「上一次真的核对成功」是什么时候。
   *   ③ checkedAt 陈旧 —— 整条链路多久没被任何人跑过（三个 workflow 全没调度 + 本机没开）。
   *      这是 2026-12-02 那次「5 天 0 次触发」唯一能提前暴露的信号。
   *   ④ 自然日陈旧 —— 兜底，覆盖老 stamp（没有上面这些字段）或交易所长期休市。
   * 正常时返回空 text，由调用方显示自己的「正常」文案。
   *
   * 周末不判 ②③：周五晚跑完到周一之间本来就没有构建窗口，报了是噪音。 */
  var LINK_LIMIT_H = 48;

  function hoursSince(iso, nowMs) {
    if (!iso) return -1;
    var t = new Date(iso).getTime();
    if (isNaN(t)) return -1;
    return ((nowMs || Date.now()) - t) / 36e5;
  }
  function isWeekend(nowMs) {
    /* 按北京时区判周末（客户端时区可能不同；nowMs 供单测注入） */
    var b = new Date((nowMs || Date.now()) + 8 * 3600e3);
    var d = b.getUTCDay();
    return d === 0 || d === 6;
  }
  function fmtAt(iso) {
    if (!iso) return '未知';
    var d = new Date(iso);
    if (isNaN(d.getTime())) return '未知';
    function p(n) { return (n < 10 ? '0' : '') + n; }
    return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' + p(d.getHours()) + ':' + p(d.getMinutes());
  }

  function stampMsg(s, nowMs) {
    if (!s) return { text: '', warn: false };
    var asOf = s.asOf || '';

    /* ① 有新披露但没构建 —— 最确定的故障 */
    if (s.sseLatest && asOf && s.sseLatest > asOf) {
      return { text: '⚠ 上交所已披露 ' + s.sseLatest + '，云端仍停在 ' + asOf + '（构建未成功，等自动重试）', warn: true };
    }

    /* ①-b 按「应得交易日」判定（2026-12-15）：不依赖云端探到 sseLatest，也不等 4 天/48h。
     *   只要到了工作日、前一交易日的数据还没进档案，就立刻显示落后。 */
    if (asOf) {
      var exp = expectedLatestDay(nowMs);
      if (asOf < exp) {
        return { text: '⚠ 数据落后：应已更新至 ' + exp + '，当前仍停在 ' + asOf + '（如遇休市可忽略）', warn: true };
      }
    }

    if (!isWeekend(nowMs)) {
      /* ② 连续问不到上交所 */
      var hOk = hoursSince(s.lastOkAt, nowMs);
      if (s.checkOk === false && hOk > LINK_LIMIT_H) {
        return { text: '⚠ 已 ' + Math.round(hOk) + ' 小时没能核对上交所披露状态（' + (s.checkErr || '接口不可达') + '）· 数据截至 ' + asOf, warn: true };
      }
      /* ③ 没人跑过整条链路 */
      var hChk = hoursSince(s.checkedAt, nowMs);
      if (hChk > LINK_LIMIT_H) {
        return { text: '⚠ 数据链路已 ' + Math.round(hChk) + ' 小时未运行（云端定时没触发 · 本机也没开）· 数据截至 ' + asOf, warn: true };
      }
    }

    /* ④ 自然日兜底 */
    var m = staleMsg(asOf, nowMs);
    return m ? { text: m, warn: true } : { text: '', warn: false };
  }

  var api = {
    init: init, setFetch: setFetch, reset: reset, srcs: srcs, stampSrcs: stampSrcs,
    req: req, pickLatest: pickLatest, genOf: genOf, load: load, fetchStamp: fetchStamp,
    commitSha: commitSha, shaUrl: shaUrl, watch: watch, resetAll: resetAll,
    staleDays: staleDays, isStale: isStale, staleMsg: staleMsg, stampMsg: stampMsg,
    expectedLatestDay: expectedLatestDay,
    STALE_LIMIT: STALE_LIMIT, TIMEOUT_MS: TIMEOUT_MS, SHA_TTL: SHA_TTL,
    get repo() { return repo; }
  };
  return api;
});
