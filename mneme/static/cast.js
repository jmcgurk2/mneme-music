// "Show on a TV": casts Mneme's big-screen page to a Chromecast or Google TV, or streams it to an Apple TV. The TV follows the
// speaker chosen in the player bar.
(function () {
  const btn = document.getElementById("tv-btn"), box = document.getElementById("tvbox");
  if (!btn || !box) return;
  const list = document.getElementById("tv-list"), res = document.getElementById("tv-res");
  const VIEWS = [["cycle", "Cycle"], ["story", "Story"], ["notes", "Notes"], ["lyrics", "Lyrics"], ["map", "Map"], ["universe", "Universe"]];
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  const post = async (url, body) => {
    const r = await fetch(url, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
    let d = {}; try { d = await r.json(); } catch (e) {}
    return {ok: r.ok && d.ok !== false, detail: d.detail || (r.ok ? "" : "Something went wrong.")};
  };
  const say = (text, good) => { res.textContent = text; res.className = "sresult" + (good === undefined ? "" : good ? " good" : " bad"); };

  async function load() {
    const r = await fetch("/api/tvs");
    const d = r.ok ? await r.json() : {tvs: []};
    if (!d.tvs.length) {
      list.innerHTML = box.dataset.owner === "1"
        ? `<p class="r">No TVs yet. <a href="/settings#tvs">Find TVs on the Setup page</a>.</p>`
        : `<p class="r">No TVs yet: an owner can find them on the Setup page.</p>`;
      return;
    }
    list.innerHTML = d.tvs.map(t => `<div class="tvrow"><span class="nm">${esc(t.name)}<small>${esc(t.model || t.ip)}</small></span>
      <button class="btn primary" type="button" data-cast="${esc(t.ip)}">Show</button>
      <label class="sr" for="tvv-${esc(t.ip)}">What ${esc(t.name)} shows</label>
      <select class="tvview" id="tvv-${esc(t.ip)}" data-view="${esc(t.ip)}" title="What this TV shows">
        ${VIEWS.map(([v, l]) => v === "universe" && t.universe === false
          ? `<option value="${v}" disabled>${l} (this TV can't draw it)</option>`
          : `<option value="${v}" ${(t.show || "cycle") === v ? "selected" : ""}>${l}</option>`).join("")}</select>
      <button class="btn ghost" type="button" data-stop="${esc(t.ip)}" aria-label="Stop showing on ${esc(t.name)}">Stop</button></div>`).join("");
  }

  list.addEventListener("click", async e => {
    const b = e.target.closest("button"); if (!b) return;
    const room = document.getElementById("room");
    b.disabled = true;
    if (b.dataset.cast) {
      if (!room || !room.value) { say("Choose a speaker in the player bar first: the TV follows it.", false); b.disabled = false; return; }
      say("Opening Mneme on the TV… (a few seconds; up to half a minute for an Apple TV)");
      const sel = list.querySelector(`select[data-view="${CSS.escape(b.dataset.cast)}"]`);
      const show = (sel && sel.value) || "cycle";  // what this TV's menu says: one place to choose
      const d = await post("/api/cast", {ip: b.dataset.cast, player_id: room.value, show});
      say(d.detail || (d.ok ? "Showing on the TV." : "Couldn't cast."), d.ok);
    } else if (b.dataset.stop) {
      say("Stopping…");
      const d = await post("/api/cast/stop", {ip: b.dataset.stop});
      say(d.detail, d.ok);
    }
    b.disabled = false;
  });

  // what a TV shows: switched while it's showing, no new cast needed
  list.addEventListener("change", async e => {
    const sel = e.target.closest("select[data-view]"); if (!sel) return;
    const d = await post("/api/tvs/view", {ip: sel.dataset.view, show: sel.value});
    const name = VIEWS.find(([v]) => v === sel.value)[1].toLowerCase();
    say(d.ok ? `Switching to ${name}: the TV changes in a few seconds.` : d.detail, d.ok);
  });

  btn.addEventListener("click", () => {
    box.hidden = !box.hidden; btn.setAttribute("aria-expanded", String(!box.hidden));
    if (!box.hidden) { say(""); load(); }
  });
  document.addEventListener("click", e => {
    if (!box.hidden && !box.contains(e.target) && !btn.contains(e.target)) { box.hidden = true; btn.setAttribute("aria-expanded", "false"); }
  });
  document.addEventListener("keydown", e => { if (e.key === "Escape" && !box.hidden) { box.hidden = true; btn.setAttribute("aria-expanded", "false"); btn.focus(); } });
})();
