/* The station's panel: asks the station for its state once a second and draws it.

   Everything shown here came over the air or from the website, so text is only ever set
   with textContent: never innerHTML. A test checks this file for innerHTML. */
"use strict";

(() => {
  const POLL_MS = 1000;
  const LOST_AFTER_MS = 5000;
  const PATHS_SHOWN = 3;

  const $ = (id) => document.getElementById(id);

  /** An element with a class and text (set as text, never as markup). */
  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = String(text);
    return e;
  }

  let state = null;
  let etag = null;
  let offset = 0;          // the station's clock minus this device's
  let answeredAt = 0;      // when the station last answered, by this device's clock
  let lastError = "";

  const serverNow = () => Date.now() + offset;

  // ---- time --------------------------------------------------------------------------------

  // The club's way of writing times ("7:30 PM", "Mon, Dec 7"), as the station's own messages do,
  // whatever language the browser is set to (the Pi's is en-GB).
  const LOCALE = "en-US";
  const formats = new Map();
  function fmt(ms, options) {
    const tz = state && state.station.timezone ? state.station.timezone : undefined;
    const key = JSON.stringify([tz, options]);
    if (!formats.has(key)) {
      try {
        formats.set(key, new Intl.DateTimeFormat(LOCALE, { ...options, timeZone: tz }));
      } catch (e) {
        formats.set(key, new Intl.DateTimeFormat(LOCALE, options));
      }
    }
    return formats.get(key).format(new Date(ms));
  }
  const time = (ms) => fmt(ms, { hour: "numeric", minute: "2-digit" });
  const day = (ms) => fmt(ms, { weekday: "short", month: "short", day: "numeric" });

  /** "42:10" under an hour ("42 min" when ``rough``), "1 h 05 min" under a day, "5 d 21 h" beyond. */
  function span(ms, rough = false) {
    const s = Math.max(0, Math.round(ms / 1000));
    const m = Math.floor(s / 60);
    if (m < 60) return rough ? `${Math.max(1, m)} min` : `${m}:${String(s % 60).padStart(2, "0")}`;
    const h = Math.floor(m / 60);
    if (h < 24) return `${h} h ${String(m % 60).padStart(2, "0")} min`;
    return `${Math.floor(h / 24)} d ${h % 24} h`;
  }

  // ---- words -------------------------------------------------------------------------------

  const STATUS = {
    closed: "closed on time",
    closed_early: "closed early",
    stopped: "stopped",
    missed: "missed",
    skipped: "skipped",
  };
  const SENT = { queued: "sending", sent: "sent", failed: "not sent", dropped: "dropped" };

  /** "Scheduled net" → "scheduled net", but "EmCom exercise" stays as it is. */
  const lowerFirst = (s) => (/^[A-Z][a-z]+\b/.test(s || "") ? s[0].toLowerCase() + s.slice(1) : s || "");

  function hopsLabel(hops) {
    if (hops === null || hops === undefined) return "hops not known";
    if (hops === 0) return "heard direct";
    return `${hops} hop${hops === 1 ? "" : "s"}`;
  }

  function hopName(hop) {
    const name = hop.name || `#${hop.hash}`;
    return hop.ambiguous ? `${name} (probably)` : name;
  }

  function routeText(copy) {
    if (!copy.via || copy.via.length === 0) return "heard direct";
    return `via ${copy.via.map(hopName).join(" → ")}`;
  }

  /** The rest of a node's name without its callsign: "Sir Lancelot N5VYS" → "Sir Lancelot". */
  function senderRest(call, sender) {
    if (!sender) return "";
    if (!call) return sender.trim();
    const c = call.trim().replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    return sender
      .replace(new RegExp(`\\(\\s*${c}\\s*\\)`, "gi"), " ")
      .replace(new RegExp(`(^|[^A-Za-z0-9])${c}(?=$|[^A-Za-z0-9])`, "gi"), "$1")
      .replace(/\s+/g, " ")
      .replace(/^[\s,;:·_-]+|[\s,;:·_-]+$/g, "")
      .trim();
  }

  /** What a check-in said, without the command, the tag, the callsign, and the name already
   *  shown beside it ("AI5KC-James-L1" sends "AI5KC James Bexar County": James once). */
  function saidText(entry) {
    const rest = senderRest(entry.station, entry.sender);
    const tag = state && state.station.checkin_tag;
    let text = (entry.text || "").replace(/^\s*(!net\s+)?qni\b[\s:,-]*/i, "");
    if (tag) text = text.split(/\s+/).filter((w) => w.toLowerCase() !== tag.toLowerCase()).join(" ");
    for (const word of [entry.station, ...rest.split(/[^\p{L}\p{N}]+/u)]) {
      if (!word) continue;
      const w = word.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      text = text.replace(new RegExp(`(^|\\s)${w}(?=\\s|$)`, "i"), "$1");
    }
    text = text.replace(/\s+/g, " ").trim();
    return [rest, text].filter(Boolean).join("  ");
  }

  // ---- the band ----------------------------------------------------------------------------

  function band() {
    const b = $("band");
    const lost = answeredAt && Date.now() - answeredAt > LOST_AFTER_MS;
    let cls = "band-idle";
    let stateText = "Idle";
    let title = "";
    let countdown = "";
    if (!state) {
      cls = "band-waiting";
      stateText = "Connecting to the station";
    } else if (state.waiting) {
      cls = "band-waiting";
      stateText = `Waiting for ${state.waiting}`;
    } else if (state.net && state.net.open) {
      const n = state.net;
      cls = n.kind === "emergency" ? "band-emergency" : n.kind === "drill" ? "band-exercise" : "band-air";
      stateText = n.kind === "emergency" ? "Emergency net" : n.kind === "drill" ? "EmCom exercise" : "On the air";
      title = `${n.title}, until ${n.until}`;
      countdown = `${span(n.closes_at - serverNow())} left`;
    } else if (state.next) {
      title = `Next net ${day(state.next.opens_at)}, ${time(state.next.opens_at)}`;
      countdown = `in ${span(state.next.opens_at - serverNow(), true)}`;
    } else {
      title = "No net scheduled";
    }
    if (lost) cls += " band-lost";
    b.className = `band ${cls}`;
    $("state").textContent = stateText;
    $("title").textContent = title;
    $("countdown").textContent = countdown;
    $("clock").textContent = time(serverNow());
  }

  function signals() {
    const radio = $("radio");
    const internet = $("internet");
    if (!state) {
      radio.className = internet.className = "signal";
      return;
    }
    const r = state.health.radio;
    radio.className = `signal ${r.connected ? "signal-ok" : "signal-bad"}`;
    radio.title = r.connected ? `Connected to ${r.node_name || "the node"}` : r.problem || "Not connected";
    const ok = state.health.internet === "ok";
    internet.className = `signal ${ok ? "signal-ok" : "signal-bad"}`;
    internet.title = ok ? "The website answers" : `The website: ${state.health.internet}`;
  }

  /** An upgrade under way (upgrade.py): its countdown, or its install. */
  function upgrading() {
    const u = state && state.upgrade && state.upgrade.hold;
    return !!u && (u.state === "countdown" || u.state === "installing");
  }

  const UPGRADE_STATE = { countdown: "Starting in a moment", installing: "Installing",
    cancelled: "Cancelled", expired: "Ran out" };
  const UPGRADE_RESULT = { ok: "upgraded", "rolled-back": "failed, rolled back" };

  function alert() {
    const a = $("alert");
    let text = "";
    if (answeredAt && Date.now() - answeredAt > LOST_AFTER_MS) {
      const ago = Math.round((Date.now() - answeredAt) / 1000);
      text = `No answer from the station for ${ago} s${lastError ? ` (${lastError})` : ""}. ` +
        "What you see may be out of date.";
    } else if (upgrading()) {
      const u = state.upgrade.hold;
      text = u.state === "countdown"
        ? `Upgrading to ${u.to} in a moment: no net can open until the station is back.`
        : `Upgrading to ${u.to}: no net can open until the station is back, in about 2 minutes.`;
    } else if (state && !state.health.radio.connected) {
      text = `The radio is not connected${state.health.radio.problem ? `: ${state.health.radio.problem}` : ""}. ` +
        "Nothing can be heard or sent until it is.";
    } else if (state && state.health.internet !== "ok" && state.net && state.net.open) {
      text = `The website cannot be reached (${state.health.internet}). The net runs on; ` +
        `${state.health.outbox.waiting} event(s) wait to go up.`;
    }
    a.textContent = text;
    a.hidden = !text;
  }

  // ---- the net -----------------------------------------------------------------------------

  function net() {
    const roster = $("roster");
    const empty = $("roster-empty");
    const summary = $("net-summary");
    const count = $("count");
    roster.replaceChildren();
    summary.replaceChildren();
    const n = state && state.net;
    if (!n) {
      count.hidden = true;
      empty.replaceChildren(document.createTextNode(
        state && state.waiting ? "The roster appears once the station has the website's settings."
          : "No net has run on this station in the last 30 days."));
      empty.hidden = false;
      return;
    }
    count.textContent = String(n.roster.length);
    count.hidden = false;

    const kind = lowerFirst(n.kind_name || n.kind);
    const opened = n.opened_at || n.opens_at;
    const a = n.activation; // an Emergency Coordinator's activation (contract 1.7)
    const activated = a ? ` Activated by ${a.by}; net control ${a.ncs || "not named"}` +
      (a.ncs_node ? ` (node ${a.ncs_node})` : "") + (a.purpose ? `; ${a.purpose}` : "") + "." : "";
    if (n.open) {
      summary.append(el("strong", "", n.title), ` (${kind}), opened ${time(opened)}` +
        (n.opened_by && !a ? ` by ${n.opened_by}` : "") + `. ${n.roster.length} checked in.` + activated +
        (a ? " Its net control runs it by direct message." : ""));
    } else {
      const until = n.closed_at ? ` to ${time(n.closed_at)}` : "";
      const how = n.status && n.status !== "closed" ? `, ${STATUS[n.status] || n.status}` : "";
      summary.append("Last net: ", el("strong", "", n.title),
        ` (${kind}), ${day(opened)}, ${time(opened)}${until}${how}. ${n.roster.length} checked in.${activated}`);
    }

    if (n.roster.length === 0) {
      empty.replaceChildren(
        n.open ? "No check-ins yet. Members check in on the channel with " : "Nobody checked in.",
        ...(n.open ? [el("code", "", "!net qni CALL NAME CITY"), "."] : []));
      empty.hidden = false;
      return;
    }
    empty.hidden = true;
    for (const entry of n.roster) roster.append(entryRow(entry));
  }

  function entryRow(entry) {
    const li = el("li", "entry");
    const tone = entry.hops === null || entry.hops === undefined ? "unknown" : Math.min(entry.hops, 3);
    const hops = el("span", `hops hops-${tone}`, entry.hops === null || entry.hops === undefined ? "?" : entry.hops);
    hops.title = hopsLabel(entry.hops);

    const who = el("div", "who");
    who.append(el("span", "call", entry.station), el("span", "said", saidText(entry)));

    const when = el("div", "when");
    if (entry.snr !== null && entry.snr !== undefined) when.append(el("span", "snr", `${entry.snr} dB`), "  ");
    when.append(time(entry.at));

    const route = el("div", "route");
    const copies = entry.paths || [];
    if (copies.length === 0) {
      route.append(el("div", "route-line", "path not captured"));
    }
    for (const copy of copies.slice(0, PATHS_SHOWN)) route.append(el("div", "route-line", routeText(copy)));
    if (copies.length > PATHS_SHOWN) {
      route.append(el("div", "route-line", `and ${copies.length - PATHS_SHOWN} more path(s)`));
    }
    li.append(hops, who, when, route);
    return li;
  }

  // ---- the channel -------------------------------------------------------------------------

  function channel() {
    const feed = $("feed");
    const empty = $("feed-empty");
    feed.replaceChildren();
    const lines = state ? state.feed : [];
    if (lines.length === 0) {
      const where = state && state.station.channel ? ` on ${state.station.channel}` : "";
      empty.textContent = `Nothing heard${where} since the station started.`;
      empty.hidden = false;
      return;
    }
    empty.hidden = true;
    for (let i = lines.length - 1; i >= 0; i--) feed.append(feedLine(lines[i]));
  }

  /** When a line was heard or sent: the time, and under it the day. The feed keeps the last 200
      messages through restarts, so it can reach back days, and a time alone would not say which. */
  function lineWhen(at) {
    const when = el("time", "line-time");
    when.dateTime = new Date(at).toISOString();
    when.append(el("span", "line-clock", time(at)), " ", el("span", "line-day", day(at)));
    return when;
  }

  function feedLine(line) {
    const kind = line.dir === "in" ? (line.kind ? ` line-${line.kind}` : "") : ` line-${line.dir}`;
    const li = el("li", `line${kind}`);
    const body = el("div", "line-body");
    if (line.dir === "dm") {
      body.append(el("span", "line-from", `To ${line.to}`), el("span", "line-text", line.text));
    } else {
      body.append(el("span", "line-from", line.sender || "unknown"), el("span", "line-text", line.text));
    }
    if (line.status) body.append(el("span", `tag tag-${line.status}`, SENT[line.status] || line.status));

    const meta = [];
    if (line.dir === "in") {
      if (line.kind === "checkin") meta.push("checked in");
      if (line.kind === "command") meta.push("command");
      if (line.hops !== null && line.hops !== undefined) meta.push(hopsLabel(line.hops));
      if (line.snr !== null && line.snr !== undefined) meta.push(`SNR ${line.snr} dB`);
    } else if (line.dir === "dm") {
      meta.push("direct message");
    }
    if (meta.length) body.append(el("span", "line-meta", meta.join(", ")));
    li.append(lineWhen(line.at), body);
    return li;
  }

  // ---- the station -------------------------------------------------------------------------

  function group(name, rows) {
    const g = el("section", "group");
    g.append(el("h2", "group-name", name));
    const dl = el("dl");
    for (const [label, value, bad] of rows) {
      if (value === null || value === undefined || value === "") continue;
      dl.append(el("dt", "", label), el("dd", bad ? "fact-bad" : "", value));
    }
    g.append(dl);
    return g;
  }

  function station() {
    const facts = $("facts");
    facts.replaceChildren();
    if (!state) return;
    const s = state.station;
    const h = state.health;
    const r = h.radio;
    facts.append(
      group("Radio", [
        ["Node", r.connected ? `Connected to ${r.node_name || "the node"}` : "Not connected", !r.connected],
        ["Problem", r.problem, true],
        ["Link", r.transport],
        ["Channel", s.channel ? `${s.channel}${r.channel_slot !== null ? `, slot ${r.channel_slot}` : ""}` : null],
        ["Firmware", r.firmware],
        ["Battery", r.battery_mv ? `${(r.battery_mv / 1000).toFixed(2)} V` : null],
      ]),
      group("Website", [
        ["Address", s.site],
        ["Internet", h.internet === "ok" ? "Reaching the website" : h.internet, h.internet !== "ok"],
        ["Events sent", `${h.delivered} since the station started`],
        ["Waiting", `${h.outbox.waiting} event(s)`, h.outbox.waiting > 50],
        ["Refused", h.outbox.refused ? `${h.outbox.refused} event(s)` : "none", h.outbox.refused > 0],
      ]),
      group("Next net", state.next ? [
        ["Net", state.next.title],
        ["Opens", `${day(state.next.opens_at)}, ${time(state.next.opens_at)}`],
        ["Closes", state.next.until],
      ] : [["Net", "None scheduled"]]),
      group("This station", [
        ["Station", s.id],
        ["Node name", s.node_name],
        ["Running since", s.started_at ? `${day(s.started_at)}, ${time(s.started_at)}` : null],
        ["MeshCoreNet", s.commit ? `${s.version} (${s.commit})` : s.version],
      ]),
      group("Upgrades", upgradeRows()),
    );
  }

  function upgradeRows() {
    const u = state.upgrade || {};
    const rows = [];
    if (u.hold) {
      const why = u.hold.reason ? `: ${u.hold.reason}` : "";
      rows.push(["Now", `${u.hold.from} to ${u.hold.to}, ${UPGRADE_STATE[u.hold.state] || u.hold.state}${why}`,
        u.hold.state === "cancelled" || u.hold.state === "expired"]);
    }
    if (u.last) {
      rows.push(["Last", `${u.last.from} to ${u.last.to}, ${UPGRADE_RESULT[u.last.result] || u.last.result}, ` +
        `${day(u.last.at)} ${time(u.last.at)}`, u.last.result === "rolled-back"]);
    }
    if (!rows.length) rows.push(["Last", "None since the station started"]);
    return rows;
  }

  // ---- the controls and Say -----------------------------------------------------------------
  //
  // The station's engine decides every press, as it decides the console's: whoever is chosen
  // here must be on the club's net control list, each request runs once (a retry with the same
  // id gets the same answer), and nothing is said on the air in answer.

  const VERB_LABEL = { open: "Open net", exercise: "EmCom exercise", emergency: "Emergency net",
    extend: "Extend", close: "Close", stop: "Stop", status: "Status" };
  const WHEN_IDLE = ["open", "exercise", "emergency"];
  const ARES = ["exercise", "emergency"]; // hidden while the website has ARES nets off (contract 1.6)
  const WHEN_OPEN = ["extend", "close", "stop"];
  const EXTEND_MINUTES = 15;
  let by = "";
  let busy = false;
  try { by = localStorage.getItem("panel-by") || ""; } catch (e) { /* private mode */ }

  /** A request id. Not crypto.randomUUID(): that needs HTTPS, and a phone on the Wi-Fi has http. */
  function requestId() {
    const bytes = new Uint8Array(12);
    crypto.getRandomValues(bytes);
    return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  }

  async function ask(path, body) {
    try {
      const r = await fetch(path, {
        method: "POST",
        cache: "no-store",
        headers: { "Content-Type": "application/json", "X-Panel": "1" },
        body: JSON.stringify(body),
      });
      if (r.status === 401) {
        location.reload();
        return null;
      }
      const answer = await r.json().catch(() => null);
      if (answer && typeof answer.reply === "string") return answer;
      return { reply: `The station refused it (${r.status}).`, accepted: false };
    } catch (e) {
      return { reply: "The station cannot be reached. Nothing was sent.", accepted: false };
    }
  }

  function setReply(id, text, accepted) {
    const p = $(id);
    p.textContent = text || "";
    p.className = `reply${accepted === true ? " reply-done" : accepted === false ? " reply-refused" : ""}`;
  }

  function pickers() {
    const calls = state ? state.operators : [];
    if (by && calls.length && !calls.includes(by)) by = "";
    for (const select of document.querySelectorAll("select.by")) {
      const want = ["", ...calls].join("|");
      if (select.dataset.calls !== want) {
        select.replaceChildren(el("option", "", "Who?"), ...calls.map((c) => el("option", "", c)));
        select.firstChild.value = "";
        select.dataset.calls = want;
      }
      select.value = by;
    }
  }

  function choose(call) {
    by = call;
    try { localStorage.setItem("panel-by", by); } catch (e) { /* private mode */ }
    setReply("reply", "");
    setReply("say-reply", "");
    saying = null;
    pickers();
    sayCount();
  }

  function controls() {
    const n = state && state.net;
    const open = !!(n && n.open);
    const ready = !!(state && !state.waiting) && !busy;
    // No ARES button while ARES nets are off (1.6) or open only on the coordinator's direct
    // message (1.8); an activated net is run by its net control by direct message: shown only.
    const noAres = !!(state && (state.ares === false || state.activation_by_dm));
    const viewOnly = open && !!n.activation;
    for (const verb of [...WHEN_IDLE, ...WHEN_OPEN]) {
      const button = $(`b-${verb}`);
      button.hidden = open ? !WHEN_OPEN.includes(verb) || viewOnly : !WHEN_IDLE.includes(verb) || (noAres && ARES.includes(verb));
      button.disabled = !ready || !by;
    }
    $("minutes").hidden = open;
    $("b-status").disabled = !ready || !by;
    $("b-upgrade").disabled = !ready || !by || upgrading();
    const emergencyList = state && state.emergency_operators;
    if (!open && emergencyList && by && !emergencyList.includes(by)) {
      $("b-emergency").disabled = true;
      $("b-emergency").title = `${by} is not on the emergency net control list`;
    } else {
      $("b-emergency").title = "";
    }
    $("say-send").disabled = !ready || !by || sayBytes() > 160 || !$("say-text").value.trim();
    if (!by && !$("reply").textContent) setReply("reply", "Choose who is pressing first.");
  }

  /** What the person sees asked before a press that cannot be taken back, or null. */
  function question(verb, minutes) {
    const next = state && state.next;
    const skips = next && WHEN_IDLE.includes(verb) && next.opens_at < serverNow() + minutes * 60000
      ? ` ${day(next.opens_at)} at ${time(next.opens_at)} (${next.title}) would be skipped: it opens while this ` +
        "net is still open." : "";
    if (verb === "close") return ["Close the net now? The station says its closing message.", "Close the net"];
    if (verb === "stop") {
      return ["Stop the net now, without a closing message? Anything waiting to be sent is dropped.", "Stop the net"];
    }
    if (verb === "emergency") {
      return [`Open an emergency net for ${minutes} minutes? It runs under emergency protocols.${skips}`,
        "Open the emergency net"];
    }
    if (skips) return [`Open ${verb === "exercise" ? "an EmCom exercise" : "a net"} for ${minutes} minutes?${skips}`,
      "Open it anyway"];
    return null;
  }

  function confirmed(text, yes) {
    return new Promise((resolve) => {
      const dialog = $("confirm");
      $("confirm-text").textContent = text;
      $("confirm-yes").textContent = yes;
      dialog.hidden = false;
      $("confirm-no").focus();
      const done = (answer) => {
        dialog.hidden = true;
        $("confirm-yes").onclick = $("confirm-no").onclick = null;
        document.removeEventListener("keydown", escape);
        resolve(answer);
      };
      const escape = (event) => { if (event.key === "Escape") done(false); };
      $("confirm-yes").onclick = () => done(true);
      $("confirm-no").onclick = () => done(false);
      document.addEventListener("keydown", escape);
    });
  }

  async function press(verb) {
    if (!by) return setReply("reply", "Choose who is pressing first.", false);
    const minutes = WHEN_IDLE.includes(verb) ? Number($("minutes").value) : verb === "extend" ? EXTEND_MINUTES : null;
    const q = question(verb, minutes);
    if (q && !(await confirmed(q[0], q[1]))) return setReply("reply", "Nothing was done.");
    busy = true;
    controls();
    setReply("reply", `${VERB_LABEL[verb]}…`);
    const body = { req_id: requestId(), verb, by };
    if (minutes !== null) body.minutes = minutes;
    const answer = await ask("/api/command", body);
    busy = false;
    controls();
    if (answer) setReply("reply", answer.reply, answer.accepted);
  }

  // A Say goes on the air as "<station>: (<callsign>) <text>": the station puts the callsign of
  // whoever typed it in front, so listeners know who is speaking.
  const SAY_OUTCOME = {
    sent: ["Sent.", true],
    failed: ["Not sent: the radio did not take it. Try again.", false],
    dropped: ["Not sent: it was dropped before the radio took it.", false],
  };
  const SAY_CLEAR_MS = 8000; // "Sent." goes away after this
  const SAY_GIVE_UP_MS = 120000; // no line for it in the feed by then: stop waiting
  let saying = null; // { text: what went on the air after the station's name, since: station time }
  let sayClear = null;

  /** What goes on the air after the station's name: the callsign, then the text. */
  const onAir = (text) => (by ? `(${by}) ${text}` : text);

  function sayBytes() {
    const name = (state && state.station.node_name) || "";
    return new TextEncoder().encode(`${name}: ${onAir($("say-text").value.trim())}`).length;
  }

  /** The text's own bytes against the room the station's name and the callsign leave
      ("MCARC NetBot: (KJ5HST) " takes 23). */
  function sayCount() {
    const name = (state && state.station.node_name) || "";
    const room = 160 - new TextEncoder().encode(`${name}: ${onAir("")}`).length;
    const used = new TextEncoder().encode($("say-text").value.trim()).length;
    const count = $("say-count");
    count.textContent = `${used}/${room}`;
    count.className = `say-count${used > room ? " say-count-over" : ""}`;
    controls();
  }

  /** The accepted Say's fate, from its line in the feed: the answer to the request only says
      the station took it, and the radio sends a moment later. */
  function sayOutcome() {
    if (!saying || !state) return;
    const lines = state.feed || [];
    let line = null;
    for (let i = lines.length - 1; i >= 0 && !line; i--) {
      const l = lines[i];
      if (l.dir === "out" && l.text === saying.text && l.at >= saying.since - 5000) line = l;
    }
    const outcome = line && SAY_OUTCOME[line.status];
    if (outcome) {
      saying = null;
      setReply("say-reply", outcome[0], outcome[1]);
      if (outcome[1]) sayClear = setTimeout(() => setReply("say-reply", ""), SAY_CLEAR_MS);
    } else if (serverNow() - saying.since > SAY_GIVE_UP_MS) {
      saying = null;
      setReply("say-reply", "");
    }
  }

  async function say(event) {
    event.preventDefault();
    const text = $("say-text").value.trim();
    if (!by) return setReply("say-reply", "Choose who is typing first.", false);
    if (!text || sayBytes() > 160) return;
    busy = true;
    controls();
    clearTimeout(sayClear);
    saying = null;
    const since = serverNow();
    const answer = await ask("/api/say", { req_id: requestId(), text, by });
    busy = false;
    if (answer) {
      setReply("say-reply", answer.accepted ? "Sending…" : answer.reply, answer.accepted ? undefined : false);
      if (answer.accepted) {
        $("say-text").value = "";
        saying = { text: onAir(text), since };
        sayOutcome();
      }
    }
    sayCount();
  }

  /** "Upgrade now": the station checks what it can, then asks the upgrader to look for a release
      (upgrade.py). The upgrader says it on the channel 60 seconds before installing. */
  async function upgradeNow() {
    if (!by) return setReply("upgrade-reply", "Choose who is pressing first.", false);
    const ok = await confirmed("Look for a new release and install it? If there is one, the station says so on the " +
      "channel 60 seconds ahead, and no net can open until it is back, about 2 minutes later.", "Look and upgrade");
    if (!ok) return setReply("upgrade-reply", "Nothing was done.");
    busy = true;
    controls();
    setReply("upgrade-reply", "Asking…");
    const answer = await ask("/api/command", { req_id: requestId(), verb: "upgrade", by });
    busy = false;
    controls();
    if (answer) setReply("upgrade-reply", answer.reply, answer.accepted);
  }

  $("b-upgrade").addEventListener("click", upgradeNow);
  for (const verb of [...WHEN_IDLE, ...WHEN_OPEN, "status"]) $(`b-${verb}`).addEventListener("click", () => press(verb));
  for (const select of document.querySelectorAll("select.by")) {
    select.addEventListener("change", () => choose(select.value));
  }
  $("say").addEventListener("submit", say);
  $("say-text").addEventListener("input", sayCount);
  pickers();
  controls(); // disabled until the first state arrives

  // ---- the loop ----------------------------------------------------------------------------

  function render() {
    net();
    channel();
    station();
    pickers();
    sayCount();
    sayOutcome();
    tick();
    mapCall("update");
  }

  function tick() {
    band();
    signals();
    alert();
  }

  /** Whether the station now runs another version than the one this page came from. */
  let pageVersion = null;
  function newVersion(s) {
    const v = s && s.station ? `${s.station.version} ${s.station.commit || ""}` : null;
    if (!v) return false;
    if (pageVersion === null) pageVersion = v;
    return v !== pageVersion;
  }

  async function poll() {
    try {
      const r = await fetch("/api/state", {
        cache: "no-store",
        headers: etag ? { "If-None-Match": etag } : {},
      });
      const now = Number(r.headers.get("X-Panel-Now"));
      if (now) offset = now - Date.now();
      if (r.status === 200) {
        etag = r.headers.get("ETag");
        state = await r.json();
        if (newVersion(state)) {
          location.reload(); // an upgrade: load its panel (on the station's screen, it stays full screen)
          return;
        }
        answeredAt = Date.now();
        lastError = "";
        render();
      } else if (r.status === 401) {
        location.reload(); // signed out (a new PIN, or 90 days): the station shows the sign-in page
        return;
      } else if (r.status === 304) {
        answeredAt = Date.now();
        lastError = "";
      } else {
        lastError = `it answered ${r.status}`;
      }
    } catch (e) {
      lastError = "it cannot be reached";
      if (!answeredAt) answeredAt = Date.now() - LOST_AFTER_MS - 1;
    }
    setTimeout(poll, POLL_MS);
  }

  // ---- the keys ----------------------------------------------------------------------------

  const TABS = ["net", "channel", "map", "station"];

  /** The map is its own script (map.js): anything wrong there costs the map, nothing else. */
  function mapCall(what) {
    if ($("tab-map").hidden || !state) return;
    try {
      if (window.panelMap) window.panelMap[what](state);
      else throw new Error("map.js did not load");
    } catch (e) {
      const s = $("map-status");
      s.textContent = "The map is unavailable here. The Net and Channel tabs have everything it would show.";
      s.hidden = false;
    }
  }

  function show(name) {
    for (const t of TABS) {
      const on = t === name;
      $(`key-${t}`).setAttribute("aria-selected", String(on));
      $(`tab-${t}`).hidden = !on;
    }
    $("main").scrollTop = 0;
    if (name === "map") mapCall("show");
    try { localStorage.setItem("panel-tab", name); } catch (e) { /* private mode */ }
  }

  for (const t of TABS) $(`key-${t}`).addEventListener("click", () => show(t));
  let saved = null;
  try { saved = localStorage.getItem("panel-tab"); } catch (e) { /* private mode */ }
  show(TABS.includes(saved) ? saved : "net");

  // Full screen. Elsewhere (a phone, a computer) the corner button toggles it. On the station's
  // own screen (the launcher opens the page as /?screen=1 in a window, &full=1 when full screen is
  // the setting: panelscreen.py) full screen is the screen's resting state. On the Pi, Chromium in
  // full screen takes taps on its own page (the tabs, the buttons) but neither a dropdown's pick
  // nor the on-screen keyboard's taps (the operator, 2026-12-05). So, with &full=1:
  // - it goes full screen by itself when it loads, and again 2 minutes after the last touch.
  //   Chromium allows that with no touch only where a policy says so (install-panel --policy);
  // - touching a text box or a dropdown leaves full screen first (the operator: "when text input
  //   is touched, not navigation buttons at the bottom"), and the dropdown opens once the panel
  //   is a window;
  // - in a window, the corner button goes full screen at once.
  const IDLE_FULL_MS = 2 * 60000;
  const params = new URLSearchParams(location.search);
  const onStationScreen = params.get("screen") === "1";
  const restFull = onStationScreen && params.get("full") === "1";
  const full = $("full");
  let touchedAt = Date.now();

  function enterFullscreen() {
    if (!document.fullscreenEnabled || document.fullscreenElement) return Promise.resolve();
    return document.documentElement.requestFullscreen();
  }

  /** The corner button shows what it does: corners out to go full screen, in to leave it. */
  function markFull() {
    const on = !!document.fullscreenElement;
    full.setAttribute("aria-label", on ? "Leave full screen" : "Full screen");
    const path = full.querySelector("path");
    const shape = on ? "M9 4v5H4M15 4v5h5M9 20v-5H4M15 20v-5h5" : "M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5";
    if (path) path.setAttribute("d", shape);
  }

  /** Back to full screen when the screen has rested: nobody has touched it for IDLE_FULL_MS. */
  function rest() {
    if (!restFull || document.fullscreenElement || Date.now() - touchedAt < IDLE_FULL_MS) return;
    if (document.activeElement && document.activeElement !== document.body) document.activeElement.blur();
    enterFullscreen().catch(() => {});
  }

  if (document.fullscreenEnabled) {
    full.hidden = false;
    full.addEventListener("click", () => {
      touchedAt = Date.now();
      if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
      else enterFullscreen().catch(() => {});
    });
    document.addEventListener("fullscreenchange", markFull);
    markFull();
  }
  if (restFull) {
    for (const what of ["pointerdown", "keydown", "input"]) {
      document.addEventListener(what, () => { touchedAt = Date.now(); }, true);
    }
    document.addEventListener("pointerdown", (event) => {
      const field = event.target.closest && event.target.closest("input, textarea, select");
      if (!field || !document.fullscreenElement) return;
      if (field.tagName === "SELECT") {
        // Its list would open in full screen and take no pick: open it once the panel is a window.
        event.preventDefault();
        document.addEventListener("fullscreenchange", () => {
          field.focus();
          try { field.showPicker(); } catch (e) { /* the next touch opens it */ }
        }, { once: true });
      }
      document.exitFullscreen().catch(() => {});
    }, true);
    setInterval(rest, 5000);
    touchedAt = 0; // rested already: full screen as soon as the page loads
    rest();
  }

  setInterval(tick, 1000);
  tick();
  poll();
})();
