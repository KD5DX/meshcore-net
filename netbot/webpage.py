"""Static HTML pages (Leaflet + OpenStreetMap) for one net and for cumulative coverage.

The pages are self-contained apart from Leaflet and map tiles from public CDNs, so the
report folder can be copied to any web host, GitHub Pages, or opened from disk.
"""

from __future__ import annotations

import json
from html import escape

LEAFLET = "https://unpkg.com/leaflet@1.9.4/dist"

CSS = """
:root{--bg:#f6f7f9;--card:#fff;--ink:#1c2430;--muted:#5d6876;--line:#dde2e8;--accent:#1f6feb;
--h0:#1a7f37;--h1:#57a63b;--h2:#c9a227;--h3:#e0731b;--h4:#c62828;--none:#8a8f98}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]){--bg:#0f141a;--card:#171e26;--ink:#e6ebf1;
--muted:#9aa6b4;--line:#2a3440;--accent:#58a6ff}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:15px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
main{max-width:1100px;margin:0 auto;padding:20px 16px 48px}
header h1{font-size:1.5rem;margin:0 0 2px}header p{margin:0;color:var(--muted)}
a{color:var(--accent)}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px;margin:18px 0}
.tile{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 12px}
.tile b{display:block;font-size:1.45rem;line-height:1.2}.tile span{color:var(--muted);font-size:.85rem}
#map{height:62vh;min-height:340px;border-radius:10px;border:1px solid var(--line)}
section{margin-top:26px}h2{font-size:1.1rem;margin:0 0 8px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:4px 0;overflow-x:auto}
table{border-collapse:collapse;width:100%;font-size:.9rem}th,td{text-align:left;padding:6px 12px;
border-bottom:1px solid var(--line);white-space:nowrap}td.wrap{white-space:normal;min-width:180px}
tr:last-child td{border-bottom:0}th{color:var(--muted);font-weight:600}
.num{text-align:right;font-variant-numeric:tabular-nums}
.dot{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:6px;vertical-align:-1px}
.flag{font-size:.75rem;border:1px solid var(--line);border-radius:4px;padding:0 4px;margin-left:4px;color:var(--muted)}
.callouts{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:10px}
.callouts .card{padding:10px 14px}.callouts h3{margin:0 0 4px;font-size:.95rem}.callouts p{margin:0;color:var(--muted)}
.notes{color:var(--muted);font-size:.85rem;margin-top:24px}
.legend{background:#fff;color:#222;padding:8px 10px;border-radius:8px;font:12px/1.5 system-ui,sans-serif;
box-shadow:0 1px 4px rgba(0,0,0,.3)}.legend i{display:inline-block;width:10px;height:10px;border-radius:50%;
margin-right:6px;vertical-align:-1px}
.rpt{width:14px;height:14px;transform:rotate(45deg);background:#334;border:2px solid #fff;box-shadow:0 0 2px #000}
.rpt.quiet{background:#c62828}.rpt.idle{background:#9aa}
.bot{font-size:22px;line-height:22px;color:#1f6feb;text-shadow:0 0 3px #fff,0 0 3px #fff}
.empty{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;z-index:500;
color:#333;background:rgba(255,255,255,.6);font-weight:600;pointer-events:none}
"""

