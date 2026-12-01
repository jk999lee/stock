# -*- coding: utf-8 -*-
"""基本面数据层：东方财富 F10 主要财务指标，批量取、按交易日缓存。

2026-12-01 加固（对应"财务抓不到→全市场基本面只剩 8 分兜底"的事故）：
  1) 东财现行分页上限是 50，pageSize>=100 一律返回 {"success":false,"code":9701}，
     旧代码用 2000 + 每批 40~60 只，必挂。→ 统一 pageSize=50、chunk=20。
  2) 双域名（datacenter-web / datacenter）+ 指数退避重试，换域名不额外等待。
  3) 抓不到就不写缓存：旧版把空结果写进 fina_YYYYMMDD.json，当天之后每次重跑都读空缓存。
  4) 跨日兜底：当天仍缺的代码，从最近 5 天的历史缓存补，并标注数据日期。
  5) 覆盖率统计：stats 回传命中率，命中率低于 90% 打 ::warning::，页面据此提示。
"""
import json, random, time, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CACHE_DIR = ROOT / "data"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)", "Referer": "https://data.eastmoney.com/"}
HOSTS = ("datacenter-web.eastmoney.com", "datacenter.eastmoney.com")
PATH = "/api/data/v1/get"
PAGE_SIZE = 50          # 东财现行硬上限：>=100 直接 9701 服务器繁忙
BACKOFF = (0.6, 1.8, 4.5)
COLS = ("SECUCODE,SECURITY_NAME_ABBR,REPORT_DATE,REPORT_DATE_NAME,TOTALOPERATEREVETZ,PARENTNETPROFITTZ,"
        "ROEJQ,XSMLL,XSJLL,ZCFZL,NCO_NETPROFIT,KCFJCXSYJLRTZ,PARENTNETPROFIT,TOTALOPERATEREVE")

LAST = {"host": "", "error": "", "ok": 0, "fail": 0}


def secucode(code: str) -> str:
    c = code[-6:]
    if c[0] == "6":
        return c + ".SH"
    if c[0] in "03":
        return c + ".SZ"
    return c + ".BJ"


def _n(v, nd=1):
    try:
        return None if v is None else round(float(v), nd)
    except Exception:
        return None


# ---------------- 底层请求：双域名 + 指数退避 ----------------
def _query(params):
    """返回 (data列表, 命中的域名)。全部失败返回 ([], "")。"""
    qs = urllib.parse.urlencode(params)
    err = ""
    for wait in BACKOFF:
        for hi, host in enumerate(HOSTS):
            try:
                req = urllib.request.Request(f"https://{host}{PATH}?{qs}", headers=UA)
                with urllib.request.urlopen(req, timeout=20) as r:
                    d = json.loads(r.read().decode("utf-8", "ignore"))
                data = (d.get("result") or {}).get("data") or []
                if data:
                    LAST["host"] = host
                    LAST["ok"] += 1
                    return data, host
                err = d.get("message") or "空结果"
                if d.get("code") in (9701, 9501):   # 限流，换域名也大概率一样，稍微缓一下
                    time.sleep(0.5)
            except Exception as e:
                err = type(e).__name__
            if hi == 0:
                continue        # 主域名失败立刻试备用域名，不额外等待
        time.sleep(wait + random.uniform(0, 0.4))
    LAST["error"] = err
    LAST["fail"] += 1
    return [], ""


def _items(rec):
    return {
        "报告期": rec.get("REPORT_DATE_NAME"),
        "营收同比": _n(rec.get("TOTALOPERATEREVETZ")),
        "净利同比": _n(rec.get("PARENTNETPROFITTZ")),
        "扣非同比": _n(rec.get("KCFJCXSYJLRTZ")),
        "营收": _n((rec.get("TOTALOPERATEREVE") or 0) / 1e8, 1),
        "净利": _n((rec.get("PARENTNETPROFIT") or 0) / 1e8, 1),
        "ROE": _n(rec.get("ROEJQ")),
        "毛利率": _n(rec.get("XSMLL")),
        "净利率": _n(rec.get("XSJLL")),
        "负债率": _n(rec.get("ZCFZL")),
        "现金含量": _n(rec.get("NCO_NETPROFIT"), 2),  # 经营现金流/净利润
    }


