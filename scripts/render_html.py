#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""render_html.py · 将 QDII 净值跟踪结果渲染为自包含静态 HTML 页面

输入：
  --json      output/daily_report.json（最新结果）
  --history   output/predictions.jsonl（累积预测历史，含已回填的 actual）
  --out       生成的 HTML 路径（如 docs/index.html）
  --holdings-full  output/holdings_full.json（全部持仓档案，可选）

输出：自包含 index.html（内联 CSS + Chart.js CDN），可直接由 GitHub Pages 发布。
页面（2026-12-15 C 方向 v3 改版）：
  顶部标题（日期/持仓期次）→ 吸顶章节导航 →
  今晚净值预测 → 历史预测验证 → 美股含量 → 近30日涨跌幅 → 持仓质量 →
  持仓与调仓（疑似调仓 + 全部持仓档案合并：基金切换 + 内嵌折叠全持仓）→ 口径与方法论
⚠️ CI 用 Python 3.11：f-string 表达式内不要嵌套同类引号 / 反斜杠
⚠️ 渲染失败不得影响已落盘的报告：main 中只做读文件 + render，异常继续抛出以便 CI 发现
"""
import argparse, json, os, html
import datetime

CST = datetime.timezone(datetime.timedelta(hours=8))

def _load_fund_names():
    """基金名称：优先读 config/funds.json（与 run_daily 配置化一致），缺失回退内置"""
    DEFAULT = {"002891": "华夏移动互联", "008254": "华宝致远C", "014002": "浦银全球智能C",
               "015202": "汇添富全球移动C", "016702": "银华海外数字C", "018147": "建信新兴C",
               "021277": "广发全球精选C", "021842": "国富全球科技C", "022184": "富国全球互联网C",
               "080006": "长盛环球行业A", "024239": "华夏全球科技C", "017093": "景顺纳科C"}
    cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config", "funds.json")
    try:
        with open(cfg_path, encoding="utf-8") as f:
            cfg = json.load(f)
        items = cfg.get("funds") or []
        names = {str(x["code"]): str(x.get("name", "")) for x in items if x.get("code")}
        if names:
            return names
    except Exception:
        pass
    return DEFAULT

FUND_NAMES = _load_fund_names()

CSS = r"""
:root{
  --bg:#f5f6f8;--panel:#fff;--ink:#15181c;--sub:#5b6470;--muted:#8b94a0;
  --line:#e3e6ea;--line2:#eef0f3;--up:#c92a2a;--dn:#1e7a52;--acc:#2563eb;--warn:#b45309;
  --mono:ui-monospace,"SF Mono","Cascadia Mono",Consolas,monospace;
  --sans:"PingFang SC","Microsoft YaHei","Noto Sans SC",system-ui,sans-serif;
}
*{box-sizing:border-box;margin:0;padding:0}
html{scroll-behavior:smooth;-webkit-text-size-adjust:100%}
body{background:var(--bg);color:var(--ink);font-family:var(--sans);font-size:14px;line-height:1.55;-webkit-font-smoothing:antialiased}
a{color:inherit}
a,button{-webkit-tap-highlight-color:transparent}
.wrap{max-width:1280px;margin:0 auto;padding:22px 24px 56px}
.mono{font-family:var(--mono);font-size:12px;color:var(--sub)}
.num{text-align:right;font-family:var(--mono);font-variant-numeric:tabular-nums;white-space:nowrap;font-size:12.5px}
.up{color:var(--up)} .dn{color:var(--dn)} .ok{color:var(--dn);font-weight:650} .no{color:var(--up);font-weight:650}
.sub{font-size:12px;color:var(--sub)}
/* 顶部 + 导航 */
.top{display:flex;align-items:baseline;justify-content:space-between;gap:20px;padding-bottom:14px}
.top h1{font-size:20px;font-weight:750;letter-spacing:-.01em}
.top .r{display:flex;gap:20px;align-items:baseline;font-size:12px;color:var(--muted)}
.top .r b{font-family:var(--mono);color:var(--sub);font-weight:600;font-size:12.5px}
.tabs{position:sticky;top:0;z-index:20;display:flex;gap:24px;margin:0 -24px 4px;padding:10px 24px;
  background:rgba(245,246,248,.94);backdrop-filter:blur(8px);border-top:1px solid var(--line);border-bottom:1px solid var(--line);
  font-size:13px;overflow-x:auto}
