// Universe: every album and the people who connect them, as a 3D network you can fly through.
import * as THREE from "/static/vendor/three.module.js?c92";
window.THREE = THREE;  // 3d-force-graph uses this full three.js instead of its own subset

const $ = id => document.getElementById(id);
// on a TV (cast from "Show on a TV"): no controls, always presenting, following one speaker through the TV's read-only key
const TVM = document.getElementById("uni").dataset.key ? document.getElementById("uni").dataset : null;
const tvq = p => TVM ? `${p}${p.includes("?") ? "&" : "?"}key=${encodeURIComponent(TVM.key)}${TVM.tv ? `&tv=${encodeURIComponent(TVM.tv)}` : ""}` : p;
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const COLOR = {album: "#E2B866", artist: "#E2B866", performer: "#7FB8D6", writer: "#B89BE0", production: "#8CCB9B", art: "#E08C9B", studio: "#9EA3BE"};
const GROUP_LABEL = {album: "Album", artist: "Artist or band", performer: "Performer", writer: "Writer", production: "Producer or engineer", art: "Artwork", studio: "Place"};
const DECADES = {1930: "#5B4A8A", 1940: "#6A5ACD", 1950: "#3F7FBF", 1960: "#2FA3A3", 1970: "#4CAF50", 1980: "#C0B030",
                 1990: "#E08A2B", 2000: "#D9534F", 2010: "#C24FA0", 2020: "#9B6BE0"};
let graph = null, data = null, byId = new Map(), adj = new Map(), via = new Map(), focus = null, mode = "type";
let albumsOnly = false, defaultStrength = null;

function loadScript(src) {
  return new Promise((ok, fail) => { const s = document.createElement("script"); s.src = src; s.onload = ok; s.onerror = fail; document.head.appendChild(s); });
}
const hue = text => { let h = 0; for (const c of String(text)) h = (h * 31 + c.charCodeAt(0)) % 360; return `hsl(${h},55%,60%)`; };

function colourOf(n) {
  if (mode === "decade") {
    const d = n.k === "album" ? n.year : avgYear(n);
    return d ? (DECADES[Math.floor(d / 10) * 10] || "#888") : "#555";
  }
  if (mode === "genre") return n.k === "album" ? (n.genre ? hue(n.genre) : "#555") : "#6B7280";
  return n.k === "album" ? COLOR.album : COLOR[n.g] || COLOR.performer;
}
function avgYear(n) {
  const ys = (adj.get(n.id) || []).map(id => byId.get(id)).filter(a => a && a.year).map(a => a.year);
  return ys.length ? ys.reduce((a, b) => a + b, 0) / ys.length : null;
}

// --- album covers, loaded a few at a time so the page stays responsive --------------------------
const loader = new THREE.TextureLoader();
const queue = [];
let loading = 0;
function pump() {
  while (loading < 6 && queue.length) {
    const {node, sprite} = queue.shift();
    loading++;
    loader.load(`/art/${node.id}/thumb`, tex => {
      tex.colorSpace = THREE.SRGBColorSpace;
      sprite.material.map = tex; sprite.material.color.set("#ffffff"); sprite.material.needsUpdate = true;
      loading--; pump();
    }, undefined, () => { loading--; pump(); });
  }
}
function albumSprite(n) {
  const mat = new THREE.SpriteMaterial({color: colourOf(n), transparent: true, opacity: n.owned === false ? 0.45 : 1});
  const s = new THREE.Sprite(mat);
  const size = 7 + Math.min(n.deg, 40) / 4;
  s.scale.set(size, size, 1);
  n.__sprite = s;
  queue.push({node: n, sprite: s});
  pump();  // tiles are made a frame after the data arrives, so start loading as each one appears
  return s;
}

