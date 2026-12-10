// Mneme on a TV: follows one speaker and shows the album in four views: the story (background stories,
// slowly scrolling), the notes (the official write-up), timed lyrics, and a map of the album's people and
// the albums they connect it to. "Cycle" turns through the views that have something to show.
// Read-only: the page's key can't play or change anything.
(function () {
  const $ = id => document.getElementById(id);
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  const fmt = s => { s = Math.max(0, Math.floor(s || 0)); return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`; };
  const KEY = document.body.dataset.key, PLAYER = document.body.dataset.player;
  const TV = document.body.dataset.tv || "";  // set when Mneme draws the page for an Apple TV
  const q = p => `${p}${p.includes("?") ? "&" : "?"}key=${encodeURIComponent(KEY)}${TV ? `&tv=${encodeURIComponent(TV)}` : ""}`;
  const VIEWS = ["story", "notes", "lyrics", "map"];
  const LABEL = {story: "Story", notes: "Notes", lyrics: "Lyrics", map: "Map"};
  const CYCLE_MS = 60000;
  const ASKED = document.body.dataset.show || "cycle";  // from the cast; a switch made in Mneme overrides it
  let chosen = ASKED, view = null, cycleAt = 0;
  let base = null, albumFor = null, trackUri = "", lines = [], plain = false, active = -1, failures = 0;
  let has = {story: false, notes: false, lyrics: false, map: false}, mapFor = null;

  const STATES = {writing: "Mneme is writing this album's story right now.",
                  next: "This album's story is next in line for the local AI model.",
                  tonight: "This album's story will be written tonight."};

  function pos() { return base ? Math.min(base.duration || 1e9, base.elapsed + (base.playing ? (Date.now() - base.at) / 1000 : 0)) : 0; }

  // --- which view is on --------------------------------------------------------------------------
  function show(which) {
    if (which === view) return;
    view = which;
    for (const v of VIEWS) document.body.classList.toggle("v-" + v, v === which);
    if (which === "story" || which === "notes") restartDrift($(which));
    if (which === "map") requestAnimationFrame(redrawMap);
    $("views").innerHTML = (chosen === "cycle" ? VIEWS.filter(v => has[v]) : [which])
      .map(v => `<span class="${v === which ? "on" : ""}">${LABEL[v]}</span>`).join("");
  }
  function choose() {
    if (chosen !== "cycle") { show(chosen); return; }
    const avail = VIEWS.filter(v => has[v]);
    if (!avail.length) { show("story"); return; }
    if (!view || !avail.includes(view)) { show(avail[0]); cycleAt = Date.now(); return; }
    if (Date.now() - cycleAt >= CYCLE_MS) {
      show(avail[(avail.indexOf(view) + 1) % avail.length]);
      cycleAt = Date.now();
    } else show(view);
  }

  function tick() {
    $("clock").textContent = new Date().toLocaleTimeString([], {hour: "numeric", minute: "2-digit"});
    if (!base || !base.duration) { $("fill").style.width = "0"; return; }
    const p = pos();
    $("el").textContent = fmt(p); $("du").textContent = fmt(base.duration);
    $("fill").style.width = (100 * p / base.duration) + "%";
    followLyrics(p);
  }

  // --- the story and notes drift upward slowly, pausing at the top and the bottom, then start over ----
  let scrollPhase = "top", phaseAt = Date.now(), drifted = 0;
  function restartDrift(box) { box.scrollTop = 0; scrollPhase = "top"; phaseAt = Date.now(); drifted = 0; }
  function drift() {
    if (view !== "story" && view !== "notes") return;
    const box = $(view);
    if (box.scrollHeight <= box.clientHeight + 4) return;
    const t = (Date.now() - phaseAt) / 1000;
    if (scrollPhase === "top" && t > 14) { scrollPhase = "down"; phaseAt = Date.now(); drifted = box.scrollTop; }
    else if (scrollPhase === "down") {
      // about 12 px a second on a 1080p screen; kept as a fraction, since scrollTop only moves in whole pixels
      drifted += Math.max(0.5, box.clientHeight / 1800);
      box.scrollTop = Math.round(drifted);
      if (box.scrollTop + box.clientHeight >= box.scrollHeight - 2) { scrollPhase = "bottom"; phaseAt = Date.now(); }
    } else if (scrollPhase === "bottom" && t > 18) { box.scrollTop = 0; scrollPhase = "top"; phaseAt = Date.now(); }
  }

  function writeups(now) {
    if (albumFor === (now.entity_id || now.album)) return;
    albumFor = now.entity_id || now.album;
    let msg = "";
    if (!now.story && !now.notes) {
      if (now.entity_id) msg = STATES[now.story_state] || "There's no story for this album yet.";
      else if (now.library_id) msg = "Mneme is researching this album now. Credits appear in a minute or two, then the story.";
    }
    $("story").innerHTML = now.story || (msg ? `<p class="muted">${esc(msg)}</p>` : "");
    $("notes").innerHTML = now.notes || "";
    has.story = !!(now.story || msg);
    has.notes = !!now.notes;
    has.map = !!now.entity_id;
    restartDrift($("story")); restartDrift($("notes"));
    if (chosen === "cycle") { view = null; }  // a new album starts the cycle again from its story
  }

  // --- lyrics ----------------------------------------------------------------------------------------
  function parseLrc(text) {
    const out = [];
    for (const raw of text.split(/\r?\n/)) {
      const words = raw.replace(/\[[^\]]*\]/g, "").trim();
      for (const m of raw.matchAll(/\[(\d+):(\d+(?:\.\d+)?)\]/g)) out.push({t: +m[1] * 60 + +m[2], text: words});
    }
    return out.sort((a, b) => a.t - b.t);
  }

  // Music Assistant fetches a track's lyrics the first time it's asked, so a song that has none yet is
  // asked about again a few times while it plays
  let lyricsTries = 0;
  async function loadLyrics(uri, again) {
    if (!uri || (uri === trackUri && !again)) return;
    if (!again) lyricsTries = 0;
    trackUri = uri; lines = []; plain = false; active = -1; has.lyrics = false;
    const box = $("lyrics");
    box.innerHTML = "";
    try {
      const r = await fetch(q(`/api/tv/lyrics?uri=${encodeURIComponent(uri)}`));
      const d = r.ok ? await r.json() : {};
      if (uri !== trackUri) return;
      if (d.lrc) { lines = parseLrc(d.lrc); box.innerHTML = lines.map((l, i) => `<p data-i="${i}">${esc(l.text) || "♪"}</p>`).join(""); }
      else if (d.plain) { plain = true; box.innerHTML = d.plain.split(/\n/).map(v => `<p class="on" style="transform:none;font-size:1.6vw">${esc(v) || "&nbsp;"}</p>`).join(""); }
      has.lyrics = !!(lines.length || plain);
      if (!has.lyrics) {
        box.innerHTML = `<p>No lyrics for this track.</p>`;
        if (++lyricsTries < 4) setTimeout(() => { if (trackUri === uri) loadLyrics(uri, true); }, 8000 * lyricsTries);
      }
    } catch (e) { box.innerHTML = ""; }
  }

  function followLyrics(p) {
    if (!lines.length) return;
    let i = -1;
    while (i + 1 < lines.length && lines[i + 1].t <= p + 0.3) i++;
    if (i === active) return;
    const box = $("lyrics");
    box.querySelector("p.on")?.classList.remove("on");
    active = i;
    const el = box.querySelector(`p[data-i="${i}"]`);
    if (el) { el.classList.add("on"); box.scrollTo({top: el.offsetTop - box.offsetTop - box.clientHeight / 3, behavior: "smooth"}); }
  }

  // --- map: the album in the middle, its people around it, the albums they connect it to further out ----
  const NS = "http://www.w3.org/2000/svg";
  const node = (tag, attrs, parent) => { const e = document.createElementNS(NS, tag); for (const k in attrs) e.setAttribute(k, attrs[k]); parent && parent.appendChild(e); return e; };
  async function loadMap(entity) {
    if (!entity || entity === mapFor) return;
    mapFor = entity;
    try {
      const r = await fetch(q(`/api/tv/map?entity=${entity}`));
      if (!r.ok || entity !== mapFor) return;
      drawMap(await r.json());
    } catch (e) { /* the other views carry on */ }
  }
  let mapData = null;
  function drawMap(d) { mapData = d; if (view === "map") requestAnimationFrame(redrawMap); }
  // drawn to the shape of the space it gets (only measurable while it's showing), so it fills it
  function redrawMap() {
    const d = mapData, svg = $("mapsvg");
    if (!d) return;
    const box = svg.getBoundingClientRect();
    if (!box.width || !box.height) return;
    const W = 1000, H = Math.round(1000 * box.height / box.width), cx = W / 2, cy = H / 2;
    const k = Math.max(0.55, Math.min(1.15, H / 520));  // faces, covers and type scale with the room there is
    svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
    svg.replaceChildren();
    const defs = node("defs", {}, svg);
    const c = node("clipPath", {id: "cpeople"}, defs); node("circle", {cx: 0, cy: 0, r: 38 * k}, c);
    const people = d.people.slice(0, 10);  // the main credits first; more than ten crowd each other
    const ring = (n, rx, ry, i) => { const a = -Math.PI / 2 + (2 * Math.PI * i) / Math.max(n, 1); return [cx + rx * Math.cos(a), cy + ry * Math.sin(a)]; };
    const lines = node("g", {}, svg);
    const short = (t, n) => t.length > n ? t.slice(0, n - 1) + "…" : t;
    people.forEach((p, i) => {  // the people on this album, and only them: the full web is on the Map page
      const [x, y] = ring(people.length, W * 0.40, H * 0.36, i);
      node("line", {x1: cx, y1: cy, x2: x, y2: y, class: "mlink"}, lines);
      const g = node("g", {transform: `translate(${x},${y})`}, svg);
      node("circle", {r: 40 * k, class: "mface"}, g);
      if (p.face) node("image", {href: p.face, x: -38 * k, y: -38 * k, width: 76 * k, height: 76 * k, "clip-path": "url(#cpeople)", preserveAspectRatio: "xMidYMid slice"}, g);
      else { const t = node("text", {y: 9 * k, class: "minit", "font-size": 26 * k}, g); t.textContent = p.initials; }
      const n = node("text", {y: 62 * k, class: "mname", "font-size": 21 * k}, g); n.textContent = short(p.name, 22);
      const r = node("text", {y: 84 * k, class: "mrole", "font-size": 16 * k}, g); r.textContent = short(p.role, 30);
    });
    node("image", {href: `/art/${d.album.id}`, x: cx - 68 * k, y: cy - 68 * k, width: 136 * k, height: 136 * k, class: "mcover main"}, svg);
    // the albums these people connect it to, as a list beside the map
    $("maprel").innerHTML = d.related.length ? `<h3>Connected albums</h3>` + d.related.slice(0, 5).map(a =>
      `<li><img src="/art/${a.id}/thumb" alt=""><div><b>${esc(a.name)}</b>${a.year ? ` <em>${a.year}</em>` : ""}<span>${esc(a.why)}</span></div></li>`).join("") : "";
  }
  window.addEventListener("resize", () => { if (view === "map") redrawMap(); });

  // --- what's playing -------------------------------------------------------------------------------
  function render(d) {
    if (d.show === "universe") {  // the 3D Universe is its own page: hand over to it, and it hands back when another view is picked
      location.replace(q(`/universe?player=${encodeURIComponent(PLAYER)}`)); return;
    }
    if (d.show && d.show !== chosen) { chosen = d.show; view = null; cycleAt = Date.now(); }
    const player = d.player, now = d.now;
    if (!player || !player.title) {
      document.body.classList.add("idle");
      $("idlemsg").textContent = player ? `Nothing playing on ${player.name}` : "That speaker isn't available";
      base = null; return;
    }
    document.body.classList.remove("idle");
    base = {elapsed: player.elapsed || 0, duration: player.duration || (now && now.duration) || 0, playing: player.state === "playing", at: Date.now()};
    $("room").textContent = (player.state === "paused" ? "Paused · " : "Now playing · ") + player.name;
    $("title").textContent = (now && now.title) || player.title;
    $("by").textContent = now && now.artists && now.artists.length ? now.artists.join(", ") : (player.artist || "");
    const album = (now && now.album) || player.album || "";
    $("album").textContent = album + (now && now.year ? ` · ${now.year}` : "");
    $("next").textContent = now && now.next ? `Next: ${now.next}` : "";
    const art = (now && now.album_art) || (now && now.art ? now.art + "?size=512" : (player.art ? player.art + "?size=512" : null));
    if (art && art !== $("art").dataset.src) {
      $("art").dataset.src = art; $("art").src = art; $("bgart").style.backgroundImage = `url("${art}")`;
    }
    const people = now && now.credits && now.credits.people ? now.credits.people.slice(0, 7) : [];
    $("credits").innerHTML = people.map(p => `<div class="cr">${p.face ? `<img class="face" src="${esc(p.face)}" alt="">` : `<span class="face">${esc(p.initials)}</span>`}
      <div><b>${esc(p.name)}</b><span>${esc(p.roles.join(", "))}</span></div></div>`).join("");
    if (now) { writeups(now); loadLyrics(now.uri); loadMap(now.entity_id); }
    choose();
  }

  async function poll() {
    try {
      const r = await fetch(q(`/api/tv/now?player=${encodeURIComponent(PLAYER)}&show=${ASKED}`));
      if (r.status === 403) { document.body.classList.add("idle"); $("idlemsg").textContent = "This TV link was reset. Cast to the TV again from Mneme."; return; }
      if (r.ok) { render(await r.json()); failures = 0; }
    } catch (e) {
      if (++failures > 3) { document.body.classList.add("idle"); $("idlemsg").textContent = "Can't reach Mneme…"; }
    }
  }

  poll();
  setInterval(poll, 4000);
  setInterval(tick, 250);
  setInterval(drift, 40);
  setInterval(choose, 1000);
  tick();
})();
