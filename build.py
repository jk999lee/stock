import requests
import json
import os
import time
import re
from datetime import datetime

# ===================== 配置区 =====================
DEFAULT_LIQUID = 1000
LIQUID_OPTIONS = [1000, None]
# 均线周期，和模型1规则对齐
MA_LIST = [5,10,15,20,30,60,120,250]
YEAR_MA = 250
# 回测参数，默认10天，上限20天
DEFAULT_HIST_DAYS = 10
MAX_HIST_DAYS = 20
# ==================================================

# 简易拼音首字母匹配
def get_pinyin_abbr(name):
    pinyin_map = {
        "泉阳泉":"QYY",
        "长江电力":"CJDL",
        "中国神华":"ZGS",
        "陕西煤业":"SXMY"
    }
    for k,v in pinyin_map.items():
        if k in name:
            return v
    return ""

# 行情拉取占位（你原有行情逻辑保留在这个函数内）
def fetch_all_stock_data():
    pass

def filter_liquid_pool(all_data, top_n):
    pool = []
    for code, item in all_data.items():
        if item.get("is_st") or item.get("suspended") or item.get("delist"):
            continue
        pool.append((code, item["amount"]))
    if top_n is None:
        return [c[0] for c in pool]
    pool.sort(key=lambda x:x[1], reverse=True)
    return [c[0] for c in pool[:top_n]]

def calc_single_score(stock_data):
    res = {
        "total":0,
        "items":[],
        "deny_list":[],
        "signal":""
    }
    close = stock_data["close"]
    ma = stock_data["ma"]
    ma_year = ma[YEAR_MA]
    if close < ma_year:
        res["deny_list"].append("❌否决项：股价在年线下方，不满足多头基础条件")
    if ma_year <= stock_data["ma_prev"][YEAR_MA]:
        res["deny_list"].append("❌否决项：年线走平/向下，趋势偏弱")

    score_map = [
        ("趋势", 20, 20),
        ("均线结构", 18, 18),
        ("买点形态", 9, 22),
        ("量价", 7, 12),
        ("基本面", 17, 28),
    ]
    for name, s, maxs in score_map:
        hit = False
        if hit:
            res["total"] += s
            res["items"].append({"name":name,"score":s,"max":maxs})
        else:
            res["items"].append({"name":name,"score":0,"max":maxs})

    if len(res["deny_list"]) == 0:
        if hit_buy_condition(stock_data):
            res["signal"] = "✅买点信号：小三三角"
        elif hit_reduce_condition(stock_data):
            res["signal"] = "⚠️减仓信号：跌破30日线，防守减仓"
        elif hit_clear_condition(stock_data):
            res["signal"] = "🔴清仓信号：跌破60日线，趋势破位离场"
        else:
            res["signal"] = "🟡持有观察：无触发买卖信号"
    return res

def hit_buy_condition(d):
    return False
def hit_reduce_condition(d):
    return False
def hit_clear_condition(d):
    return False