.tabs a{color:var(--sub);text-decoration:none;white-space:nowrap;padding:1px 0;border-bottom:2px solid transparent}
.tabs a:hover{color:var(--ink)}
.tabs a.on{color:var(--ink);font-weight:650;border-bottom-color:var(--ink)}
.tscroll{overflow-x:auto;-webkit-overflow-scrolling:touch}
/* 板块标题 */
section{scroll-margin-top:54px}
.ph{display:flex;align-items:baseline;justify-content:space-between;gap:16px;flex-wrap:wrap;margin:24px 0 10px}
.ph h2{font-size:15px;font-weight:700;letter-spacing:-.005em}
.ph .meta{display:inline-flex;align-items:center;gap:10px;flex-wrap:wrap;font-size:12px;color:var(--sub)}
.ndx b{font-family:var(--mono);font-weight:650}
.dqbadge{font-size:12px;font-weight:600;color:var(--warn);background:#fff7ed;border:1px solid #fed7aa;padding:0 7px;border-radius:99px}
.lead{font-size:13px;color:#3a4557;margin:0 0 12px}
.lead b{font-weight:650}
.provb{border:1px solid #fcd9a8;background:#fffbeb;border-radius:8px;padding:10px 14px;font-size:13px;margin:10px 0 4px;color:#7c2d12}
.provb .provt{font-weight:700;color:#92400e}
/* 卡片 */
.grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px}
.fund{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:13px 15px 10px;display:flex;flex-direction:column}
.fund:hover{border-color:#cfd6de}
.fh{display:flex;justify-content:space-between;align-items:flex-start;gap:8px}
.fn{font-size:13.5px;font-weight:650}
.fc{font-family:var(--mono);font-size:12px;color:var(--muted);margin-left:4px}
.spk{display:block;flex:none}
.ftag{display:flex;gap:6px;align-items:center;margin-top:8px;min-height:19px;flex-wrap:wrap}
.pill,.st{font-size:12px;font-weight:600;padding:0 7px;border-radius:4px;line-height:1.65}
.st-done{background:#f0fdf4;color:#166534}
.flag{font-size:12px;color:var(--warn)}
.cnote{font-size:12px;color:var(--muted)}
.fp{font-size:30px;font-weight:800;letter-spacing:-.02em;font-variant-numeric:tabular-nums;line-height:1.2;margin-top:4px}
.fch{font-size:12px;color:var(--sub);margin-top:1px}
.fnv{display:flex;justify-content:space-between;gap:8px;font-size:12px;color:var(--sub);margin-top:9px;padding-top:8px;border-top:1px dashed var(--line)}
.fnv b{color:var(--ink);font-weight:650;font-variant-numeric:tabular-nums}
.fver{display:flex;justify-content:space-between;gap:8px;font-size:12.5px;margin-top:7px}
.fver b{font-variant-numeric:tabular-nums}
.fpur{display:flex;justify-content:space-between;align-items:baseline;font-size:12px;color:var(--sub);padding-top:8px;border-top:1px dashed var(--line);margin-top:8px}
.amt{font-size:13px;font-weight:700;color:var(--acc);font-variant-numeric:tabular-nums}
.amt.paused{color:var(--sub);text-decoration:line-through}
/* 面板 */
.panel{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:14px 18px 16px;margin-top:14px}
.panel .ph{margin:0 0 10px}
.panel .ph h2{font-size:14px}
/* 表格 */
table{border-collapse:collapse;width:100%}
th{color:var(--muted);font-weight:600;font-size:12px;text-align:left;padding:7px 8px;border-bottom:1px solid var(--line);white-space:nowrap}
td{padding:7px 8px;border-bottom:1px solid var(--line2);vertical-align:middle}
tr:hover td{background:#fafbfc}
th.num{text-align:right} th.c{text-align:center}
.c{text-align:center}
.fnm{font-weight:600}
/* 验证 */
.stats{display:grid;grid-template-columns:repeat(6,1fr);gap:10px;margin:4px 0 14px}
.sv{background:#f8f9fb;border:1px solid var(--line2);border-radius:6px;padding:9px 10px;text-align:center}
.sv .n{font-size:20px;font-weight:800;font-variant-numeric:tabular-nums;letter-spacing:-.01em;line-height:1.25;font-family:var(--mono)}
.sv .k{font-size:12px;color:var(--sub);line-height:1.4}
.vmore{margin-top:10px;text-align:center}
.vmore button{cursor:pointer;border:1px solid var(--line);background:#fff;color:var(--acc);border-radius:6px;padding:5px 18px;font-size:12.5px}
.vmore button:hover{background:#f5f8ff}
.vtab td.c{width:52px}
/* 图表 */
.chart{position:relative;height:310px}
.legend{display:flex;gap:16px;flex-wrap:wrap;font-size:12px;color:var(--sub);margin:0 0 8px}
.legend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:5px;vertical-align:-1px}
.legend .dot{border-radius:99px}
.note{font-size:12px;color:var(--sub);margin-top:8px;line-height:1.7}
.swipe-hint{display:none}
/* 质量表 */
.qn{font-weight:650}
.qc{font-family:var(--mono);font-size:12px;color:var(--muted)}
.qcov{font-size:12px;color:var(--sub);font-weight:400}
.qcov.covwarn{color:var(--warn)}
/* 持仓与调仓 */
.ftabs{display:flex;flex-wrap:wrap;gap:6px;margin:0 0 12px}
.ftab{cursor:pointer;border:1px solid var(--line);background:#fff;color:#3a4557;border-radius:6px;padding:4px 9px;font-size:12.5px;
  display:inline-flex;align-items:center;gap:5px;font-family:var(--sans)}
.ftab:hover{border-color:#c2ccd8}
.ftab em{font-style:normal;font-family:var(--mono);font-size:11.5px;color:var(--warn);font-weight:700}
.ftab.on{background:#1c232b;border-color:#1c232b;color:#fff}
.ftab.on em{color:#f6c177}
.fpane{display:none}
.fpane.on{display:block}
.pmeta{font-size:12.5px;color:var(--sub);margin:2px 0 8px}
.pmeta b{color:var(--ink);font-weight:650}
.warn-n{color:var(--warn)}
table.adj{table-layout:fixed;margin-bottom:10px}
table.adj th,table.adj td{padding:6px 8px;font-size:12.5px}
table.adj td.wname{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.fulldet{border-top:1px solid var(--line2);margin-top:2px}
.fulldet summary{cursor:pointer;padding:10px 2px;font-size:12.5px;color:#3a4557;list-style:none;display:flex;align-items:baseline;gap:8px;flex-wrap:wrap}
.fulldet summary::-webkit-details-marker{display:none}
.fulldet summary::before{content:"＋";color:var(--muted);font-size:12px;width:12px}
.fulldet[open] summary::before{content:"－"}
.fulldet summary b{font-weight:650;font-size:13px}
.fulldet summary:hover b{color:var(--acc)}
.hgrid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:0 24px;padding:4px 0 10px}
.hrow{display:grid;grid-template-columns:26px 92px minmax(0,1fr) 58px;gap:6px;align-items:baseline;
  padding:3px 0;border-bottom:1px solid #f2f4f7;font-size:12.5px}
.hrow.hh{color:var(--muted);font-size:12px;border-bottom:1px solid var(--line)}
.hrow .hn{font-family:var(--mono);font-size:11.5px;color:var(--muted)}
.hrow .hc{font-family:var(--mono);font-size:12px;color:#475569;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.hrow .hname{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
/* 口径与方法论 */
.cal{margin-top:26px;border-top:1px solid var(--line);padding-top:12px}
.cal summary{cursor:pointer;font-size:13px;color:var(--sub);list-style:none}
.cal summary::-webkit-details-marker{display:none}
.cal summary::before{content:"＋ ";color:var(--muted)}
.cal[open] summary::before{content:"－ "}
.cal .c{max-width:88ch;font-size:13px;color:var(--sub);line-height:1.85;margin-top:10px;text-align:left}
.cal .c p{margin:0 0 6px}
.cal .c b{color:#3a4557;font-weight:650}
footer{margin-top:22px;text-align:center;font-size:12px;color:var(--muted)}
@media(max-width:1000px){
  .grid{grid-template-columns:repeat(2,minmax(0,1fr))}
  .stats{grid-template-columns:repeat(3,1fr)}
  .hgrid{grid-template-columns:repeat(2,minmax(0,1fr))}
}
@media(max-width:640px){
  .wrap{padding:12px 12px calc(30px + env(safe-area-inset-bottom))}
  .top{flex-direction:column;align-items:flex-start;gap:3px;padding-bottom:10px}
  .top h1{font-size:18px}
  .top .r{gap:12px}
  .tabs{gap:10px;margin:0 -12px 2px;padding:8px 12px;font-size:12.5px;scrollbar-width:none}
  .tabs::-webkit-scrollbar{display:none}
  section{scroll-margin-top:46px}
  .ph{flex-direction:column;align-items:flex-start;gap:2px;margin:18px 0 8px}
  .ph h2{font-size:15px}
  .ph .meta{font-size:12px;line-height:1.75}
  .panel{margin-top:10px;padding:12px 12px 12px}
  .panel .ph{margin:0 0 8px}
  .lead{font-size:13px;margin-bottom:8px}
  .provb{font-size:12.5px;padding:8px 10px}
  /* 预测卡片：单列 + 左右分区（左名称/标签，右大数字） */
  .grid{grid-template-columns:minmax(0,1fr);gap:8px}
  .fund{display:grid;grid-template-columns:minmax(0,1fr) auto;column-gap:8px;padding:10px 12px 8px}
  .fh{grid-column:1;grid-row:1;align-items:center}
  .fh .spk{display:none}
  .ftag{grid-column:1;grid-row:2;margin-top:3px;gap:4px}
  .fp{grid-column:2;grid-row:1 / span 2;align-self:center;justify-self:end;margin:0;font-size:26px;text-align:right;white-space:nowrap}
  .fch{grid-column:1 / -1;margin-top:5px}
  .fnv{grid-column:1 / -1;gap:6px;margin-top:6px;padding-top:6px}
  .fver{grid-column:1 / -1;margin-top:5px;font-size:12px}
  .fpur{grid-column:1 / -1;margin-top:6px;padding-top:6px}
  /* 验证统计 */
  .stats{gap:6px;margin:2px 0 10px}
  .sv{padding:7px 4px;border-radius:5px}
  .sv .n{font-size:17px}
  .sv .k{font-size:11.5px}
  /* 表格横滑（只在表内滑，不撑宽页面） */
  .swipe-hint{display:block;text-align:right;font-size:12px;color:var(--muted);margin:0 0 4px}
  .tscroll{margin:0 -2px;padding-bottom:2px}
  .tvwrap table{min-width:520px}
  .tqwrap table{min-width:560px}
  .tawrap table{min-width:520px}
  th{padding:6px 6px}
  td{padding:6px 6px;font-size:12.5px}
  .tscroll td{white-space:nowrap}
  .vmore button{padding:7px 20px;font-size:13px}
  /* 图表 */
  .chart{height:280px}
  .legend{gap:6px 14px;font-size:12px}
  .note{font-size:12px}
  /* 持仓与调仓：基金切换条横滑 */
  .ftabs{flex-wrap:nowrap;overflow-x:auto;-webkit-overflow-scrolling:touch;margin:0 -12px 8px;padding:0 12px 2px;scrollbar-width:none;overscroll-behavior-x:contain}
  .ftabs::-webkit-scrollbar{display:none}
  .ftab{flex:0 0 auto;min-height:32px;padding:5px 10px;font-size:13px}
  .pmeta{font-size:12px;line-height:1.7;margin:0 0 8px}
  .fulldet summary{font-size:12px;padding:9px 0}
  .hgrid{grid-template-columns:minmax(0,1fr);gap:0}
  .hcol:not(:first-child) .hrow.hh{display:none}
  .hrow{grid-template-columns:24px 86px minmax(0,1fr) 52px;gap:4px;font-size:12.5px}
  .hrow .hc{font-size:11.5px}
  /* 口径 / 页脚 */
  .cal{margin-top:18px;padding-top:10px}
  .cal summary{font-size:12.5px}
  .cal .c{max-width:100%;font-size:12.5px;line-height:1.8}
  footer{margin-top:18px}
}
"""

def fmt_pct(v, digits=2):
    """百分比格式化：0.0107 → '+1.07%'"""
    if v is None:
        return "-"
    return f"{v*100:+.{digits}f}%"

def fmt_pp(v, digits=2):
    """百分点格式化：err 是小数 0.0110 → '+1.10pp'（×100）
    ⚠️ 曾漏乘 100 导致网页误差列显示 0.01pp（差100倍），2026-08-20 修复"""
    if v is None:
        return "-"
    return f"{v*100:+.{digits}f}pp"

def pred_color(v):
    if v is None:
        return ""
    return "up" if v > 0 else ("dn" if v < 0 else "")

def _as_bool(v):
    """安全布尔转换：兼容 JSON 里的原生 bool 和字符串 'True'/'False'
    ⚠️ 曾因 default=str 把 np.bool_ 序列化成 'False'，bool('False')==True 误判背离"""
    if isinstance(v, str):
        return v.strip().lower() == "true"
    return bool(v)

def esc(s):
    return html.escape(str(s))

def fmt_nav(v):
    try:
        return f"{float(v):.4f}"
    except Exception:
        return "-"

def _spark(pcts, w=98, h=30):
    """卡片右上角 30 日微走势线（来自 report.trend[code].pct）"""
    vals = [v for v in (pcts or []) if v is not None]
    if len(vals) < 2:
        return ""
    mn, mx = min(vals), max(vals)
    rg = (mx - mn) or 1.0
    n = len(vals)
    pts = " ".join(f"{i/(n-1)*w:.1f},{h - (v-mn)/rg*(h-4) - 2:.1f}" for i, v in enumerate(vals))
    col = "var(--up)" if vals[-1] >= vals[0] else "var(--dn)"
    return (f'<svg class="spk" width="{w}" height="{h}" viewBox="0 0 {w} {h}" aria-hidden="true">'
            f'<polyline points="{pts}" fill="none" stroke="{col}" stroke-width="1.6" stroke-linejoin="round"/></svg>')

def load_history(path):
    rows = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        rows.append(json.loads(line))
                    except Exception:
                        pass
    return rows

JS_TMPL = r"""
(function(){
  var usLabels=__US_LABELS__, usEst=__US_EST__, usTop=__US_TOP__,
      usFull=__US_FULL__, usPer=__US_PER__, usBeta=__US_BETA__,
      usTopPer=__US_TOPPER__, usKind=__US_KIND__, usCov=__US_COV__;
  var small=window.innerWidth<640;
  var el=document.getElementById('usChart');
  if(el && window.Chart){
    new Chart(el,{type:'bar',data:{labels:usLabels,datasets:[
      {label:'估算美股含量（结构外推）',data:usEst,backgroundColor:'#2563eb',borderRadius:3,barPercentage:.62,categoryPercentage:.62},
      {label:'当期披露（下限）',data:usTop,type:'line',borderColor:'#f59e0b',backgroundColor:'#f59e0b',borderWidth:2,pointRadius:3,tension:.2,fill:false}
    ]},options:{responsive:true,maintainAspectRatio:false,interaction:{mode:'index',intersect:false},
      plugins:{legend:{display:false},tooltip:{callbacks:{
        label:function(c){return ' '+c.dataset.label+': '+c.parsed.y.toFixed(1)+'%';},
        afterLabel:function(c){var i=c.dataIndex;
          if(c.datasetIndex===0){
            var d=(c.parsed.y-usTop[i]).toFixed(1);
            return ['= 当期披露 '+usTop[i]+'%（'+usTopPer[i]+'）',
                    '＋ 未覆盖仓位外推 '+d+'pp',
                    '外推结构取自 '+usPer[i]+' 全持仓（美股 '+usFull[i]+'%）',
                    'NDX β '+usBeta[i]];
          }
          return ['期次 '+usTopPer[i]+' · '+usKind[i],
                  '覆盖净值仓位 '+usCov[i]+'%',
                  '季报只披露前十大 → 这是下限，不是真实敞口'];
        }}}},
      scales:{y:{beginAtZero:true,max:100,ticks:{callback:function(v){return v+'%';}},grid:{color:'rgba(100,116,139,.12)'}},
              x:{grid:{display:false},ticks:small?{autoSkip:false,maxRotation:90,minRotation:90,font:{size:11}}:{font:{size:12}}}}}});
  }
  var td=__TREND_DATES__, ts=__TREND_SETS__;
  var tl=document.getElementById('trendChart');
  if(tl && window.Chart){
    new Chart(tl,{type:'line',data:{labels:td,datasets:ts},options:{responsive:true,maintainAspectRatio:false,
      interaction:{mode:'index',intersect:false},
      plugins:{legend:{position:'bottom',labels:{boxWidth:small?8:10,padding:small?5:9,font:{size:small?11:12},usePointStyle:true}},
        tooltip:{displayColors:true,callbacks:{label:function(c){var v=c.parsed.y;
          return ' '+c.dataset.label+': '+(v>=0?'+':'')+v.toFixed(2)+'%';}}}},
      scales:{y:{ticks:{callback:function(v){return (v>=0?'+':'')+v+'%';}},grid:{color:'rgba(100,116,139,.12)'}},
              x:{grid:{display:false},ticks:{maxTicksLimit:small?4:8,font:{size:small?11:12}}}}}});
  }
  // 验证表：查看更多 / 收起
  var btn=document.getElementById('v-more-btn');
  if(btn){btn.addEventListener('click',function(){
    var a=document.getElementById('v-rows-all'), s=document.getElementById('v-rows-show');
    if(!a || !s) return;
    if(a.style.display==='none'){a.style.display=''; s.style.display='none'; btn.textContent='收起';}
    else{a.style.display='none'; s.style.display=''; btn.textContent='查看更多';}
  });}
  // 持仓与调仓：基金切换
  var ftabs=[].slice.call(document.querySelectorAll('.ftab'));
  var fpanes=[].slice.call(document.querySelectorAll('.fpane'));
  ftabs.forEach(function(t){
    t.addEventListener('click',function(){
      var c=t.getAttribute('data-code');
      ftabs.forEach(function(x){x.classList.toggle('on', x===t);});
      fpanes.forEach(function(p){p.classList.toggle('on', p.getAttribute('data-code')===c);});
    });
  });
  // 顶部导航：滚动高亮当前板块
  var links=[].slice.call(document.querySelectorAll('.tabs a'));
  var secs=links.map(function(a){return document.querySelector(a.getAttribute('href'));});
  var tabbar=document.querySelector('.tabs');
  function spy(){
    var y=window.scrollY+100, idx=0;
    secs.forEach(function(s,i){
      if(s && (s.getBoundingClientRect().top + window.scrollY) <= y) idx=i;
    });
    var act=null;
    links.forEach(function(a,i){
      var on=(i===idx); a.classList.toggle('on', on); if(on) act=a;
    });
    if(act && tabbar && tabbar.scrollWidth>tabbar.clientWidth+1){
      var ar=act.getBoundingClientRect(), tr=tabbar.getBoundingClientRect();
      if(ar.right>tr.right-10) tabbar.scrollLeft += ar.right-tr.right+10;
      else if(ar.left<tr.left+10) tabbar.scrollLeft -= tr.left-ar.left+10;
    }
  }
  window.addEventListener('scroll', spy, {passive:true}); spy();
})();
"""

def render(report, history, out_path, full_holdings=None):
    date = report.get("date", "")
    gen = report.get("generated_at", "")
    funds = report.get("funds", {})
    verify = report.get("verify", {})
    purchase = report.get("purchase") or {}  # {code: {"status","limit"}} 申购限额（2026-08-18 加入）
    trend = report.get("trend") or {}
    # 口径一致性（2026-11-03）：页面只展示「当前基金清单」的记录。
    # 已从 config/funds.json 移出的基金（如 012922）历史记录仍留在 predictions.jsonl，
    # 但不再出现在验证表/待验证计数里——否则会永久占着「每只基金最近 2 条」的名额，
    # 且名称查不到而显示裸代码。统计侧由 run_daily.verify_history 同步过滤。
    _valid_codes = set(FUND_NAMES)
    history = [h for h in history if h.get("code") in _valid_codes]
    hist_verified = [h for h in history if h.get("actual") is not None]

    # ---- 全持仓档案口径（年报/半年报）汇总，供"美股含量"结构外推使用（2026-11-03）----
    full_map = {}
    if full_holdings:
        for _c, _e in (full_holdings.get("funds") or {}).items():
            _hs = _e.get("holdings") or []
            if not _hs:
                continue
            full_map[_c] = {
                "total": sum((x.get("pct") or 0) for x in _hs),
                "us": sum((x.get("pct") or 0) for x in _hs if x.get("market") == "US"),
                "by_code": {x.get("code"): (x.get("pct") or 0) for x in _hs},
                "us_codes": {x.get("code") for x in _hs if x.get("market") == "US"},
                "period": (_e.get("report_date")
                           or full_holdings.get("report_date") or ""),
            }
    # 参考值模式（2026-09-26）：目标净值日非 A股交易日 → 该日无净值，预测仅供观看、不参与验证
    provisional = bool(report.get("provisional"))
    prov_banner = ("" if not provisional else
                   '<div class="provb"><div class="provt">参考值模式（本日无对应净值）</div>'
                   '<div>目标净值日非 A股交易日 → QDII 基金当日不公布净值，'
                   '下列预测<b>不对应任何真实净值</b>，仅供观看参考、<b>不落库、不参与验证统计</b>。'
                   '休市市场当日收益按 0 计（非缺失剔除），汇率按中国日历处理。</div></div>')

    # ---- 今晚预测卡片（保留全部基金：待验证显示预测，已公布显示预测vs实际）----
    pred_cards = []
    for code, r in funds.items():
        if "error" in r:
            continue
        p = r.get("predict")
        diverge = _as_bool(p.get("diverge")) if p else False
        src_cache = (r.get("holdings_source") or {}).get("q2") == "cache"
        if p is not None:
            # 有预测：待验证
            pn = p.get("pred_nnls")
            # 2026-11-25：主数字改用 pred_final（三通道自动选优结果），静态/指数降为小字
            pred_cards.append({
                "code": code, "name": FUND_NAMES.get(code, code),
                "pred": (p.get("pred_final") if p.get("pred_final") is not None else p["pred_static"]), "pred_nnls": pn,
                "pred_static": p["pred_static"], "pred_beta": p.get("pred_beta"),
                "channel": p.get("channel"),
                "pred_nav": p.get("pred_nav_final", p["pred_nav_static"]), "last_nav": p["last_nav"],
                "next_date": str(p["next_date"])[:10],
                "status": "pending", "actual": None, "hit": None, "err": None,
                "diverge": diverge, "src_cache": src_cache,
                "purchase": purchase.get(code),
            })
        else:
            # 已公布：从 history 找该基金最新已验证记录（预测 vs 实际对照）
            recs = [h for h in history if h.get("code") == code and h.get("actual") is not None]
            if recs:
                rec = recs[-1]
                pred_cards.append({
                    "code": code, "name": FUND_NAMES.get(code, code),
                    "pred": (rec.get("pred_final") if rec.get("pred_final") is not None else rec["pred_static"]), "pred_nnls": rec.get("pred_nnls"),
                    "pred_static": rec["pred_static"], "pred_beta": rec.get("pred_beta"),
                    "channel": rec.get("channel"),
                    "pred_nav": rec.get("pred_nav_final", rec.get("pred_nav_static")),
                    "last_nav": rec.get("actual_nav"),
                    "next_date": rec["pred_date"],
                    "status": "verified", "actual": rec["actual"], "hit": rec.get("hit"),
                    "err": rec.get("err"), "diverge": diverge, "src_cache": src_cache,
                    "purchase": purchase.get(code),
                })
    pred_cards.sort(key=lambda x: (0 if x["status"] == "pending" else 1, -x["pred"]))

    CH_LABEL = {"nnls": "NNLS", "static": "披露", "beta": "指数"}
    CH_TINT = {"beta": "background:#e5eefb;color:#1d4ed8",
               "nnls": "background:#e0f2fe;color:#0369a1",
               "static": "background:#ede9fe;color:#6d28d9"}
    cards_html = []
    for c in pred_cards:
        cls = pred_color(c["pred"])
        arrow = "▲" if c["pred"] > 0 else ("▼" if c["pred"] < 0 else "—")
        nnls_s = fmt_pct(c["pred_nnls"]) if c["pred_nnls"] is not None else "-"
        _ch = c.get("channel")
        _ch_label = CH_LABEL.get(_ch, "")
        ch_badge = (f'<span class="pill" style="{CH_TINT.get(_ch, "background:#f1f5f9;color:#475569")}" '
                    f'title="最终预测取自该通道（近 20 日实测误差最小）">{_ch_label}</span>'
                    if _ch_label else "")
        _pb_s = fmt_pct(c.get("pred_beta")) if c.get("pred_beta") is not None else "-"
        ch_line = f"静态 {fmt_pct(c.get('pred_static'))} · NNLS {nnls_s} · 指数 {_pb_s}"
        diverge_note = ('<span class="flag" title="预测方向与纳指100当日涨跌相反">与大盘背离</span>'
                        if c.get("diverge") else "")
        cache_note = ('<span class="cnote" title="当期持仓取自缓存（7 天有效）">持仓缓存</span>'
                      if c.get("src_cache") else "")
        # 申购限额（东财 fund_purchase_em）：仅金额，暂停申购显示「暂停」（2026-08-18 加入）
        _pur = c.get("purchase") or {}
        _lim = _pur.get("limit")
        if _pur.get("status") == "暂停申购":
            amt_html = '<span class="amt paused">暂停</span>'
        elif _lim is not None:
            _amt = f'{_lim:.0f}元' if _lim >= 1 else f'{_lim:g}元'
            if _lim >= 10000:
                _amt = f'{_lim/10000:.0f}万'
            amt_html = f'<span class="amt">{_amt}</span>'
        else:
            amt_html = '<span class="amt">不限购</span>'
        if c["status"] == "pending":
            status_badge = ""
            nav2 = f'<span>最新净值 <b>{fmt_nav(c["last_nav"])}</b></span>'
            actual_html = ""
        else:
            # 综合命中：方向对 且 |误差|≤1.0pp 才算 ✓
            hit = bool(c.get("hit")) and abs(c.get("err") or 0) <= 0.010
            mark = '<span class="ok">✓</span>' if hit else '<span class="no">✗</span>'
            status_badge = f'<span class="st st-done">已公布 {mark}</span>'
            nav2 = f'<span>实际净值 <b>{fmt_nav(c["last_nav"])}</b></span>'
            actual_html = (
                f'<div class="fver"><span>实际 <b class="{pred_color(c.get("actual"))}">{fmt_pct(c.get("actual"))}</b></span>'
                f'<span>误差 <b>{fmt_pp(c.get("err"))}</b> · <span class="sub">{esc(c["next_date"])}</span></span></div>')
        _td = (trend.get(c["code"]) or {}).get("pct") or []
        cards_html.append(f'''<article class="fund">
        <div class="fh"><div><span class="fn">{esc(c['name'])}</span> <span class="fc">{esc(c['code'])}</span></div>{_spark(_td)}</div>
        <div class="ftag">{ch_badge}{status_badge}{diverge_note}{cache_note}</div>
        <div class="fp {cls}">{arrow} {fmt_pct(c['pred'])}</div>
        <div class="fch">{ch_line}</div>
        <div class="fnv"><span>预测净值 <b>{fmt_nav(c['pred_nav'])}</b></span>{nav2}</div>
        {actual_html}
        <div class="fpur"><span>申购限额</span>{amt_html}</div>
      </article>''')
    pred_block = "\n".join(cards_html) if cards_html else "<p class='sub'>暂无预测数据</p>"

    # ---- 板块导语（只保留一句结论，方法说明统一进页尾口径区）----
    pending_cards = [c for c in pred_cards if c["status"] == "pending"]
    pend_preds = [c["pred"] for c in pending_cards if c["pred"] is not None]
    lead = ""
    if pend_preds:
        _n_up = sum(1 for v in pend_preds if v > 0)
        _n_dn = sum(1 for v in pend_preds if v < 0)
        _avg = sum(pend_preds) / len(pend_preds)
        _worst = min(pending_cards, key=lambda c: c["pred"])
        lead = (f"今晚 {len(pend_preds)} 只待公布：<b class='dn'>{_n_dn} 跌</b>、<b class='up'>{_n_up} 涨</b>，"
                f"等权平均 <b class='{pred_color(_avg)}'>{fmt_pct(_avg)}</b>"
                f"，最深 {esc(_worst['name'])} <b class='{pred_color(_worst['pred'])}'>{fmt_pct(_worst['pred'])}</b>。")

    # NDX 当日收盘（只在预测板块标题右侧出现一次；2026-08-26 加入）
    # 2026-09-24：涨跌幅来自行情接口自带值（见 data_fetcher.index_quote），
    #   不再由日线序列相减（序列缺口会把多日累计当单日）
    ndx_meta = ""
    ndx = report.get("ndx")
    if ndx and ndx.get("close"):
        _pct = ndx.get("pct")
        _cls = "up" if (_pct or 0) > 0 else ("dn" if (_pct or 0) < 0 else "")
        _arrow = "▲" if (_pct or 0) > 0 else ("▼" if (_pct or 0) < 0 else "—")
        _pct_s = f"{_pct:+.2f}%" if _pct is not None else "-"
        _src = ndx.get("source") or ""
        _tip = f"纳指100 {ndx.get('date','')} 收盘；预测方向与其相反时标「与大盘背离」"
        if _src:
            _tip += f"（数据源：{_src}）"
        if _pct is None:
            _tip += "；涨跌幅暂不可得——行情源异常时宁可不显示，也不拿有缺口的序列相减"
        ndx_meta = (f'<span class="ndx" title="{esc(_tip)}">纳指100 '
                    f'<b>{ndx["close"]:,.0f}</b> <b class="{_cls}">{_arrow} {_pct_s}</b></span>')

    # 数据质量告警（2026-09-24）：存在「未修复缺口」→ 页面可见提示（防静默出错）
    _dq = report.get("data_quality") or {}
    _dqc = _dq.get("counts") or {}
    _n_unres = _dqc.get("unresolved") or 0
    dq_badge = ""
    if _n_unres:
        _u_txt = "、".join((g.get("symbol", "") + "@" + g.get("date", ""))
                          for g in (_dq.get("unresolved") or [])[:5])
        _u_tip = "存在未修复的数据缺口：" + _u_txt + "；相关基金当日已跳过预测"
        dq_badge = (f'<span class="dqbadge" title="{esc(_u_tip)}">'
                    f'数据缺口 {_n_unres}</span>')

    _next_date = next((c["next_date"] for c in pending_cards if c.get("next_date")), "")
    _meta_bits = []
    if _next_date:
        _meta_bits.append(f"净值日 {esc(_next_date)}")
    if ndx_meta:
        _meta_bits.append(ndx_meta)
    if dq_badge:
        _meta_bits.append(dq_badge)
    pred_meta = " · ".join(_meta_bits)

    # ---- 历史验证 ----
    v_n = verify.get("n", 0)
    v_dir = verify.get("dir_acc")
    v_mae = verify.get("mae")
    v_mag = verify.get("mag_acc")       # 幅度命中率 ±1pp
    v_combo = verify.get("combo_acc")   # 综合精度命中
    v_cover = verify.get("cover")       # 区间覆盖率
    v_band = verify.get("band")         # 误差带宽度 pp
    v_bias = verify.get("bias")         # 平均误差 pp
    # 待验证：预测净值日已过但尚未回填（今晚将公布）
    pending_verify = [h for h in history if h.get("actual") is None]
    pv_count = len(pending_verify)
    # 已验证记录全部（按验证顺序：pred_date 升序），默认显示最近 5 条，可展开全部
    hist_by_key = {(h.get("code"), h.get("pred_date")): h for h in history}
    verified_all = [h for h in history if h.get("actual") is not None]
    verified_all.sort(key=lambda x: (x.get("pred_date", ""), x.get("code", "")))
    verified_recent = verified_all[-5:][::-1]  # 最近 5 条，最新在前

    def _vrow(v):
        # 综合命中：方向对 且 |误差|≤1.0pp 才算 ✓（2026-08-20 用户要求统一）
        hit = bool(v.get("hit")) and abs(v.get("err") or 0) <= 0.010
        mark = '<span class="ok">✓</span>' if hit else '<span class="no">✗</span>'
        hk = hist_by_key.get((v["code"], v["pred_date"]), {})
        run_date = str(hk.get("run_date", ""))[:10]
        _pv = v.get("pred_final") if v.get("pred_final") is not None else v["pred_static"]
        return (f'<tr><td class="fnm">{esc(FUND_NAMES.get(v["code"], v["code"]))}</td>'
                f'<td class="mono">{esc(run_date)}</td><td class="mono">{esc(v["pred_date"])}</td>'
                f'<td class="num {pred_color(_pv)}">{fmt_pct(_pv)}</td>'
                f'<td class="num {pred_color(v.get("actual"))}">{fmt_pct(v.get("actual"))}</td>'
                f'<td class="c">{mark}</td><td class="num">{fmt_pp(v.get("err"))}</td></tr>')

    v_rows_show = "".join(_vrow(v) for v in verified_recent)
    # 查看更多：每只基金取各自最近 2 条已验证（12基金×2=24条，跨多日展示）
    # 2026-09-05 修复：原实现"全局最新 2N 条"只覆盖最近 2 天，早前验证被挤出表格
    per_fund_last2 = []
    _seen_code = {}
    for v in reversed(verified_all):  # 最新在前
        c = v["code"]
        if _seen_code.get(c, 0) < 2:
            per_fund_last2.append(v)
            _seen_code[c] = _seen_code.get(c, 0) + 1
    v_rows_all = "".join(_vrow(v) for v in per_fund_last2)
    v_table_head = ("<table class='vtab'><thead><tr><th>基金</th><th>预测来源日</th><th>净值日</th>"
                    "<th class='num'>预测</th><th class='num'>实际</th><th class='c'>命中</th>"
                    "<th class='num'>误差</th></tr></thead>")
    v_hint = '<div class="swipe-hint">左右滑动查看完整表格 →</div>' if v_rows_show else ""
    v_more = ""
    if v_rows_show:
        if len(verified_all) > 5:
            v_table = (v_table_head
                       + f"<tbody id='v-rows-show'>{v_rows_show}</tbody>"
                       + f"<tbody id='v-rows-all' style='display:none'>{v_rows_all}</tbody></table>")
            v_more = "<div class='vmore'><button id='v-more-btn' type='button'>查看更多</button></div>"
        else:
            v_table = v_table_head + f"<tbody>{v_rows_show}</tbody></table>"
    else:
        v_table = "<p class='sub'>暂无已公布验证记录，明日起自动累积</p>"

    # ---- 美股含量图表数据（2026-11-03 A+B 改造）----
    chart_labels, chart_us, chart_beta = [], [], []
    chart_est, chart_full, chart_period = [], [], []
    chart_topper, chart_kind, chart_cov = [], [], []
    for code in funds:  # 动态取基金（与"今晚净值预测"一致，2026-08-21 修复 8→10）
        r = funds.get(code)
        if not r or "error" in r:
            continue
        _us_top = float(r.get("us_pct") or 0)
        _tot_top = float(r.get("q2_total") or 0)
        _f = full_map.get(code) or {}
        _est = _us_top
        if _f.get("by_code"):
            _top = r.get("holdings") or []
            _bys, _us_codes = _f["by_code"], _f["us_codes"]
            _ov_all = sum(_bys.get(x.get("code"), 0) for x in _top)
            _ov_us = sum(_bys.get(x.get("code"), 0) for x in _top if x.get("code") in _us_codes)
            _rest_total = max(0.0, _f["total"] - _ov_all)
            _rest_us = max(0.0, _f["us"] - _ov_us)
            _share = (_rest_us / _rest_total) if _rest_total > 0 else 0.0
            _gap = max(0.0, _f["total"] - _tot_top)
            _est = min(100.0, _us_top + _gap * _share)
        _per = str(r.get("holdings_period") or "").strip()
        _q = int(_per[-1]) if len(_per) >= 2 and _per[-1] in "1234" else 0
        chart_labels.append(f"{FUND_NAMES.get(code, code)}")
        chart_us.append(round(_us_top, 1))
        chart_est.append(round(_est, 1))
        chart_full.append(f"{_f['us']:.1f}" if _f else "—")
        chart_period.append(_f.get("period", "") or "—")
        chart_topper.append(_per or "—")
        chart_kind.append("季报前十大" if _q in (1, 3)
                          else ("年报/半年报前二十大" if _q else "披露持仓"))
        chart_cov.append(round(_tot_top, 1))
        chart_beta.append(round((r.get("ndx_beta") or {}).get("ndx_beta", 0), 2))

    # 图例用的当期报告期（各基金通常一致，取众数）
    _tp_cnt = {}
    for _v in chart_topper:
        if _v and _v != "—":
            _tp_cnt[_v] = _tp_cnt.get(_v, 0) + 1
    top_period = sorted(_tp_cnt.items(), key=lambda kv: (-kv[1], kv[0]))[0][0] if _tp_cnt else ""
    top_kind = ("季报前十大" if top_period[-1:] in ("1", "3")
                else ("年报/半年报前二十大" if top_period else ""))
    top_desc = (top_period + " " + top_kind).strip()
    full_period_any = ((full_holdings or {}).get("report_date") or "").strip()
    _us_meta = ""
    if top_desc or full_period_any:
        _left = esc(top_desc) if top_desc else "当期披露"
        _us_meta = f"{_left} × {esc(full_period_any)} 全持仓" if full_period_any else _left
    _us_note = ("估算 = 当期披露美股% + 未覆盖仓位按全持仓结构外推；"
                + (f"当期取 {esc(top_period)}（季报只披露前十大，为下限）。" if top_period
                   else "季报只披露前十大，当期值为下限。")
                + "β &gt; 1 放大纳指暴露（悬停看全持仓与 β）。")

    # ---- 30 日涨跌幅走势对比（2026-08-21 新增；相对区间首日累计涨跌%）----
    # 颜色自动分配（2026-08-26 升级）：预定义 16 色调色板 + 按 code 排序稳定分配，
    # 超限用 code 哈希生成色相——用户增减基金零维护，颜色永不重复
    # ⚠️ 固定色（用户确认过）：华宝=黑、易方达=橙、长盛=深青、华夏科技=棕褐，先占用，其余按序补
    TREND_PALETTE = ["#2563eb", "#dc2626", "#16a34a", "#7c3aed", "#0891b2",
                     "#db2777", "#d97706", "#65a30d", "#6366f1", "#e11d48",
                     "#a3a000", "#475569"]
    TREND_FIXED = {"008254": "#111827", "012922": "#f97316",
                   "080006": "#0d9488", "024239": "#92400e"}
    _color_map = dict(TREND_FIXED)
    _used = set(_color_map.values())
    _palette_iter = iter([c for c in TREND_PALETTE if c not in _used])
    for _c in sorted(trend.keys()):
        if _c in _color_map:
            continue
        try:
            _color_map[_c] = next(_palette_iter)
        except StopIteration:  # 超限：code 哈希 → 色相环（黄金角散列）
            _h = (int(_c) * 137.508) % 360
            _color_map[_c] = f"hsl({_h:.0f},70%,45%)"
    # 日期对齐：取各基金日期的并集（升序），缺失日补 null（避免 tooltip 少显示基金）
    all_dates = sorted({dd for td in trend.values() for dd in (td.get("dates") or [])})
    trend_dates, trend_sets = [], []
    for code, td in trend.items():
        if not td or len(td.get("dates", [])) < 2 or not td.get("pct"):
            continue
        pct_map = dict(zip(td["dates"], td["pct"]))
        trend_dates = all_dates
        trend_sets.append({
            "label": FUND_NAMES.get(code, code),
            "data": [pct_map.get(dd) for dd in all_dates],  # 缺失日 None（Chart.js 显示为空）
            "borderColor": _color_map[code],
            "backgroundColor": _color_map[code],
            "borderWidth": 2,
            "pointRadius": 1.5,
            "tension": 0.2,
            "spanGaps": True,  # 缺失日连线（不中断）
        })

    # ---- 持仓质量表 ----
    q_rows = []
    def sorter_key(code):
        r = funds.get(code) or {}
        return -(r.get("us_pct") or 0)
    for code in sorted(funds.keys(), key=sorter_key):
        r = funds[code]
        if "error" in r:
            q_rows.append(f"<tr><td><div class='qn'>{esc(FUND_NAMES.get(code, code))}</div>"
                          f"<div class='qc'>{esc(code)}</div></td>"
                          f"<td colspan='6' class='sub'>错误: {esc(str(r.get('error',''))[:40])}</td></tr>")
            continue
        s = r.get("static") or {}
        rr = r.get("roll") or {}
        beta = (r.get("ndx_beta") or {}).get("ndx_beta")
        # 披露覆盖率（2026-11-03 新增）：季报只有前十大，覆盖率可能低至 20% 出头，
        #   此时静态预测的"篮子缩放"会让预测值系统性偏小 → 用橙色提示读者降低信任度。
        _cov = float(r.get("q2_total") or 0)
        if _cov < 40:
            cov_html = (f"<div class='qcov covwarn' title='披露持仓仅覆盖 {_cov:.1f}% 仓位，"
                        f"静态预测参考价值下降'>覆盖 {_cov:.1f}%</div>")
        else:
            cov_html = f"<div class='qcov'>覆盖 {_cov:.1f}%</div>"
        q_rows.append(f"<tr><td><div class='qn'>{esc(FUND_NAMES.get(code, code))}</div>"
                      f"<div class='qc'>{esc(code)}</div></td>"
                      f"<td class='num'>{float(r.get('us_pct') or 0):.1f}%{cov_html}</td>"
                      f"<td class='num'>{float(beta or 0):.2f}</td>"
                      f"<td class='num'>{float(s.get('dir_acc') or 0):.1f}%</td>"
                      f"<td class='num'>{float(s.get('mae') or 0):.2f}pp</td>"
                      f"<td class='num'>{float(rr.get('mae') or 0):.2f}pp</td>"
                      f"<td class='num'>{float(s.get('r2') or 0):.3f}</td></tr>")
    q_table = ("<table><thead><tr><th>基金</th>"
               "<th class='num'>披露美股%（覆盖仓位）</th>"
               "<th class='num'>NDX β</th><th class='num'>方向准确率</th>"
               "<th class='num'>静态MAE</th><th class='num'>滚动MAE</th>"
               "<th class='num'>持仓R²</th></tr></thead>"
               f"<tbody>{''.join(q_rows)}</tbody></table>")

    # ---- 持仓与调仓（2026-12-15 合并：疑似调仓 + 全部持仓档案）----
    # 原两个板块各自 12 条折叠行，且「查看全部持仓档案」锚点跳转。
    # 合并后：12 个基金切换按钮 + 调仓表 + 内嵌折叠全持仓档案（4 栏紧凑列表）。
    HL_COLS = 3
    tabs_html, panes_html = [], []
    first_code = None
    for code, r in funds.items():
        if "error" in r:
            continue
        if first_code is None:
            first_code = code
        w = r.get("nnls_weight") or {}
        holdings = r.get("holdings", [])
        # 档位文案：季报（Q1/Q3）只有前十大；半年报/年报（Q2/Q4）才有前二十大
        _per = str(r.get("holdings_period") or "").strip()
        _q = int(_per[-1]) if len(_per) >= 2 and _per[-1] in "1234" else 0
        _tier = "十大" if _q in (1, 3) else ("二十大" if _q in (2, 4) else "")
        hold_desc = (f"{_per} {_tier}持仓 {len(holdings)} 项" if _per
                     else f"披露持仓 {len(holdings)} 项")
        names = {x["code"]: x["name"] for x in holdings}
        p = r.get("predict") or {}
        contrib_ret = {x.get("code"): x.get("ret") for x in (p.get("contributors") or [])}
        # 2026-12-11：目标日收盘价缺失的成分（如台股当日数据未落定）→ 表格标"数据未到"
        _stale_set = set(p.get("stale_symbols") or [])
        rows, changed = [], 0
        for x in sorted(holdings, key=lambda v: v["pct"], reverse=True):
            c = x["code"]
            d = x["pct"]
            wt = w.get(c, 0) or 0
            diff = wt * 100 - d
            if abs(diff) > 2:
                changed += 1
            flag = ('<span class="ok">▲加仓</span>' if diff > 2 else
                    ('<span class="no">▼减仓</span>' if diff < -2 else ""))
            nm = names.get(c, "")
            ret = contrib_ret.get(c)
            if ret is not None and ret == ret:  # 非 NaN
                _cls = pred_color(ret)
                ret_cell = f'<span class="{_cls}">{ret*100:+.2f}%</span>' if _cls else f"{ret*100:+.2f}%"
            elif c in _stale_set:
                ret_cell = '<span class="sub">数据未到</span>'
            else:
                ret_cell = "-"
            rows.append(f'<tr><td class="mono">{esc(c)}</td><td class="wname">{esc(nm)}</td>'
                        f'<td class="num">{d:.1f}%</td><td class="num">{wt*100:.1f}%</td>'
                        f'<td class="num">{diff:+.1f}% {flag}</td><td class="num">{ret_cell}</td></tr>')
        proxy = r.get("holdings_proxy")
        proxy_note = (f' <span class="sub">· 持仓代理自 {esc(proxy)}（穿透）</span>' if proxy else "")

        # 全持仓档案（年报/半年报口径，来自 output/holdings_full.json；可选）
        he = ((full_holdings or {}).get("funds") or {}).get(code) or {}
        fhs = he.get("holdings") or []
        fdate = (he.get("report_date") or full_period_any or "").strip()
        fts = str(he.get("ts") or "").strip()[:10]
        ftotal = sum((x.get("pct") or 0) for x in fhs)
        frows = sorted(fhs, key=lambda v: v.get("seq", 0))
        proxy2 = he.get("holdings_proxy")
        proxy2_note = (f' · 持仓代理自 {esc(proxy2)}（穿透）' if proxy2 else "")
        if frows:
            chunk = max(1, -(-len(frows) // HL_COLS))
            cols_html = []
            for ci in range(HL_COLS):
                part = frows[ci * chunk:(ci + 1) * chunk]
                if not part:
                    continue
                col_rows = ['<div class="hrow hh"><span class="hn">#</span><span>代码</span>'
                            '<span>名称</span><span class="num">占净值%</span></div>']
                for x in part:
                    nm = str(x.get("name", ""))
                    col_rows.append(
                        f'<div class="hrow"><span class="hn">{esc(x.get("seq", ""))}</span>'
                        f'<span class="hc" title="{esc(x.get("code", ""))}">{esc(x.get("code", ""))}</span>'
                        f'<span class="hname" title="{esc(nm)}">{esc(nm)}</span>'
                        f'<span class="num">{float(x.get("pct") or 0):.2f}%</span></div>')
                cols_html.append('<div class="hcol">' + "".join(col_rows) + "</div>")
            full_html = (f'<details class="fulldet"><summary><b>全部持仓档案</b> '
                         f'<span class="sub">{esc(fdate) or "期次未知"} 年报/半年报 · {len(fhs)} 项 · '
                         f'累计 {ftotal:.1f}%' + (f' · 抓取 {esc(fts)}' if fts else "")
                         + f'{proxy2_note}</span></summary>'
                         f'<div class="hgrid">{"".join(cols_html)}</div></details>')
        else:
            full_html = ('<details class="fulldet"><summary><b>全部持仓档案</b> '
                         '<span class="sub">暂无全持仓数据（待披露期抓取）</span></summary></details>')

        _cnt = f'<em>{changed}</em>' if changed else ''
        tabs_html.append(f'<button type="button" class="ftab{" on" if code == first_code else ""}" '
                         f'data-code="{esc(code)}" title="疑似调仓 {changed} 项">'
                         f'{esc(FUND_NAMES.get(code, code))}{_cnt}</button>')
        panes_html.append(f'''<div class="fpane{" on" if code == first_code else ""}" data-code="{esc(code)}">
      <div class="pmeta"><b>{esc(FUND_NAMES.get(code, code))}</b> <span class="mono">{esc(code)}</span> ·
        {esc(hold_desc)} · 疑似调仓 <b class="warn-n">{changed}</b> 项
        <span class="sub">（|NNLS − 披露| &gt; 2pp）</span>{proxy_note}</div>
      <div class="swipe-hint">左右滑动查看完整表格 →</div>
      <div class="tscroll tawrap"><table class="adj">
        <colgroup><col style="width:9%"><col style="width:23%"><col style="width:13%"><col style="width:16%"><col style="width:22%"><col style="width:17%"></colgroup>
        <thead><tr><th>代码</th><th>名称</th><th class="num">披露%</th><th class="num">NNLS估计%</th><th class="num">差异</th><th class="num">最新涨跌幅</th></tr></thead>
        <tbody>{''.join(rows)}</tbody>
      </table></div>
      {full_html}
    </div>''')
    if tabs_html:
        holdings_block = (f'<div class="ftabs" role="tablist">{"".join(tabs_html)}</div>'
                          + "\n".join(panes_html))
    else:
        holdings_block = "<p class='sub'>暂无数据</p>"

    # ---- 口径与方法论（所有说明集中在此，正文不再堆 legend）----
    _band_s = f"{v_band:.2f}" if v_band is not None else "-"
    cal_html = f'''<details class="cal">
  <summary>口径与方法论</summary>
  <div class="c">
    <p><b>预测方法</b>　三通道并行：静态（当期披露持仓 × 行情）、滚动 NNLS（近期净值拟合权重）、指数回归（纳指 100 β）。卡片主数字取近 20 日实测误差最小的通道，徽章标明所用通道。</p>
    <p><b>与大盘背离</b>　预测方向与纳指 100 当日涨跌相反时提示。</p>
    <p><b>历史验证</b>　✓ = 方向对且 |误差| ≤ 1.0pp；区间覆盖率 = 实际净值落在预测 ±{_band_s}pp 内的比例；每晚净值公布后次日回填。</p>
    <p><b>美股含量</b>　估算 = 当期披露美股% + 未覆盖仓位按 {esc(full_period_any or "最近年报/半年报")} 全持仓结构外推；当期披露{f"取 {esc(top_desc)}" if top_desc else "取最新报告期"}，是下限；全持仓取最近年报/半年报，期次必然滞后，仅用于补齐未披露仓位。β &gt; 1 表示对纳指放大暴露。</p>
    <p><b>持仓与调仓</b>　疑似调仓 = 滚动 NNLS 权重 − 披露权重，|差异| &gt; 2pp 标加仓/减仓；最新涨跌幅取目标日行情，缺失标「数据未到」；全部持仓档案为年报/半年报披露的全部股票持仓（季报只披露前十大，不纳入）。</p>
    <p><b>数据源</b>　持仓 天天基金 F10；净值 东财 lsjz；汇率 中行牌价；行情 新浪 / 腾讯 / 东方财富 / yfinance。持仓缓存 7 天复用。</p>
    <p><b>免责</b>　仅供个人研究，不构成任何投资建议。</p>
  </div>
</details>'''

    nav_items = [("predict", "净值预测"), ("verify", "历史验证"), ("us", "美股含量"),
                 ("trend", "30日涨跌"), ("quality", "持仓质量"), ("holdings", "持仓与调仓")]
    _nav_links = []
    for _i, (_k, _v) in enumerate(nav_items):
        _on = ' class="on"' if _i == 0 else ""
        _nav_links.append(f'<a href="#{_k}"{_on}>{_v}</a>')
    nav_html = "\n".join(_nav_links)

    # 页头时间/持仓期次
    _gen_hm = ""
    if gen:
        _gen_hm = str(gen).split(" ")[-1][:5]
    if not _gen_hm:
        _gen_hm = datetime.datetime.now(CST).strftime("%H:%M")
    _top_period = top_period or next(
        (str(r.get("holdings_period") or "").strip() for r in funds.values()
         if isinstance(r, dict) and r.get("holdings_period")), "")

    js = (JS_TMPL
          .replace("__US_LABELS__", json.dumps(chart_labels, ensure_ascii=False))
          .replace("__US_EST__", json.dumps(chart_est))
          .replace("__US_TOP__", json.dumps(chart_us))
          .replace("__US_FULL__", json.dumps(chart_full, ensure_ascii=False))
          .replace("__US_PER__", json.dumps(chart_period, ensure_ascii=False))
          .replace("__US_BETA__", json.dumps(chart_beta))
          .replace("__US_TOPPER__", json.dumps(chart_topper, ensure_ascii=False))
          .replace("__US_KIND__", json.dumps(chart_kind, ensure_ascii=False))
          .replace("__US_COV__", json.dumps(chart_cov))
          .replace("__TREND_DATES__", json.dumps(trend_dates, ensure_ascii=False))
          .replace("__TREND_SETS__", json.dumps(trend_sets, ensure_ascii=False)))
    _top_meta = (f"<span>持仓 <b>{esc(_top_period)}</b></span>" if _top_period else "")
    _stat_dir = (f"{v_dir:.1f}%" if v_dir is not None else "-")
    _stat_mag = (f"{v_mag:.1f}%" if v_mag is not None else "-")
    _stat_combo = (f"{v_combo:.1f}%" if v_combo is not None else "-")
    _stat_cover = (f"{v_cover:.0f}%" if v_cover is not None else "-")
    _stat_mae = (f"{v_mae:.2f}" if v_mae is not None else "-")

    html_doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#f5f6f8">
<title>QDII 净值跟踪 · {esc(date)}</title>
<link rel="icon" type="image/svg+xml" href="favicon.svg">
<link rel="icon" type="image/png" sizes="32x32" href="favicon-32.png">
<link rel="icon" type="image/png" sizes="16x16" href="favicon-16.png">
<link rel="apple-touch-icon" href="apple-touch-icon.png">
<style>{CSS}</style>
</head>
<body>
<div class="wrap">
<header class="top">
  <h1>QDII 净值跟踪</h1>
  <div class="r"><span>{esc(date)} {esc(_gen_hm)} 更新</span>{_top_meta}</div>
</header>
<nav class="tabs" aria-label="板块导航">
{nav_html}
</nav>
{prov_banner}

<section id="predict">
  <div class="ph">
    <h2>今晚净值预测</h2>
    <span class="meta">{pred_meta}</span>
  </div>
  <p class="lead">{lead}</p>
  <div class="grid">{pred_block}</div>
</section>

<section class="panel" id="verify">
  <div class="ph"><h2>历史预测验证</h2><span class="meta">已验证 {v_n} 条 · ✓ 方向对且 |误差| ≤ 1.0pp</span></div>
  <div class="stats">
    <div class="sv" title="预测方向与实际方向一致的比例"><div class="n">{_stat_dir}</div><div class="k">方向命中率</div></div>
    <div class="sv" title="方向对且绝对误差 ≤ 1pp 的比例"><div class="n">{_stat_mag}</div><div class="k">幅度命中率 ±1pp</div></div>
    <div class="sv" title="方向与幅度同时命中"><div class="n">{_stat_combo}</div><div class="k">综合精度</div></div>
    <div class="sv" title="实际净值落在预测 ±{_band_s}pp 区间内的比例"><div class="n">{_stat_cover}</div><div class="k">区间覆盖率</div></div>
    <div class="sv" title="平均绝对误差（百分点）"><div class="n">{_stat_mae}</div><div class="k">MAE（pp）</div></div>
    <div class="sv" title="今晚净值公布后回填"><div class="n">{pv_count}</div><div class="k">待验证</div></div>
  </div>
  {v_hint}
  <div class="tscroll tvwrap">{v_table}</div>
  {v_more}
</section>

<section class="panel" id="us">
  <div class="ph"><h2>美股含量</h2><span class="meta">{_us_meta}</span></div>
  <div class="legend">
    <span><i style="background:var(--acc)"></i>估算美股含量（结构外推）</span>
    <span><i class="dot" style="background:#f59e0b"></i>当期披露美股%（下限）</span>
  </div>
  <div class="chart"><canvas id="usChart" role="img" aria-label="美股含量对比条形图">美股含量对比</canvas></div>
  <p class="note">{_us_note}</p>
</section>

<section class="panel" id="trend">
  <div class="ph"><h2>基金涨跌幅对比（近30日）</h2><span class="meta">相对区间首日累计 %</span></div>
  <div class="chart"><canvas id="trendChart" role="img" aria-label="基金涨跌幅对比折线图">基金涨跌幅对比</canvas></div>
</section>

<section class="panel" id="quality">
  <div class="ph"><h2>持仓质量（历史回测）</h2><span class="meta">披露覆盖率 &lt; 40% 标橙</span></div>
  <div class="swipe-hint">左右滑动查看完整表格 →</div>
  <div class="tscroll tqwrap">{q_table}</div>
</section>

<section class="panel" id="holdings">
  <div class="ph"><h2>持仓与调仓</h2><span class="meta">季报前十大 vs 滚动 NNLS · 全持仓档案为年报/半年报</span></div>
  {holdings_block}
</section>

{cal_html}

<footer>qdii-nav-tracker · 仅供研究，非投资建议</footer>
</div>
<script src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.js"></script>
<script>{js}</script>
</body>
</html>"""

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(html_doc)
    print("HTML ->", out_path, f"({len(html_doc)} bytes)")

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", required=True)
    ap.add_argument("--history", default="")
    ap.add_argument("--out", required=True)
    ap.add_argument("--holdings-full", default="", help="output/holdings_full.json（全部持仓档案，年报/半年报口径，可选）")
    a = ap.parse_args()
    with open(a.json, encoding="utf-8") as f:
        report = json.load(f)
    history = load_history(a.history) if a.history else []
    full_h = None
    if a.holdings_full and os.path.exists(a.holdings_full):
        with open(a.holdings_full, encoding="utf-8") as f:
            full_h = json.load(f)
    render(report, history, a.out, full_h)

if __name__ == "__main__":
    main()
