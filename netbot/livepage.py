"""The live net page. One template, two modes:

  control  served by the bot itself (netbot run --gui): buttons, channel log, simulator.
  public   a static file for the club website that polls live.json: read-only.
"""

from __future__ import annotations

import json
from html import escape

from .webpage import CSS, LEAFLET, MAP_JS

LIVE_CSS = """
main{max-width:1440px}
.top{display:flex;flex-wrap:wrap;align-items:center;gap:8px 12px;margin-bottom:14px}
.top h1{font-size:1.3rem;margin:0 8px 0 0}
.badge{border:1px solid var(--line);border-radius:999px;padding:2px 10px;font-size:.85rem;color:var(--muted);background:var(--card)}
.live{display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--none);margin-right:6px;vertical-align:1px}
.live.on{background:var(--h0)}
.layout{display:grid;grid-template-columns:340px minmax(0,1fr);gap:16px;align-items:start}
.public .layout{grid-template-columns:minmax(0,1fr)}
@media (max-width:920px){.layout{grid-template-columns:minmax(0,1fr)}}
.layout>*{min-width:0}
.panel{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px;margin-bottom:14px}
.panel h2{font-size:.95rem;margin:0 0 8px}
.phase{font-size:1.55rem;font-weight:750;letter-spacing:.01em;line-height:1.2}
.phase.idle{color:var(--muted)}.phase.armed{color:var(--h2)}.phase.checkin{color:var(--h0)}.phase.traffic{color:var(--accent)}
.sub{color:var(--muted);font-size:.9rem;margin-top:2px}
.btns{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:12px}
button{font:inherit;padding:9px 12px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--ink);cursor:pointer}
button:hover:not(:disabled){border-color:var(--accent)}
button:disabled{opacity:.4;cursor:default}
button.primary{background:var(--accent);border-color:var(--accent);color:#fff}
button.stand{background:#c62828;border-color:#c62828;color:#fff;font-weight:750;width:100%;margin-top:10px;padding:12px;letter-spacing:.04em}
input{font:inherit;padding:8px 10px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--ink);min-width:0}
.row{display:flex;gap:8px}.row input{flex:1}
.count{font-size:.78rem;color:var(--muted);text-align:right;margin-top:3px}
.replies div{font-size:.88rem;padding:6px 10px;border-radius:8px;background:var(--bg);margin-top:8px;border-left:3px solid var(--accent)}
.log{max-height:300px;overflow-y:auto;font:12.5px/1.45 ui-monospace,SFMono-Regular,Menlo,monospace}
.log div{padding:3px 0;border-bottom:1px dashed var(--line);overflow-wrap:anywhere}
.log .t{color:var(--muted);margin-right:6px}.log .out{color:var(--accent)}.log .dm{color:var(--h3)}
.log .meta{color:var(--muted)}
.nets a{display:flex;justify-content:space-between;padding:4px 0;text-decoration:none;border-bottom:1px solid var(--line)}
.nets a span{color:var(--muted)}
.tiles{margin:0 0 12px}
#map{height:56vh;min-height:320px}
.fitbtn{background:#fff;color:#222;border:0;border-radius:4px;padding:4px 8px;font:12px system-ui;box-shadow:0 1px 4px rgba(0,0,0,.3);cursor:pointer}
.public .control-only{display:none!important}
.hint{font-size:.85rem;color:var(--muted);margin:6px 0 0}
.radio-down{background:#c62828;color:#fff;border-radius:12px;padding:10px 14px;margin-bottom:14px;line-height:1.4}
.radio-down b{display:block;font-size:1rem}
.rdot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:6px;vertical-align:1px;background:var(--h0)}
.rdot.down{background:#c62828}
code{font-size:.85em;background:var(--bg);padding:1px 4px;border-radius:4px}
"""

