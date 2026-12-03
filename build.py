# -*- coding: utf-8 -*-
"""模型1 每日构建（GitHub Actions / 本地均可）

能力：
1. 流动性池可切换：前1000（默认）/ 不限制（全A股）。两套结果一次构建都算好，页面即时切换。
2. 自选股单票打分：代码 / 名称 / 拼音首字母都能查，覆盖全市场，与池子同一套规则。
3. 大盘择时：读上证指数年线状态，给出市场结构与建议仓位（讲义里的牛市满仓、熊市半仓）。
4. 历史回看：默认池保留最近 HIST_DAYS 个交易日快照（不限制池只出当天）。

产物：
  dist/index.html                  当天默认池（内嵌数据，双击可看）
  dist/data/all_YYYYMMDD.json      全市场当天结果（不限制池 + 自选股索引）
  dist/data/bars.json              默认池日K（历史回看时懒加载）
  dist/data/hist/YYYYMMDD.json     默认池历史日结果
"""
import json, os, sys, time, traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
import pandas as pd
import server as SV
import scanner as S
import fundamentals as F
from score_v2 import score_v2

POOL_DEFAULT = int(os.environ.get("POOL_DEFAULT", 1000))   # 默认流动性池
HIST_DAYS = max(1, min(20, int(os.environ.get("HIST_DAYS", 10))))  # 默认池回看天数：默认10，硬上限20
WORKERS = int(os.environ.get("WORKERS", 16))               # 取K线并发
BARS_EMBED = 250                                           # 当天内嵌K线根数
EMBED_ROWS = int(os.environ.get("EMBED_ROWS", 300))          # 只给总分前N名内嵌K线，其余懒加载
BARS_HIST = 260                                            # 历史懒加载K线根数
LIMIT = int(os.environ.get("TEST_LIMIT", 0))               # 本地自测限样本，0=不限
MIN_ROWS = int(os.environ.get("MIN_ROWS", 300))            # 盘中池子/成功只数下限，低于此不发布（避免发出只有两三只的残缺榜单）
REALTIME = os.environ.get("REALTIME", "0") == "1"          # 盘中模式：只扫默认池、用当日未完成K线
VERSION = "2026-12-03b"      # 构建版本号，日志第一行会打出来，便于确认仓库里跑的是不是最新代码
DIST = ROOT / "dist"
DISC_LAG = 45
BJ = timezone(timedelta(hours=8))          # 所有时点一律按北京时间


def bj_now():
    return datetime.now(BJ)


TODAY = bj_now().strftime("%Y-%m-%d")

FINA_KEYS = ("报告期", "营收", "净利", "营收同比", "净利同比", "扣非同比", "ROE", "毛利率",
             "净利率", "负债率", "现金含量")

# GB2312 首字节区间 → 拼音首字母（常用字近似表，选股搜索够用）
PY_RANGES = [
    ("A", 0xB0A1, 0xB0C4), ("B", 0xB0C5, 0xB2C0), ("C", 0xB2C1, 0xB4ED),
    ("D", 0xB4EE, 0xB6E9), ("E", 0xB6EA, 0xB7A1), ("F", 0xB7A2, 0xB8C0),
    ("G", 0xB8C1, 0xB9FD), ("H", 0xB9FE, 0xBBF6), ("J", 0xBBF7, 0xBFA5),
    ("K", 0xBFA6, 0xC0AB), ("L", 0xC0AC, 0xC2E7), ("M", 0xC2E8, 0xC4C2),
    ("N", 0xC4C3, 0xC5B5), ("O", 0xC5B6, 0xC5BD), ("P", 0xC5BE, 0xC6D9),
    ("Q", 0xC6DA, 0xC8BA), ("R", 0xC8BB, 0xC8F5), ("S", 0xC8F6, 0xCBF9),
    ("T", 0xCBFA, 0xCDD9), ("W", 0xCDDA, 0xCEF3), ("X", 0xCEF4, 0xD1B8),
    ("Y", 0xD1B9, 0xD4D0), ("Z", 0xD4D1, 0xD7F9),
]