// --- focus: fly to a node, light its connections, show the panel -----------------------------------
function setFocus(n, withPanel = true) {
  focus = n;
  const near = new Set(n ? [n.id, ...(adj.get(n.id) || [])] : []);
  graph.nodeColor(m => !n || near.has(m.id) ? colourOf(m) : "rgba(80,85,95,0.25)");
  graph.linkColor(l => !n ? linkColour(l) : (l.source.id === n.id || l.target.id === n.id ? "#6FD3C1" : "rgba(60,65,75,0.12)"));
  graph.linkWidth(l => n && (l.source.id === n.id || l.target.id === n.id) ? 0.6 : 0);
  for (const m of data.nodes) if (m.__sprite) m.__sprite.material.opacity = !n || near.has(m.id) ? (m.owned === false ? 0.45 : 1) : 0.12;
  if (!n) { $("upanel").hidden = true; return; }
  const dist = n.k === "album" ? 160 : 140 + Math.min(n.deg, 60) * 2, r = 1 + dist / Math.hypot(n.x || 1, n.y || 1, n.z || 1);
  graph.cameraPosition({x: (n.x || 0) * r, y: (n.y || 0) * r, z: (n.z || 0) * r}, n, withPanel ? 1400 : 3500);
  if (withPanel) panel(n); else $("upanel").hidden = true;
}
const linkColour = l => l.g === "album" ? "rgba(226,184,102,0.35)" : mode === "type" ? (COLOR[l.g] || "#556") : "rgba(140,150,165,0.5)";

function panel(n) {
  const near = (adj.get(n.id) || []).map(id => byId.get(id)).filter(Boolean)
    .sort((a, b) => (b.k === "album") - (a.k === "album") || b.deg - a.deg);
  const page = n.k === "album" ? `/album/${n.id}` : n.k === "studio" ? `/studio/${n.id}` : `/person/${n.id}`;
  const pic = n.k === "album" ? `<img class="upic sq" src="/art/${n.id}/thumb" alt="" onerror="this.remove()">`
    : n.face ? `<img class="upic" src="${esc(n.face)}" alt="">` : "";
  const kind = n.k === "album" ? `Album${n.year ? " · " + n.year : ""}${n.genre ? " · " + esc(n.genre) : ""}${n.owned === false ? " · not in your library" : ""}`
    : GROUP_LABEL[n.g] || "Person";
  $("upanel").innerHTML = `<button class="uclose" type="button" aria-label="Close">✕</button>
    <div class="uhead">${pic}<div><p class="kicker">${kind}</p><h2>${esc(n.name)}</h2></div></div>
    <div class="ubtns"><a class="btn primary sm" href="${page}">Open page</a><a class="btn ghost sm" href="/map/${n.id}">Map</a>
      ${n.k === "album" && n.owned !== false ? `<button class="btn ghost sm" type="button" data-play-u="${n.id}">▶ Play</button>` : ""}
      ${n.k !== "studio" ? `<button class="btn ghost sm" type="button" data-radio="${n.k === "album" ? "album" : "person"}" data-id="${n.id}">Radio</button>` : ""}</div>
    <p class="label" style="margin-top:12px">Connected (${near.length})</p>
    <ul class="ulist">${near.slice(0, 60).map(m => `<li><button type="button" data-go="${m.id}"><span class="dot" style="background:${colourOf(m)}"></span>${esc(m.name)}${m.year ? ` <em>${m.year}</em>` : ""}${via.get(n.id + "-" + m.id) ? `<small class="uvia">through ${esc(via.get(n.id + "-" + m.id).slice(0, 3).join(", "))}</small>` : ""}</button></li>`).join("")}</ul>`;
  $("upanel").hidden = false;
  $("upanel").querySelector(".uclose").onclick = () => setFocus(null);
  $("upanel").querySelectorAll("[data-go]").forEach(b => b.onclick = () => setFocus(byId.get(+b.dataset.go)));
  const play = $("upanel").querySelector("[data-play-u]");
  if (play) play.onclick = () => window.maestroPlay && window.maestroPlay({entity_id: n.id}, play);
}

// --- legend --------------------------------------------------------------------------------------
function legend() {
  let items;
  if (mode === "type" && albumsOnly) items = [[COLOR.album, "Album"], ["rgba(226,184,102,0.6)", "Line: people they share"]];
  else if (mode === "type") items = Object.entries(GROUP_LABEL).filter(([k]) => k !== "artist" || true).map(([k, v]) => [COLOR[k], v]);
  else if (mode === "decade") items = Object.entries(DECADES).map(([d, c]) => [c, d + "s"]);
  else {
    const count = {};
    for (const n of data.nodes) if (n.genre) count[n.genre] = (count[n.genre] || 0) + 1;
    items = Object.entries(count).sort((a, b) => b[1] - a[1]).slice(0, 12).map(([g]) => [hue(g), g]);
  }
  $("ulegend").innerHTML = items.map(([c, t]) => `<span><i style="background:${c}"></i>${esc(t)}</span>`).join("");
}

