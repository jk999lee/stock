# -*- coding: utf-8 -*-
"""
A股选股系统 · 本地网页版服务端
纯标准库，无 Flask 依赖。复用 ../scanner.py 的均线形态与打分逻辑。

启动：
  cd 选股系统/webapp && python3 server.py
  浏览器打开 http://127.0.0.1:8848

接口：
  GET  /                     网页
  POST /api/scan             启动扫描  body: {"n":300,"refresh":false}
  GET  /api/job?id=&since=   轮询进度与增量结果
  GET  /api/kline?symbol=    日K与均线（画图用）
  GET  /api/score?code=      单只即时打分（同步，插件用）
  GET  /api/scan_sync?n=100  同步扫描（插件用，n<=120）
  GET  /openapi.json         OpenAPI 3.0 描述（扣子插件可直接导入）
"""
import json, os, sys, time, math, threading, tempfile
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT.parent))
import numpy as np
import pandas as pd
import scanner as S  # noqa: E402
import fundamentals as F  # noqa: E402
from score_v2 import score_v2  # noqa: E402

CACHE = ROOT / "data" / "cache"
CACHE.mkdir(parents=True, exist_ok=True)
PORT = int(os.environ.get("PORT", 8848))

# ---------- 工具 ----------


def plain(o):
    """把 numpy / NaN 转成可 JSON 化的原生类型"""
    if isinstance(o, (np.bool_,)):
        return bool(o)
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.floating,)):
        o = float(o)
    if isinstance(o, float):
        return None if (math.isnan(o) or math.isinf(o)) else round(o, 3)
    if isinstance(o, dict):
        return {k: plain(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [plain(v) for v in o]
    return o


def norm_symbol(code: str) -> str:
    c = code.strip().lower()
    if c.startswith(("sh", "sz", "bj")):
        return c
    c = "".join(ch for ch in c if ch.isdigit())
    if len(c) != 6:
        return ""
    if c[0] == "6":
        return "sh" + c
    if c[0] in "03":
        return "sz" + c
    return "bj" + c


def cached_kline(symbol: str, refresh=False, n=900):
    """带当日缓存的日K，减少重复请求"""
    f = CACHE / f"{symbol}.json"
    if not refresh and f.exists() and time.time() - f.stat().st_mtime < 6 * 3600:
        try:
            obj = json.loads(f.read_text(encoding="utf-8"))
            df = pd.DataFrame(obj["bars"])
            for c in ("open", "high", "low", "close", "volume"):
                df[c] = pd.to_numeric(df[c], errors="coerce")
            return df
        except Exception:
            pass
    df = S.get_kline(symbol, n=n)
    if df is None or df.empty:
        return None
    try:
        f.write_text(json.dumps({"bars": df.to_dict("records")}, ensure_ascii=False),
                     encoding="utf-8")
    except Exception:
        pass
    return df


def analyse_symbol(symbol, meta=None, refresh=False, fina=None):
    df = cached_kline(symbol, refresh=refresh)
    r = S.analyse(df)
    if not r:
        return None
    meta = meta or {}
    r["symbol"] = symbol
    r["code"] = meta.get("code") or symbol[2:]
    r["name"] = meta.get("name") or ""
    # 市值统一为亿元口径（新浪原始为万元）
    mc = meta.get("mktcap")
    r["mktcap"] = round(float(mc) / 10000, 1) if mc and not pd.isna(mc) else None
    r["pe"] = meta.get("per")
    r["pb"] = meta.get("pb")
    r["换手"] = meta.get("turnoverratio")
    if fina is None:
        fina = F.fetch_many([symbol[2:]])[symbol[2:]]
    r.update({k: fina.get(k) for k in ("报告期", "营收", "净利", "营收同比", "净利同比",
                                       "ROE", "毛利率", "净利率", "负债率", "现金含量")})
    sc = score_v2(r, fina)
    r["总分"], r["分项"] = sc["总分"], sc["分项"]
    r["信号"], r["否决"] = sc["信号"], sc["否决"]
    return r


ROW_KEYS = ["code", "name", "symbol", "date", "close", "pct", "总分", "信号", "否决", "分项",
            "mktcap", "pe", "pb", "换手", "vr", "ma5", "ma15", "ma30", "ma60",
            "ma120", "ma250", "90日涨幅", "年线托底", "年线上行", "多头排列",
            "15日节点", "30日节点", "小三角", "麻花结", "双响炮", "W突破", "天量",
            "报告期", "营收", "净利", "营收同比", "净利同比", "ROE", "毛利率",
            "净利率", "负债率", "现金含量"]


def to_row(r):
    return plain({k: r.get(k) for k in ROW_KEYS})


def get_targets(n: int):
    rows = []
    for page in range(1, 80):
        url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
               f"Market_Center.getHQNodeData?page={page}&num=100&sort=symbol&asc=1&node=hs_a")
        txt = ""
        for k in range(3):                      # 单页失败重试，别因为一次限流把整张表截断
            txt = S._get(url, retry=2)
            if txt and txt.strip() != "null":
                break
            time.sleep(0.4 * (k + 1))
        if not txt or txt.strip() == "null":
            break
        try:
            data = json.loads(txt)
        except Exception:
            break
        if not data:
            break
        rows.extend(data)
        if len(rows) >= n * 2 + 200:
            break
    df = pd.DataFrame(rows)
    if len(df) < n * 0.5:                       # 分页被限流截断：改用全量列表兜底
        try:
            u = S.get_universe()
            if u is not None and not u.empty:
                df = u
        except Exception:
            pass
    for c in ["trade", "amount", "mktcap", "nmc", "per", "pb", "turnoverratio", "changepercent"]:
        if c not in df.columns:
            continue
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df[df["trade"] > 0]
    df = df[~df["name"].astype(str).str.contains("ST")]
    df = df.sort_values("amount", ascending=False).head(n)
    return df.to_dict("records")


# ---------- 任务 ----------
JOB = {"id": 0, "status": "idle", "total": 0, "done": 0, "rows": [], "t0": None, "err": ""}
LOCK = threading.Lock()


def run_job(jid, targets, refresh, workers=8):
    fina_map = F.fetch_many([t["symbol"][2:] for t in targets])
    def one(t):
        try:
            return analyse_symbol(t["symbol"], t, refresh, fina_map.get(t["symbol"][2:], {}))
        except Exception:
            return None

    with ThreadPoolExecutor(max_workers=workers) as ex:
        for i, r in enumerate(ex.map(one, targets)):
            with LOCK:
                if JOB["id"] != jid:
                    return
                JOB["done"] = i + 1
                if r:
                    JOB["rows"].append(to_row(r))
    with LOCK:
        if JOB["id"] == jid:
            JOB["status"] = "done"


def start_scan(n, refresh):
    targets = get_targets(n)
    with LOCK:
        JOB.update({"id": JOB["id"] + 1, "status": "running", "total": len(targets),
                    "done": 0, "rows": [], "t0": time.time(), "err": ""})
        jid = JOB["id"]
    threading.Thread(target=run_job, args=(jid, targets, refresh), daemon=True).start()
    return jid, len(targets)


# ---------- HTTP ----------
class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, obj, ctype="application/json; charset=utf-8", code=200):
        body = obj if isinstance(obj, bytes) else json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        try:
            if u.path in ("/", "/index.html"):
                html = (ROOT / "templates" / "index.html").read_bytes()
                return self._send(html, "text/html; charset=utf-8")
            if u.path == "/api/job":
                with LOCK:
                    since = int(q.get("since", 0))
                    rows = JOB["rows"][since:]
                    return self._send({"id": JOB["id"], "status": JOB["status"],
                                       "total": JOB["total"], "done": JOB["done"],
                                       "elapsed": round(time.time() - JOB["t0"], 1) if JOB["t0"] else 0,
                                       "rows": rows, "err": JOB["err"],
                                       "has_more": True})
            if u.path == "/api/kline":
                sym = norm_symbol(q.get("symbol", ""))
                if not sym:
                    return self._send({"ok": False, "msg": "代码不合法"}, code=400)
                df = cached_kline(sym)
                if df is None or len(df) < 60:
                    return self._send({"ok": False, "msg": "无行情数据"}, code=404)
                df = df.tail(260).reset_index(drop=True)
                ma = {f"ma{n}": [None if pd.isna(x) else round(float(x), 2)
                                 for x in df["close"].rolling(n).mean()]
                      for n in (5, 15, 30, 60, 120, 250)}
                return self._send({"ok": True, "bars": plain(df[["day", "open", "high", "low", "close", "volume"]].to_dict("records")),
                                   "ma": ma})
            if u.path == "/api/score":
                sym = norm_symbol(q.get("code", ""))
                if not sym:
                    return self._send({"ok": False, "msg": "代码不合法"}, code=400)
                r = analyse_symbol(sym, {"name": ""})
                if not r:
                    return self._send({"ok": False, "msg": "行情数据不足（需 300 根以上日K）"}, code=404)
                row = to_row(r)
                if row["mktcap"] is None:
                    r2 = {"note": "本次未取到市值与估值，基本面 11 分按 0 计，总分可能偏低约 11 分"}
                else:
                    r2 = {}
                return self._send({"ok": True, "data": row, **r2})
            if u.path == "/api/scan_sync":
                n = min(int(q.get("n", 60)), 120)
                refresh = q.get("refresh", "0") == "1"
                tg = get_targets(n)
                fm = F.fetch_many([t["symbol"][2:] for t in tg])
                with ThreadPoolExecutor(max_workers=8) as ex:
                    res = [x for x in ex.map(lambda t: analyse_symbol(t["symbol"], t, refresh, fm.get(t["symbol"][2:], {})), tg) if x]
                res = sorted([to_row(x) for x in res], key=lambda x: -x["总分"])
                passed = [x for x in res if not x["否决"]]
                return self._send({"ok": True, "scan": n, "records": len(res),
                                   "passed": len(passed), "data": passed[:40]})
            if u.path == "/openapi.json":
                return self._send(OPENAPI)
            return self._send({"ok": False, "msg": "not found"}, code=404)
        except Exception as e:
            return self._send({"ok": False, "msg": repr(e)}, code=500)

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        try:
            ln = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(ln) or b"{}")
        except Exception:
            body = {}
        if u.path == "/api/scan":
            n = max(30, min(int(body.get("n", 300)), 800))
            jid, total = start_scan(n, bool(body.get("refresh", False)))
            return self._send({"ok": True, "job": jid, "total": total})
        return self._send({"ok": False, "msg": "not found"}, code=404)


