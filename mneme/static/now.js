// Now playing: follows the speaker chosen in the player bar. Lyrics scroll with the song when they're timed.
(function () {
  if (!document.getElementById("nowapp")) return;
  const $ = id => document.getElementById(id);
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  let lines = [], lyricsFor = "", active = -1;

  function parseLrc(text) {
    const out = [];
    for (const raw of text.split(/\r?\n/)) {
      const stamps = [...raw.matchAll(/\[(\d+):(\d+(?:\.\d+)?)\]/g)];
      const words = raw.replace(/\[[^\]]*\]/g, "").trim();
      for (const m of stamps) out.push({t: +m[1] * 60 + +m[2], text: words});
    }
    return out.sort((a, b) => a.t - b.t);
  }

  // Music Assistant fetches a track's lyrics the first time it's asked, so ask again a few times
  let lyricsTries = 0;
  async function loadLyrics(uri, again) {
    if (!uri || (uri === lyricsFor && !again)) return;
    if (!again) lyricsTries = 0;
    lyricsFor = uri; lines = []; active = -1;
    const box = $("ly");
    box.innerHTML = "<p class='muted'>Looking for lyrics…</p>"; $("ly-src").hidden = true;
    try {
      const r = await fetch(`/api/lyrics?uri=${encodeURIComponent(uri)}`);
      const d = r.ok ? await r.json() : {};
      if (uri !== lyricsFor) return;
      if (d.lrc) {
        lines = parseLrc(d.lrc);
        box.innerHTML = lines.map((l, i) => `<p data-i="${i}">${esc(l.text) || "♪"}</p>`).join("");
      } else if (d.plain) {
        box.innerHTML = d.plain.split(/\n{2,}/).map(v => `<p>${esc(v).replace(/\n/g, "<br>")}</p>`).join("");
      } else {
        box.innerHTML = "<p class='muted'>No lyrics found for this track.</p>";
        if (++lyricsTries < 4) setTimeout(() => { if (lyricsFor === uri) loadLyrics(uri, true); }, 8000 * lyricsTries);
        return;
      }
      $("ly-src").hidden = false;
    } catch (e) { box.innerHTML = "<p class='muted'>Couldn't load lyrics.</p>"; }
  }

  function follow() {
    if (!lines.length || !window.maestroPosition) return;
    const pos = window.maestroPosition() + 0.3;
    let i = -1;
    while (i + 1 < lines.length && lines[i + 1].t <= pos) i++;
    if (i === active) return;
    const box = $("ly");
    box.querySelector("p.on")?.classList.remove("on");
    active = i;
    const el = box.querySelector(`p[data-i="${i}"]`);
    if (el) {
      el.classList.add("on");
      // keep the current line in view without yanking the page if someone is reading elsewhere
      const top = el.offsetTop - box.offsetTop - box.clientHeight / 3;
      box.scrollTo({top, behavior: "smooth"});
    }
  }
  setInterval(follow, 300);

  const STATES = {writing: "Mneme is writing this album's story right now. It appears here in a few minutes.",
                  next: "This album's story is next for the local AI model. It appears here in a few minutes.",
                  tonight: "This album's story will be written tonight."};
  let storyFor = null;
  function showStory(now) {
    const box = $("np-story");
    $("np-more-wrap").hidden = !now.entity_id;
    if (now.entity_id) $("np-more").href = `/album/${now.entity_id}`;
    if (now.story || now.notes) {
      if (storyFor !== now.entity_id) {
        box.innerHTML = now.story || "<p class='muted'>This album's write-up has notes but no background stories yet.</p>";
        $("np-notes").innerHTML = now.notes || "<p class='muted'>No notes for this album yet.</p>";
        storyFor = now.entity_id;
      }
      return;
    }
    storyFor = null;
    $("np-notes").innerHTML = "<p class='muted'>No notes for this album yet.</p>";
    let msg;
    if (now.entity_id) msg = STATES[now.story_state] || "There's no story for this album yet.";
    else if (now.research_state === "not_found") msg = "Mneme couldn't identify this album on MusicBrainz, so there's no story for it.";
    else if (now.library_id) msg = "Mneme is researching this album now, because it's playing. The credits appear in a minute or two, then the story.";
    else msg = "This isn't an album from your library, so Mneme has no story for it.";
    box.innerHTML = `<p class="muted">${esc(msg)}</p>`;
  }

  // tabs: the story first, lyrics one tap away
  const tabs = [["tab-story", "pane-story"], ["tab-notes", "pane-notes"], ["tab-song", "pane-song"], ["tab-lyrics", "pane-lyrics"]];
  function pick(which, remember = true) {
    if ($(which).hidden) which = "tab-story";  // "This song" only shows for songs with a story
    for (const [t, p] of tabs) { const on = t === which; $(t).setAttribute("aria-selected", String(on)); $(p).hidden = !on; }
    if (remember) localStorage.setItem("maestro.nowtab", which);
  }
  const savedTab = () => tabs.some(([t]) => t === localStorage.getItem("maestro.nowtab")) ? localStorage.getItem("maestro.nowtab") : "tab-story";
  tabs.forEach(([t]) => $(t).addEventListener("click", () => pick(t)));
  pick(savedTab(), false);

  // the song's own story (from its Wikipedia article), fetched once per song
  let songFor = null;
  async function showSong(now) {
    const id = now && now.credits && now.credits.song_notes ? now.credits.song_id : null;
    if (id === songFor) return;
    songFor = id;
    $("tab-song").hidden = !id;
    if (!id) { $("np-songabout").innerHTML = ""; pick(savedTab(), false); return; }
    try {
      const r = await fetch(`/api/song/${id}/about`);
      const a = r.ok ? (await r.json()).about : null;
      if (!a || songFor !== id) return;
      const ps = list => list.map(p => `<p>${esc(p)}</p>`).join("");
      $("np-songabout").innerHTML = `<h2 class="label">${esc(now.title)}</h2>${ps(a.lead)}` +
        a.sections.map((s, i) => `<details${i === 0 && a.lead.length < 2 ? " open" : ""}><summary>${esc(s.heading)}</summary>${ps(s.paras)}</details>`).join("") +
        `<p class="fine">From Wikipedia: <a href="${esc(a.url)}" rel="noopener">${esc(a.title)}</a>, CC BY-SA 4.0. <a href="/song/${id}">Song page</a></p>`;
    } catch (e) { /* the tab stays as it was */ }
    pick(savedTab(), false);
  }

  function show(player, now) {
    if (!player) { $("np-title").textContent = "Choose a speaker in the player bar"; return; }
    $("np-room").textContent = `Now playing · ${player.name}` + (player.members.length ? ` +${player.members.length}` : "");
    if (!now || !now.title) {
      $("np-title").textContent = player.title || "Nothing playing";
      $("np-by").textContent = player.artist || ""; $("np-album").textContent = player.album || "";
      $("np-art").style.visibility = player.art ? "visible" : "hidden";
      if (player.art) $("np-art").src = player.art;
      return;
    }
    $("np-title").textContent = now.title;
    $("np-by").textContent = now.artists.join(", ");
    const albumText = esc(now.album || "") + (now.year ? ` · ${esc(now.year)}` : "");
    $("np-album").innerHTML = now.entity_id ? `<a href="/album/${now.entity_id}">${albumText}</a>` : albumText;
    $("np-next").textContent = now.next ? `Next: ${now.next}` : "";
    const art = now.album_art || (now.art ? now.art + "?size=600" : player.art);
    $("np-art").style.visibility = art ? "visible" : "hidden";
    if (art) $("np-art").src = art;
    const credits = now.credits && now.credits.people.length ? now.credits.people : null;
    $("np-credits-box").hidden = !credits;
    $("np-journey").hidden = !(now.entity_id || (now.credits && now.credits.recording_id));
    $("np-map-link").hidden = !now.entity_id;
    if (now.entity_id) $("np-map-link").href = `/map/${now.entity_id}`;
    $("np-journey-link").hidden = $("np-radio").hidden = !(now.credits && now.credits.recording_id);
    if (now.credits) { $("np-journey-link").href = `/journey/${now.credits.recording_id}`; $("np-radio").dataset.id = now.credits.recording_id; }
    const songLink = now.credits && now.credits.song_id ? `<a href="/song/${now.credits.song_id}">${now.credits.song_notes ? "The song's story" : "About the song"}</a>` : "";
    $("np-song").innerHTML = songLink;
    if (credits) $("np-credits").innerHTML = credits.map(p => `
      <a class="person" href="/person/${p.id}">${p.face ? `<img class="face" src="${esc(p.face)}" alt="">` : `<span class="face" aria-hidden="true">${esc(p.initials)}</span>`}
        <span><span style="font-weight:600">${esc(p.name)}</span><br><span class="r">${esc(p.roles.join(", "))}</span></span></a>`).join("");
    showStory(now);
    showSong(now);
    loadLyrics(now.uri);
  }

  document.addEventListener("maestro:now", e => show(e.detail.player, e.detail.now));
  // while a story or research is in progress, look again every 30 seconds
  setInterval(async () => {
    const p = document.getElementById("room") && document.getElementById("room").value;
    if (!p || storyFor) return;
    const r = await fetch(`/api/player/${encodeURIComponent(p)}/now`);
    if (r.ok) showStory(await r.json());
  }, 30000);
  document.addEventListener("maestro:state", e => { if (!lyricsFor) show(e.detail.player, null); });
})();
