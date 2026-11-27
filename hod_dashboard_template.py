# -*- coding: utf-8 -*-
"""HTML template for hod_dashboard.py (Parakh portal). One self-contained page:
embedded CSS + vanilla JS + inline-SVG charts, no internet needed. The portal
data blob is injected where /*__DATA__*/ appears."""

HTML_TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Parakh — Counsellor Call Intelligence</title>
<style>
:root{
  --bg:#f4f6fb; --card:#ffffff; --ink:#1f2937; --muted:#6b7280; --line:#e6e9f0;
  --brand:#4f46e5; --brand2:#7c3aed; --brand-soft:#eef2ff; --good:#15803d; --good-soft:#dcfce7;
  --warn:#b45309; --warn-soft:#fef3c7; --bad:#b91c1c; --bad-soft:#fee2e2;
  --sky:#0369a1; --sky-soft:#e0f2fe; --shadow:0 1px 2px rgba(16,24,40,.06),0 1px 3px rgba(16,24,40,.1);
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
  font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
  font-size:14px;line-height:1.5;-webkit-font-smoothing:antialiased}
a{color:var(--brand);text-decoration:none} a:hover{text-decoration:underline}
header.top{background:#0f1117;color:#fff;padding:13px 22px;display:flex;align-items:center;
  gap:14px;flex-wrap:wrap;position:sticky;top:0;z-index:20}
header.top .brand{font-weight:800;font-size:18px;letter-spacing:.3px;display:flex;align-items:center;gap:9px}
header.top .brand .dot{width:11px;height:11px;border-radius:3px;
  background:linear-gradient(135deg,var(--brand),var(--brand2));display:inline-block}