MAP_JS = """
const css = getComputedStyle(document.documentElement);
const HOP = ['--h0','--h1','--h2','--h3','--h4'].map(v => css.getPropertyValue(v).trim());
const hopColor = h => h == null ? css.getPropertyValue('--none').trim() : HOP[Math.min(h, HOP.length - 1)];
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const map = L.map('map', {scrollWheelZoom: false});
L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {maxZoom: 18,
  attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'}).addTo(map);
const bounds = [];  // what the map zooms to: stations, paths and the bot (not every repeater in range)
const add = (layer, latlng) => { if (latlng && latlng[0] != null) bounds.push(latlng); return layer; };
function repeaterMarker(r, extra) {
  const cls = r.quiet ? 'rpt quiet' : (r.checkins ? 'rpt' : 'rpt idle');
  return L.marker([r.lat, r.lon], {icon: L.divIcon({className: '', html: `<div class="${cls}"></div>`,
    iconSize: [14, 14], iconAnchor: [7, 7]})}).bindPopup(`<b>${esc(r.name)}</b><br>repeater${extra || ''}`);
}
function botMarker(b) {
  if (!b || b.lat == null) return null;
  return add(L.marker([b.lat, b.lon], {icon: L.divIcon({className: '', html: '<div class="bot">&#9733;</div>',
    iconSize: [22, 22], iconAnchor: [11, 11]})}).bindPopup(`<b>${esc(b.name || 'Net bot')}</b><br>net bot node (listening post)`), [b.lat, b.lon]);
}
function legend(extra) {
  const c = L.control({position: 'bottomright'});
  c.onAdd = () => { const d = L.DomUtil.create('div', 'legend');
    d.innerHTML = ['direct', '1 hop', '2 hops', '3 hops', '4+ hops'].map((t, i) => `<i style="background:${HOP[i]}"></i>${t}`).join('<br>')
      + '<br><i style="background:#334;border-radius:0;transform:rotate(45deg)"></i>repeater' + (extra || '');
    return d; };
  c.addTo(map);
}
function newGroups() {
  const g = {paths: L.layerGroup(), repeaters: L.layerGroup(), stations: L.layerGroup(), missing: L.layerGroup()};
  Object.values(g).forEach(x => x.addTo(map));
  L.control.layers(null, {'Paths': g.paths, 'Stations': g.stations, 'Missing regulars': g.missing,
    'Repeaters': g.repeaters}, {collapsed: true}).addTo(map);
  return g;
}
function drawNet(D, g) {
  Object.values(g).forEach(x => x.clearLayers());
  bounds.length = 0;
  for (const c of D.checkins) {
    for (const p of c.paths) {
      if (p.points.length < 2) continue;
      L.polyline(p.points, {color: hopColor(p.hops), weight: 3, opacity: .75, dashArray: p.complete ? null : '6 6'})
        .bindTooltip(`${esc(c.station)} &rarr; ${esc(p.observer)}: ${p.hops} hop(s)` + (p.complete ? '' : ' (partly unknown)'))
        .addTo(g.paths);
      p.points.forEach(pt => bounds.push(pt));
    }
    if (c.lat == null) continue;
    const via = c.routes.length ? c.routes.map(r => esc(r.replaceAll(' > ', ' → '))).join('<br>') : (c.hops === 0 ? 'direct' : 'unknown');
    add(L.circleMarker([c.lat, c.lon], {radius: 8, color: '#1b1f24', weight: 1.5, fillColor: hopColor(c.hops), fillOpacity: .92})
      .bindPopup(`<b>${esc(c.station)}</b> ${esc(c.node_name && c.node_name !== c.station ? '(' + c.node_name + ')' : '')}<br>
        ${esc(c.time)} &middot; ${c.hops ?? '?'} hop(s) &middot; SNR ${c.snr ?? '?'}<br>${via}<br>
        ${c.path_count} path(s) heard &middot; location from ${esc(c.loc_source)}<br><i>${esc(c.text)}</i>`), [c.lat, c.lon])
      .addTo(g.stations);
  }
  for (const m of D.missing_regulars) {
    if (m.lat == null) continue;
    add(L.circleMarker([m.lat, m.lon], {radius: 7, color: '#6b7280', weight: 2, dashArray: '3 3', fillOpacity: .15})
      .bindPopup(`<b>${esc(m.station)}</b><br>regular, not heard tonight<br>last check-in ${esc(m.last_seen)}`), [m.lat, m.lon])
      .addTo(g.missing);
  }
  for (const r of D.repeaters) repeaterMarker(r, `<br>${r.checkins} check-in(s) routed through it`
    + (r.quiet ? '<br><b>quiet tonight</b> (used in recent nets)' : '')).addTo(g.repeaters);
  const b = botMarker(D.bot); if (b) b.addTo(g.repeaters);
}
const NET_LEGEND = '<br><i style="border:2px dashed #6b7280"></i>missing regular<br><span style="color:#1f6feb">&#9733;</span> net bot';
function fit(emptyText) {
  const m = document.getElementById('map');
  m.querySelectorAll('.empty').forEach(e => e.remove());
  if (bounds.length) map.fitBounds(bounds, {padding: [30, 30], maxZoom: 13});
  else { if (!map._loaded) map.setView([39.5, -98.35], 4);
    const e = document.createElement('div'); e.className = 'empty'; e.textContent = emptyText || 'No located stations yet';
    m.appendChild(e); }
}
"""