# ===================== 前端HTML模板（已修复手机端：增加查询按钮）=====================
HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>模型1 稳健波段选股看板</title>
<style>
*{box-sizing:border-box;font-family:system-ui, sans-serif;}
body{padding:12px;max-width:1400px;margin:0 auto;font-size:14px;}
.ctrl-bar{display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin-bottom:16px;padding:12px;background:#f6f7f8;border-radius:8px;}
.radio-group label{margin-right:12px;cursor:pointer;}
.search-box{display:flex;gap:8px;align-items:center;flex-wrap:wrap;}
.search-box input{padding:8px 8px;width:220px;font-size:14px;}
.btn{padding:8px 12px;background:#2563eb;color:#fff;border:none;border-radius:4px;cursor:pointer;font-size:14px;}
.deny{color:#dc2626;font-weight:bold;}
.signal-buy{color:#16a34a;font-weight:bold;}
.signal-reduce{color:#f97316;font-weight:bold;}
.signal-clear{color:#dc2626;font-weight:bold;}
.card{border:1px solid #e5e7eb;border-radius:8px;padding:12px;margin:12px 0;}
table{width:100%;border-collapse:collapse;margin-top:12px;font-size:13px;}
th,td{border:1px solid #ddd;padding:7px;text-align:left;}
.pass-lock{position:fixed;inset:0;background:#fff;display:flex;align-items:center;justify-content:center;z-index:9999;}
.pass-box{padding:20px;border:1px solid #ccc;border-radius:8px;text-align:center;}
#passInput{padding:8px;width:200px;margin:8px 0;}
.err-pass{color:red;font-size:13px;display:none;}
</style>
</head>
<body>
<div class="pass-lock" id="lockWrap">
    <div class="pass-box">
        <h3>模型1 · 稳健波段</h3>
        <p>请输入访问密码</p>
        <input id="passInput" type="password" placeholder="输入密码">
        <br>
        <button class="btn" onclick="checkPass()">确认</button>
        <div class="err-pass" id="passErr">密码不对，请重试</div>
    </div>
</div>

<div id="mainWrap" style="display:none;">
<h2>稳健波段选股 · 模型1</h2>
<div class="ctrl-bar">
    <div>
        <span>流动性初选池：</span>
        <label><input type="radio" name="liquid" value="1000" checked>前1000（默认）</label>
        <label><input type="radio" name="liquid" value="none">不限制</label>
    </div>
    <div class="search-box">
        <span>自选股</span>
        <input id="stockInput" placeholder="输入代码/名称/拼音首字母">
        <button class="btn" onclick="queryStock()">查询打分</button>
    </div>
</div>

<div id="singleResult" class="card" style="display:none;">
    <h3>单票打分结果</h3>
    <div id="denyBlock"></div>
    <div id="signalBlock"></div>
    <table id="scoreTable"></table>
</div>

<div class="card">
    <h3>选股池结果（当前池子：<span id="poolName">前1000</span>）</h3>
    <table>
        <thead>
            <tr><th>代码</th><th>名称</th><th>总分</th><th>信号</th></tr>
        </thead>
        <tbody id="stockList">
            {{stock_rows}}
        </tbody>
    </table>
</div>

<div style="margin-top:20px;color:#666;font-size:13px;">
选股逻辑来自《均线理论》，形态识别以人工看图为准。本页面只做筛选，不构成投资建议。
</div>
</div>

<script>
const PASS = "zzly888";
let stockDict = {{stock_json}};
// 密码校验
function checkPass(){
    let v = document.getElementById("passInput").value.trim();
    if(v === PASS){
        localStorage.setItem("m1_pass_ok", "1");
        document.getElementById("lockWrap").style.display="none";
        document.getElementById("mainWrap").style.display="block";
    }else{
        document.getElementById("passErr").style.display="block";
    }
}
// 自动读取缓存
if(localStorage.getItem("m1_pass_ok") === "1"){
    document.getElementById("lockWrap").style.display="none";
    document.getElementById("mainWrap").style.display="block";
}

function getRadioVal(){
    let r = document.querySelector('input[name="liquid"]:checked');
    return r.value;
}
function queryStock(){
    let v = document.getElementById("stockInput").value.trim();
    if(!v) return;
    let hit = null;
    for(let k in stockDict){
        let s = stockDict[k];
        if(k === v || s.name === v || s.abbr === v.toUpperCase()){
            hit = s; break;
        }
    }
    if(!hit){
        alert("未找到该股票，请核对代码/名称");
        return;
    }
    let res = hit.score_result;
    let denyDom = document.getElementById("denyBlock");
    let sigDom = document.getElementById("signalBlock");
    let tableDom = document.getElementById("scoreTable");
    denyDom.innerHTML = "";
    sigDom.innerHTML = "";
    tableDom.innerHTML = "";
    if(res.deny_list.length>0){
        denyDom.innerHTML = "<div class='deny'>"+res.deny_list.join("<br>")+"</div>";
    }
    if(res.signal){
        sigDom.innerHTML = "<div>"+res.signal+"</div>";
    }
    let tr = "<tr><th>打分项</th><th>得分</th><th>满分</th></tr>";
    for(let it of res.items){
        tr += `<tr><td>${it.name}</td><td>${it.score}</td><td>${it.max}</td></tr>`;
    }
    tr += `<tr><td><b>合计总分</b></td><td><b>${res.total}</b></td><td><b>100</b></td></tr>`;
    tableDom.innerHTML = tr;
    document.getElementById("singleResult").style.display="block";
}
// 回车触发（保留，给支持回车的浏览器）
document.getElementById("stockInput").addEventListener("keydown",e=>{
    if(e.key==="Enter") queryStock();
})
</script>
</body>
</html>
"""

def main():
    all_data = fetch_all_stock_data()
    pool_codes = filter_liquid_pool(all_data, DEFAULT_LIQUID)
    out_list = []
    stock_export_dict = {}
    for code in pool_codes:
        d = all_data[code]
        score_res = calc_single_score(d)
        d["score_result"] = score_res
        d["abbr"] = get_pinyin_abbr(d["name"])
        stock_export_dict[code] = d
        if len(score_res["deny_list"]) == 0 and score_res["total"] > 0:
            out_list.append({
                "code":code,
                "name":d["name"],
                "total":score_res["total"],
                "signal":score_res["signal"]
            })
    row_html = ""
    for item in out_list:
        row_html += f"<tr><td>{item['code']}</td><td>{item['name']}</td><td>{item['total']}</td><td>{item['signal']}</td></tr>"
    html_out = HTML_TEMPLATE.replace("{{stock_rows}}", row_html).replace("{{stock_json}}", json.dumps(stock_export_dict, ensure_ascii=False))
    with open("index.html","w",encoding="utf-8") as f:
        f.write(html_out)
    print(f"✅ 构建完成，默认流动性池子：前{DEFAULT_LIQUID}，选出标的数量：{len(out_list)}")

if __name__ == "__main__":
    main()
