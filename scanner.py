# -*- coding: utf-8 -*-
"""
A股均线选股系统 v1
规则来源：《均线理论》四节讲义（均线排列/节点/特殊形态/W形态）＋ 主线逻辑（10倍股、固态电池、战争逻辑、宏观传导）
数据来源：新浪财经公开行情接口（日K，前复权）

用法：
  python3 scanner.py --universe top300 --out 候选_YYYYMMDD.csv
  python3 scanner.py --stocks 300073,601600,000807 --out 指定.csv
"""
import argparse, json, math, sys, time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
import pandas as pd
import numpy as np

UA = {"User-Agent": "Mozilla/5.0"}


def _get(url, retry=3):
    for i in range(retry):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.read().decode("utf-8", "ignore")
        except Exception:
            time.sleep(0.5 * (i + 1))
    return ""


def get_universe():
    """全A列表，按成交额降序"""
    rows = []
    for page in range(1, 70):
        txt = _get(f"https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                   f"Market_Center.getHQNodeData?page={page}&num=100&sort=symbol&asc=1&node=hs_a")
        if not txt or txt.strip() == "null":
            break
        try:
            data = json.loads(txt)
        except Exception:
            break
        if not data:
            break
        rows.extend(data)
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    for c in ["trade", "amount", "mktcap", "nmc", "per", "pb", "turnoverratio", "changepercent"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df[df["trade"] > 0]
    df = df.sort_values("amount", ascending=False).reset_index(drop=True)
    return df


def get_kline(symbol, n=900):
    txt = _get("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
               f"CN_MarketData.getKLineData?symbol={symbol}&scale=240&ma=no&datalen={n}")
    if not txt:
        return None
    try:
        d = json.loads(txt)
    except Exception:
        return None
    if not d:
        return None
    df = pd.DataFrame(d)
    for c in ["open", "high", "low", "close", "volume"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def ma(s, n):
    return s.rolling(n).mean()


def slope(s, n=20):
    if len(s) < n + 1:
        return np.nan
    a, b = s.iloc[-n - 1], s.iloc[-1]
    return (b - a) / a if a else np.nan


def analyse(df):
    """返回当期指标与信号"""
    if df is None or len(df) < 300:
        return None
    df = df.copy().reset_index(drop=True)
    for n in (5, 15, 30, 60, 120, 250):
        df[f"ma{n}"] = ma(df["close"], n)
    df["vol5"] = ma(df["volume"], 5)
    df["pct"] = df["close"].pct_change() * 100
    df["amp"] = (df["high"] - df["low"]) / df["close"] * 100
    df["body"] = (df["close"] - df["open"]) / df["close"] * 100
    last = df.iloc[-1]

    r = {"date": str(last["day"]), "close": round(last["close"], 2), "pct": round(last["pct"], 2)}
    for k in ("ma5", "ma15", "ma30", "ma60", "ma120", "ma250"):
        r[k] = round(float(last[k]), 3)
    r["vr"] = round(float(last["volume"] / last["vol5"]), 2) if last["vol5"] else np.nan

    # 年线状态
    r["ma250_slope"] = round(float(slope(df["ma250"], 20)), 4)
    r["ma120_slope"] = round(float(slope(df["ma120"], 10)), 4)
    above = last["close"] > last["ma250"]
    r["年线上行"] = bool(r["ma250_slope"] > 0)
    r["年线托底"] = bool(above and r["ma250_slope"] > 0 and last["ma250"] <= min(last["ma5"], last["ma15"], last["ma30"]))
    r["年线反压"] = bool(r["ma250_slope"] < 0)

    order = [last["ma5"], last["ma15"], last["ma30"], last["ma60"], last["ma120"], last["ma250"]]
    r["多头排列"] = bool(all(pd.notna(x) for x in order) and order == sorted(order, reverse=True))
    r["完全多头"] = bool(r["多头排列"] and all(x > 0 for x in [r["ma5_slope"] if "ma5_slope" in r else 1])) if False else r["多头排列"]
    r["均线向上"] = bool(all(
        df[f"ma{n}"].iloc[-1] > df[f"ma{n}"].iloc[-6]
        for n in (5, 15, 30, 60, 120) if pd.notna(df[f"ma{n}"].iloc[-1])
    ))
    spread = (max(order) - min(order)) / min(order) * 100
    r["均线离散度"] = round(float(spread), 2)
    r["缠绕"] = bool(spread < 3.0)

    # ---- 15日节点：5日线下穿后回勾，K线贴近15日线，缩量窄幅
    node15 = False
    for i in range(len(df) - 4, len(df)):
        if df["ma5"].iloc[i - 1] < df["ma15"].iloc[i - 1] and df["ma5"].iloc[i] > df["ma15"].iloc[i]:
            if abs(last["close"] / last["ma15"] - 1) <= 0.02 and r["vr"] <= 0.9 and abs(last["pct"]) <= 3 and last["amp"] < df["amp"].iloc[-20:-1].mean():
                node15 = True
    r["15日节点"] = node15

    # ---- 30日节点：K线触30日线获支撑，缩量
    node30 = bool(
        last["ma30"] > df["ma30"].iloc[-6]
        and abs(last["low"] / last["ma30"] - 1) <= 0.02
        and r["vr"] <= 0.9
        and df["ma5"].iloc[-3] < df["ma15"].iloc[-3]
    )
    r["30日节点"] = node30

    # ---- 小三角：5-15死叉后在30日线获支撑，再金叉
    xiao = False
    if last["ma30"] > df["ma30"].iloc[-8]:
        for i in range(len(df) - 15, len(df) - 1):
            if df["ma5"].iloc[i] < df["ma15"].iloc[i] and df["ma5"].iloc[i - 1] >= df["ma15"].iloc[i - 1]:
                seg = df.iloc[i:len(df)]
                if seg["low"].min() <= seg["ma30"].max() * 1.02 and last["ma5"] > last["ma15"]:
                    if seg["volume"].mean() < df["vol5"].iloc[i] * 0.95:
                        xiao = True
    r["小三角"] = xiao

    # ---- 麻花结：5上穿15、15在中间、30下行、放量大阳
    mahua = bool(
        last["ma5"] > last["ma15"] > last["ma30"]
        and df["ma30"].iloc[-1] < df["ma30"].iloc[-6]
        and last["pct"] >= 5
        and r["vr"] >= 3
        and df["ma5"].iloc[-3] <= df["ma15"].iloc[-3]
    )
    r["麻花结"] = mahua

    # ---- 双响炮
    twin = False
    for k in range(4, 11):
        if len(df) < k + 2:
            continue
        i1, i2 = len(df) - 1 - k, len(df) - 1
        if df["pct"].iloc[i1] >= 5 and df["pct"].iloc[i2] >= 5:
            mid = df.iloc[i1 + 1:i2]
            body1 = abs(df["body"].iloc[i1])
            if mid["amp"].max() <= max(body1 * 0.5, 3.0) and mid["volume"].mean() <= df["volume"].iloc[i1] * 0.75:
                twin = True
                break
    r["双响炮"] = twin
    r["双响炮炮型"] = ("大炮" if twin and df["pct"].iloc[-1] >= 9.5 and df["pct"].iloc[-1 - k] >= 9.5 else "小炮") if twin else ""

    # ---- W形态（简化：两底一颈线，突破颈线）
    w = False
    w_info = ""
    if len(df) >= 90:
        seg = df.iloc[-90:].reset_index(drop=True)
        lows = []
        for i in range(5, len(seg) - 5):
            if seg["low"].iloc[i] == seg["low"].iloc[i - 5:i + 6].min():
                if not lows or i - lows[-1] > 8:
                    lows.append(i)
        if len(lows) >= 2:
            l1, l2 = lows[-2], lows[-1]
            h = seg["high"].iloc[l1:l2].max()
            neck_idx = seg["high"].iloc[l1:l2].idxmax()
            if seg["low"].iloc[l2] >= seg["low"].iloc[l1] * 0.95 and seg["high"].iloc[l1:neck_idx].max() >= h * 0.98:
                if seg["close"].iloc[-1] > h and seg["close"].iloc[-6:-1].max() <= h * 1.0 and seg["volume"].iloc[-3:].mean() > seg["volume"].iloc[l2:l2 + 3].mean() * 1.3:
                    if len(seg) - 1 - l2 <= 25:
                        w = True
                        w_info = f"后底距今{len(seg)-1-l2}天"
    r["W突破"] = w
    r["W备注"] = w_info

    # ---- 平台前端涨幅（W/双响炮适用：近90日区间涨幅）
    r["90日涨幅"] = round(float((last["close"] / df["close"].iloc[-90] - 1) * 100), 1) if len(df) >= 90 else np.nan

    # ---- 天量滞涨
    r["天量"] = bool(r["vr"] > 3 and last["pct"] < 2)
    # ---- 缺口：近5日跳空
    r["近5日跳空"] = bool((df["open"].iloc[-5:].values > df["high"].iloc[-6:-1].values).any())

    return r


def score(r):
    """100分制 + 否决"""
    s, reasons, veto = 0, [], []

    # 1 趋势 25
    if r["年线托底"]:
        s += 15; reasons.append("年线托底")
    elif r["年线上行"]:
        s += 8; reasons.append("年线上行")
    else:
        veto.append("年线下行反压")
    if r["ma120_slope"] > 0:
        s += 5
    if r["close"] > r["ma250"]:
        s += 5
    else:
        veto.append("股价在年线下方")

    # 2 均线结构 20
    if r["多头排列"]:
        s += 12; reasons.append("多头排列")
    else:
        veto.append("均线未多头排列")
    if r["均线向上"]:
        s += 5
    if r["缠绕"]:
        veto.append("均线缠绕")
    else:
        s += 3

    # 3 买点形态 25
    if r["15日节点"]:
        s += 10; reasons.append("15日节点")
    if r["30日节点"]:
        s += 12; reasons.append("30日节点")
    if r["小三角"]:
        s += 10; reasons.append("小三角")
    if r["麻花结"]:
        s += 14; reasons.append("麻花结")
    if r["双响炮"]:
        s += 12; reasons.append(f"双响炮({r['双响炮炮型']})")
    if r["W突破"]:
        s += 15; reasons.append("W突破")
    if (r["15日节点"] or r["30日节点"]) and r["小三角"]:
        s += 4; reasons.append("经典组合")

    # 4 量价 15
    if r["vr"] and 1.2 <= r["vr"] <= 3:
        s += 6
    elif r["vr"] and r["vr"] < 1.2:
        s += 3
    if r["天量"]:
        veto.append("天量滞涨")
    else:
        s += 4
    if r["W突破"] or r["麻花结"]:
        if r["vr"] and r["vr"] >= 1.5:
            s += 5
    else:
        s += 2

    # 5 基本面代理 15（市值/估值/换手，来自行情列表）
    mktcap = r.get("mktcap", np.nan)
    if 50 <= (mktcap or 0) <= 5000:
        s += 6
    pe = r.get("pe", np.nan)
    if pd.notna(pe) and 0 < pe <= 60:
        s += 5
    elif pd.notna(pe) and pe > 60:
        s += 2
    if r.get("main_line"):
        s += 4; reasons.append("主线标签")

    # 额外否决
    if r["90日涨幅"] and r["90日涨幅"] > 150:
        veto.append("平台前端涨幅过大")
    if r["多头排列"] and r["close"] > r["ma15"] * 1.08:
        veto.append("偏离15日线过远(追高)")

    total = max(0, min(100, s))
    return total, reasons, veto


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--universe", default="top300")
    ap.add_argument("--stocks", default="")
    ap.add_argument("--out", default="候选.csv")
    ap.add_argument("--workers", type=int, default=6)
    a = ap.parse_args()

    if a.stocks:
        targets = [{"symbol": s.strip(), "name": "", "code": s.strip()[2:]} for s in a.stocks.split(",") if s.strip()]
    else:
        df = get_universe()
        n = int(a.universe.replace("top", "")) if a.universe.startswith("top") else 300
        df = df[~df["name"].astype(str).str.contains("ST")]
        targets = df.head(n).to_dict("records")

    def one(t):
        sym = t["symbol"]
        df = get_kline(sym)
        r = analyse(df)
        if not r:
            return None
        r["symbol"] = sym
        r["code"] = t.get("code") or sym[2:]
        r["name"] = t.get("name") or ""
        r["mktcap"] = t.get("mktcap", np.nan)
        r["pe"] = t.get("per", np.nan)
        r["pb"] = t.get("pb", np.nan)
        r["main_line"] = ""
        sc, rs, vt = score(r)
        r["总分"] = sc
        r["信号"] = "、".join(rs)
        r["否决"] = "、".join(sorted(set(vt)))
        return r

    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        res = [x for x in ex.map(one, targets) if x]

    out = pd.DataFrame(res)
    out = out.sort_values("总分", ascending=False)
    out.to_csv(a.out, index=False, encoding="utf-8-sig")
    print(f"扫描 {len(targets)} 只，有效 {len(out)} 只，输出 {a.out}")
    if len(out):
        print(out.head(15)[["code", "name", "close", "pct", "总分", "信号", "否决"]].to_string(index=False))


if __name__ == "__main__":
    main()
