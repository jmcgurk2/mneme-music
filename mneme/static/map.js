// Relationship map, in the style of the arix evidence map: pick a group on the left, see it as one ring,
// read the numbered list on the right, jump sideways with the chips underneath.
(function () {
  const app = document.getElementById("mapapp");
  if (!app) return;
  const centre = +app.dataset.centre;
  localStorage.setItem("maestro.lastmap", String(centre));
  const $ = id => document.getElementById(id);
  const NS = "http://www.w3.org/2000/svg";
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  const COLOR = {artist: "#E2B866", performer: "#7FB8D6", writer: "#B89BE0", production: "#8CCB9B", art: "#E08C9B", studio: "#9EA3BE"};
  const MAX_RING = 24;
  let data = null, group = null, picked = null;

  const el = (tag, attrs, parent) => { const e = document.createElementNS(NS, tag); for (const k in attrs) e.setAttribute(k, attrs[k]); if (parent) parent.appendChild(e); return e; };
  const pageOf = n => n.kind === "album" ? `/album/${n.id}` : n.kind === "studio" ? `/studio/${n.id}` : `/person/${n.id}`;
  const kindLabel = n => n.kind === "album" ? (n.owned ? "Album · in your library" : "Album · not in your library") : n.kind === "studio" ? "Place" : n.kind === "artist" ? "Artist" : "Person";
  function wrap(text, max) {
    const out = []; let line = "";
    String(text).split(" ").forEach(w => { if ((line + " " + w).trim().length > max && line) { out.push(line); line = w; } else line = (line + " " + w).trim(); });
    if (line) out.push(line);
    return out.slice(0, 3);
  }

  // Everything at once: each connection keeps its own group's colour; the ring shows the most involved,
  // taking some from every group so none disappears.
  function everyone(groups) {
    const items = [], seen = new Set();
    for (const g of groups) for (const n of g.items) if (!seen.has(n.id)) { seen.add(n.id); items.push({...n, g: g.key, glabel: g.label}); }
    const quota = Math.max(3, Math.floor(MAX_RING / groups.length));
    const ring = [], left = [];
    for (const g of groups) {
      const mine = items.filter(n => n.g === g.key);
      ring.push(...mine.slice(0, quota)); left.push(...mine.slice(quota));
    }
    left.sort((a, b) => b.weight - a.weight);
    while (ring.length < MAX_RING && left.length) ring.push(left.shift());
    const order = Object.fromEntries(groups.map((g, i) => [g.key, i]));
    ring.sort((a, b) => order[a.g] - order[b.g] || b.weight - a.weight);  // colours sit together round the ring
    const also = new Map();
    for (const g of groups) for (const m of g.also) also.set(m.id, {...m, n: (also.get(m.id)?.n || 0) + m.n});
    return {key: "all", label: "Everyone", items, ring, also: [...also.values()].sort((a, b) => b.n - a.n).slice(0, 12)};
  }
  const colorOf = n => COLOR[n.g || group.key];

  async function load() {
    const r = await fetch(`/api/map/${centre}/focus`);
    if (!r.ok) { $("detail").innerHTML = "<p>Couldn't load the map.</p>"; return; }
    data = await r.json();
    if (data.groups.length > 1) data.groups.unshift(everyone(data.groups));
    const want = decodeURIComponent((location.hash.match(/group=(\w+)/) || [])[1] || "");
    const g = data.groups.find(x => x.key === want) || data.groups[0];
    groupsList();
    if (g) pick(g.key); else $("detail").innerHTML = "<p class='muted'>Nothing is connected here yet.</p>";
  }

  function groupsList() {
    const ul = $("groupList"); ul.textContent = "";
    for (const g of data.groups) {
      const li = document.createElement("li");
      const b = document.createElement("button"); b.type = "button"; b.dataset.key = g.key;
      b.innerHTML = `<span class="gname">${esc(g.label)}</span><span class="gnum">${g.items.length}</span>
        <span class="gbar">${g.items.slice(0, 24).map(n => `<i style="background:${COLOR[n.g || g.key]}"></i>`).join("")}</span>`;
      b.addEventListener("click", () => { pick(g.key); history.replaceState(null, "", `#group=${g.key}`); });
      li.appendChild(b); ul.appendChild(li);
    }
  }

  function pick(key) {
    group = data.groups.find(x => x.key === key);
    picked = null;
    document.querySelectorAll("#groupList button").forEach(b => b.classList.toggle("on", b.dataset.key === key));
    draw(); showGroup(); also();
  }

  function draw() {
    const svg = $("ring"); svg.replaceChildren();
    const box = svg.getBoundingClientRect();
    const W = box.width || 700, H = Math.max(box.height, 440);
    svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
    const narrow = W < 560;
    const items = (group.ring || group.items).slice(0, MAX_RING);
    const cx = W / 2, cy = H / 2 - 6;
    const R = narrow ? Math.min(W / 2 - 40, H * 0.36) : Math.max(110, Math.min(W / 2 - 180, H * 0.36));
    const compact = narrow && items.length > 6;
    const defs = el("defs", {}, svg);
    const pos = items.map((n, i) => { const a = -Math.PI / 2 + (i / items.length) * Math.PI * 2; return {n, a, x: cx + R * Math.cos(a), y: cy + R * Math.sin(a)}; });
    pos.forEach(p => el("line", {x1: cx, y1: cy, x2: p.x, y2: p.y, class: "spoke"}, svg));
    // centre: the cover or the photo, with the count
    const c = data.centre, cg = el("g", {transform: `translate(${cx},${cy})`}, svg);
    const img = c.kind === "album" ? c.art : c.face;
    el("circle", {r: 40, class: "cbg"}, cg);
    if (img) { el("clipPath", {id: "cclip"}, defs).appendChild(el("circle", {r: 40})); el("image", {href: img, x: -40, y: -40, width: 80, height: 80, "clip-path": "url(#cclip)", preserveAspectRatio: "xMidYMid slice", class: "cimg"}, cg); }
    el("circle", {r: 40, class: "cring"}, cg);
    const badge = el("g", {transform: "translate(30,-30)"}, cg);
    el("circle", {r: 15, class: "cbadge"}, badge);
    el("text", {"text-anchor": "middle", dy: 5, class: "cnum"}, badge).textContent = group.items.length;
    if (!narrow) wrap(group.label, 16).forEach((w, i) => { el("text", {"text-anchor": "middle", y: 62 + i * 17, class: "clbl"}, cg).textContent = w; });

    pos.forEach((p, idx) => {
      const n = p.n, right = Math.cos(p.a) >= 0;
      const above = Math.sin(p.a) < 0 && Math.abs(Math.cos(p.a)) < 0.15, below = Math.sin(p.a) > 0 && Math.abs(Math.cos(p.a)) < 0.15;
      const g = el("g", {class: "rnode" + (picked === n.id ? " sel" : ""), transform: `translate(${p.x},${p.y})`, tabindex: 0, role: "button", "aria-label": n.name}, svg);
      const pic = n.kind === "album" ? n.art : n.face, r = compact ? 13 : pic ? 15 : 9;
      if (pic && !compact) {
        el("clipPath", {id: "c" + n.id}, defs).appendChild(n.kind === "album" ? el("rect", {x: -r, y: -r, width: 2 * r, height: 2 * r, rx: 4}) : el("circle", {r}));
        el("image", {href: pic, x: -r, y: -r, width: 2 * r, height: 2 * r, "clip-path": `url(#c${n.id})`, preserveAspectRatio: "xMidYMid slice"}, g);
        n.kind === "album" ? el("rect", {x: -r, y: -r, width: 2 * r, height: 2 * r, rx: 4, class: "rrim", stroke: colorOf(n)}, g)
                           : el("circle", {r, class: "rrim", stroke: colorOf(n)}, g);
      } else {
        el("circle", {r, fill: colorOf(n), class: n.kind === "album" && !n.owned ? "notlib" : ""}, g);
      }
      if (compact) { el("text", {"text-anchor": "middle", dy: 4, class: "rnum"}, g).textContent = idx + 1; }
      else {
        const lines = wrap(n.name, narrow ? 14 : 22), t = el("text", {class: "rlbl"}, g), off = r + 6;
        if (above || below) {
          t.setAttribute("text-anchor", "middle");
          lines.forEach((ln, i) => { const s = el("tspan", {x: 0, y: above ? -off - 4 - (lines.length - 1 - i) * 15 : off + 12 + i * 15}, t); s.textContent = ln; });
        } else {
          t.setAttribute("text-anchor", right ? "start" : "end");
          lines.forEach((ln, i) => { const s = el("tspan", {x: right ? off : -off, y: 4 + (i - (lines.length - 1) / 2) * 15}, t); s.textContent = ln; });
        }
      }
      g.addEventListener("click", () => showItem(n.id));
      g.addEventListener("keydown", ev => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); showItem(n.id); } });
    });
    const more = group.items.length - items.length;
    const shown = group.key === "all" ? data.groups.filter(g => g.key !== "all") : [group];
    $("legend").innerHTML = shown.map(g => `<span><i style="background:${COLOR[g.key]}"></i>${esc(g.label)}</span>`).join("") +
      (more > 0 ? `<span class="muted">The ring shows ${items.length} of ${group.items.length}; everyone is in the list.</span>` : "");
  }

  function showGroup() {
    const box = $("detail");
    let i = 0, last = null;
    const rows = group.items.map(n => {
      const head = group.key === "all" && n.g !== last ? `<li class="mhead">${esc(n.glabel)}</li>` : "";
      last = n.g; i += 1;
      return head + `<li><span class="dot" style="background:${colorOf(n)}"></span>
        <button type="button" data-id="${n.id}"><strong>${i}. ${esc(n.name)}</strong><span>${esc(n.role)}</span></button></li>`;
    }).join("");
    box.innerHTML = `<p class="kicker">${esc(group.label)}</p><h2>${esc(data.centre.name)}</h2><ol class="mlist">${rows}</ol>`;
    box.querySelectorAll("button[data-id]").forEach(b => b.addEventListener("click", () => showItem(+b.dataset.id)));
  }

  function showItem(id) {
    picked = id;
    document.querySelectorAll(".rnode").forEach(g => g.classList.toggle("sel", g.getAttribute("aria-label") === (group.items.find(x => x.id === id) || {}).name));
    const n = group.items.find(x => x.id === id);
    if (!n) return;
    const pic = n.kind === "album" ? `<img class="selart" src="${esc(n.art)}" alt="">` : n.face ? `<img class="face xl" src="${esc(n.face)}" alt="">` : `<span class="face xl" aria-hidden="true">${esc(n.initials)}</span>`;
    const box = $("detail");
    box.innerHTML = `<button type="button" class="back">← ${esc(group.label)}</button>
      <div class="selhead">${pic}<div><p class="kicker">${esc(kindLabel(n))}</p><h2>${esc(n.name)}</h2></div></div>
      <p class="role">${esc(n.role)}</p>
      <div class="selbtns"><a class="btn primary sm" href="/map/${n.id}">Centre the map here</a><a class="btn ghost sm" href="${pageOf(n)}">Open page</a>
        ${n.kind === "album" && n.owned ? `<button class="btn ghost sm" type="button" id="playit">▶ Play</button>` : ""}</div>`;
    box.querySelector(".back").addEventListener("click", () => { picked = null; showGroup(); draw(); });
    const play = box.querySelector("#playit");
    if (play) play.addEventListener("click", () => window.maestroPlay && window.maestroPlay({entity_id: n.id}, play));
    const to = $("pf-to");
    if (!to.value || to.dataset.auto) { to.value = n.name; to.dataset.id = n.id; to.dataset.auto = "1"; }
  }

  function also() {
    const box = $("also");
    if (!group.also.length) { box.textContent = ""; return; }
    const what = data.centre.kind === "album" ? "These people are also on" : "These albums also feature";
    box.innerHTML = `<span class="muted small">${what}:</span> ` + group.also.map(m =>
      `<a class="chip plain" href="/map/${m.id}">${esc(m.name)} <span class="r">(${m.n})</span></a>`).join("");
  }

  let resizeTimer = null;
  window.addEventListener("resize", () => { clearTimeout(resizeTimer); resizeTimer = setTimeout(() => { if (group) draw(); }, 200); });

  // --- path finder ----------------------------------------------------
  function autocomplete(input) {
    const list = input.parentElement.querySelector(".aclist");
    let timer = null;
    input.addEventListener("input", () => {
      input.dataset.id = ""; delete input.dataset.auto;
      clearTimeout(timer);
      timer = setTimeout(async () => {
        const r = await fetch(`/api/map/find?q=${encodeURIComponent(input.value)}`);
        const hits = r.ok ? await r.json() : [];
        list.innerHTML = hits.map(h => `<li><button type="button" data-id="${h.id}">${esc(h.name)} <span>${esc(h.kind === "album" ? "album" : h.kind)}</span></button></li>`).join("");
        list.hidden = !hits.length;
        list.querySelectorAll("button").forEach(b => b.addEventListener("click", () => {
          input.value = b.firstChild.textContent.trim(); input.dataset.id = b.dataset.id; list.hidden = true;
        }));
      }, 180);
    });
    input.addEventListener("blur", () => setTimeout(() => { list.hidden = true; }, 200));
  }
  const from = $("pf-from"), to = $("pf-to"), out = $("pf-out");
  autocomplete(from); autocomplete(to);
  $("pf-go").addEventListener("click", async () => {
    if (!from.dataset.id || !to.dataset.id) { out.innerHTML = "<li class='r'>Pick both names from the suggestions.</li>"; return; }
    out.innerHTML = "<li class='r'>Searching…</li>";
    const r = await fetch(`/api/map/path?start=${from.dataset.id}&goal=${to.dataset.id}`);
    if (!r.ok) { out.innerHTML = `<li class='r'>${esc((await r.json()).detail || "No connection found.")}</li>`; return; }
    const {steps} = await r.json();
    if (!steps.length) { out.innerHTML = "<li class='r'>That's the same one.</li>"; return; }
    out.innerHTML = `<li class="r">${steps.length} step${steps.length > 1 ? "s" : ""}</li>` + steps.map(s => {
      const who = s.from.kind === "album" ? s.to : s.from, album = s.from.kind === "album" ? s.from : s.to;
      return `<li><a href="/map/${s.to.id}">${esc(s.to.name)}</a><span>${esc(who.name)}: ${esc(s.label)} · ${esc(album.name)}</span></li>`;
    }).join("");
  });

  load();
})();
