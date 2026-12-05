"""内置简易控制台 HTML（无外部 CDN 依赖）。

题目要求的参数设置主入口是 FastAPI 自动生成的 /docs（Swagger "Try it out"）；
本页面提供同构表单与结果可视化，便于浏览器内核对事件流与计数。
"""

INDEX_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>虚拟网关换机断时长演练台</title>
<style>
  :root { --bg:#0f172a; --panel:#1e293b; --line:#334155; --txt:#e2e8f0; --mut:#94a3b8;
          --ok:#22c55e; --warn:#f59e0b; --bad:#ef4444; --accent:#38bdf8; }
  * { box-sizing:border-box; }
  body { margin:0; font:14px/1.5 -apple-system,"Segoe UI","Noto Sans CJK SC",sans-serif;
         background:var(--bg); color:var(--txt); }
  header { padding:18px 24px; border-bottom:1px solid var(--line); display:flex;
           align-items:baseline; gap:16px; flex-wrap:wrap; }
  header h1 { font-size:19px; margin:0; }
  header a { color:var(--accent); text-decoration:none; }
  header .sub { color:var(--mut); font-size:13px; }
  main { padding:20px 24px; display:grid; grid-template-columns:380px 1fr; gap:20px; align-items:start; }
  @media (max-width:980px){ main{ grid-template-columns:1fr; } }
  .panel { background:var(--panel); border:1px solid var(--line); border-radius:10px; padding:16px; }
  .panel h2 { font-size:15px; margin:0 0 12px; }
  label.f { display:block; margin:10px 0; }
  label.f span { display:block; color:var(--mut); font-size:12px; margin-bottom:3px; }
  input[type=number] { width:100%; padding:7px 9px; border-radius:6px; border:1px solid var(--line);
        background:#0b1220; color:var(--txt); font-size:14px; }
  label.chk { display:flex; gap:8px; align-items:center; margin:12px 0; }
  .row { display:flex; gap:8px; flex-wrap:wrap; }
  button { cursor:pointer; border:0; border-radius:7px; padding:9px 14px; font-size:13px;
           background:#334155; color:var(--txt); }
  button.primary { background:#0284c7; font-weight:600; }
  button.preset { background:#164e63; }
  button:disabled { opacity:.5; cursor:not-allowed; }
  .hint { color:var(--mut); font-size:12px; margin-top:8px; }
  .cards { display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr)); gap:10px; margin-bottom:14px; }
  .card { background:#0b1220; border:1px solid var(--line); border-radius:8px; padding:10px 12px; }
  .card .k { color:var(--mut); font-size:12px; }
  .card .v { font-size:20px; font-weight:700; margin-top:2px; font-variant-numeric:tabular-nums; }
  .badge { display:inline-block; padding:2px 10px; border-radius:999px; font-weight:700; font-size:13px; }
  .badge.running { background:#1e3a5f; color:#7dd3fc; }
  .badge.ok { background:#14361f; color:var(--ok); }
  .badge.bad { background:#3f1d1d; color:#fca5a5; }
  .badge.warn { background:#3d2c0d; color:var(--warn); }
  table { width:100%; border-collapse:collapse; font-size:12.5px; }
  th,td { text-align:left; padding:5px 8px; border-bottom:1px solid var(--line); vertical-align:top; }
  th { color:var(--mut); position:sticky; top:0; background:var(--panel); }
  .scroll { max-height:380px; overflow:auto; border:1px solid var(--line); border-radius:8px; }
  .mono { font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace; }
  .lv-warning { color:var(--warn); } .lv-error { color:#fca5a5; } .lv-success { color:var(--ok); }
  .tag { font-size:11px; padding:1px 6px; border-radius:4px; background:#334155; }
  .muted { color:var(--mut); }
  #msg { margin:10px 0; }
  .tabs { display:flex; gap:6px; margin:14px 0 8px; }
  .tabs button.active { background:#0284c7; }
  .hidden { display:none; }
  pre.detail { white-space:pre-wrap; word-break:break-all; margin:0; }
</style>
</head>
<body>
<header>
  <h1>虚拟网关换机断时长 · 单 VLAN 演练台</h1>
  <span class="sub">本机 UDP 承载样例 Ethernet 帧 · 共用虚拟 MAC · MAC 学习 / 老化 / 泛洪</span>
  <a href="/docs" target="_blank">📘 /docs (Swagger 设参)</a>
  <a href="/openapi.json" target="_blank">openapi.json</a>
  <a href="/health" target="_blank">/health</a>
</header>
<main>
  <section class="panel">
    <h2>演练参数</h2>
    <div class="row" style="margin-bottom:6px">
      <button class="preset" data-preset="normal">① 正常换机</button>
      <button class="preset" data-preset="loss">② 首份通告丢失</button>
    </div>
    <div class="row" style="margin-bottom:10px">
      <button class="preset" data-preset="aging">③ 额度用尽后老化</button>
      <button class="preset" data-preset="never">④ 始终无应答</button>
    </div>

    <label class="f"><span>探测开始时刻 probe_start_s（秒）</span>
      <input type="number" id="probe_start_s" step="0.1" min="0"></label>
    <label class="f"><span>探测间隔 probe_interval_s（秒）</span>
      <input type="number" id="probe_interval_s" step="0.1" min="0.01"></label>
    <label class="f"><span>探测停止时刻 probe_stop_s（秒）</span>
      <input type="number" id="probe_stop_s" step="0.1" min="0.1"></label>
    <label class="f"><span>切换时刻 switch_at_s（秒）</span>
      <input type="number" id="switch_at_s" step="0.1" min="0"></label>
    <label class="f"><span>MAC 表项老化时间 aging_s（秒）</span>
      <input type="number" id="aging_s" step="0.1" min="0.1"></label>
    <label class="f"><span>无偿 ARP 发包上限 garp_max（份，丢失也占额）</span>
      <input type="number" id="garp_max" step="1" min="0" max="20"></label>
    <label class="f"><span>无偿 ARP 间隔 garp_interval_s（秒）</span>
      <input type="number" id="garp_interval_s" step="0.1" min="0.01"></label>
    <label class="f"><span>首份通告延迟 garp_start_offset_s（秒）</span>
      <input type="number" id="garp_start_offset_s" step="0.1" min="0"></label>
    <label class="chk"><input type="checkbox" id="lose_first_garp">
      <span>模拟首份无偿 ARP 在到达交换机前丢失（仍占额度）</span></label>

    <div class="row" style="margin-top:14px">
      <button class="primary" id="startBtn">▶ 发起演练</button>
      <button id="cancelBtn" disabled>取消</button>
    </div>
    <div class="hint">也可直接在 <a href="/docs" target="_blank">/docs</a> 调用
      <span class="mono">POST /api/drills</span>；启动后本页每 0.4 秒轮询结果。</div>
  </section>

  <section class="panel">
    <h2>结果与核对</h2>
    <div id="statusLine"><span class="badge muted">尚未发起</span> <span id="drillId" class="mono muted"></span></div>
    <div id="msg" class="muted">填写参数后点击“发起演练”，或使用左侧预设场景。</div>

    <div class="cards">
      <div class="card"><div class="k">恢复时长（切换→首个应答）</div>
        <div class="v" id="cRecovery">—</div></div>
      <div class="card"><div class="k">恢复探测序号</div><div class="v" id="cSeq">—</div></div>
      <div class="card"><div class="k">切换后探测 / 已答</div>
        <div class="v" id="cProbes">—</div></div>
      <div class="card"><div class="k">恢复前丢失探测</div><div class="v" id="cLostProbe">—</div></div>
      <div class="card"><div class="k">GARP 实发 / 到达 / 丢失</div>
        <div class="v" id="cGarp" style="font-size:16px">—</div></div>
      <div class="card"><div class="k">演练耗时</div><div class="v" id="cElapsed">—</div></div>
    </div>

    <div class="tabs">
      <button data-tab="events" class="active">事件流</button>
      <button data-tab="probes">探测明细</button>
      <button data-tab="mac">MAC 表</button>
    </div>

    <div id="tab-events" class="tabpane">
      <div class="scroll"><table>
        <thead><tr><th style="width:64px">t(s)</th><th style="width:90px">级别</th>
          <th style="width:210px">事件</th><th>详情</th></tr></thead>
        <tbody id="eventsBody"></tbody>
      </table></div>
    </div>
    <div id="tab-probes" class="tabpane hidden">
      <div class="scroll"><table>
        <thead><tr><th>#</th><th>发送 t(s)</th><th>切换后</th><th>交换机路径</th>
          <th>应答 t(s)</th><th>状态</th></tr></thead>
        <tbody id="probesBody"></tbody>
      </table></div>
    </div>
    <div id="tab-mac" class="tabpane hidden">
      <div class="scroll"><table>
        <thead><tr><th>MAC</th><th>端口</th><th>年龄(s)</th><th>学习次数</th></tr></thead>
        <tbody id="macBody"></tbody>
      </table></div>
    </div>
  </section>
</main>

<script>
const FIELDS = ["probe_start_s","probe_interval_s","probe_stop_s","switch_at_s",
  "aging_s","garp_max","garp_interval_s","garp_start_offset_s"];
const PRESETS = {
  normal: {probe_start_s:0.3, probe_interval_s:0.4, probe_stop_s:5.6, switch_at_s:2.0,
           aging_s:6.0, garp_max:3, garp_interval_s:0.5, garp_start_offset_s:0.0, lose_first_garp:false},
  loss:   {probe_start_s:0.3, probe_interval_s:0.4, probe_stop_s:5.6, switch_at_s:2.0,
           aging_s:6.0, garp_max:2, garp_interval_s:0.5, garp_start_offset_s:0.0, lose_first_garp:true},
  aging:  {probe_start_s:0.2, probe_interval_s:0.3, probe_stop_s:7.4, switch_at_s:1.5,
           aging_s:2.0, garp_max:1, garp_interval_s:0.5, garp_start_offset_s:0.0, lose_first_garp:true},
  never:  {probe_start_s:0.2, probe_interval_s:0.25, probe_stop_s:3.0, switch_at_s:1.0,
           aging_s:60.0, garp_max:0, garp_interval_s:0.5, garp_start_offset_s:0.0, lose_first_garp:false}
};
let pollTimer = null, currentId = null;

function applyConfig(cfg){
  FIELDS.forEach(k => { document.getElementById(k).value = cfg[k]; });
  document.getElementById("lose_first_garp").checked = !!cfg.lose_first_garp;
}
function readConfig(){
  const cfg = {};
  FIELDS.forEach(k => { cfg[k] = (k === "garp_max") ? parseInt(document.getElementById(k).value, 10)
                                                 : parseFloat(document.getElementById(k).value); });
  cfg.lose_first_garp = document.getElementById("lose_first_garp").checked;
  return cfg;
}
async function loadDefaults(){
  try { const r = await fetch("/api/config/defaults"); applyConfig(await r.json()); }
  catch(e){ /* 页面仍可用内置默认 */ }
}
function esc(s){ return String(s == null ? "" : s).replace(/[&<>"]/g, c =>
  ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c])); }
function fmtDetail(d){
  try { return JSON.stringify(d); } catch(e){ return String(d); }
}
function setBadge(status, recovered){
  const el = document.getElementById("statusLine").firstElementChild;
  let cls = "badge running", txt = status;
  if (status === "completed") { cls = "badge " + (recovered ? "ok" : "bad"); txt = recovered ? "已恢复" : "尚未恢复"; }
  if (status === "failed") { cls = "badge bad"; txt = "引擎异常"; }
  if (status === "cancelled") { cls = "badge warn"; txt = "已取消"; }
  el.className = cls; el.textContent = txt;
}
function render(r){
  setBadge(r.status, r.recovered);
  document.getElementById("drillId").textContent = "ID " + r.drill_id;
  document.getElementById("msg").textContent = r.message;
  document.getElementById("cRecovery").textContent =
    r.recovery_seconds_from_switch == null ? "—（未恢复）" : r.recovery_seconds_from_switch.toFixed(3) + " s";
  document.getElementById("cSeq").textContent = r.recovery_probe_seq == null ? "—" : "#" + r.recovery_probe_seq;
  document.getElementById("cProbes").textContent = r.probes_after_switch + " / " + r.probes_answered_after_switch;
  document.getElementById("cLostProbe").textContent = r.lost_probes_before_recovery;
  document.getElementById("cGarp").textContent =
    r.garp_sent + " / " + r.garp_delivered + " / " + r.garp_lost +
    ' <span class="muted">(上限' + r.garp_quota + ")</span>";
  document.getElementById("cElapsed").textContent = r.elapsed_s == null ? "—" : r.elapsed_s.toFixed(2) + " s";

  document.getElementById("eventsBody").innerHTML = r.events.map(e =>
    '<tr><td class="mono muted">' + e.t_s.toFixed(2) + '</td>' +
    '<td class="lv-' + esc(e.level) + '">' + esc(e.level) + '</td>' +
    '<td class="mono">' + esc(e.event) + '</td>' +
    '<td><pre class="detail mono muted">' + esc(fmtDetail(e.detail)) + '</pre></td></tr>').join("");

  document.getElementById("probesBody").innerHTML = r.probes.map(p =>
    '<tr><td class="mono">#' + p.seq + '</td><td class="mono">' + p.sent_at_s.toFixed(2) + '</td>' +
    '<td>' + (p.post_switch ? '<span class="tag">是</span>' : '<span class="muted">否</span>') + '</td>' +
    '<td class="mono">' + esc(p.switch_path || "—") + '</td>' +
    '<td class="mono">' + (p.reply_at_s == null ? "—" : p.reply_at_s.toFixed(3)) + '</td>' +
    '<td>' + (p.answered ? '<span style="color:var(--ok)">应答</span>'
                         : '<span style="color:var(--bad)">丢失</span>') + '</td></tr>').join("");

  document.getElementById("macBody").innerHTML = r.mac_table.map(m =>
    '<tr><td class="mono">' + esc(m.mac) + '</td><td>' + esc(m.port_label) +
    ' <span class="tag mono">' + esc(m.port_id) + '</span></td>' +
    '<td class="mono">' + m.age_s.toFixed(2) + '</td><td class="mono">' + m.learn_count + '</td></tr>').join("");
}
async function poll(){
  if (!currentId) return;
  try {
    const r = await fetch("/api/drills/" + currentId);
    if (!r.ok) return;
    const data = await r.json();
    render(data);
    if (["completed","failed","cancelled"].includes(data.status)) {
      clearInterval(pollTimer); pollTimer = null;
      document.getElementById("startBtn").disabled = false;
      document.getElementById("cancelBtn").disabled = true;
    }
  } catch(e){ /* 网络抖动下一轮继续 */ }
}
async function start(){
  document.getElementById("startBtn").disabled = true;
  document.getElementById("cancelBtn").disabled = false;
  document.getElementById("eventsBody").innerHTML = "";
  document.getElementById("probesBody").innerHTML = "";
  document.getElementById("macBody").innerHTML = "";
  const r = await fetch("/api/drills", { method:"POST", headers:{"Content-Type":"application/json"},
                                          body: JSON.stringify(readConfig()) });
  if (!r.ok) {
    const txt = await r.text();
    document.getElementById("msg").textContent = "参数被拒绝 (" + r.status + ")：" + txt;
    document.getElementById("startBtn").disabled = false;
    document.getElementById("cancelBtn").disabled = true;
    return;
  }
  const acc = await r.json();
  currentId = acc.drill_id;
  document.getElementById("statusLine").firstElementChild.className = "badge running";
  document.getElementById("statusLine").firstElementChild.textContent = "running";
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = setInterval(poll, 400);
  poll();
}
document.getElementById("startBtn").addEventListener("click", start);
document.getElementById("cancelBtn").addEventListener("click", async () => {
  if (currentId) await fetch("/api/drills/" + currentId + "/cancel", {method:"POST"});
});
document.querySelectorAll("[data-preset]").forEach(b => b.addEventListener("click", () =>
  applyConfig(PRESETS[b.dataset.preset])));
document.querySelectorAll(".tabs button").forEach(b => b.addEventListener("click", () => {
  document.querySelectorAll(".tabs button").forEach(x => x.classList.remove("active"));
  b.classList.add("active");
  document.querySelectorAll(".tabpane").forEach(p => p.classList.add("hidden"));
  document.getElementById("tab-" + b.dataset.tab).classList.remove("hidden");
}));
loadDefaults();
</script>
</body>
</html>
"""
