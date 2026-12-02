/* The panel's map: where each check-in came from and the path its copies took, coloured by
   how many repeaters they crossed, as on the club website's net report; and with no net open,
   the paths heard in the last hour.

   It is on its own, so that it can fail alone: if Leaflet did not load, or anything here
   throws, the Map tab says so and the other tabs carry on (panel.js calls it inside a guard
   too). The street tiles need the internet; without them the dots and lines still draw on a
   blank background. Everything in a popup came over the air, so it is set as text, never as
   markup. */
"use strict";

(() => {
  // The website's hop tones (mcarc src/utils/mesh-display.ts HOP_TONES).
  const TONES = [
    { label: "Heard direct", fill: "#166534", mark: "0" },
    { label: "1 hop", fill: "#1a2744", mark: "1" },
    { label: "2 hops", fill: "#805814", mark: "2" },
    { label: "3 or more hops", fill: "#9f1239", mark: "3+" },
    { label: "Hops not known", fill: "#4a6a9e", mark: "?" },
  ];
  const tone = (hops) => (hops === null || hops === undefined ? TONES[4] : TONES[Math.min(Math.max(hops, 0), 3)]);
  const CASTROVILLE = [29.3458, -98.8781];
  const TILES = "https://tile.openstreetmap.org/{z}/{x}/{y}.png";

  const $ = (id) => document.getElementById(id);
  let map = null;
  let layer = null;
  let drawn = "";
  let fitted = false;
  let broken = null;

  function status(text) {
    const s = $("map-status");
    s.textContent = text || "";
    s.hidden = !text;
  }

  function fail(error) {
    broken = error;
    status("The map is unavailable here. The Net and Channel tabs have everything it would show.");
    try { console.error("panel map:", error); } catch (e) { /* nothing more to do */ }
  }

  function legend() {
    const list = $("map-legend");
    list.replaceChildren();
    for (const t of TONES.slice(0, 4)) {
      const item = document.createElement("li");
      const dot = document.createElement("span");
      dot.className = "map-dot";
      dot.style.background = t.fill;
      dot.textContent = t.mark;
      item.append(dot, t.label);
      list.append(item);
    }
    const item = document.createElement("li");
    const diamond = document.createElement("span");
    diamond.className = "map-repeater map-repeater-small";
    item.append(diamond, "Repeater");
    list.append(item);
  }

  function init() {
    if (map) return;
    if (!window.L) throw new Error("Leaflet did not load");
    map = L.map("map", { zoomControl: true, attributionControl: true }).setView(CASTROVILLE, 10);
    L.tileLayer(TILES, {
      maxZoom: 18,
      attribution: "© OpenStreetMap contributors",
      referrerPolicy: "strict-origin-when-cross-origin", // OSM's tile policy wants a Referer
    }).addTo(map);
    layer = L.layerGroup().addTo(map);
    legend();
  }

  /** Text-only popup content. */
  function popup(lines) {
    const box = document.createElement("div");
    box.className = "map-popup";
    lines.forEach((line, i) => {
      const p = document.createElement("div");
      p.textContent = line;
      if (i === 0) p.className = "map-popup-title";
      box.append(p);
    });
    return box;
  }

  function dotIcon(t, small) {
    const el = document.createElement("div");
    el.className = small ? "map-dot map-dot-small" : "map-dot";
    el.style.background = t.fill;
    el.textContent = small ? "" : t.mark;
    const size = small ? 14 : 26;
    return L.divIcon({ className: "", html: el, iconSize: [size, size], iconAnchor: [size / 2, size / 2] });
  }

  function repeaterIcon() {
    const el = document.createElement("div");
    el.className = "map-repeater";
    return L.divIcon({ className: "", html: el, iconSize: [16, 16], iconAnchor: [8, 8] });
  }

  const placed = (p) => p && typeof p.lat === "number" && typeof p.lon === "number";

  /** Stations on the same spot, fanned out so each dot can be seen. */
  function spread(entries) {
    const groups = new Map();
    for (const e of entries) {
      const key = `${e.loc.lat},${e.loc.lon}`;
      groups.set(key, [...(groups.get(key) || []), e]);
    }
    const out = new Map();
    for (const group of groups.values()) {
      group.forEach((e, i) => {
        const { lat, lon } = e.loc;
        if (group.length === 1) return out.set(e.msg, [lat, lon]);
        const angle = (2 * Math.PI * i) / group.length;
        const r = 0.004; // about 450 m
        out.set(e.msg, [lat + r * Math.sin(angle), lon + (r * Math.cos(angle)) / Math.cos((lat * Math.PI) / 180)]);
      });
    }
    return out;
  }

  /** A path from ``start`` through each hop placed; a hop not placed, or only probably, dashes
   *  the segment across it. Returns the repeaters it went through. */
  function path(start, via, t, light, bounds) {
    const carried = [];
    let prev = start;
    let gap = !start;
    for (const hop of via || []) {
      const p = placed(hop) ? [hop.lat, hop.lon] : null;
      if (!p || hop.ambiguous) gap = true;
      if (!p) continue;
      carried.push(hop);
      bounds.push(p);
      if (prev) {
        L.polyline([prev, p], {
          color: t.fill, weight: light ? 2 : 3, opacity: light ? 0.55 : 0.85,
          dashArray: gap ? "6 7" : undefined, interactive: false,
        }).addTo(layer);
      }
      prev = p;
      gap = !!hop.ambiguous;
    }
    return carried;
  }

  function draw(state) {
    const net = state && state.net;
    const roster = net ? net.roster : [];
    const heard = (state && state.heard) || [];
    const signature = JSON.stringify([roster.map((r) => [r.msg, r.loc, r.hops, r.paths]), heard.map((h) => h.msg + h.via.length)]);
    if (signature === drawn) return;
    drawn = signature;
    layer.clearLayers();
    const bounds = [];
    const repeaters = new Map();
    const count = (hops) => { for (const h of hops) {
      const key = h.name || h.hash;
      const r = repeaters.get(key) || { hop: h, copies: 0 };
      r.copies += 1;
      repeaters.set(key, r);
    } };

    for (const copy of heard) { // with no net open: the last hour, drawn lighter
      const t = tone(copy.hops);
      const start = copy.start;
      if (start) bounds.push(start);
      count(path(start, copy.via, t, true, bounds));
      if (start) {
        L.marker(start, { icon: dotIcon(t, true), keyboard: false })
          .bindPopup(popup([copy.sender || "Unknown sender", `Heard ${hopsText(copy.hops)}, no net open`]))
          .addTo(layer);
      }
    }

    const located = roster.filter((r) => placed(r.loc));
    const at = spread(located);
    for (const entry of roster) {
      const t = tone(entry.hops);
      const start = at.get(entry.msg) || null;
      if (start) bounds.push(start);
      // Each copy's line in the tone of the hops it crossed: a check-in heard direct can also have
      // come round through two repeaters, and that line is not "direct".
      for (const copy of entry.paths || []) count(path(start, copy.via, tone((copy.via || []).length), false, bounds));
      if (start) {
        L.marker(start, { icon: dotIcon(t, false), keyboard: true, title: entry.station, riseOnHover: true })
          .bindPopup(popup([entry.station, hopsText(entry.hops), entry.text || ""]))
          .addTo(layer);
      }
    }

    for (const { hop, copies } of repeaters.values()) {
      L.marker([hop.lat, hop.lon], { icon: repeaterIcon(), keyboard: true, title: hop.name || hop.hash })
        .bindPopup(popup([hop.name || `Repeater ${hop.hash}`, `Carried ${copies} ${copies === 1 ? "copy" : "copies"}`]))
        .addTo(layer);
    }

    if (bounds.length === 0) {
      status(net ? "No positions to map yet. A check-in appears here when the member's radio shares a position " +
        "or they give a grid square." : "Nothing heard in the last hour to map.");
    } else {
      status("");
      if (!fitted) {
        map.fitBounds(bounds, { padding: [24, 24], maxZoom: 12 });
        fitted = true;
      }
    }
  }

  function hopsText(hops) {
    if (hops === null || hops === undefined) return "hops not known";
    return hops === 0 ? "heard direct" : `${hops} hop${hops === 1 ? "" : "s"}`;
  }

  window.panelMap = {
    /** The Map tab was opened: make the map (its container now has a size) and draw. */
    show(state) {
      if (broken) return;
      try {
        init();
        map.invalidateSize();
        draw(state);
      } catch (e) {
        fail(e);
      }
    },
    /** A new state while the Map tab is open. */
    update(state) {
      if (broken) return;
      if (!map) return window.panelMap.show(state); // opened on the Map tab before any state came
      try {
        draw(state);
      } catch (e) {
        fail(e);
      }
    },
  };
})();
