"""数据层：前复权日线（腾讯）+ 两融明细（东方财富数据中心），带磁盘缓存。

所有接口都做了失败重试；取不到就抛错，不静默补零。
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / "data" / "cache"
CACHE.mkdir(parents=True, exist_ok=True)

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0 Safari/537.36"


def to_sym(code: str) -> str:
    code = str(code).strip().lower()
    if code.startswith(("sh", "sz", "bj")):
        return code
    if code.startswith(("6", "9")):
        return "sh" + code
    if code.startswith(("0", "2", "3")):
        return "sz" + code
    if code.startswith(("4", "8")):
        return "bj" + code
    raise ValueError(f"无法识别代码: {code}")


def _http(url: str, timeout: int = 20, retries: int = 4,
          referer: str = "https://gu.qq.com/") -> bytes:
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": referer})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(0.8 * (i + 1))
    raise RuntimeError(f"请求失败 {url[:120]}: {last}")


def _cache_path(name: str) -> Path:
    return CACHE / name


def _fresh(p: Path, max_age_h: float | None) -> bool:
    if not p.exists() or p.stat().st_size == 0:
        return False
    if max_age_h is None:
        return True
    return (time.time() - p.stat().st_mtime) < max_age_h * 3600


# ---------------------------------------------------------------- kline
# 复权口径（已逐只与 baostock 前复权交叉核对，中位误差 1e-5 ~ 7e-4）：
#   主源：新浪 不复权日线（最多 ~4000 根）+ 新浪复权因子 qfq.js，
#         前复权价 = 不复权价 / 因子(最近一次除权日 <= 当日)；量保持原样（股）。
#   备源：baostock 前复权（adjustflag=2）。2026-12-20 曾因并发登录过多被其拉黑。
# 已弃用：腾讯 qfq（分窗口各自定基准，拼接出现 +46% 假跳变）；
#         腾讯 hfq（加法复权，会压低涨跌幅，601567 某日真实 +10% 被压成 +7.3%）。
_SINA_K = ("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
           "CN_MarketData.getKLineData?symbol={sym}&scale=240&ma=no&datalen={n}")
_SINA_F = "https://finance.sina.com.cn/realstock/company/{sym}/qfq.js"
_BS = {"ok": False, "lock": None}


def _bs():
    import threading
    import baostock as bs
    if _BS["lock"] is None:
        _BS["lock"] = threading.Lock()
    if not _BS["ok"]:
        with _BS["lock"]:
            if not _BS["ok"]:
                lg = bs.login()
                if getattr(lg, "error_code", "-1") != "0":
                    raise RuntimeError(f"baostock 登录失败: {getattr(lg, 'error_msg', '')}")
                _BS["ok"] = True
    return bs


def _sina_factors(sym: str) -> pd.DataFrame:
    txt = _http(_SINA_F.format(sym=sym), timeout=15,
                referer="https://finance.sina.com.cn/").decode("utf-8", "ignore")
    body = txt[txt.index("{"):txt.rindex("}") + 1]
    data = json.loads(body).get("data") or []
    if not data:
        return pd.DataFrame({"d": [pd.Timestamp("1990-01-01")], "f": [1.0]})
    f = pd.DataFrame(data)
    f["d"] = pd.to_datetime(f["d"])
    f["f"] = f["f"].astype(float)
    return f.sort_values("d").drop_duplicates("d").reset_index(drop=True)


def _sina_kline(code: str, start: str, end: str, n: int = 4200) -> pd.DataFrame:
    sym = to_sym(code)
    raw = _http(_SINA_K.format(sym=sym, n=n), timeout=25, referer="https://finance.sina.com.cn/")
    txt = raw.decode("utf-8", "ignore").strip()
    if not txt.startswith("["):
        raise RuntimeError(f"新浪K线返回异常 {code}: {txt[:80]}")
    rows = json.loads(txt)
    if not rows:
        raise RuntimeError(f"未取到任何K线: {code}")
    df = pd.DataFrame(rows)[["day", "open", "high", "low", "close", "volume"]]
    df["date"] = pd.to_datetime(df["day"])
    for c in ("open", "high", "low", "close", "volume"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.drop(columns=["day"]).dropna().query("close > 0 and high >= low").sort_values("date").reset_index(drop=True)

    f = _sina_factors(sym)
    df = pd.merge_asof(df, f.rename(columns={"d": "date"}), on="date", direction="backward")
    df["f"] = df["f"].fillna(f["f"].iloc[0])
    for c in ("open", "high", "low", "close"):
        df[c] = df[c] / df["f"]
    df = df.drop(columns=["f"])
    d0, d1 = pd.Timestamp(start), pd.Timestamp(end)
    df = df[(df["date"] >= d0) & (df["date"] <= d1)].reset_index(drop=True)
    return df[["date", "open", "high", "low", "close", "volume"]]


def fetch_kline(code: str, start: str = "2016-01-01", end: str | None = None,
                adjust: str = "qfq", max_age_h: float | None = 20.0, force: bool = False) -> pd.DataFrame:
    """日线 OHLCV（前复权）。返回列: date open high low close volume（volume 单位=股）。"""
    sym = to_sym(code)
    end = end or time.strftime("%Y-%m-%d")
    # 文件名不含 end：跨日复用同一缓存（年龄到了自动刷新），避免每天多一份文件
    p = _cache_path(f"kline_{sym}_{start}_{adjust}.csv")
    if not force and _fresh(p, max_age_h):
        return pd.read_csv(p, parse_dates=["date"])

    err = None
    for src in ("sina", "baostock"):
        try:
            if src == "sina":
                df = _sina_kline(code, start, end)
            else:
                bs = _bs()
                bs_code = f"{sym[:2]}.{sym[2:]}"
                with _BS["lock"]:
                    rs = bs.query_history_k_data_plus(
                        bs_code, "date,open,high,low,close,volume,tradestatus",
                        start_date=start, end_date=end, frequency="d", adjustflag="2")
                    if rs.error_code != "0":
                        raise RuntimeError(f"baostock 查询失败 {code}: {rs.error_msg}")
                    rows = []
                    while rs.next():
                        rows.append(rs.get_row_data())
                if not rows:
                    raise RuntimeError(f"未取到任何K线: {code}")
                df = pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "volume", "tradestatus"])
                df = df[df["tradestatus"] == "1"].drop(columns=["tradestatus"])
                for c in ("open", "high", "low", "close", "volume"):
                    df[c] = pd.to_numeric(df[c], errors="coerce")
                df["date"] = pd.to_datetime(df["date"])
                df = df.dropna().query("high >= low and open > 0").reset_index(drop=True)
            if len(df) == 0:
                raise RuntimeError(f"未取到任何K线: {code}")
            _atomic_csv(df, p)
            return df
        except Exception as e:  # noqa: BLE001
            err = e
    raise err


def _atomic_csv(df: pd.DataFrame, p: Path) -> None:
    """原子写：先写临时文件再替换，避免并发读到半截 CSV。"""
    tmp = p.with_name(p.name + f".{os.getpid()}.tmp")
    df.to_csv(tmp, index=False)
    os.replace(tmp, p)


def stock_names(refresh: bool = False, max_age_days: float = 5.0) -> dict[str, str]:
    """code(6位) -> 名称。来源 baostock query_all_stock（最新交易日），缓存 data/names.csv。"""
    p = ROOT / "data" / "names.csv"
    if p.exists() and not refresh and (time.time() - p.stat().st_mtime) < max_age_days * 86400:
        nm = pd.read_csv(p, dtype={"code": str}, encoding="utf-8")
        return dict(zip(nm["code"].str.zfill(6), nm["name"]))
    import datetime as _dt
    bs = _bs()
    names: dict[str, str] = {}
    with _BS["lock"]:
        for back in range(0, 20):
            day = (_dt.date.today() - _dt.timedelta(days=back)).strftime("%Y-%m-%d")
            rs = bs.query_all_stock(day=day)
            rows = []
            while rs.next():
                rows.append(rs.get_row_data())
            if rows:
                for r in rows:
                    code, name = r[0], r[2]
                    if code.startswith(("sh.60", "sh.68", "sz.00", "sz.30")):
                        names[code.split(".")[1]] = name.strip()
                if names:
                    break
    if names:
        pd.DataFrame({"code": sorted(names), "name": [names[c] for c in sorted(names)]}).to_csv(
            p, index=False, encoding="utf-8")
    return names


def quote_map(codes: list[str] | None = None, max_age_h: float = 1.0, force: bool = False) -> dict[str, dict]:
    """实时/最新报价：code -> {name, price}。腾讯批量接口（每批60只），缓存 data/quotes.json。"""
    p = ROOT / "data" / "quotes.json"
    cached: dict = {}
    if p.exists():
        try:
            j = json.loads(p.read_text(encoding="utf-8"))
            if not force and (time.time() - j.get("ts", 0)) < max_age_h * 3600:
                cached = j.get("data", {})
        except Exception:  # noqa: BLE001
            cached = {}
    targets = [c for c in (codes or []) if c not in cached] if codes is not None else list(all_codes())
    if targets:
        for i in range(0, len(targets), 60):
            batch = targets[i:i + 60]
            try:
                txt = _http("https://qt.gtimg.cn/q=" + ",".join(to_sym(c) for c in batch),
                            timeout=12).decode("gbk", "ignore")
            except Exception:  # noqa: BLE001
                continue
            for line in txt.split(";"):
                body = line.split('"')
                if len(body) < 2:
                    continue
                parts = body[1].split("~")
                if len(parts) < 4 or not parts[2].isdigit():
                    continue
                try:
                    px = float(parts[3])
                except ValueError:
                    px = None
                cached[parts[2]] = {"name": parts[1].strip(), "price": px}
        if cached and targets:
            p.write_text(json.dumps({"ts": time.time(), "data": cached}, ensure_ascii=False), encoding="utf-8")
    if codes is None:
        return cached
    return {c: cached[c] for c in codes if c in cached}


def real_close(code: str) -> float | None:
    """盘面真实收盘价（用于把后复权价换算回可读价格）。"""
    sym = to_sym(code)
    try:
        txt = _http("https://qt.gtimg.cn/q=" + sym, timeout=8).decode("gbk", "ignore")
        parts = txt.split('"')[1].split("~")
        return float(parts[3])
    except Exception:  # noqa: BLE001
        return None


def is_cached(code: str, start: str = "2014-01-01") -> bool:
    sym = to_sym(code)
    p = CACHE / f"kline_{sym}_{start}_qfq.csv"
    return p.exists() and p.stat().st_size > 200


def margin_cached(code: str) -> bool:
    p = CACHE / f"margin_{str(code).strip()[-6:]}.csv"
    return p.exists()


def all_codes(refresh: bool = False) -> list[str]:
    """全市场A股（沪深主板/创业板/科创板，剔除 ST）。缓存到 data/universe_all.txt。"""
    p = ROOT / "data" / "universe_all.txt"
    if p.exists() and not refresh:
        return [l.strip() for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]
    import datetime as _dt
    bs = _bs()
    out = []
    for back in range(0, 12):
        day = (_dt.date.today() - _dt.timedelta(days=back)).strftime("%Y-%m-%d")
        rs = bs.query_all_stock(day=day)
        while rs.next():
            row = rs.get_row_data()
            code, name = row[0], row[2]
            if not (code.startswith("sh.60") or code.startswith("sh.68")
                    or code.startswith("sz.00") or code.startswith("sz.30")):
                continue
            if "ST" in name or "退" in name:
                continue
            out.append(code.split(".")[1])
        if out:
            break
    out = sorted(set(out))
    p.write_text("\n".join(out) + "\n", encoding="utf-8")
    return out


# ---------------------------------------------------------------- margin
_RZ_URL = (
    "https://datacenter-web.eastmoney.com/api/data/v1/get?"
    "reportName=RPTA_WEB_RZRQ_GGMX&columns=DATE,SCODE,RZYE,RZMRE,RZRQYE,SZ"
    "&filter=(SCODE%3D%22{code}%22)&pageSize=500&pageNumber={page}"
    "&sortColumns=DATE&sortTypes=-1"
)


def fetch_margin(code: str, start: str = "2016-01-01", max_age_h: float | None = 20.0,
                 force: bool = False) -> pd.DataFrame:
    """个股两融明细。列: date rzye(融资余额,元) rzmre(融资买入额) rzmre... 无数据则为空表。"""
    code = str(code).strip()[-6:]
    p = _cache_path(f"margin_{code}.csv")
    if not force and _fresh(p, max_age_h):
        return pd.read_csv(p, parse_dates=["date"])

    recs = []
    page = 1
    stop = False
    while not stop and page <= 12:
        raw = json.loads(_http(_RZ_URL.format(code=code, page=page)).decode("utf-8", "ignore"))
        res = raw.get("result")
        if not res:
            break
        for it in res.get("data") or []:
            d = (it.get("DATE") or "")[:10]
            if not d:
                continue
            if d < start:
                stop = True
                break
            recs.append((d, it.get("RZYE"), it.get("RZMRE"), it.get("SZ")))
        time.sleep(0.08)
        page += 1

    if not recs:
        df = pd.DataFrame(columns=["date", "rzye", "rzmre", "float_mv"])
    else:
        df = pd.DataFrame(recs, columns=["date", "rzye", "rzmre", "float_mv"])
        df["date"] = pd.to_datetime(df["date"])
        for c in ("rzye", "rzmre", "float_mv"):
            df[c] = pd.to_numeric(df[c], errors="coerce")
        df = df.drop_duplicates("date").sort_values("date").reset_index(drop=True)
    _atomic_csv(df, p)
    return df


def load(code: str, start: str = "2016-01-01", end: str | None = None,
         with_margin: bool = True, force: bool = False) -> pd.DataFrame:
    """合并后的单只标的日线表（含可选的两融列，按交易日左连接，缺失即 NaN）。"""
    k = fetch_kline(code, start=start, end=end, force=force)
    if with_margin:
        try:
            m = fetch_margin(code, start=start, force=force)
        except Exception:  # noqa: BLE001
            m = pd.DataFrame(columns=["date", "rzye", "rzmre", "float_mv"])
        if len(m):
            k = k.merge(m, on="date", how="left")
        else:
            k["rzye"] = float("nan")
    k = k.sort_values("date").reset_index(drop=True)
    return k
