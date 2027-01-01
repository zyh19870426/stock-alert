# -*- coding: utf-8 -*-
"""A 股（沪深交易所）交易日历（纯标准库，无外部依赖）
=================================================================
两层判定，互相兜底：
1) 静态官方休市表（主）：周末 + 上交所年度休市安排（2026、2027 全年节假日区间）。
   来源：
     - 上证公告〔2025〕45 号（2026 年部分节假日休市安排，2025-12-22）
     - 上证函〔2026〕4229 号（2027 年部分节假日休市安排，2026-12-23）
   注意：A 股周末一律休市，调休上班的周六/周日同样不开市（静态表已含周末自然覆盖）。
   2028 年及以后官方休市安排公布后，可二选一更新（不改策略代码逻辑）：
     - 在下方 HOLIDAY_RANGES 追加区间；
     - 或在仓库 espv1-daily/data/trade-calendar-extra.json 写 {"closedDates": ["YYYY-MM-DD", ...]}。
2) 实时行情核验（兜底，防「未录入的新年度节假日 / 临时休市」）：
   - latest_closed_day() 用上证指数日 K 最后一根 bar 日期交叉校验；
   - exchange_open_today()（供 09:30 清待买用）用上证实时行情时间戳日期核对今天是否开市。
   网络不可达时静默退回静态日历，绝不因取行情失败而阻塞主流程。

接口（兼容 datetime.date 与 'YYYY-MM-DD' 字符串）：
  is_trade_date(d) / next_trade_date(d) / prev_trade_date(d)
  trade_days_between(a, b)   —— (a, b] 内交易日数，与旧 weekdays_between 签名一致
  latest_closed_day(now)     —— 此刻应已拿到日线的最新交易日（date）
  exchange_open_today(now)   —— (是否开市 bool, 依据字符串)，供盘后可盘前清理判断
"""
import datetime
import json
import os
import re
import urllib.request

# (起始闭市区间, 结束闭市区间, 名称) —— 闭区间（含首尾），区间内周末自然休市
HOLIDAY_RANGES = [
    # ---- 2026（上证公告〔2025〕45 号）----
    ("2026-01-01", "2026-01-03", "2026元旦"),
    ("2026-02-15", "2026-02-23", "2026春节"),
    ("2026-04-04", "2026-04-06", "2026清明"),
    ("2026-05-01", "2026-05-05", "2026劳动节"),
    ("2026-06-19", "2026-06-21", "2026端午"),
    ("2026-09-25", "2026-09-27", "2026中秋"),
    ("2026-10-01", "2026-10-07", "2026国庆"),
    # ---- 2027（上证函〔2026〕4229 号）----
    ("2027-01-01", "2027-01-03", "2027元旦"),
    ("2027-02-05", "2027-02-13", "2027春节"),
    ("2027-04-03", "2027-04-05", "2027清明"),
    ("2027-05-01", "2027-05-05", "2027劳动节"),
    ("2027-06-09", "2027-06-09", "2027端午"),
    ("2027-09-15", "2027-09-15", "2027中秋"),
    ("2027-10-01", "2027-10-07", "2027国庆"),
]

BASE = os.path.dirname(os.path.abspath(__file__))
EXTRA_FILE = os.path.join(BASE, "espv1-daily", "data", "trade-calendar-extra.json")
COVERED_YEARS = (2026, 2027)


def _build_holidays():
    out = set()
    for a, b, _name in HOLIDAY_RANGES:
        da = datetime.date.fromisoformat(a)
        db = datetime.date.fromisoformat(b)
        d = da
        while d <= db:
            out.add(d.isoformat())
            d += datetime.timedelta(days=1)
    # 环境变量追加（逗号分隔），便于临时覆盖
    for s in (os.environ.get("TRADE_EXTRA_CLOSED") or "").split(","):
        s = s.strip()
        if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
            out.add(s)
    # 仓库内追加文件（每次进程启动读取一次）
    try:
        if os.path.exists(EXTRA_FILE):
            j = json.load(open(EXTRA_FILE, encoding="utf-8"))
            for s in (j.get("closedDates") or []):
                s = str(s).strip()
                if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
                    out.add(s)
    except Exception:
        pass
    return out


HOLIDAYS = _build_holidays()


def _to_date(d):
    if isinstance(d, datetime.datetime):
        return d.date()
    if isinstance(d, datetime.date):
        return d
    if isinstance(d, str):
        return datetime.date.fromisoformat(d[:10])
    return None


def is_trade_date(d):
    dd = _to_date(d)
    if dd is None:
        return False
    return dd.weekday() < 5 and dd.isoformat() not in HOLIDAYS