// --- albums only: albums joined directly, by the people they share --------------------------------
// Each person on 2+ albums links those albums; more shared people make a stronger, shorter link.
// People on a huge number of albums (a house engineer, a big studio) would join everything to
// everything, so they count for less, and each album keeps only its strongest few neighbours.
const KEEP = 6, HUB = 60;
function albumGraph(full) {
  const albums = full.nodes.filter(n => n.k === "album");
  const isAlbum = new Set(albums.map(n => n.id));
  const of = new Map();
  for (const l of full.links) if (isAlbum.has(l.t) && !isAlbum.has(l.s)) (of.get(l.s) || of.set(l.s, []).get(l.s)).push(l.t);
  const names = new Map(full.nodes.map(n => [n.id, n.name]));
  const pair = new Map();
  for (const [who, list] of of) {
    if (list.length < 2) continue;
    const w = list.length > HUB ? 0.25 : 1;
    for (let i = 0; i < list.length; i++) for (let j = i + 1; j < list.length; j++) {
      const [a, b] = list[i] < list[j] ? [list[i], list[j]] : [list[j], list[i]];
      const key = a + "-" + b;
      const e = pair.get(key) || pair.set(key, {s: a, t: b, w: 0, via: []}).get(key);
      e.w += w; if (e.via.length < 4) e.via.push(names.get(who));
    }
  }
  const best = new Map();
  for (const e of pair.values()) for (const id of [e.s, e.t]) (best.get(id) || best.set(id, []).get(id)).push(e);
  const keep = new Set();
  for (const list of best.values()) list.sort((x, y) => y.w - x.w).slice(0, KEEP).forEach(e => keep.add(e));
  const links = [...keep].map(e => ({s: e.s, t: e.t, g: "album", w: e.w, via: e.via}));
  return {nodes: albums, links, version: full.version + "-albums"};
}

// --- load and draw ---------------------------------------------------------------------------------
async function load() {
  $("ustatus").textContent = "Loading the universe…"; $("ustatus").hidden = false;
  const shown = TVM ? "albums" : $("ushow").value;
  const everyone = shown === "everyone";
  albumsOnly = shown === "albums";
  const r = await fetch(tvq(`/api/universe${everyone ? "?everyone=true" : ""}`));
  if (!r.ok) { $("ustatus").textContent = "Couldn't load the universe."; return false; }
  data = await r.json();
  if (albumsOnly) data = albumGraph(data);
  byId = new Map(data.nodes.map(n => [n.id, n]));
  adj = new Map(); via = new Map();
  for (const l of data.links) {
    (adj.get(l.s) || adj.set(l.s, []).get(l.s)).push(l.t);
    (adj.get(l.t) || adj.set(l.t, []).get(l.t)).push(l.s);
    if (l.via) { via.set(l.s + "-" + l.t, l.via); via.set(l.t + "-" + l.s, l.via); }
  }
  // reuse the settled layout from last time, so it opens instantly
  const key = `maestro.universe.${data.version}`;
  const saved = JSON.parse(localStorage.getItem(key) || "null");
  if (saved) for (const n of data.nodes) { const p = saved[n.id]; if (p) [n.x, n.y, n.z] = p; }
  if (!TVM) $("unames").innerHTML = data.nodes.filter(n => n.k === "album" || n.deg >= 3).map(n => `<option value="${esc(n.name)}">`).join("");
  const links = data.links.map(l => ({source: l.s, target: l.t, g: l.g, w: l.w || 1}));
  queue.length = 0;
  graph.graphData({nodes: data.nodes, links});
  graph.d3Force("link").distance(l => albumsOnly ? 70 / Math.sqrt(l.w) : l.g === "artist" ? 18 : 34)
    .strength(albumsOnly ? (l => Math.min(1, 0.15 + l.w / 6)) : defaultStrength);
  graph.d3Force("charge").strength(albumsOnly ? -60 : -28);
  graph.warmupTicks(saved ? 0 : 60).cooldownTicks(saved ? 0 : 250);
  graph.onEngineStop(() => {
    const pos = {};
    for (const n of data.nodes) pos[n.id] = [Math.round(n.x), Math.round(n.y), Math.round(n.z)];
    try {
      for (const k of Object.keys(localStorage)) if (k.startsWith("maestro.universe.") && k !== key) localStorage.removeItem(k);
      localStorage.setItem(key, JSON.stringify(pos));
    } catch (e) { /* storage full: just lay it out again next time */ }
  });
  setFocus(null); legend(); pump();
  $("ustatus").textContent = albumsOnly
    ? `${data.nodes.length} albums, joined by the people they share. Drag to turn, pinch or scroll to zoom, tap an album.`
    : `${data.nodes.filter(n => n.k === "album").length} albums and ${data.nodes.filter(n => n.k !== "album").length} people and places. Drag to turn, pinch or scroll to zoom, tap anything.`;
  setTimeout(() => { $("ustatus").hidden = true; }, 7000);
  if (TVM) $("ustatus").hidden = true;
  if (presenting) { stops = 0; clearTimeout(tourTimer); tourTimer = setTimeout(nextStop, 5000); }
  const want = new URLSearchParams(location.search).get("focus");
  if (want && byId.get(+want)) setTimeout(() => setFocus(byId.get(+want)), saved ? 600 : 4000);
}