header.top .brand small{font-weight:500;color:#9ca3af;font-size:12px;letter-spacing:0}
header.top .crumb{color:#c7cad1;font-size:13px}
header.top .crumb a{color:#a5b4fc}
header.top .meta{color:#9ca3af;font-size:12px;margin-left:auto;text-align:right}
nav.tabs{background:#fff;border-bottom:1px solid var(--line);padding:0 22px;display:flex;gap:4px;
  position:sticky;top:49px;z-index:19}
nav.tabs button{background:none;border:none;padding:14px 16px;font-size:14px;color:var(--muted);
  cursor:pointer;border-bottom:2px solid transparent;font-weight:600}
nav.tabs button.active{color:var(--brand);border-bottom-color:var(--brand)}
.wrap{max-width:1180px;margin:0 auto;padding:22px}
/* home */
.hero{background:linear-gradient(135deg,#1e1b4b,#4f46e5);color:#fff;border-radius:16px;padding:30px 28px;margin-bottom:24px}
.hero h1{margin:0 0 6px;font-size:26px}
.hero p{margin:0;color:#dbe1ff;font-size:14px}
.catgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:18px}
.catcard{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:20px;box-shadow:var(--shadow);cursor:pointer;transition:.15s;display:flex;flex-direction:column}
.catcard:hover{transform:translateY(-2px);box-shadow:0 6px 18px rgba(16,24,40,.1);border-color:#c7cdfa}
.catcard h3{margin:0 0 3px;font-size:18px}
.catcard .biz{color:var(--muted);font-size:12.5px;margin-bottom:14px;min-height:34px}
.catcard .mini{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-bottom:14px}
.catcard .mini .m .n{font-size:22px;font-weight:700}
.catcard .mini .m .t{color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.3px}
.catcard .open{margin-top:auto;color:var(--brand);font-weight:600;font-size:13px}
.addcard{border:1.5px dashed #c7cdda;border-radius:14px;padding:20px;color:var(--muted);display:flex;flex-direction:column;justify-content:center;align-items:center;text-align:center;min-height:180px}
/* shared */
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:14px;margin-bottom:22px}
.kpi{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px;box-shadow:var(--shadow)}
.kpi .label{color:var(--muted);font-size:12px;font-weight:600;text-transform:uppercase;letter-spacing:.4px}
.kpi .val{font-size:28px;font-weight:700;margin-top:6px}
.kpi .sub{color:var(--muted);font-size:12px;margin-top:2px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:18px;box-shadow:var(--shadow);margin-bottom:18px}
.card h2{margin:0 0 4px;font-size:16px}
.card .hint{color:var(--muted);font-size:12.5px;margin:0 0 14px}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:18px}
@media(max-width:860px){.grid2{grid-template-columns:1fr}}
table{width:100%;border-collapse:collapse;font-size:13.5px}
th,td{text-align:left;padding:9px 10px;border-bottom:1px solid var(--line);vertical-align:middle}
th{color:var(--muted);font-size:11.5px;text-transform:uppercase;letter-spacing:.4px;cursor:pointer;user-select:none;white-space:nowrap}
tbody tr:hover{background:#fafbff}
.pill{display:inline-block;padding:2px 9px;border-radius:999px;font-size:11.5px;font-weight:700;white-space:nowrap}
.p-good{background:var(--good-soft);color:var(--good)} .p-bad{background:var(--bad-soft);color:var(--bad)}
.p-warn{background:var(--warn-soft);color:var(--warn)} .p-neutral{background:#eef2f7;color:#475569}
.bar{height:8px;border-radius:999px;background:#eef2f7;overflow:hidden;min-width:60px}
.bar>span{display:block;height:100%;background:var(--brand)}
.search{width:100%;padding:10px 12px;border:1px solid var(--line);border-radius:10px;font-size:14px;margin-bottom:12px}
.clist{max-height:70vh;overflow:auto;border:1px solid var(--line);border-radius:10px}
.clist .row{padding:10px 12px;border-bottom:1px solid var(--line);cursor:pointer;display:flex;justify-content:space-between;gap:8px;align-items:center}
.clist .row:hover,.clist .row.sel{background:var(--brand-soft)}
.clist .row .nm{font-weight:600} .clist .row .mini{color:var(--muted);font-size:12px}
.detail h3{margin:0 0 2px;font-size:20px}
.scorebox{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin:14px 0}
.scorebox .s{background:#f8fafc;border:1px solid var(--line);border-radius:10px;padding:10px;text-align:center}
.scorebox .s .n{font-size:20px;font-weight:700} .scorebox .s .t{color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.3px}
.theme{display:flex;align-items:center;gap:10px;margin:7px 0}
.theme .tl{flex:0 0 46%;font-size:13px} .theme .tn{flex:0 0 auto;color:var(--muted);font-size:12px;width:70px;text-align:right}
.review{border:1px solid var(--line);border-radius:10px;padding:12px;margin:10px 0;background:#fcfcfe}
.review .meta{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:6px;font-size:12px;color:var(--muted)}
.review .leak{color:var(--bad);font-weight:600;margin:4px 0}
.review .fix{margin:6px 0}
.review .huddle{background:var(--brand-soft);border-left:3px solid var(--brand);padding:8px 10px;border-radius:6px;margin-top:8px;font-style:italic}
.lbl{color:var(--muted);font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.4px;margin:14px 0 6px}
.spark{vertical-align:middle}
.note{color:var(--muted);font-size:12.5px}
.badge-shift{font-weight:700}
.shift-down{color:var(--good)} .shift-up{color:var(--bad)} .shift-flat{color:var(--muted)}
.empty{color:var(--muted);padding:30px;text-align:center}
</style>
</head>
<body>
<header class="top">
  <div class="brand"><span class="dot"></span>Parakh <small id="brandTag"></small></div>
  <div class="crumb" id="crumb"></div>
  <div class="meta" id="hdrMeta"></div>
</header>
<nav class="tabs" id="tabs" style="display:none">
  <button data-tab="overview" class="active">Overview</button>
  <button data-tab="counsellors">Counsellors</button>
  <button data-tab="justify">Is it working?</button>
</nav>
<div class="wrap">
  <div id="home"></div>
  <div id="overview" style="display:none"></div>
  <div id="counsellors" style="display:none"></div>
  <div id="justify" style="display:none"></div>
</div>

<script>
const PORTAL = /*__DATA__*/;
let CAT = null;

const esc = s => (s==null?"":String(s)).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const fmt = n => n==null?"—":n;
function standingPill(s){const m={"Above team":"p-good","Below team":"p-bad","In line":"p-neutral","Too few calls":"p-neutral"};return `<span class="pill ${m[s]||'p-neutral'}">${esc(s)}</span>`;}
function trendPill(t){const m={"Improving":"p-good","Dropping":"p-bad","Steady":"p-neutral","Too few recent calls":"p-neutral"};return `<span class="pill ${m[t]||'p-neutral'}">${esc(t)}</span>`;}
function scoreClass(v){if(v==null)return "";return v>=7?"shift-down":(v<5?"shift-up":"");}

function lineChart(series,w=560,h=140,key="rate",unit="%"){
  if(!series.length) return '<div class="note">Not enough data yet.</div>';
  const pad=28,iw=w-pad*2,ih=h-pad*2;
  const vals=series.map(s=>s[key]==null?0:s[key]);
  const max=Math.max(20,Math.ceil(Math.max(...vals)/10)*10);
  const x=i=>pad+(series.length==1?iw/2:iw*i/(series.length-1));
  const y=v=>pad+ih-(v/max)*ih;
  const pts=series.map((s,i)=>`${x(i)},${y(vals[i])}`).join(" ");
  const dots=series.map((s,i)=>`<circle cx="${x(i)}" cy="${y(vals[i])}" r="3.5" fill="#4f46e5"/><text x="${x(i)}" y="${y(vals[i])-9}" font-size="10" text-anchor="middle" fill="#4f46e5">${vals[i]}${unit}</text>`).join("");
  const labels=series.map((s,i)=>`<text x="${x(i)}" y="${h-8}" font-size="10" text-anchor="middle" fill="#9ca3af">${s.month.slice(5)}</text>`).join("");
  const grid=[0,.5,1].map(f=>`<line x1="${pad}" x2="${w-pad}" y1="${pad+ih*f}" y2="${pad+ih*f}" stroke="#eef2f7"/><text x="${pad-6}" y="${pad+ih*f+3}" font-size="9" text-anchor="end" fill="#cbd5e1">${Math.round(max*(1-f))}</text>`).join("");
  return `<svg viewBox="0 0 ${w} ${h}" width="100%" style="max-width:${w}px">${grid}<polyline points="${pts}" fill="none" stroke="#4f46e5" stroke-width="2"/>${dots}${labels}</svg>`;
}
function spark(vals,w=90,h=24,col="#4f46e5"){
  vals=vals.map(v=>v==null?0:v); if(!vals.length) return "";
  const max=Math.max(...vals,1),min=Math.min(...vals,0),rng=(max-min)||1;
  const x=i=>vals.length==1?w/2:w*i/(vals.length-1),y=v=>h-2-((v-min)/rng)*(h-4);
  return `<svg class="spark" width="${w}" height="${h}" viewBox="0 0 ${w} ${h}"><polyline points="${vals.map((v,i)=>`${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(" ")}" fill="none" stroke="${col}" stroke-width="1.5"/></svg>`;
}
function themeBars(arr,color="#4f46e5"){
  if(!arr||!arr.length) return '<div class="note">None stood out.</div>';
  const max=Math.max(...arr.map(a=>a.count));
  return arr.map(a=>`<div class="theme"><div class="tl">${esc(a.label)}</div><div class="bar" style="flex:1"><span style="width:${Math.round(100*a.count/max)}%;background:${color}"></span></div><div class="tn">${a.count} calls</div></div>`).join("");
}

// ---------- HOME ----------
function renderHome(){
  let cards=PORTAL.categories.map(c=>{
    const t=c.team,j=c.justify;
    return `<div class="catcard" data-id="${esc(c.id)}">
      <h3>${esc(c.name)}</h3><div class="biz">${esc(c.business)}</div>
      <div class="mini">
        <div class="m"><div class="n">${t.rate}%</div><div class="t">Conversion</div></div>
        <div class="m"><div class="n">${t.counsellors}</div><div class="t">Counsellors</div></div>
        <div class="m"><div class="n" style="color:var(--good)">${j.improving}</div><div class="t">Improving</div></div>
        <div class="m"><div class="n">${t.calls}</div><div class="t">Calls analysed</div></div>
      </div>
      <div class="open">Open dashboard &rarr;</div></div>`;
  }).join("");
  cards+=`<div class="addcard"><div style="font-size:22px;margin-bottom:6px">+</div>
     <b>Add a category</b><div style="font-size:12px;margin-top:4px">Point Parakh at another brand&rsquo;s data in <code>CATEGORIES</code> and it appears here.</div></div>`;
  document.getElementById('home').innerHTML=`
    <div class="hero"><h1>${esc(PORTAL.brand)}</h1><p>${esc(PORTAL.tagline)}</p></div>
    <div class="catgrid">${cards}</div>`;
  document.querySelectorAll('.catcard').forEach(el=>el.onclick=()=>openCategory(el.dataset.id));
}

// ---------- OVERVIEW ----------
function renderOverview(){
  const t=CAT.team,cs=CAT.counsellors;
  let html=`<div class="kpis">
    <div class="kpi"><div class="label">Conversion</div><div class="val">${t.rate}%</div><div class="sub">${t.conv} of ${t.calls} settled calls &middot; ${t.awaiting} awaiting result</div></div>
    <div class="kpi"><div class="label">Calls analysed</div><div class="val">${t.calls}</div><div class="sub">${CAT.range.start} to ${CAT.range.end}</div></div>
    <div class="kpi"><div class="label">Counsellors</div><div class="val">${t.counsellors}</div><div class="sub">${t.above} above &middot; ${t.below} below team</div></div>
    <div class="kpi"><div class="label">Avg pitch score</div><div class="val">${fmt(t.pitch)}</div><div class="sub">closing ${fmt(t.close)} &middot; objection ${fmt(t.obj)}</div></div>
  </div>`;
  html+=`<div class="card"><h2>Team conversion by month</h2>
     <p class="hint">Share of settled calls that converted (new calls wait 15 days before they count). This is the number coaching is meant to move.</p>
     ${lineChart(CAT.team_trend)}</div>`;
  html+=`<div class="card"><h2>Counsellor leaderboard</h2>
    <p class="hint">Click any name for the full card. Sort by clicking a column heading.</p>
    <table id="lb"><thead><tr>
      <th data-k="name">Counsellor</th><th data-k="calls">Calls</th><th data-k="rate">Conv %</th>
      <th data-k="standing">Standing</th><th data-k="trend">Trend</th>
      <th data-k="close">Closing</th><th data-k="pitch">Pitch</th><th data-k="topmistake">Top mistake</th>
    </tr></thead><tbody></tbody></table></div>`;
  document.getElementById('overview').innerHTML=html;
  const tb=document.querySelector('#lb tbody');
  const rowHtml=c=>{const tm=c.mistakes&&c.mistakes[0]?c.mistakes[0].label:"—";
    return `<tr data-nm="${esc(c.name)}" style="cursor:pointer"><td><b>${esc(c.name)}</b></td><td>${c.calls}</td><td><b>${c.rate}%</b></td>
      <td>${standingPill(c.standing)}</td><td>${trendPill(c.trend)}</td>
      <td class="${scoreClass(c.close)}">${fmt(c.close)}</td><td class="${scoreClass(c.pitch)}">${fmt(c.pitch)}</td>
      <td class="note">${esc(tm)}</td></tr>`;};
  let sortK="rate",asc=false;
  function draw(){
    const val=c=>({name:c.name.toLowerCase(),calls:c.calls,rate:c.rate,standing:c.standing,trend:c.trend,
      close:c.close==null?-1:c.close,pitch:c.pitch==null?-1:c.pitch,topmistake:(c.mistakes[0]||{}).label||""}[sortK]);
    const few=c=>c.standing=="Too few calls"?1:0;
    const arr=[...cs].sort((a,b)=>{if(few(a)!=few(b))return few(a)-few(b);const x=val(a),y=val(b);return (x>y?1:x<y?-1:0)*(asc?1:-1)});
    tb.innerHTML=arr.map(rowHtml).join("");
    tb.querySelectorAll('tr').forEach(tr=>tr.onclick=()=>openCounsellor(tr.dataset.nm));
  }
  document.querySelectorAll('#lb th').forEach(th=>th.onclick=()=>{const k=th.dataset.k;if(k==sortK)asc=!asc;else{sortK=k;asc=(k=='name');}draw();});
  draw();
}

// ---------- COUNSELLORS ----------
let selName=null;
function renderCounsellors(){
  const cs=CAT.counsellors;
  document.getElementById('counsellors').innerHTML=`<div class="grid2">
    <div><input class="search" id="csearch" placeholder="Search counsellor...">
      <div class="clist" id="clist"></div></div>
    <div class="detail card" id="cdetail"><div class="empty">Select a counsellor to see their coaching card.</div></div></div>`;
  const list=document.getElementById('clist');
  function drawList(q){
    q=(q||"").toLowerCase();
    list.innerHTML=cs.filter(c=>c.name.toLowerCase().includes(q)).map(c=>`
      <div class="row ${c.name==selName?'sel':''}" data-nm="${esc(c.name)}">
        <span class="nm">${esc(c.name)}</span>
        <span class="mini">${c.rate}% &middot; ${c.calls} calls ${standingPill(c.standing)}</span></div>`).join("")||'<div class="empty">No match.</div>';
    list.querySelectorAll('.row').forEach(r=>r.onclick=()=>openCounsellor(r.dataset.nm));
  }
  document.getElementById('csearch').oninput=e=>drawList(e.target.value);
  drawList(""); if(selName) drawCounsellorDetail(selName);
}
function drawCounsellorDetail(name){
  const c=CAT.counsellors.find(x=>x.name==name); if(!c) return;
  const d=document.getElementById('cdetail'); if(!d) return;
  const sc=(v,t)=>`<div class="s"><div class="n ${scoreClass(v)}">${fmt(v)}</div><div class="t">${t}</div></div>`;
  const rev=c.review.length?c.review.map(r=>`<div class="review">
     <div class="meta"><span>${esc(r.date)}</span>${r.persona?`<span>&middot; ${esc(r.persona)}</span>`:""}
       <span>&middot; closing ${fmt(r.close)}, pitch ${fmt(r.pitch)}</span>
       <a href="${esc(r.link)}" target="_blank" rel="noopener">&#9658; Listen</a></div>
     ${r.leakage?`<div class="leak">Where it slipped: ${esc(r.leakage)}</div>`:""}
     ${r.next_action?`<div class="fix"><b>Coaching:</b> ${esc(r.next_action)}</div>`:""}
     ${r.huddle?`<div class="huddle">&#128172; ${esc(r.huddle)}</div>`:""}</div>`).join(""):'<div class="note">No lost calls with a recording to review.</div>';
  const ms=c.mistake_shift; let shift="";
  if(ms){
    const cls=ms.direction=="down"?"shift-down":(ms.direction=="up"?"shift-up":"shift-flat");
    const word=ms.direction=="down"?"shrinking &#9660;":(ms.direction=="up"?"growing &#9650;":"unchanged");
    shift=`<p class="note">Top mistake "<b>${esc(ms.mistake)}</b>" went from ${ms.from}% of lost calls (${ms.from_month}) to
      <span class="badge-shift ${cls}">${ms.to}% (${ms.to_month}) &mdash; ${word}</span>. Conversion over the same windows: ${ms.conv_from}% &rarr; <b>${ms.conv_to}%</b>.</p>`;
  }
  const rates=c.monthly.map(m=>m.rate),closes=c.monthly.map(m=>m.close);
  d.innerHTML=`<h3>${esc(c.name)}</h3>
    <div class="note">${c.calls} settled calls &middot; ${c.conv} admissions &middot; ${c.rate}% conversion${c.awaiting?` &middot; ${c.awaiting} awaiting result`:""} &nbsp; ${standingPill(c.standing)} ${trendPill(c.trend)}</div>
    <div class="scorebox">${sc(c.pitch,"Pitch")}${sc(c.close,"Closing")}${sc(c.obj,"Objection")}</div>
    <div class="lbl">Mistakes costing conversions</div>${themeBars(c.mistakes,"#b91c1c")}
    <div class="lbl">What&rsquo;s working &mdash; keep doing it</div>
    ${c.winning.length?c.winning.map(w=>`<div class="theme"><div style="flex:1">&#10003; ${esc(w.text)}</div><div class="tn">${w.count}&times;</div></div>`).join(""):'<div class="note">No standout strength logged yet.</div>'}
    <div class="lbl">Why students hesitated (student side)</div>${themeBars(c.resistance,"#0369a1")}
    <div class="lbl">Calls to review &mdash; with the exact fix &amp; what to say</div>${rev}
    <div class="lbl">Month-by-month movement</div>
    <div class="note">Conversion ${spark(rates)} &nbsp; Closing score ${spark(closes,90,24,"#0369a1")}</div>${shift}
    <table style="margin-top:8px"><thead><tr><th>Month</th><th>Calls</th><th>Conv %</th><th>Closing</th><th>Pitch</th><th>Top mistake</th></tr></thead>
      <tbody>${c.monthly.map(m=>`<tr><td>${m.month}</td><td>${m.calls}</td><td>${m.rate}%</td>
        <td class="${scoreClass(m.close)}">${fmt(m.close)}</td><td class="${scoreClass(m.pitch)}">${fmt(m.pitch)}</td>
        <td class="note">${esc(m.top_mistake)}</td></tr>`).join("")}</tbody></table>`;
}
function openCounsellor(name){selName=name;showTab('counsellors');renderCounsellors();}

// ---------- IS IT WORKING? ----------
function renderJustify(){
  const cs=CAT.counsellors.filter(c=>c.mistake_shift);
  const imp=cs.filter(c=>c.mistake_shift.direction=="down"),worse=cs.filter(c=>c.mistake_shift.direction=="up");
  let html=`<div class="card"><h2>Is the coaching landing?</h2>
    <p class="hint">For every counsellor with enough history we track their <b>top recurring mistake</b> and whether it is shrinking.
      A shrinking mistake with rising conversion is the proof that acting on insights works. New calls wait 15 days before they count, so these numbers are settled.</p>
    <div class="kpis" style="margin-bottom:0">
      <div class="kpi"><div class="label">Improving</div><div class="val" style="color:var(--good)">${imp.length}</div><div class="sub">top mistake shrinking</div></div>
      <div class="kpi"><div class="label">Needs attention</div><div class="val" style="color:var(--bad)">${worse.length}</div><div class="sub">top mistake growing</div></div>
      <div class="kpi"><div class="label">Tracked</div><div class="val">${cs.length}</div><div class="sub">with enough history</div></div>
    </div></div>`;
  html+=`<div class="card"><h2>Team conversion trend</h2><p class="hint">Where the whole team is heading.</p>${lineChart(CAT.team_trend)}</div>`;
  html+=`<div class="card"><h2>Per-counsellor movement</h2>
    <p class="hint">Biggest improvements on top. "Then &rarr; now" compares the earlier 60 days with the recent 60 days. Click a name for the full card.</p>
    <table><thead><tr><th>Counsellor</th><th>Conv trend</th><th>Top recurring mistake</th>
      <th>Mistake: then &rarr; now</th><th>Movement</th><th>Conversion: then &rarr; now</th></tr></thead><tbody>`;
  const ordered=[...cs].sort((a,b)=>{const sc=x=>x.mistake_shift.direction=="down"?0:x.mistake_shift.direction=="flat"?1:2;
    if(sc(a)!=sc(b))return sc(a)-sc(b);return (b.mistake_shift.from-b.mistake_shift.to)-(a.mistake_shift.from-a.mistake_shift.to);});
  html+=ordered.map(c=>{const ms=c.mistake_shift;
    const cls=ms.direction=="down"?"shift-down":(ms.direction=="up"?"shift-up":"shift-flat");
    const word=ms.direction=="down"?"Improving &#9660;":(ms.direction=="up"?"Slipping &#9650;":"Flat");
    const convCls=ms.conv_to>ms.conv_from+2?"shift-down":(ms.conv_to<ms.conv_from-2?"shift-up":"");
    return `<tr data-nm="${esc(c.name)}" style="cursor:pointer"><td><b>${esc(c.name)}</b></td><td>${spark(c.monthly.map(m=>m.rate))}</td>
      <td>${esc(ms.mistake)}</td><td>${ms.from}% &rarr; <b>${ms.to}%</b></td>
      <td class="badge-shift ${cls}">${word}</td><td class="${convCls}">${ms.conv_from}% &rarr; <b>${ms.conv_to}%</b></td></tr>`;}).join("");
  html+=`</tbody></table></div>`;
  document.getElementById('justify').innerHTML=html;
  document.querySelectorAll('#justify tr[data-nm]').forEach(tr=>tr.onclick=()=>openCounsellor(tr.dataset.nm));
}

// ---------- routing ----------
function showTab(id){
  ['overview','counsellors','justify'].forEach(t=>document.getElementById(t).style.display=t==id?'':'none');
  document.getElementById('home').style.display='none';
  document.getElementById('tabs').style.display='flex';
  document.querySelectorAll('nav.tabs button').forEach(b=>b.classList.toggle('active',b.dataset.tab==id));
  if(id=='overview')renderOverview(); if(id=='counsellors')renderCounsellors(); if(id=='justify')renderJustify();
}
function openCategory(id){
  CAT=PORTAL.categories.find(c=>c.id==id); selName=null;
  document.getElementById('crumb').innerHTML=`<a href="#" onclick="goHome();return false">Home</a> &rsaquo; ${esc(CAT.name)}`;
  showTab('overview');
}
function goHome(){
  CAT=null;
  ['overview','counsellors','justify'].forEach(t=>document.getElementById(t).style.display='none');
  document.getElementById('tabs').style.display='none';
  document.getElementById('crumb').innerHTML='';
  document.getElementById('home').style.display='';
}
document.querySelectorAll('nav.tabs button').forEach(b=>b.onclick=()=>showTab(b.dataset.tab));

// ---------- init ----------
document.getElementById('brandTag').textContent='Counsellor Call Intelligence';
document.getElementById('hdrMeta').innerHTML=`Generated ${PORTAL.generated}`;
renderHome();
</script>
</body>
</html>
"""