BODY = """
<div class="top">
  <h1 id="title">Mesh Net</h1>
  <span class="badge control-only" id="node"></span>
  <span class="badge control-only" id="chan"></span>
  <span class="badge" id="mode"></span>
  <span class="badge"><span class="live" id="live"></span><span id="livetxt">connecting…</span></span>
</div>
<div class="radio-down control-only" id="radiodown" hidden></div>
<div class="layout">
  <aside class="control-only">
    <div class="panel">
      <div class="phase idle" id="phase">…</div>
      <div class="sub" id="phasesub"></div>
      <div class="btns">
        <button class="primary" id="b-open">Open net</button>
        <button id="b-traffic">Close check-ins</button>
        <button id="b-close">Close net</button>
        <button id="b-arm">Arm</button>
      </div>
      <button class="stand" id="b-stand" title="Stop transmitting immediately and disarm">STAND DOWN</button>
      <div class="replies" id="replies"></div>
    </div>
    <div class="panel">
      <h2>Say on channel</h2>
      <div class="row"><input id="say" autocomplete="off" placeholder="Next up: W0XYZ with traffic"><button id="b-say">Send</button></div>
      <div class="count" id="saycount"></div>
      <h2 style="margin-top:12px">Relayed check-in</h2>
      <div class="row"><input id="relay" autocomplete="off" placeholder="CALL note, e.g. N0GHI via phone"><button id="b-relay">Add</button></div>
    </div>
    <div class="panel" id="simpanel" hidden>
      <h2>Simulator</h2>
      <div class="row"><input id="sim" autocomplete="off" placeholder="K0ABC Pat: K0ABC Pat EM29 TFC"><button id="b-sim">Inject</button></div>
      <p class="hint">Type as another station (<code>Name: text</code>), or <code>/down Hilltop East</code> to knock out a repeater.</p>
    </div>
    <div class="panel"><h2>Channel</h2><div class="log" id="log"></div></div>
    <div class="panel"><h2>Past nets</h2><div class="nets" id="nets"></div></div>
  </aside>
  <section>
    <div class="panel public-only" id="pubstatus" style="display:none">
      <div class="phase idle" id="pphase">…</div><div class="sub" id="pphasesub"></div>
    </div>
    <div class="tiles" id="tiles"></div>
    <div id="map" style="position:relative"></div>
    <section><h2 id="cihead">Check-ins</h2><div class="card"><table><thead><tr><th>Time</th><th>Station</th>
      <th class="num">Hops</th><th class="num">SNR</th><th class="num">Paths</th><th>Via</th><th>Check-in</th></tr></thead>
      <tbody id="cirows"></tbody></table></div></section>
    <section class="public-only" id="pubnets" style="display:none"><h2>Recent nets</h2><div class="card nets" style="padding:6px 14px" id="pnets"></div></section>
  </section>
</div>
"""

