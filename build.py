# -*- coding: utf-8 -*-
"""GitHub Actions 构建：一次取全量日K，算出最近 HIST_DAYS 个交易日的选股结果。
产物：
  dist/index.html                当天（内嵌数据，双击可直接看）
  dist/data/bars.json            全量日K（切历史时懒加载）
  dist/data/hist/YYYYMMDD.json   历史日结果（轻量）
  dist/data/dates.json           可选日期列表
不落库、不留历史原始数据，每次跑都现算。
"""
import json, os, sys, time, traceback
from datetime import datetime, timedelta
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
import pandas as pd
import server as SV
import scanner as S
import fundamentals as F
from score_v2 import score_v2

N = int(sys.argv[1]) if len(sys.argv) > 1 else 300
HIST_DAYS = int(os.environ.get("HIST_DAYS", 20))
BARS = 250          # 当天内嵌的K线根数
HIST_BARS = 400     # 历史懒加载的K线根数
DIST = ROOT / "dist"
DISC_LAG = 45       # 财报披露滞后天数（近似）

FINA_KEYS = ("报告期", "营收", "净利", "营收同比", "净利同比", "ROE", "毛利率",
             "净利率", "负债率", "现金含量")


def pack(bars):
    out = []
    for rec in bars:
        out.append([int(rec["day"].replace("-", "")),
                    round(float(rec["open"]), 2), round(float(rec["high"]), 2),
                    round(float(rec["low"]), 2), round(float(rec["close"]), 2),
                    round(float(rec["volume"]) / 1e4, 1)])
    return out


def score_row(sym, meta, sub, fina):
    r = S.analyse(sub)
    if not r:
        return None
    r["symbol"], r["code"], r["name"] = sym, meta.get("code"), meta.get("name")
    mc = meta.get("mktcap")
    r["mktcap"] = round(float(mc) / 10000, 1) if mc and not pd.isna(mc) else None
    r["pe"], r["pb"], r["换手"] = meta.get("per"), meta.get("pb"), meta.get("turnoverratio")
    r.update({k: fina.get(k) for k in FINA_KEYS})
    sc = score_v2(r, fina)
    r["总分"], r["分项"], r["信号"], r["否决"] = sc["总分"], sc["分项"], sc["信号"], sc["否决"]
    row = SV.to_row(r)
    row["基本面"] = sc["分项"].get("基本面")
    return row


def fina_at(periods, code, asof_day):
    """asof 当天能看到的最近一期财报（报告日 + 披露滞后 <= asof），避免前视偏差"""
    cut = (datetime.strptime(str(asof_day), "%Y%m%d") - timedelta(days=DISC_LAG)).strftime("%Y%m%d")
    for p in periods.get(code, []):
        if p.get("_rd", "") <= cut:
            return {k: v for k, v in p.items() if not k.startswith("_")}
    return {}


def main():
    tg = SV.get_targets(N)
    print(f"目标 {len(tg)} 只", flush=True)
    codes = [t["symbol"][2:] for t in tg]
    fmap = F.fetch_many(codes)
    periods = F.fetch_periods(codes)
    print("财务就绪，取日K…", flush=True)

    dfmap = {}
    def load(t):
        try:
            return t["symbol"], SV.cached_kline(t["symbol"]).copy()
        except Exception:
            return t["symbol"], None
    with ThreadPoolExecutor(max_workers=10) as ex:
        for sym, df in ex.map(load, tg):
            if df is not None and len(df) >= 260:
                dfmap[sym] = df
    print(f"日K就绪 {len(dfmap)} 只", flush=True)

    # 交易日序列：上证指数优先，失败则用样本股日期并集
    try:
        ref = S.get_kline("sh000001", n=900)
    except Exception:
        ref = None
    if ref is None or ref.empty:
        dates = sorted({d for df in dfmap.values() for d in df["day"].tolist()})[-HIST_DAYS:]
    else:
        dates = ref["day"].tolist()[-HIST_DAYS:]
    print("回溯区间", dates[0], "→", dates[-1], f"{len(dates)} 个交易日", flush=True)

    today = dates[-1]
    today_str = today.replace("-", "")

    # 当天全量（内嵌 bars）
    t0 = time.time()
    rows, bars = [], {}
    def one_today(t):
        sym = t["symbol"]
        df = dfmap.get(sym)
        if df is None:
            return None
        try:
            return score_row(sym, t, df, fmap.get(sym[2:], {})), pack(df.tail(BARS).to_dict("records"))
        except Exception as e:
            print("fail", sym, e, file=sys.stderr)
            return None
    with ThreadPoolExecutor(max_workers=8) as ex:
        for item in ex.map(one_today, tg):
            if item and item[0]:
                rows.append(item[0]); bars[item[0]["symbol"]] = item[1]
    print(f"当天完成 {len(rows)} 只 {round(time.time() - t0, 1)}s", flush=True)
    if len(rows) < 50:
        print("样本不足，放弃发布")
        return 1
    rows.sort(key=lambda r: -r["总分"])

    # 历史日（不含当天）
    def one_day(d):
        ymd = d.replace("-", "")
        rows_d = []
        for t in tg:
            sym = t["symbol"]; df = dfmap.get(sym)
            if df is None:
                continue
            try:
                row = score_row(sym, t, df[df["day"] <= d], fina_at(periods, sym[2:], ymd))
                if row:
                    rows_d.append(row)
            except Exception:
                continue
        rows_d.sort(key=lambda r: -r["总分"])
        return ymd, rows_d

    hist_dates, hist_rows_map = [], {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        for ymd, rd in ex.map(one_day, dates[:-1]):
            if len(rd) > 50:
                hist_dates.append(ymd); hist_rows_map[ymd] = rd
    print(f"历史 {len(hist_dates)} 天完成", flush=True)

    # ---------------- 输出 ----------------
    (DIST / "data" / "hist").mkdir(parents=True, exist_ok=True)

    allbars = {}
    for sym, df in dfmap.items():
        allbars[sym] = pack(df.tail(HIST_BARS).to_dict("records"))
    (DIST / "data" / "bars.json").write_text(
        json.dumps(allbars, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    for ymd in hist_dates:
        (DIST / "data" / "hist" / f"{ymd}.json").write_text(
            json.dumps(hist_rows_map[ymd], ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8")

    dates_sorted = sorted(hist_dates, reverse=True)
    (DIST / "data" / "dates.json").write_text(json.dumps(dates_sorted), encoding="utf-8")

    payload = {"date": int(today_str), "rows": rows, "bars": bars,
               "history": dates_sorted, "built": time.strftime("%Y-%m-%d %H:%M")}
    js = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    tpl = (ROOT / "report_template.html").read_text(encoding="utf-8")
    html = tpl.replace("/*__PAYLOAD__*/ null", js)
    (DIST / "index.html").write_text(html, encoding="utf-8")
    print("完成 index.html", round((DIST / "index.html").stat().st_size / 1e6, 2), "MB")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(1)