// --- present: full screen, slowly turning, visiting albums with a caption ---------------------------
// For showing on a TV from a laptop, phone or iPad (AirPlay or Chrome's Cast tab). Any tap or key stops it.
let presenting = false, startedAt = 0, tourTimer = null, nowAlbum = null, stops = 0, wake = null;
const AT_ALBUM = 16000, BETWEEN = 9000;

// frame where most of the universe is: loosely linked albums drift far out, and fitting them all
// shrinks the main cluster to a dot, so frame the nearest 85% and let the stragglers fall off the edge
function overview(ms) {
  const pts = data.nodes.filter(n => n.x != null);
  if (!pts.length) return;
  const c = {x: 0, y: 0, z: 0};
  for (const n of pts) { c.x += n.x / pts.length; c.y += n.y / pts.length; c.z += n.z / pts.length; }
  const d = pts.map(n => Math.hypot(n.x - c.x, n.y - c.y, n.z - c.z)).sort((a, b) => a - b);
  const r = d[Math.floor(d.length * 0.85)] || 100;
  const cam = graph.camera().position;
  let v = {x: cam.x - c.x, y: cam.y - c.y, z: cam.z - c.z};
  const len = Math.hypot(v.x, v.y, v.z) || 1;
  v = {x: v.x / len, y: v.y / len, z: v.z / len};
  const dist = r * 2.4;
  graph.cameraPosition({x: c.x + v.x * dist, y: c.y + v.y * dist, z: c.z + v.z * dist}, c, ms);
}

// the tour favours what's actually played, with connections counting a little, and keeps moving around:
// no album again within 25 stops, no artist again within 6 (a shelf of one band shouldn't take over)
const seenAlbums = [], seenArtists = [];
function pickAlbum() {
  const albums = data.nodes.filter(n => n.k === "album" && (adj.get(n.id) || []).length >= 1);
  const all = albums.length ? albums : data.nodes.filter(n => n.k === "album");
  const fresh = all.filter(n => n !== focus && !seenAlbums.includes(n.id) && !(n.artist && seenArtists.includes(n.artist)));
  const list = fresh.length ? fresh : all.filter(n => n !== focus);
  // most of a library is never played, so a played album weighs much more: about half the stops are music you play
  const weight = n => (n.plays ? 8 * Math.sqrt(1 + Math.min(n.plays, 40)) : 1) * (1 + Math.min((adj.get(n.id) || []).length, 8) / 8);
  let total = 0; for (const n of list) total += weight(n);
  let r = Math.random() * total, pick = list[list.length - 1] || all[0];
  for (const n of list) { r -= weight(n); if (r <= 0) { pick = n; break; } }
  return pick;
}
function visited(n) {
  seenAlbums.push(n.id); if (seenAlbums.length > 25) seenAlbums.shift();
  if (n.artist) { seenArtists.push(n.artist); if (seenArtists.length > 6) seenArtists.shift(); }
}

