// Player bar: picks a Music Assistant player, shows what's on, sends commands.
// Music Assistant does the playing, so closing Mneme never stops the music.
(function () {
  const $ = id => document.getElementById(id);
  const sel = $("room"), title = $("now-title"), sub = $("now-sub"), pp = $("pp"), vol = $("vol");
  const seek = $("seek"), tEl = $("t-el"), tDu = $("t-du"), art = $("now-art"), link = $("now-link"), fill = $("bar-fill");
  let players = [], chosen = localStorage.getItem("maestro.player") || "", now = null, lastKey = "";
  let base = null; // {elapsed, at, playing, duration}

  const enc = encodeURIComponent;
  async function post(url, body) {
    const r = await fetch(url, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body || {})});
    if (!r.ok) { let d = r.statusText; try { d = (await r.json()).detail || d; } catch (e) {} throw new Error(d); }
    return r.json();
  }
  const fmt = s => { s = Math.max(0, Math.floor(s || 0)); return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0"); };
  const current = () => players.find(x => x.id === chosen);

  // for the now-playing page: the chosen player, what's on, and where in the track we are
  window.maestroPosition = () => base ? Math.min(base.duration || 1e9, base.elapsed + (base.playing ? (Date.now() - base.at) / 1000 : 0)) : 0;
  function announce() { document.dispatchEvent(new CustomEvent("maestro:now", {detail: {player: current(), now}})); }

  function tick() {
    if (!base || !base.duration) { tEl.textContent = "0:00"; tDu.textContent = "0:00"; fill.style.width = "0"; return; }
    let pos = base.elapsed + (base.playing ? (Date.now() - base.at) / 1000 : 0);
    pos = Math.min(pos, base.duration);
    if (document.activeElement !== seek) { seek.max = base.duration; seek.value = pos; }
    tEl.textContent = fmt(pos); tDu.textContent = fmt(base.duration);
    fill.style.width = (100 * pos / base.duration) + "%";
  }

  function markTrack() {
    document.querySelectorAll(".track.on").forEach(t => t.classList.remove("on"));
    const list = document.querySelector(".tracks[data-album]");
    if (!list || !now || String(now.entity_id) !== list.dataset.album) return;
    const t = list.querySelector(`.track[data-disc="${now.disc || 1}"][data-n="${now.track}"]`);
    if (t) t.classList.add("on");
  }

  async function loadNow(p) {
    const key = p.id + "|" + (p.title || "") + "|" + (p.album || "");
    if (key === lastKey) { document.dispatchEvent(new CustomEvent("maestro:state", {detail: {player: p}})); return; }
    lastKey = key;
    try { const r = await fetch(`/api/player/${enc(p.id)}/now`); now = r.ok ? await r.json() : null; } catch (e) { now = null; }
    link.href = "/now";
    mapLink();
    markTrack();
    announce();
  }

  // The menu's Map follows the page you're on (album, person, studio); elsewhere it opens the map
  // of what's playing, or the last map you looked at.
  function mapLink() {
    const a = $("nav-map");
    if (!a || a.dataset.fixed === "1") return;
    const id = (now && now.entity_id) || localStorage.getItem("maestro.lastmap");
    a.href = id ? `/map/${id}` : "/map";
  }
  mapLink();

  function render() {
    const p = current();
    if (!p) { title.textContent = "Choose a speaker"; sub.textContent = ""; base = null; tick(); return; }
    title.textContent = p.title || (p.state === "idle" ? "Nothing playing" : (p.state || ""));
    sub.textContent = [p.artist, p.album].filter(Boolean).join(" · ") || p.name;
    art.src = p.art || "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7";
    art.style.visibility = p.art ? "visible" : "hidden";
    const playing = p.state === "playing";
    pp.textContent = playing ? "❚❚" : "▶";
    pp.setAttribute("aria-label", playing ? "Pause" : "Play");
    // grouped: the main slider is the whole group's volume; alone: that speaker's
    const grouped = p.members.length > 0, level = grouped ? p.group_volume : p.volume;
    vol.disabled = !p.can_volume;
    vol.setAttribute("aria-label", grouped ? `Volume for ${p.name} and its group` : `Volume for ${p.name}`);
    if (!busy(vol) && level != null) vol.value = level;
    seek.disabled = !p.can_seek || !p.duration;
    base = {elapsed: p.elapsed || 0, at: Date.now(), playing, duration: p.duration || 0};
    tick();
    loadNow(p);
    renderRooms();
  }

  async function refresh() {
    try {
      const r = await fetch("/api/players");
      if (!r.ok) return;
      players = await r.json();
      // followers of a group play whatever their leader plays, so offer the leaders
      const pick = players.filter(p => p.available && !p.synced_to);
      sel.replaceChildren(...pick.map(p => {
        const o = document.createElement("option");
        o.value = p.id;
        // ● only when Music Assistant is playing music there; a TV or line-in says so instead
        const mark = p.source ? ` · ${p.source}` : p.state === "playing" ? " ●" : p.state === "paused" ? " (paused)" : "";
        o.textContent = p.name + (p.members.length ? ` +${p.members.length}` : "") + mark;
        return o;
      }));
      const me = players.find(p => p.id === chosen);
      if (me && me.synced_to) chosen = me.synced_to;
      if (!pick.some(p => p.id === chosen) && pick.length) chosen = (pick.find(p => p.state === "playing" && !p.source) || pick[0]).id;
      sel.value = chosen;
      render();
    } catch (e) { /* keep the last view */ }
  }

  // --- volume: send while dragging (a few times a second), and don't let refreshes fight the finger ---
  const touched = new WeakMap();
  const busy = el => document.activeElement === el || Date.now() - (touched.get(el) || 0) < 2500;
  function volumeSlider(el, send) {
    let timer = null, last = null;
    const go = () => { timer = null; if (last !== +el.value) { last = +el.value; send(last).catch(e => alert("Couldn't change the volume: " + e.message)); } };
    el.addEventListener("input", () => { touched.set(el, Date.now()); if (!timer) timer = setTimeout(go, 250); });
    el.addEventListener("change", () => { touched.set(el, Date.now()); clearTimeout(timer); go(); });
  }
  volumeSlider(vol, level => {
    const p = current();
    if (!p) return Promise.resolve();
    return post(`/api/player/${enc(p.id)}/${p.members.length ? "group_volume" : "volume"}`, {level});
  });

  // --- speakers panel: a volume for each speaker in the group, and (members only) grouping ---
  const roomsBox = $("rooms"), roomsBtn = $("rooms-btn"), roomsList = $("rooms-list"), volList = $("vol-list");
  let volKey = "";
  function renderVolumes(p) {
    const ids = [p.id, ...p.members];
    const list = ids.map(id => players.find(x => x.id === id)).filter(Boolean);
    const key = list.map(x => x.id).join(",");
    if (key !== volKey) {  // rebuild only when the set of speakers changes
      volKey = key;
      volList.replaceChildren(...list.map(x => {
        const row = document.createElement("div"); row.className = "volrow";
        const name = document.createElement("label"); name.textContent = x.name + (x.id === p.id && list.length > 1 ? " (leads)" : "");
        const r = document.createElement("input"); r.type = "range"; r.min = 0; r.max = 100; r.dataset.pid = x.id;
        r.id = name.htmlFor = "vol-" + x.id.replace(/[^\w-]/g, "_");
        r.disabled = !x.can_volume;
        const num = document.createElement("span"); num.className = "volnum";
        r.addEventListener("input", () => { num.textContent = r.value; });
        volumeSlider(r, level => post(`/api/player/${enc(x.id)}/volume`, {level}));
        row.append(name, r, num);
        return row;
      }));
    }
    volList.querySelectorAll("input[type=range]").forEach(r => {
      const x = players.find(y => y.id === r.dataset.pid);
      if (x && !busy(r) && x.volume != null) { r.value = x.volume; r.nextSibling.textContent = x.volume; }
    });
  }
  function renderRooms() {
    if (!roomsBox || roomsBox.hidden) return;
    const p = current();
    if (!p) { volList.textContent = "Choose a speaker first."; volKey = ""; if (roomsList) roomsList.textContent = ""; return; }
    renderVolumes(p);
    if (!roomsList) return;  // guests can change volume but not regroup
    if (!p.can_group) { roomsList.textContent = `${p.name} can't be grouped with other speakers.`; return; }
    const others = players.filter(x => x.available && p.can_group_with.includes(x.id));
    if (!others.length) { roomsList.textContent = "No other speakers can join this one."; return; }
    const want = others.map(x => x.id + (p.members.includes(x.id) ? "1" : "0")).join(",");
    if (roomsList.dataset.key === want) return;  // unchanged: keep focus where it is
    roomsList.dataset.key = want;
    roomsList.replaceChildren(...others.map(x => {
      const l = document.createElement("label"); l.className = "roomrow";
      const c = document.createElement("input"); c.type = "checkbox"; c.checked = p.members.includes(x.id);
      c.addEventListener("change", async () => {
        c.disabled = true;
        try { await post(`/api/player/${enc(p.id)}/rooms`, c.checked ? {add: [x.id]} : {remove: [x.id]}); }
        catch (e) { alert("Couldn't change the group: " + e.message); c.checked = !c.checked; }
        finally { c.disabled = false; roomsList.dataset.key = ""; setTimeout(refresh, 800); }
      });
      l.append(c, document.createTextNode(" " + x.name));
      return l;
    }));
  }
  if (roomsBtn) roomsBtn.addEventListener("click", () => {
    roomsBox.hidden = !roomsBox.hidden; roomsBtn.setAttribute("aria-expanded", String(!roomsBox.hidden));
    volKey = ""; if (roomsList) roomsList.dataset.key = ""; renderRooms();
  });
  document.addEventListener("click", e => {
    if (roomsBox && !roomsBox.hidden && !roomsBox.contains(e.target) && e.target !== roomsBtn) { roomsBox.hidden = true; roomsBtn.setAttribute("aria-expanded", "false"); }
  });

  // --- controls -------------------------------------------------------
  const cmd = (c, body) => chosen && post(`/api/player/${enc(chosen)}/${c}`, body).then(refresh).catch(e => alert(e.message));
  sel.addEventListener("change", () => { chosen = sel.value; localStorage.setItem("maestro.player", chosen); lastKey = ""; volKey = ""; render(); });
  pp.addEventListener("click", () => cmd("play_pause"));
  $("prev").addEventListener("click", () => cmd("previous"));
  $("next").addEventListener("click", () => cmd("next"));
  seek.addEventListener("change", () => { if (base) { base.elapsed = +seek.value; base.at = Date.now(); } cmd("seek", {position: +seek.value}); seek.blur(); });
  link.addEventListener("click", e => { if (!current()) e.preventDefault(); });

  // Play an album (or start at a track) on the chosen speaker; other pages call this too.
  async function playNow(body, button) {
    if (!chosen) { alert("Choose a speaker first (in the player bar)."); return; }
    if (button) button.disabled = true;
    try { await post("/api/play", {...body, player_id: chosen}); lastKey = ""; setTimeout(refresh, 1500); }
    catch (e) { alert("Couldn't play: " + e.message); }
    finally { if (button) button.disabled = false; }
  }
  window.maestroPlay = playNow;  // body: {entity_id[, track_id, ma_uri]}, {library_id[, track_uri]} or {track_uri}
  document.querySelectorAll("[data-play]").forEach(b => b.addEventListener("click", () => {
    const body = {entity_id: +b.dataset.play};
    if (b.dataset.track) body.track_id = +b.dataset.track;
    playNow(body, b);
  }));

  // a single song (Singles, an artist's page)
  document.addEventListener("click", e => {
    const b = e.target.closest("[data-play-track]");
    if (b) playNow({track_uri: b.dataset.playTrack}, b);
  });

  // Radio from an album, person or track: a journey now, more connected music as it runs low
  document.addEventListener("click", async e => {
    const b = e.target.closest("[data-radio]");
    if (!b || !b.dataset.id) return;
    if (!chosen) { alert("Choose a speaker first (in the player bar)."); return; }
    b.disabled = true;
    try {
      const r = await post("/api/radio", {player_id: chosen, kind: b.dataset.radio, entity_id: +b.dataset.id});
      lastKey = ""; setTimeout(refresh, 1500);
      b.textContent = `Radio on (${r.queued} tracks queued)`;
    } catch (err) { alert("Couldn't start the radio: " + err.message); }
    finally { b.disabled = false; }
  });

  refresh();
  setInterval(refresh, 5000);
  setInterval(tick, 1000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
})();