NET_JS = """
const D = JSON.parse(document.getElementById('data').textContent);
drawNet(D, newGroups());
legend(NET_LEGEND);
fit();
"""

INDEX_JS = """
const D = JSON.parse(document.getElementById('data').textContent);
const max = Math.max(1, ...D.links.map(l => l.count));
for (const l of D.links) L.polyline([l.a, l.b], {color: '#1f6feb', weight: 1.5 + 5 * l.count / max, opacity: .55})
  .bindTooltip(`link used by ${l.count} check-in path(s)`).addTo(map);
for (const r of D.repeaters) repeaterMarker(r, `<br>${r.checkins} check-in(s) routed in recent nets`).addTo(map);
for (const s of D.stations) {
  if (s.lat == null) continue;
  add(L.circleMarker([s.lat, s.lon], {radius: 5 + Math.min(6, s.nets), color: '#1b1f24', weight: 1.5,
    fillColor: hopColor(s.best_hops), fillOpacity: .9})
    .bindPopup(`<b>${esc(s.station)}</b><br>${s.nets} of last ${D.considered} nets<br>best ${s.best_hops ?? '?'} hop(s)`),
    [s.lat, s.lon]).addTo(map);
}
const b = botMarker(D.bot); if (b) b.addTo(map);
legend('<br>circle size = nets attended<br>line width = how often a link is used');
fit();
"""


def _page(title: str, subtitle: str, body: str, data: dict, script: str) -> str:
    blob = json.dumps(data, separators=(",", ":")).replace("<", "\\u003c")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(title)}</title>