def _abbr_gb(name):
    """兜底：GB2312 首字节区间近似表（pypinyin 不可用时使用）"""
    out = []
    for ch in str(name):
        if ch.isascii():
            out.append(ch.upper())
            continue
        try:
            b = ch.encode("gb2312")
        except Exception:
            continue
        if len(b) != 2:
            continue
        code = b[0] * 256 + b[1]
        for letter, lo, hi in PY_RANGES:
            if lo <= code <= hi:
                out.append(letter)
                break
    return "".join(out)


def pinyin_keys(name):
    """返回 (拼音首字母, 全拼)。用 pypinyin 词组模式识别多音字：
    银行→YH（不是 YX）、重庆→CQ、长江→CJ、长安→CA，老版按 GB 区间逐字取，银行全被取成 X。"""
    n = str(name or "")
    ascii_part = "".join(ch.upper() for ch in n if ch.isascii())
    han_part = "".join(ch for ch in n if "\u4e00" <= ch <= "\u9fff")
    try:
        from pypinyin import lazy_pinyin, Style
        ini = "".join(t.upper() for t in lazy_pinyin(han_part, style=Style.FIRST_LETTER, errors="ignore"))
        full = "".join(lazy_pinyin(han_part, errors="ignore")).lower()
    except Exception:
        ini, full = _abbr_gb(han_part), ""
    if ascii_part:                      # ST、TCL 这类字母放在最前
        ini = ascii_part + ini
        full = ascii_part.lower() + full
    return ini, full


def abbr(name):
    """中文名转拼音首字母，兼容旧接口"""
    return pinyin_keys(name)[0]



def intraday_bar(sym, today):
    """盘中：用5分钟K拼出当日未完成bar（同源数据，量纲与日K一致）"""
    url = ("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
           f"CN_MarketData.getKLineData?symbol={sym}&scale=5&ma=no&datalen=60")
    txt = S._get(url)
    if not txt:
        return None
    try:
        arr = json.loads(txt)
    except Exception:
        return None
    bars = [b for b in arr if str(b.get("day", ""))[:10] == today]
    if not bars:
        return None
    return {"day": today,
            "open": float(bars[0]["open"]),
            "high": max(float(b["high"]) for b in bars),
            "low": min(float(b["low"]) for b in bars),
            "close": float(bars[-1]["close"]),
            "volume": sum(float(b["volume"]) for b in bars)}


def patch_today(df, sym, today):
    """把当日盘中数据补进日K最后一根；日K已含当天则原样返回"""
    if df is None or df.empty:
        return df
    if str(df["day"].iloc[-1])[:10] == today:
        return df
    bar = intraday_bar(sym, today)
    if not bar:
        return df
    import pandas as _pd
    return _pd.concat([df, _pd.DataFrame([bar])], ignore_index=True)


def gh_pages_base():
    """从 Actions 环境推出 Pages 根地址；本地跑则返回空"""
    owner = (os.environ.get("GITHUB_REPOSITORY_OWNER") or "").lower()
    repo = (os.environ.get("GITHUB_REPOSITORY") or "").split("/")[-1]
    if not owner or not repo:
        return ""
    if repo.lower() == f"{owner}.github.io":
        return f"https://{owner}.github.io"
    return f"https://{owner}.github.io/{repo}"


def load_prev_index():
    """盘中：读上一版全市场结果，作为自选股搜索的兜底索引"""
    p = os.environ.get("PREV_INDEX", "")
    if p and Path(p).exists():
        try:
            return json.loads(Path(p).read_text(encoding="utf-8"))
        except Exception:
            return []
    base = gh_pages_base()
    if not base:
        return []
    for name in ("search_latest.json", "all_latest.json"):
        txt = S._get(base + "/data/" + name, retry=2)
        if not txt:
            continue
        try:
            data = json.loads(txt)
        except Exception:
            continue
        if isinstance(data, list) and data:
            print(f"  自选股索引：沿用上一版 {len(data)} 只", flush=True)
            return data
    return []