def _chunk_fetch(codes):
    q = "(SECUCODE in (" + ",".join(f'"{secucode(c)}"' for c in codes) + "))"
    params = {
        "reportName": "RPT_F10_FINANCE_MAINFINADATA", "columns": COLS, "filter": q,
        "pageNumber": "1", "pageSize": str(PAGE_SIZE),
        "sortColumns": "REPORT_DATE", "sortTypes": "-1",
    }
    data, _ = _query(params)
    out = {}
    for rec in data:
        c = (rec.get("SECUCODE") or "")[:6]
        if not c or c in out:      # 已按报告期倒序，取第一条即最新
            continue
        out[c] = _items(rec)
    return out


# ---------------- 缓存 ----------------
def _load(p):
    try:
        d = json.loads(Path(p).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save(p, cache):
    if not cache:              # 空结果绝不落盘（旧版就是这里把当天缓存写废了）
        return
    try:
        Path(p).write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _prev_caches(prefix, days=5):
    """最近几天（不含今天）的非空缓存文件，从新到旧。只认 prefix_YYYYMMDD.json"""
    today = time.strftime("%Y%m%d")
    files = []
    for p in CACHE_DIR.glob(f"{prefix}_*.json"):
        stem = p.stem
        if stem.count("_") != 1:          # 排除 fina_periods_YYYYMMDD.json 之类
            continue
        d = stem.split("_")[1]
        if len(d) == 8 and d.isdigit() and d != today:
            files.append((d, p))
    files.sort(reverse=True)
    return [p for d, p in files[:days]]


def _run_chunks(parts, fn, workers):
    """并发执行分片，控制发射节奏；逐片 yield 结果"""
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = []
        for p in parts:
            futs.append(ex.submit(fn, p))
            time.sleep(0.12)     # 别把请求一次性打出去
        for f in futs:
            try:
                yield f.result() or {}
            except Exception:
                yield {}


# ---------------- 对外：当日一期 ----------------
def fetch_many(codes, refresh=False, chunk=20, workers=2, stats=None):
    """codes: 6 位代码列表；返回 {code: 财务指标}；stats 回传覆盖率"""
    codes = [c[-6:] for c in codes if c]
    key = time.strftime("%Y%m%d")
    cf = CACHE_DIR / f"fina_{key}.json"
    cache = _load(cf) if (cf.exists() and not refresh) else {}
    need = [c for c in codes if not cache.get(c)]
    added = 0
    if need:
        parts = [need[i:i + chunk] for i in range(0, len(need), chunk)]
        for part in _run_chunks(parts, _chunk_fetch, workers):
            added += len(part)
            cache.update(part)
        _save(cf, cache)
        print(f"  财务本次新取 {added} 只，分 {len(parts)} 批（每批 {chunk}），域名 {LAST['host'] or '—'}",
              flush=True)
        if added == 0:
            print("::warning::财务接口整轮没有返回数据（东财限流或参数异常），本次基本面将按兜底 8 分计算",
                  flush=True)

    # 跨日兜底：当天没拿到的，用最近几天的缓存补，标注数据日期
    filled = 0
    miss = [c for c in codes if not cache.get(c)]
    if miss:
        prev = [(p, _load(p)) for p in _prev_caches("fina")]
        for c in miss:
            for p, d in prev:
                v = d.get(c)
                if v:
                    item = dict(v)
                    item["数据日期"] = p.stem.split("_")[1]
                    cache[c] = item
                    filled += 1
                    break
    if filled:
        print(f"  财务跨日兜底 {filled} 只（沿用最近缓存，页面仍按兜底口径计分）", flush=True)

    out = {c: cache.get(c, {}) for c in codes}
    if stats is not None:
        ok = sum(1 for c in codes if (out[c] or {}).get("报告期"))
        stats.update({"ok": ok, "total": len(codes),
                      "pct": round(ok * 100.0 / len(codes), 1) if codes else 0.0,
                      "filled": filled, "fresh": added, "host": LAST["host"],
                      "error": LAST["error"]})
    return out


# ---------------- 对外：历史各报告期 ----------------
def _chunk_periods(codes):
    """同一批代码的多期财报（倒序），带 _rd 日期，用于按历史日取当期数据"""
    q = "(SECUCODE in (" + ",".join(f'"{secucode(c)}"' for c in codes) + "))"
    out = {}
    for page in (1, 2):
        params = {
            "reportName": "RPT_F10_FINANCE_MAINFINADATA", "columns": COLS, "filter": q,
            "pageNumber": str(page), "pageSize": str(PAGE_SIZE),
            "sortColumns": "REPORT_DATE", "sortTypes": "-1",
        }
        data, _ = _query(params)
        for rec in data:
            c = (rec.get("SECUCODE") or "")[:6]
            rd = str(rec.get("REPORT_DATE") or "")[:10].replace("-", "")
            if not c or not rd:
                continue
            item = dict(_items(rec))
            item["_rd"] = rd
            out.setdefault(c, []).append(item)
        if len(data) < PAGE_SIZE:
            break
    for c in out:
        out[c].sort(key=lambda x: -int(x["_rd"]))
    return out


def fetch_periods(codes, refresh=False, chunk=10, workers=2, stats=None):
    """{code: [全部报告期(倒序)]}；当天缓存。供历史回溯按日取"当时已披露"的一期。"""
    codes = [c[-6:] for c in codes if c]
    key = time.strftime("%Y%m%d")
    cf = CACHE_DIR / f"fina_periods_{key}.json"
    cache = _load(cf) if (cf.exists() and not refresh) else {}
    need = [c for c in codes if not cache.get(c)]
    added = 0
    if need:
        parts = [need[i:i + chunk] for i in range(0, len(need), chunk)]
        for part in _run_chunks(parts, _chunk_periods, workers):
            added += len(part)
            cache.update(part)
        _save(cf, cache)
        if added == 0:
            print("::warning::财报期接口整轮没有返回数据，历史回看的基本面将为空", flush=True)
    out = {c: cache.get(c, []) for c in codes}
    if stats is not None:
        ok = sum(1 for c in codes if out.get(c))
        stats.update({"ok": ok, "total": len(codes), "pct": round(ok * 100.0 / len(codes), 1) if codes else 0.0})
    return out


def fina_score(f):
    """基本面 28 分的明细，返回 (分数, 命中说明, 否决列表)"""
    if not f or not f.get("报告期"):
        return 8, ["无财务数据"], []
    s, why, veto = 0, [], []
    rev, np_, roe = f.get("营收同比"), f.get("净利同比"), f.get("ROE")

    # 成长 10
    if rev is not None and rev > 0:
        s += 3; why.append(f"营收增{rev}%")
    if np_ is not None and np_ > 0:
        s += 3; why.append(f"净利增{np_}%")
    if np_ is not None:
        if np_ >= 20:
            s += 4
        elif np_ >= 0:
            s += 2
    # 质量 10
    if roe is not None:
        if roe >= 15:
            s += 5; why.append(f"ROE{roe}%")
        elif roe >= 8:
            s += 3
        elif roe > 0:
            s += 1
    g, nm = f.get("毛利率"), f.get("净利率")
    if g is not None:
        s += 3 if g >= 30 else (2 if g >= 15 else 1)
    if nm is not None and nm >= 10:
        s += 2
    # 安全 5（金融类豁免负债率）
    debt, cq = f.get("负债率"), f.get("现金含量")
    is_fin = debt is not None and nm is not None and debt > 75 and nm > 15
    if is_fin:
        s += 3; why.append("金融类")
    elif debt is not None:
        s += 3 if debt < 60 else (1 if debt < 75 else 0)
    if cq is not None:
        s += 2 if cq >= 1 else 0
    if cq is not None and cq < 0.3:
        veto.append("利润含金量差")

    # 否决：业绩塌方
    npv = f.get("净利")
    if npv is not None and npv < 0:
        veto.append("净利润为负")
    if np_ is not None and rev is not None and np_ < -30 and rev < -10:
        veto.append("营收利润双降")

    return min(28, s), why, veto