def _op(pid, summary, desc, params, path):
    return {
        "operationId": pid, "summary": summary, "description": desc,
        "parameters": [{"name": k, "in": "query", "required": r,
                        "description": d, "schema": {"type": "string"}} for (k, r, d) in params],
        "responses": {"200": {"description": "OK", "content": {"application/json": {"schema": {"type": "object"}}}}},
        "x-path": path,
    }


OPENAPI = {
    "openapi": "3.0.1",
    "info": {"title": "A股均线选股系统", "description": "基于均线理论八形态与十倍股主线标准的 A 股扫描与打分服务",
             "version": "1.0.0"},
    "servers": [{"url": "http://127.0.0.1:8848", "description": "本地部署，上线后替换为公网域名"}],
    "paths": {
        "/api/score": {"get": _op("score_stock", "个股打分",
                                  "输入6位股票代码，返回均线形态信号、100分制总分、否决原因、买点与止损参考位。",
                                  [("code", True, "6位代码，如 600900 / 300073")], "/api/score")},
        "/api/scan_sync": {"get": _op("scan_market", "扫描候选股",
                                      "按成交额从高到低扫描市场，返回通过全部否决的候选股清单（最多40条）。",
                                      [("n", False, "扫描只数，默认60，最大120"), ("refresh", False, "1=忽略缓存重新取数")],
                                      "/api/scan_sync")},
    },
}


if __name__ == "__main__":
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), H)
    print(f"A股选股系统 · 网页版 已启动  http://127.0.0.1:{PORT}  (Ctrl+C 停止)")
    srv.serve_forever()