function caption(n, lead) {
  const near = (adj.get(n.id) || []).map(id => byId.get(id)).filter(Boolean);
  let line;
  if (albumsOnly) {
    const top = near.sort((a, b) => (via.get(n.id + "-" + b.id) || []).length - (via.get(n.id + "-" + a.id) || []).length).slice(0, 3);
    line = top.length ? top.map(m => `<li>${esc(m.name)}${m.year ? ` <em>${m.year}</em>` : ""}<small>through ${esc((via.get(n.id + "-" + m.id) || []).slice(0, 2).join(", "))}</small></li>`).join("") : "";
  } else {
    const people = near.filter(m => m.k !== "album").sort((a, b) => b.deg - a.deg);
    const reach = new Set(); for (const p of people) for (const a of adj.get(p.id) || []) if (a !== n.id) reach.add(a);
    line = people.length ? `<li>${people.length} ${people.length === 1 ? "person links" : "people link"} it to ${reach.size} other albums</li>`
      + people.slice(0, 3).map(p => `<li>${esc(p.name)}<small>${esc(GROUP_LABEL[p.g] || "")} · on ${p.deg} albums</small></li>`).join("") : "";
  }
  const kicker = lead || [n.year, n.genre].filter(Boolean).join(" · ") || "Album";
  $("ucap").innerHTML = `<img src="/art/${n.id}/thumb" alt="" onerror="this.remove()"><div><p class="kicker">${esc(kicker)}</p>
    <h2>${esc(n.name)}</h2><ul>${line}</ul></div>`;
  $("ucap").hidden = false;
}

function nextStop() {
  clearTimeout(tourTimer);
  if (!presenting || !data) return;
  const playing = nowAlbum && byId.get(nowAlbum);
  const n = playing && stops % 3 === 0 ? playing : pickAlbum();  // come back to what's playing every third stop
  stops++;
  visited(n);
  setFocus(n, false);
  caption(n, n === playing ? "Now playing" : null);
  tourTimer = setTimeout(() => {
    if (!presenting) return;
    setFocus(null, false); $("ucap").hidden = true;
    overview(4000);
    tourTimer = setTimeout(nextStop, BETWEEN);
  }, AT_ALBUM);
}

async function present(on) {
  if (on === presenting || !graph) return;
  presenting = on;
  document.body.classList.toggle("presenting", on);
  const controls = graph.controls();
  controls.autoRotate = on; controls.autoRotateSpeed = 0.45;
  if (on) {
    startedAt = Date.now(); stops = 0;
    setFocus(null);
    const el = $("uni");
    try { await (el.requestFullscreen || el.webkitRequestFullscreen || (() => {})).call(el); } catch (e) { /* the page fills the window anyway */ }
    try { wake = await navigator.wakeLock?.request("screen"); } catch (e) { wake = null; }  // keep the screen on
    overview(2500);
    tourTimer = setTimeout(nextStop, 7000);
  } else {
    clearTimeout(tourTimer); $("ucap").hidden = true; setFocus(null); overview(1200);
    try { wake && wake.release(); } catch (e) {} wake = null;
    if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
  }
}
const stopPresenting = () => { if (presenting && !TVM && Date.now() - startedAt > 800) present(false); };
document.addEventListener("keydown", e => { if (presenting && !TVM) { e.preventDefault(); present(false); } }, true);
document.addEventListener("pointerdown", e => { if (presenting) { e.stopPropagation(); e.preventDefault(); stopPresenting(); } }, true);
document.addEventListener("fullscreenchange", () => { if (!document.fullscreenElement && presenting && !TVM) present(false); });
document.addEventListener("visibilitychange", async () => {
  if (presenting && !document.hidden && !wake) try { wake = await navigator.wakeLock?.request("screen"); } catch (e) {}
});
// follow the music: when the album changes, go and look at it
document.addEventListener("maestro:now", e => {
  const id = e.detail && e.detail.now && e.detail.now.entity_id;
  if (!id || id === nowAlbum) return;
  nowAlbum = id;
  if (presenting && byId.get(id)) { stops = 0; nextStop(); }
});