<link rel="stylesheet" href="{LEAFLET}/leaflet.css">
<style>{CSS}</style></head>
<body><main>
<header><h1>{escape(title)}</h1><p>{subtitle}</p></header>
{body}
</main>
<script id="data" type="application/json">{blob}</script>
<script src="{LEAFLET}/leaflet.js"></script>
<script>{MAP_JS}{script}</script>
</body></html>
"""


def _tile(value, label: str) -> str:
    return f'<div class="tile"><b>{escape(str(value))}</b><span>{escape(label)}</span></div>'


def _v(v, spec: str = "") -> str:
    return "–" if v is None else format(v, spec)


HOP_VARS = ["--h0", "--h1", "--h2", "--h3", "--h4"]


def _hopdot(h) -> str:
    var = "--none" if h is None else HOP_VARS[min(h, 4)]
    return f'<span class="dot" style="background:var({var})"></span>'


def render_net_html(rep: dict) -> str:
    n, s = rep["net"], rep["stats"]
    title = f"{n['name']} · Net #{n['id']}"
    when = f"{n['start']}–{n['end']}" if n["end"] else n["start"]
    status = "" if n["status"] == "closed" else f" · status: {escape(n['status'])}"
    subtitle = f'{escape(when)} · {escape(n["mode"])} mode{status} · <a href="index.html">all nets &amp; coverage</a>'

    tiles = "".join([
        _tile(s["checkins"], "check-ins"),
        _tile(_v(s["avg_hops"]), "average hops"),
        _tile(_v(s["max_hops"]), "most hops"),
        _tile(f"{s['multi_path']}/{s['checkins']}" if s["receptions"] else "–", "heard via 2+ paths"),
        _tile(len(rep["missing_regulars"]), "regulars missing"),
        _tile(len(rep["new_stations"]), "new stations"),
    ])

    callouts = []
    if rep["missing_regulars"]:
        callouts.append(("Missing regulars", ", ".join(m["station"] for m in rep["missing_regulars"])))
    if rep["quiet_repeaters"]:
        callouts.append(("Quiet repeaters", ", ".join(q["name"] for q in rep["quiet_repeaters"])
                         + " carried check-ins in recent nets but none tonight."))
    if rep["new_stations"]:
        callouts.append(("New stations", ", ".join(rep["new_stations"])))
    if rep["bot_echo"]:
        callouts.append(("Bot announcements repeated by", ", ".join(rep["bot_echo"])))
    unlocated = [c["station"] for c in rep["checkins"] if c["lat"] is None]
    if unlocated:
        callouts.append(("Not on the map", ", ".join(unlocated)
                         + ". Add a grid square to the check-in or share position in adverts."))
    callout_html = "".join(f'<div class="card"><h3>{escape(t)}</h3><p>{escape(b)}</p></div>' for t, b in callouts)

    rows = []
    for c in rep["checkins"]:
        flags = "".join(f'<span class="flag">{f}</span>' for f, on in
                        (("TFC", c["traffic"]), ("late", c["late"]), ("relay", c["source"] == "relay")) if on)
        via = "<br>".join(escape(r.replace(" > ", " → ")) for r in c["routes"]) or ("direct" if c["hops"] == 0 else "–")
        rows.append(f"<tr><td>{escape(c['time'])}</td><td>{escape(c['station'])}{flags}</td>"
                    f"<td class='num'>{_hopdot(c['hops'])}{_v(c['hops'])}</td><td class='num'>{_v(c['snr'], '.1f')}</td>"
                    f"<td class='num'>{c['path_count'] or '–'}</td><td class='wrap'>{via}</td>"
                    f"<td class='wrap'>{escape(c['text'] or '')}</td></tr>")
    checkin_table = ("<table><thead><tr><th>Time</th><th>Station</th><th class='num'>Hops</th><th class='num'>SNR</th>"
                     "<th class='num'>Paths</th><th>Via</th><th>Check-in</th></tr></thead><tbody>"
                     + "".join(rows) + "</tbody></table>")

    body = f'<div class="tiles">{tiles}</div><div id="map" style="position:relative"></div>'
    if callout_html:
        body += f'<section><div class="callouts">{callout_html}</div></section>'
    body += f'<section><h2>Check-ins</h2><div class="card">{checkin_table}</div></section>'
    if rep["messages"]:
        mrows = "".join(f"<tr><td>{escape(m['time'])}</td><td>{escape(m['station'])}</td><td>{escape(m['kind'])}</td>"
                        f"<td class='wrap'>{escape(m['text'])}</td></tr>" for m in rep["messages"])
        body += (f"<section><h2>Traffic &amp; comments</h2><div class='card'><table><thead><tr><th>Time</th>"
                 f"<th>Station</th><th>Kind</th><th>Text</th></tr></thead><tbody>{mrows}</tbody></table></div></section>")
    if rep["repeater_use"]:
        rrows = "".join(f"<tr><td>{escape(r['name'])}</td><td class='num'>{r['checkins']}</td></tr>"
                        for r in rep["repeater_use"])
        body += (f"<section><h2>Repeaters used</h2><div class='card'><table><thead><tr><th>Repeater</th>"
                 f"<th class='num'>Check-ins routed</th></tr></thead><tbody>{rrows}</tbody></table></div></section>")
    body += '<p class="notes">' + "<br>".join(escape(x) for x in rep["notes"]) + "</p>"
    return _page(title, subtitle, body, rep, NET_JS)


def render_index_html(idx: dict) -> str:
    title = f"{idx['title']} · Coverage"
    subtitle = (f"Where check-ins came from and which links carried them, last {idx['considered']} nets. "
                "Gaps between stations and repeaters are candidate dead zones.")
    rows = "".join(
        f"<tr><td><a href='net-{n['id']:04d}.html'>#{n['id']}</a></td><td>{escape(n['date'])}</td>"
        f"<td class='num'>{n['checkins']}</td><td class='num'>{_v(n['avg_hops'])}</td><td>{escape(n['status'])}</td></tr>"
        for n in idx["nets"])
    body = ('<div id="map" style="position:relative;margin-top:18px"></div>'
            "<section><h2>Nets</h2><div class='card'><table><thead><tr><th>Net</th><th>Date</th>"
            "<th class='num'>Check-ins</th><th class='num'>Avg hops</th><th>Status</th></tr></thead>"
            f"<tbody>{rows}</tbody></table></div></section>")
    return _page(title, escape(subtitle), body, idx, INDEX_JS)