def pack(bars):
    return [[int(rec["day"].replace("-", "")),
             round(float(rec["open"]), 2), round(float(rec["high"]), 2),
             round(float(rec["low"]), 2), round(float(rec["close"]), 2),
             round(float(rec["volume"]) / 1e4, 1)] for rec in bars]


def score_row(sym, meta, df, fina):
    r = S.analyse(df)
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
    row["扣非同比"] = fina.get("扣非同比")
    # 财务接口没取到：分项里仍是兜底 8 分，但页面要标出来，别让读者当成真实财务评分
    row["基本面缺失"] = not bool(fina.get("报告期"))
    row["财务数据日"] = fina.get("数据日期") or None
    return row


def fina_at(periods, code, asof_day):
    cut = (datetime.strptime(str(asof_day), "%Y%m%d") - timedelta(days=DISC_LAG)).strftime("%Y%m%d")
    for p in periods.get(code, []):
        if p.get("_rd", "") <= cut:
            return {k: v for k, v in p.items() if not k.startswith("_")}
    return {}


def market_state():
    """上证指数年线状态 → 市场结构 + 建议仓位"""
    try:
        df = S.get_kline("sh000001", n=500)
        if df is None or len(df) < 260:
            return {}
        close = float(df["close"].iloc[-1])
        ma60 = float(df["close"].rolling(60).mean().iloc[-1])
        ma250 = float(df["close"].rolling(250).mean().iloc[-1])
        prev250 = float(df["close"].rolling(250).mean().iloc[-21])
        slope_up = ma250 > prev250
        pct = round((close / float(df["close"].iloc[-2]) - 1) * 100, 2)
        if close > ma250 and slope_up:
            struc, pos, hint = "牛市结构", "可满仓", "年线之上且年线上行，持股为主"
        elif close < ma250 and not slope_up:
            struc, pos, hint = "熊市结构", "半仓以下", "年线之下且年线下行，只做反弹，不重仓"
        elif close > ma250:
            struc, pos, hint = "震荡偏强", "六成仓", "站上年线但年线未上行，控制回撤"
        else:
            struc, pos, hint = "震荡偏弱", "三成仓", "年线下方整理，站回年线再加仓"
        return {"close": round(close, 2), "pct": pct, "ma60": round(ma60, 2),
                "ma250": round(ma250, 2), "slope_up": bool(slope_up),
                "structure": struc, "position": pos, "hint": hint}
    except Exception:
        return {}