LIVE_JS = """
const MODE = CONFIG.mode, T = new URLSearchParams(location.search).get('t') || '';
const $ = id => document.getElementById(id);
const groups = newGroups();
legend(NET_LEGEND);
let S = null, skew = 0, userMoved = false, fitKey = '';
const FitBtn = L.Control.extend({onAdd() { const b = L.DomUtil.create('button', 'fitbtn'); b.textContent = 'Fit';
  b.onclick = e => { L.DomEvent.stop(e); userMoved = false; fit(); }; return b; }});
new FitBtn({position: 'topleft'}).addTo(map);
map.on('dragstart', () => userMoved = true);
map.getContainer().addEventListener('wheel', () => userMoved = true, {passive: true});
if (MODE === 'public') {
  document.body.classList.add('public');
  document.querySelectorAll('.public-only').forEach(e => e.style.display = '');
}

const mmss = s => { s = Math.max(0, Math.round(s)); return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`; };
const fmtTime = t => new Date(t * 1000).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'});
const fmtWhen = t => new Date(t * 1000).toLocaleString([], {weekday: 'short', month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit'});
const tile = (v, l) => `<div class="tile"><b>${esc(v)}</b><span>${esc(l)}</span></div>`;
const HOPV = ['--h0','--h1','--h2','--h3','--h4'];
const dot = h => `<span class="dot" style="background:var(${h == null ? '--none' : HOPV[Math.min(h, 4)]})"></span>`;
const PHASE = {idle: 'IDLE', checkin: 'CHECK-INS OPEN', traffic: 'TRAFFIC'};

function phaseInfo() {
  const now = Date.now() / 1000 - skew;
  if (S.phase === 'idle') {
    if (S.armed_for) return ['armed', 'ARMED', `Net opens ${fmtWhen(S.armed_for)}`];
    return ['idle', MODE === 'public' ? 'NO NET IN PROGRESS' : 'IDLE',
            S.schedule ? `Scheduled ${S.schedule}` + (MODE === 'public' ? '' : ' · not armed') : 'Open the net by command'];
  }
  const bits = [`Net #${S.net_id}`, `running ${mmss(now - S.opened_at)}`];
  if (S.phase_ends) bits.push(`${S.phase === 'checkin' ? 'check-ins close' : 'closes'} in ${mmss(S.phase_ends - now)}`);
  if (MODE !== 'public' && S.pending_acks && S.pending_acks.length) bits.push(`${S.pending_acks.length} awaiting ACK`);
  return [S.phase, PHASE[S.phase], bits.join(' · ')];
}

function renderClock() {
  if (!S) return;
  const [cls, label, sub] = phaseInfo();
  for (const [p, s] of [['phase', 'phasesub'], ['pphase', 'pphasesub']]) {
    $(p).className = 'phase ' + cls; $(p).textContent = label; $(s).textContent = sub;
  }
}
setInterval(renderClock, 1000);

function rowsHtml(list, live) {
  return list.map(c => {
    const flags = [['TFC', c.traffic], ['late', c.late], ['relay', c.source === 'relay']].filter(f => f[1])
      .map(f => `<span class="flag">${f[0]}</span>`).join('');
    const via = c.routes.length ? c.routes.map(r => esc(r.replaceAll(' > ', ' → '))).join('<br>')
      : (c.hops === 0 ? 'direct' : (c.hops != null ? `${c.hops} hops, route not captured` : '–'));
    return `<tr><td>${esc(c.time)}</td><td>${esc(c.station)}${flags}</td><td class="num">${dot(c.hops)}${c.hops ?? '–'}</td>
      <td class="num">${c.snr == null ? '–' : c.snr.toFixed(1)}</td><td class="num">${c.path_count || '–'}</td>
      <td class="wrap">${via}</td><td class="wrap">${esc(c.text || '')}</td></tr>`;
  }).join('') || `<tr><td colspan="7" class="sub">${live ? 'Waiting for check-ins…' : 'No check-ins.'}</td></tr>`;
}

function render() {
  const live = S.phase !== 'idle';
  $('title').textContent = S.net_name;
  document.title = `${S.net_name} · ${live ? PHASE[S.phase] : 'live'}`;
  $('mode').textContent = `${S.mode} mode`;
  if (MODE === 'control') {
    const up = S.radio.connected;
    $('node').innerHTML = `<span class="rdot${up ? '' : ' down'}"></span>${esc(S.bot.name || 'radio')}`;
    $('radiodown').hidden = up;
    if (!up) $('radiodown').innerHTML = `<b>Radio not connected. Nothing can be sent until it is.</b>${esc(S.radio.status)}`;
    $('chan').textContent = `ch ${S.channel.idx} · ${S.channel.name}`;
    $('b-open').disabled = live || !up;
    $('b-say').disabled = !up;
    $('b-traffic').disabled = S.phase !== 'checkin';
    $('b-close').disabled = !live;
    $('b-arm').disabled = live || !S.schedule;
    $('b-arm').textContent = S.armed_for ? 'Disarm' : 'Arm';
    $('saycount').textContent = `${$('say').value.length}/${S.max_msg_len}`;
    $('say').maxLength = S.max_msg_len;
    $('simpanel').hidden = !S.sim;
    $('replies').innerHTML = S.replies.slice(-3).reverse().map(r => `<div>${esc(r.text)}</div>`).join('');
    const log = $('log'), atBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 30;
    log.innerHTML = S.log.map(e => {
      const cls = e.dir === 'out' ? 'out' : (e.dir.startsWith('dm') ? 'dm' : '');
      const who = e.dir === 'dm-in' ? `DM from ${e.who}` : e.dir === 'dm-out' ? `DM to ${e.who}` : e.who;
      const meta = e.hops != null ? ` <span class="meta">(${e.hops} hops${e.snr != null ? ', SNR ' + e.snr : ''})</span>` : '';
      return `<div class="${cls}"><span class="t">${fmtTime(e.at)}</span>${esc(who)}: ${esc(e.text)}${meta}</div>`;
    }).join('') || '<div class="meta">Nothing heard on the net channel yet.</div>';
    if (atBottom) log.scrollTop = log.scrollHeight;
  }
  const nets = S.nets.map(n => `<a href="${CONFIG.reports}${n.file}${MODE === 'control' ? '?t=' + encodeURIComponent(T) : ''}" target="_blank">
    #${n.id} ${esc(n.date)}<span>${n.checkins} check-ins${n.status !== 'closed' ? ' · ' + esc(n.status) : ''}</span></a>`).join('')
    || '<span class="sub">No nets yet.</span>';
  $('nets').innerHTML = nets; $('pnets').innerHTML = nets;

  const A = MODE === 'control' && !live && S.activity ? S.activity : null;
  if (A) {
    $('cihead').textContent = `Heard on ${S.channel.name || 'the net channel'} · no net open (last ${A.minutes} min)`;
    const hv = A.checkins.map(c => c.hops).filter(h => h != null);
    $('tiles').innerHTML = [tile(A.checkins.length, 'messages heard'),
      tile(A.checkins.filter(c => c.lat != null).length, 'on the map'),
      tile(hv.length ? (hv.reduce((a, b) => a + b, 0) / hv.length).toFixed(1) : '–', 'average hops'),
      tile(hv.length ? Math.max(...hv) : '–', 'most hops'),
      tile(A.checkins.filter(c => c.path_count >= 2).length, 'heard via 2+ paths'),
      tile(A.repeaters.length, 'repeaters used')].join('');
    $('cirows').innerHTML = rowsHtml(A.checkins, false);
    drawNet(A, groups);
    const key = `act:${A.checkins.length}:${A.checkins.reduce((n, c) => n + c.path_count, 0)}`;
    if (!userMoved && key !== fitKey) { fitKey = key; fit(); }
    renderClock(); return;
  }
  const R = S.report;
  if (!R) { $('tiles').innerHTML = ''; $('cirows').innerHTML = ''; $('cihead').textContent = 'Check-ins';
            drawNet({checkins: [], missing_regulars: [], repeaters: [], bot: S.bot}, groups);
            if (!userMoved) fit('No net yet'); renderClock(); return; }
  const st = R.stats;
  $('cihead').textContent = live ? `Check-ins · net #${R.net.id} (live)` : `Check-ins · last net #${R.net.id}, ${R.net.date}`;
  $('tiles').innerHTML = [tile(st.checkins, 'check-ins'), tile(st.avg_hops ?? '–', 'average hops'),
    tile(st.max_hops ?? '–', 'most hops'), tile(st.receptions ? `${st.multi_path}/${st.checkins}` : '–', 'heard via 2+ paths'),
    tile(st.traffic, 'with traffic'), tile(R.missing_regulars.length, 'regulars missing')].join('');
  $('cirows').innerHTML = rowsHtml(R.checkins, live);
  drawNet(R, groups);
  const key = `${R.net.id}:${R.checkins.length}`;
  if (!userMoved && key !== fitKey) { fitKey = key; fit(live ? 'Waiting for located check-ins' : undefined); }
  renderClock();
}

function setLive(on, text) { $('live').className = 'live' + (on ? ' on' : ''); $('livetxt').textContent = text; }
// The control panel streams fresh server time; a public snapshot's time is when it was written.
function accept(data) { S = data; skew = MODE === 'public' ? 0 : Date.now() / 1000 - S.now; render(); }

if (MODE === 'control') {
  const es = new EventSource('/api/events?t=' + encodeURIComponent(T));
  es.onmessage = e => accept(JSON.parse(e.data));
  es.onopen = () => setLive(true, 'panel live');
  es.onerror = () => setLive(false, 'reconnecting…');
  async function post(path, body) {
    const r = await fetch(path, {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Netbot-Token': T},
                                 body: JSON.stringify(body)});
    if (!r.ok) alert(`netbot: ${r.status} ${await r.text()}`);
  }
  const cmd = text => post('/api/command', {text});
  $('b-open').onclick = () => confirm(`Open the net? This transmits the preamble on ${S.channel.name} as ${S.bot.name}.`) && cmd('!open');
  $('b-traffic').onclick = () => cmd('!traffic');
  $('b-close').onclick = () => confirm('Close the net and write the report?') && cmd('!close');
  $('b-arm').onclick = () => cmd(S.armed_for ? '!disarm' : '!arm');
  $('b-stand').onclick = () => cmd('!standdown');
  const send = (input, prefix) => { const v = $(input).value.trim(); if (!v) return; cmd(prefix + v); $(input).value = ''; render(); };
  $('b-say').onclick = () => send('say', '!say ');
  $('b-relay').onclick = () => send('relay', '!add ');
  $('b-sim').onclick = () => { const v = $('sim').value.trim(); if (v) { post('/api/sim', {line: v}); $('sim').value = ''; } };
  for (const [i, b] of [['say', 'b-say'], ['relay', 'b-relay'], ['sim', 'b-sim']])
    $(i).addEventListener('keydown', e => { if (e.key === 'Enter') $(b).click(); });
  $('say').addEventListener('input', () => S && ($('saycount').textContent = `${$('say').value.length}/${S.max_msg_len}`));
} else {
  async function poll() {
    try {
      const r = await fetch('live.json?_=' + Date.now(), {cache: 'no-store'});
      if (!r.ok) throw new Error(r.status);
      accept(await r.json());
      const age = Date.now() / 1000 - S.written_at;
      setLive(age < 3 * CONFIG.interval, S.phase === 'idle' ? `updated ${fmtTime(S.written_at)}` : (age < 3 * CONFIG.interval ? 'live' : 'stale'));
    } catch (e) { setLive(false, 'no live data'); }
    setTimeout(poll, (S && S.phase !== 'idle' ? 15 : 60) * 1000);
  }
  poll();
}
"""


def render_live_html(mode: str, title: str, reports_prefix: str, interval: float = 30) -> str:
    cfg = json.dumps({"mode": mode, "reports": reports_prefix, "interval": interval})
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(title)}</title>
<link rel="stylesheet" href="{LEAFLET}/leaflet.css">
<style>{CSS}{LIVE_CSS}</style></head>
<body><main>{BODY}</main>
<script src="{LEAFLET}/leaflet.js"></script>
<script>const CONFIG = {cfg};{MAP_JS}{LIVE_JS}</script>
</body></html>
"""
