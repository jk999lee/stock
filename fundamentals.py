# -*- coding: utf-8 -*-
"""基本面数据层：东方财富 F10 主要财务指标，批量取、按交易日缓存。"""
import json, time, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CACHE_DIR = ROOT / "data"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)", "Referer": "https://data.eastmoney.com/"}
API = "https://datacenter-web.eastmoney.com/api/data/v1/get"
COLS = ("SECUCODE,SECURITY_NAME_ABBR,REPORT_DATE,REPORT_DATE_NAME,TOTALOPERATEREVETZ,PARENTNETPROFITTZ,"
        "ROEJQ,XSMLL,XSJLL,ZCFZL,NCO_NETPROFIT,KCFJCXSYJLRTZ,PARENTNETPROFIT,TOTALOPERATEREVE")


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


def _chunk_fetch(codes):
    q = "(SECUCODE in (" + ",".join(f'"{secucode(c)}"' for c in codes) + "))"
    params = {
        "reportName": "RPT_F10_FINANCE_MAINFINADATA", "columns": COLS, "filter": q,
        "pageNumber": "1", "pageSize": "2000",
        "sortColumns": "REPORT_DATE", "sortTypes": "-1",
    }
    url = API + "?" + urllib.parse.urlencode(params)
    for _ in range(3):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=20) as r:
                d = json.loads(r.read().decode("utf-8", "ignore"))
            data = (d.get("result") or {}).get("data") or []
            out = {}
            for rec in data:
                c = rec["SECUCODE"][:6]
                if c in out:      # 已按报告期倒序，取第一条即最新
                    continue
                out[c] = {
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
            return out
        except Exception:
            time.sleep(0.8)
    return {}


def fetch_many(codes, refresh=False, chunk=40, workers=4):
    """codes: 6 位代码列表；返回 {code: 财务指标}"""
    codes = [c[-6:] for c in codes if c]
    key = time.strftime("%Y%m%d")
    cf = CACHE_DIR / f"fina_{key}.json"
    cache = {}
    if cf.exists() and not refresh:
        try:
            cache = json.loads(cf.read_text(encoding="utf-8"))
        except Exception:
            cache = {}
    need = [c for c in codes if c not in cache]
    if need:
        parts = [need[i:i + chunk] for i in range(0, len(need), chunk)]
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for part in ex.map(_chunk_fetch, parts):
                cache.update(part)
        try:
            cf.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
    return {c: cache.get(c, {}) for c in codes}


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

def _chunk_periods(codes):
    """同一批代码的全部财报期（倒序），带 _rd 日期，用于按历史日取当期数据"""
    q = "(SECUCODE in (" + ",".join(f'"{secucode(c)}"' for c in codes) + "))"
    params = {
        "reportName": "RPT_F10_FINANCE_MAINFINADATA", "columns": COLS, "filter": q,
        "pageNumber": "1", "pageSize": "2000",
        "sortColumns": "REPORT_DATE", "sortTypes": "-1",
    }
    url = API + "?" + urllib.parse.urlencode(params)
    for _ in range(3):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=25) as r:
                d = json.loads(r.read().decode("utf-8", "ignore"))
            data = (d.get("result") or {}).get("data") or []
            out = {}
            for rec in data:
                c = rec["SECUCODE"][:6]
                rd = str(rec.get("REPORT_DATE") or "")[:10].replace("-", "")
                if not rd:
                    continue
                item = {
                    "_rd": rd,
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
                    "现金含量": _n(rec.get("NCO_NETPROFIT"), 2),
                }
                out.setdefault(c, []).append(item)
            for c in out:
                out[c].sort(key=lambda x: -int(x["_rd"]))
            return out
        except Exception:
            time.sleep(0.8)
    return {}


def fetch_periods(codes, refresh=False, chunk=40, workers=4):
    """{code: [全部报告期(倒序)]}；当天缓存。供历史回溯按日取"当时已披露"的一期。"""
    codes = [c[-6:] for c in codes if c]
    key = time.strftime("%Y%m%d")
    cf = CACHE_DIR / f"fina_periods_{key}.json"
    cache = {}
    if cf.exists() and not refresh:
        try:
            cache = json.loads(cf.read_text(encoding="utf-8"))
        except Exception:
            cache = {}
    need = [c for c in codes if c not in cache]
    if need:
        parts = [need[i:i + chunk] for i in range(0, len(need), chunk)]
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for part in ex.map(_chunk_periods, parts):
                cache.update(part)
        try:
            cf.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
    return {c: cache.get(c, []) for c in codes}