def next_trade_date(d):
    """严格晚于 d 的下一个交易日；找不到抛 ValueError（绝不退回 d 本身）。"""
    x = _to_date(d)
    if x is None:
        raise ValueError("invalid date for next_trade_date: %r" % (d,))
    for _ in range(45):
        x += datetime.timedelta(days=1)
        if is_trade_date(x):
            return x
    raise ValueError("next_trade_date not found within 45 days after %s" % d)


def prev_trade_date(d):
    """严格早于 d 的上一个交易日。"""
    x = _to_date(d)
    if x is None:
        raise ValueError("invalid date for prev_trade_date: %r" % (d,))
    for _ in range(45):
        x -= datetime.timedelta(days=1)
        if is_trade_date(x):
            return x
    raise ValueError("prev_trade_date not found within 45 days before %s" % d)


def trade_days_between(a, b):
    """(a, b] 之间的真实交易日数（剔除周末与节假日）。签名同旧 weekdays_between。"""
    da, db = _to_date(a), _to_date(b)
    if da is None or db is None:
        return None
    n, d = 0, da
    while d < db:
        d += datetime.timedelta(days=1)
        if is_trade_date(d):
            n += 1
    return n


# ---------------- 实时行情兜底（带进程内缓存，失败返回 None） ----------------
_CACHE = {}


def _http_get(url, timeout=4, encoding="utf-8"):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    return urllib.request.urlopen(req, timeout=timeout).read().decode(encoding, "replace")


def index_last_bar_date():
    """上证指数日 K 最后一根 bar 的日期 'YYYY-MM-DD'；取不到返回 None。"""
    if "idx_lb" in _CACHE:
        return _CACHE["idx_lb"]
    val = None
    try:
        u = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=sh000001,day,,,15,qfq"
        j = json.loads(_http_get(u, timeout=4))
        d = (j.get("data") or {}).get("sh000001") or {}
        rows = d.get("qfqday") or d.get("day") or []
        if rows and re.match(r"^\d{4}-\d{2}-\d{2}$", str(rows[-1][0])):
            cand = str(rows[-1][0])
            # 非周末（防异常脏 bar）才采信
            if datetime.date.fromisoformat(cand).weekday() < 5:
                val = cand
    except Exception:
        val = None
    _CACHE["idx_lb"] = val
    return val


def market_quote_date():
    """上证指数实时行情时间戳日期 'YYYY-MM-DD'（休市日会停在上一交易日）；失败返回 None。"""
    if "q_date" in _CACHE:
        return _CACHE["q_date"]
    val = None
    try:
        txt = _http_get("https://qt.gtimg.cn/q=sh000001", timeout=4, encoding="gbk")
        m = re.search(r"~(\d{8})\d{6}~", txt)
        if m:
            s = m.group(1)
            val = "%s-%s-%s" % (s[:4], s[4:6], s[6:8])
    except Exception:
        val = None
    _CACHE["q_date"] = val
    return val


def latest_closed_day(now):
    """此刻「应已拿到日线」的最新交易日（date）。now 需已是北京时间 datetime。"""
    today = now.date()
    hm = now.strftime("%H%M")
    if is_trade_date(today) and hm >= "1505":
        base = today
    else:
        base = prev_trade_date(today)
    base_iso = base.isoformat()
    today_iso = today.isoformat()
    # 实时兜底：用「实时行情时间戳日期」交叉校验（不用日 K 接口，避免收盘后日 K 缓存延迟导致漏跑）。
    # 真实交易日 15:20 后行情时间戳必为当天；若时间戳仍停在前一交易日，说明今天实际未开市（未录入节假日/临时休市）。
    qd = market_quote_date()
    if qd and qd < base_iso:
        if base_iso != today_iso or hm >= "1520":
            try:
                d_qd = datetime.date.fromisoformat(qd)
                # 时间戳日期本身须为合法交易日（防异常旧行情把正常周五往后误退）
                if is_trade_date(d_qd):
                    return d_qd
            except Exception:
                pass
    return base


def exchange_open_today(now):
    """供 09:30 清待买判定「今天是否真实开盘」：返回 (bool, reason)。
    - 静态非交易日（周末/节假日）→ 直接 False（绝不联网翻案）。
    - 静态交易日 → 用实时行情时间戳核对；时间戳日期 != 今天说明今天实际休市 → False。
      网络失败 → 退回静态日历 True（不误停真实交易日的正常清理）。"""
    today_iso = now.date().isoformat()
    if not is_trade_date(now.date()):
        return False, "周末/法定节假日休市（静态日历）"
    qd = market_quote_date()
    if qd is not None:
        return (qd == today_iso), "行情时间戳日期=%s（今天=%s）" % (qd, today_iso)
    return True, "行情时间戳不可用，退回静态交易日历"