async function start() {
  await loadScript("/static/vendor/3d-force-graph.min.js?c92");
  const el = $("space");
  graph = new ForceGraph3D(el, {controlType: "orbit"})
    .backgroundColor("#090B14")
    .showNavInfo(false)
    .nodeId("id")
    .nodeRelSize(3)
    .nodeVal(n => n.k === "album" ? 4 : 1 + Math.min(n.deg, 25) / 4)
    .nodeColor(colourOf)
    .nodeResolution(10)
    .nodeOpacity(0.95)
    .nodeLabel(n => `<div class="utip">${esc(n.name)}<small>${n.k === "album" ? (n.year || "") : (GROUP_LABEL[n.g] || "")}</small></div>`)
    .nodeThreeObject(n => n.k === "album" ? albumSprite(n) : null)
    .linkColor(linkColour)
    .linkOpacity(0.22)
    .linkWidth(0)
    .enableNodeDrag(false)
    .cooldownTime(9000)
    .onNodeClick(n => setFocus(n))
    .onBackgroundClick(() => setFocus(null));
  graph.d3Force("charge").strength(-28);
  graph.d3Force("link").distance(l => l.g === "artist" ? 18 : 34);
  defaultStrength = graph.d3Force("link").strength();  // d3's own: weaker for well-connected nodes
  const size = () => graph.width(el.clientWidth).height(el.clientHeight);
  size(); window.addEventListener("resize", size);
  // a link can open a view directly: ?show=albums and/or ?present=1
  const qp = new URLSearchParams(location.search);
  if (!TVM && ["connectors", "everyone", "albums"].includes(qp.get("show"))) $("ushow").value = qp.get("show");
  const loaded = await load();
  if (TVM && loaded === false) return;  // the TV's watchdog takes it back to the usual TV page
  if (TVM) { present(true); followTv(); if (window.__uniStarted) window.__uniStarted(); }
  else if (qp.get("present") === "1") present(true);
}

// on a TV: learn what the speaker plays from the TV feed, and hand back to the TV page when another view is picked
function followTv() {
  let failures = 0;
  const back = show => location.replace(tvq(`/tv?player=${encodeURIComponent(TVM.player)}&show=${encodeURIComponent(show)}`));
  async function poll() {
    try {
      const r = await fetch(tvq(`/api/tv/now?player=${encodeURIComponent(TVM.player)}&show=universe`));
      if (r.status === 403) { $("ustatus").textContent = "This TV link was reset. Cast to the TV again from Mneme."; $("ustatus").hidden = false; return; }
      if (!r.ok) return;
      failures = 0;
      const d = await r.json();
      if (d.show && d.show !== "universe") return back(d.show);
      document.dispatchEvent(new CustomEvent("maestro:now", {detail: {player: d.player, now: d.now}}));
    } catch (e) { if (++failures > 5) { $("ustatus").textContent = "Can't reach Mneme…"; $("ustatus").hidden = false; } }
  }
  poll(); setInterval(poll, 4000);
}

if (!TVM) $("ucolour").addEventListener("change", e => { mode = e.target.value; setFocus(focus); legend();
  for (const n of data.nodes) if (n.__sprite && !n.__sprite.material.map) n.__sprite.material.color.set(colourOf(n)); });
if (!TVM) $("ushow").addEventListener("change", load);
if (!TVM) $("usearch").addEventListener("change", e => {
  const q = e.target.value.trim().toLowerCase();
  const hit = data.nodes.find(n => n.name.toLowerCase() === q) || data.nodes.find(n => n.name.toLowerCase().includes(q));
  if (hit) { setFocus(hit); e.target.blur(); }
});
if (!TVM) $("upresent").addEventListener("click", () => present(true));
if (!TVM) $("ufull").addEventListener("click", () => {
  const el = $("uni");
  if (document.fullscreenElement) document.exitFullscreen(); else (el.requestFullscreen || el.webkitRequestFullscreen || (() => {})).call(el);
});

start().catch(err => { $("ustatus").textContent = "The 3D view couldn't start on this device: " + err; });