def main():
    t_start = time.time()
    bj = bj_now()
    print(f"[build] {VERSION} REALTIME={int(REALTIME)} POOL={POOL_DEFAULT} HIST_DAYS={HIST_DAYS} "
          f"北京时间 {bj:%Y-%m-%d %H:%M}", flush=True)
    mins = bj.hour * 60 + bj.minute
    # 盘中口径的有效窗口是 09:30—15:40：
    #  - 09:30 之前（cron 跑早/被误触发）当日还没有成交，跳过早盘前就不会把上一交易日的K线当成“今日盘中”
    #  - 15:40 之后（收盘任务已启动）跳过，避免覆盖收盘结果
    if REALTIME and mins < 9 * 60 + 30:
        print(f"::notice::[{VERSION}] 现在北京时间 {bj:%H:%M}，还没开盘，盘中构建按规则跳过（页面保持上一版）", flush=True)
        return 0
    if REALTIME and mins >= 15 * 60 + 40:
        # 这是“按规则跳过”，不是出错：退出码给 0，Actions 里显示绿勾 + notice，
        # 免得每天下午手点一次盘中任务都变红叉
        print(f"::notice::[{VERSION}] 现在北京时间 {bj:%H:%M}，已过 15:40，盘中构建按规则跳过，不发布、不覆盖收盘结果", flush=True)
        return 0
    # 收盘口径只认收盘后的完整日K：09:30—15:40 之间启动（多为 cron 跑偏或手点）直接跳过，
    # 否则会把“昨天收盘 + 今天未完成”的数据当成今天发布，页面日期和分数都会错
    if (not REALTIME) and 9 * 60 + 30 <= mins < 15 * 60 + 40:
        print(f"::notice::[{VERSION}] 现在北京时间 {bj:%H:%M}，还没收盘，收盘构建按规则跳过（等 15:40 后再跑）", flush=True)
        return 0
    # 盘中只取默认池（快），收盘版扫全市场
    tg = SV.get_targets(POOL_DEFAULT if REALTIME else 10000)
    if LIMIT:
        tg = tg[:LIMIT]
    print(f"全市场目标 {len(tg)} 只", flush=True)
    # 目标池残缺（接口限流只回了十几只）时先重取一次，还不行就整单跳过，绝不发布残缺榜单
    min_need = min(MIN_ROWS, LIMIT or POOL_DEFAULT)   # 本地 TEST_LIMIT 小样本时不误判
    if REALTIME and len(tg) < min_need:
        print(f"::warning::[{VERSION}] 目标池只有 {len(tg)} 只（应约 {POOL_DEFAULT}），重取一次", flush=True)
        time.sleep(2)
        tg = SV.get_targets(POOL_DEFAULT)
        if LIMIT:
            tg = tg[:LIMIT]
        print(f"重取后目标 {len(tg)} 只", flush=True)
        if len(tg) < min_need:
            print(f"::notice::[{VERSION}] 目标池仍只有 {len(tg)} 只，接口异常，本次跳过发布（页面保持上一版）", flush=True)
            return 0
    pool_syms = {t["symbol"] for t in tg[:POOL_DEFAULT]}
    codes = [t["symbol"][2:] for t in tg]
    # 成交额（亿元）与流动性排名，便于页面解释"为什么没进池"
    amt = {t.get("code"): t.get("amount") for t in tg}
    rank = {t.get("code"): i + 1 for i, t in enumerate(tg)}

    fstats = {}
    fmap = F.fetch_many(codes, chunk=20, workers=2, stats=fstats)
    pstats = {}
    periods = F.fetch_periods([t["symbol"][2:] for t in tg[:POOL_DEFAULT]],
                              chunk=10, workers=2, stats=pstats)
    cov = fstats.get("pct", 0)
    print(f"财务就绪 {round(time.time() - t_start)}s：命中 {fstats.get('ok', 0)}/{len(codes)}"
          f"（{cov}%），跨日兜底 {fstats.get('filled', 0)} 只，域名 {fstats.get('host') or '—'}"
          f"；财报期覆盖 {pstats.get('pct', 0)}%，开始取日K…", flush=True)
    if cov < 90:
        print(f"::warning::基本面只命中 {cov}%，其余按兜底 8 分计，当日分数整体偏低，排名仅供参考", flush=True)

    dfpool, all_rows = {}, []
    patch_set = set()       # 盘中成功补上“当日未完成K线”的票

    def work(t):
        sym = t["symbol"]
        try:
            df = S.get_kline(sym, n=500)
            if df is None or df.empty:
                return None
            ok = True
            if REALTIME:
                df2 = patch_today(df, sym, TODAY)
                ok = df2 is not None and str(df2["day"].iloc[-1])[:10] == TODAY
                df = df2
            if df is None or len(df) < 300:
                return None
            row = score_row(sym, t, df, fmap.get(sym[2:], {}))
            if not row:
                return None
            row["abbr"], row["py"] = pinyin_keys(row.get("name") or "")
            a = amt.get(row["code"])
            row["成交额"] = round(float(a) / 1e8, 2) if a not in (None, "") else None
            row["成交额排名"] = rank.get(row["code"])
            return row, (df if sym in pool_syms else None), ok
        except Exception:
            return None

    done = 0
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        for item in ex.map(work, tg):
            done += 1
            if item:
                row, df, ok = item
                all_rows.append(row)
                if df is not None:
                    dfpool[row["symbol"]] = df
                if ok:
                    patch_set.add(row["symbol"])
            if done % 500 == 0:
                print(f"  已处理 {done}/{len(tg)}，成功 {len(all_rows)}，{round(time.time() - t_start)}s",
                      flush=True)

    failed_n = len(tg) - len(all_rows)
    print(f"行情完成 {len(all_rows)} 只（失败 {failed_n}），{round(time.time() - t_start)}s", flush=True)

    # 少量失败（接口限流常有）补抓一次，用低并发 + 轻微错峰，避免越抓越被限
    got = {r["symbol"] for r in all_rows}
    miss = [t for t in tg if t["symbol"] not in got]
    if miss and len(miss) <= len(tg) * 0.2:
        print(f"  补抓 {len(miss)} 只…", flush=True)
        with ThreadPoolExecutor(max_workers=min(6, WORKERS)) as ex:
            for i, item in enumerate(ex.map(work, miss)):
                if item:
                    row, df, ok = item
                    all_rows.append(row)
                    if df is not None:
                        dfpool[row["symbol"]] = df
                    if ok:
                        patch_set.add(row["symbol"])
                if i % 100 == 0:
                    time.sleep(0.2)
        print(f"  补抓后 {len(all_rows)} 只，{round(time.time() - t_start)}s", flush=True)

    if REALTIME:
        need = max(1, len(all_rows))
        n_ok = len(patch_set)
        pct = n_ok / need * 100
        print(f"  盘中补当日K线 {n_ok}/{need}（{pct:.0f}%）", flush=True)
        if pct < 60:
            print(f"::warning::[{VERSION}] 只有 {pct:.0f}% 的票补到当日未完成K线，其余按上一交易日收盘算，"
                  f"当日涨跌/量能信号会偏弱", flush=True)

    if len(all_rows) < min(min_need, int(len(tg) * 0.6)):
        print(f"::notice::[{VERSION}] 成功只数 {len(all_rows)}/{len(tg)} 过少，本次跳过发布（页面保持上一版）", flush=True)
        return 0

    all_rows.sort(key=lambda r: -r["总分"])
    # 当日日期按全池最新交易日取，避免榜首停牌/数据滞后时把整页日期标错
    today_str = max(str(r["date"]) for r in all_rows).replace("-", "")
    today = int(today_str)

    pool_rows = [r for r in all_rows if r["symbol"] in pool_syms]
    bars = {r["symbol"]: pack(dfpool[r["symbol"]].tail(BARS_EMBED).to_dict("records"))
            for r in pool_rows[:EMBED_ROWS] if r["symbol"] in dfpool}

    try:
        ref = S.get_kline("sh000001", n=500)
        dates = ref["day"].tolist()[-HIST_DAYS:] if ref is not None and not ref.empty else []
    except Exception:
        dates = []
    if not dates:
        dates = sorted({d for df in dfpool.values() for d in df["day"].tolist()})[-HIST_DAYS:]
    dates = [d for d in dates if d.replace("-", "") != today_str]

    def one_day(d):
        ymd = d.replace("-", "")
        rows_d = []
        for t in tg:
            sym = t["symbol"]
            if sym not in pool_syms or sym not in dfpool:
                continue
            try:
                row = score_row(sym, t, dfpool[sym][dfpool[sym]["day"] <= d],
                                fina_at(periods, sym[2:], ymd))
                if row:
                    rows_d.append(row)
            except Exception:
                continue
        rows_d.sort(key=lambda r: -r["总分"])
        return ymd, rows_d

    hist_dates, hist_rows = [], {}
    keep = min(50, max(3, len(pool_rows) // 20))   # 小池/小样本时不要把历史全丢掉，否则下拉只剩一天
    if dates:
        with ThreadPoolExecutor(max_workers=6) as ex:
            for ymd, rd in ex.map(one_day, dates):
                if len(rd) >= keep:
                    hist_dates.append(ymd)
                    hist_rows[ymd] = rd
    hist_rows[today_str] = pool_rows
    if today_str not in hist_dates:
        hist_dates.append(today_str)
    print(f"历史 {len(hist_dates)} 天完成，{round(time.time() - t_start)}s", flush=True)

    # ---------------- 输出 ----------------
    (DIST / "data" / "hist").mkdir(parents=True, exist_ok=True)

    (DIST / "data" / "bars.json").write_text(json.dumps(
        {r["symbol"]: pack(dfpool[r["symbol"]].tail(BARS_HIST).to_dict("records"))
         for r in pool_rows if r["symbol"] in dfpool},
        ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    for ymd in hist_dates:
        (DIST / "data" / "hist" / f"{ymd}.json").write_text(
            json.dumps(hist_rows[ymd], ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    # 全市场结果只有收盘版才写：盘中只扫了前1000，写出来会被页面当成“全A股”
    if not REALTIME:
        (DIST / "data" / f"all_{today_str}.json").write_text(
            json.dumps(all_rows, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    # 自选股搜索索引：当日全市场（盘中则池内 + 上一版收盘全市场兜底）
    prev_ok = True
    if REALTIME:
        search_rows = [dict(r) for r in pool_rows]
        seen = {r["code"] for r in pool_rows}
        prev = load_prev_index()
        prev_ok = bool(prev)
        for r in prev:
            if r.get("code") and r["code"] not in seen:
                r2 = dict(r)
                r2["stale"] = True
                if not r2.get("abbr") or not r2.get("py"):
                    a2, p2 = pinyin_keys(r2.get("name") or "")
                    r2.setdefault("abbr", a2); r2.setdefault("py", p2)
                search_rows.append(r2)
                seen.add(r2["code"])
        search_rows.sort(key=lambda r: -r["总分"])
    else:
        # 收盘版扫的是全市场，索引直接给全市场，自选股不受 1000 池限制
        search_rows = [dict(r) for r in all_rows]
    (DIST / "data" / f"search_{today_str}.json").write_text(
        json.dumps(search_rows, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    index_scope = "market" if not REALTIME else ("market" if prev_ok else "pool")
    (DIST / "data" / "search_latest.json").write_text(
        json.dumps(search_rows, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    if REALTIME and not prev_ok:
        print("  上一版全市场索引没取到：本次索引只含池内 " + str(len(pool_rows)) +
              " 只，收盘构建后自动恢复全市场", flush=True)
    if not REALTIME:
        (DIST / "data" / "all_latest.json").write_text(
            json.dumps(all_rows, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    payload = {"date": today, "rows": pool_rows, "bars": bars,
               "history": sorted(hist_dates, reverse=True),
               "pool_default": POOL_DEFAULT, "market": market_state(),
               "realtime": REALTIME, "rt_time": bj_now().strftime("%H:%M"),
               "built": bj_now().strftime("%Y-%m-%d %H:%M"),
               "fina": {"ok": fstats.get("ok", 0), "total": len(codes), "pct": cov,
                        "filled": fstats.get("filled", 0), "host": fstats.get("host") or ""},
               "index_scope": index_scope, "index_n": len(search_rows),
               "patched": len(patch_set) if REALTIME else None}
    js = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    tpl = (ROOT / "report_template.html").read_text(encoding="utf-8")
    (DIST / "index.html").write_text(tpl.replace("/*__PAYLOAD__*/ null", js), encoding="utf-8")

    print(f"{'盘中' if REALTIME else '收盘'}全市场 {len(all_rows)} 只，默认池 {len(pool_rows)} 只，"
          f"通过 {sum(1 for r in pool_rows if not r['否决'])} 只，总耗时 {round(time.time() - t_start)}s",
          flush=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(1)
