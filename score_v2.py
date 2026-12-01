# -*- coding: utf-8 -*-
"""v2 打分卡：趋势20 / 均线结构18 / 买点形态22 / 量价12 / 基本面28 = 100，另加一票否决。

口径补记（与《稳健波段选股体系说明》一致）：
- 量价 12 = 量比合适 5 + 非天量 3 + 形态放量 4；无形态时把 4 换成基础分 2。
- 年线下行反压只在 250 日线斜率小于 0 时否决，走平不否决也不加分。
- 量比缺失时不判缩量、不判天量，量比相关分与非天量分都不给。
"""
import math

from fundamentals import fina_score


def _has(v):
    return v is not None and not (isinstance(v, float) and math.isnan(v))


def score_v2(r, f=None):
    """r: scanner.analyse() 的结果；f: 财务指标 dict。返回 dict"""
    sub = {}
    why, veto = [], []

    # ---- 趋势 20：年线定生死
    t = 0
    if r["年线托底"]:
        t += 12; why.append("年线托底")
    elif r["年线上行"]:
        t += 7; why.append("年线上行")
    # 只有年线斜率小于 0 才算“下行反压”；走平（斜率 = 0）不否决、也不给这档分
    if r["ma250_slope"] < 0:
        veto.append("年线下行反压")
    if r["ma120_slope"] > 0:
        t += 4
    if r["close"] > r["ma250"]:
        t += 4
    else:
        veto.append("股价在年线下方")
    sub["趋势"] = min(20, t)

    # ---- 均线结构 18
    m = 0
    if r["多头排列"]:
        m += 11; why.append("多头排列")
    else:
        veto.append("均线未多头排列")
    if r["均线向上"]:
        m += 4
    if r["缠绕"]:
        veto.append("均线缠绕")
    else:
        m += 3
    sub["均线"] = min(18, m)

    # ---- 买点形态 22
    b = 0
    if r["15日节点"]:
        b += 9; why.append("15日节点")
    if r["30日节点"]:
        b += 10; why.append("30日节点")
    if r["小三角"]:
        b += 9; why.append("小三角")
    if r["麻花结"]:
        b += 12; why.append("麻花结")
    if r["双响炮"]:
        b += 10; why.append(f"双响炮({r['双响炮炮型']})")
    if r["W突破"]:
        b += 13; why.append("W突破")
    if (r["15日节点"] or r["30日节点"]) and r["小三角"]:
        b += 3; why.append("经典组合")
    sub["买点"] = min(22, b)

    # ---- 量价 12：量比合适 5 / 缩量 2 + 非天量 3 + 形态放量 4；无形态改给基础分 2
    v = 0
    vr = r["vr"]
    has_vr = _has(vr)
    if has_vr:
        if 1.2 <= vr <= 3:
            v += 5
        elif vr < 1.2:
            v += 2
        if r["天量"]:
            veto.append("天量滞涨")
        else:
            v += 3
    elif r["天量"]:
        veto.append("天量滞涨")
    if r["W突破"] or r["麻花结"]:
        if has_vr and vr >= 1.5:
            v += 4
    else:
        v += 2
    sub["量价"] = min(12, v)

    # ---- 基本面 28
    fs, fwhy, fveto = fina_score(f)
    sub["基本面"] = fs
    why.extend(fwhy[:2])
    veto.extend(fveto)

    # ---- 额外否决
    if r["90日涨幅"] and r["90日涨幅"] > 150:
        veto.append("平台前端涨幅过大")
    if r["多头排列"] and r["close"] > r["ma15"] * 1.08:
        veto.append("偏离15日线过远(追高)")

    total = sum(sub.values())
    return {"总分": max(0, min(100, total)), "分项": sub,
            "信号": why, "否决": sorted(set(veto))}
