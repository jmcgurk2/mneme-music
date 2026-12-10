// Account menu: add a device, invite someone (owners), sign out.
(function () {
  const btn = document.getElementById("who"), menu = document.getElementById("acct-menu");
  if (!btn || !menu) return;
  const me = +menu.dataset.me, name = btn.querySelector(".nm").textContent;
  const open = show => { menu.hidden = !show; btn.setAttribute("aria-expanded", String(show)); if (show) menu.querySelector("[role=menuitem]")?.focus(); };
  btn.addEventListener("click", e => { e.stopPropagation(); open(menu.hidden); });
  document.addEventListener("click", e => { if (!menu.hidden && !menu.contains(e.target)) open(false); });
  document.addEventListener("keydown", e => { if (e.key === "Escape" && !menu.hidden) { open(false); btn.focus(); } });

  async function post(url, body) {
    const r = await fetch(url, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body || {})});
    if (!r.ok) { let d = r.statusText; try { d = (await r.json()).detail || d; } catch (e) {} throw new Error(d); }
    return r.json();
  }

  const dlg = document.getElementById("linkdlg");
  const $ = id => document.getElementById(id);
  function showLink(res, who, help) {
    $("linkdlg-ask").hidden = true; $("linkdlg-out").hidden = false;
    $("linkdlg-help").textContent = help;
    $("linkdlg-qr").innerHTML = res.qr;  // SVG made by Mneme's own server
    $("linkdlg-url").value = res.url;
    $("linkdlg-days").textContent = res.expires_days;
    $("linkdlg-who").textContent = who;
    $("linkdlg-copy").textContent = "Copy";
  }
  function reset(title) {
    $("linkdlg-title").textContent = title;
    $("linkdlg-ask").hidden = true; $("linkdlg-out").hidden = true;
    if (!dlg.open) dlg.showModal();
  }

  async function addDevice() {
    reset("Add a device");
    try {
      const res = await post(`/api/people/${me}/device-link`);
      showLink(res, name, `Scan this with the phone or tablet's camera, or open the link on it. It signs that device in as ${name}, with your history and settings.`);
    } catch (e) { dlg.close(); alert("Couldn't make a link: " + e.message); }
  }

  function invite() {
    reset("Invite someone");
    $("linkdlg-ask").hidden = false; $("invite-name").value = ""; $("invite-owner").checked = false;
    $("invite-name").focus();
  }
  if ($("invite-go")) $("invite-go").addEventListener("click", async () => {
    const who = $("invite-name").value.trim();
    if (!who) { $("invite-name").focus(); return; }
    $("invite-go").disabled = true;
    try {
      const res = await post("/api/people/invite", {name: who, role: $("invite-owner").checked ? "owner" : "member"});
      showLink(res, who, `Send this to ${who}, or let them scan it. Opening it creates their own Mneme account with its own history.`);
    } catch (e) { alert("Couldn't make an invite: " + e.message); }
    finally { $("invite-go").disabled = false; }
  });
  if ($("invite-name")) $("invite-name").addEventListener("keydown", e => { if (e.key === "Enter") $("invite-go").click(); });

  if ($("linkdlg-copy")) $("linkdlg-copy").addEventListener("click", async () => {
    const box = $("linkdlg-url");
    box.focus(); box.select();
    let ok = false;
    try { if (navigator.clipboard && window.isSecureContext) { await navigator.clipboard.writeText(box.value); ok = true; } } catch (e) {}
    if (!ok) { try { ok = document.execCommand("copy"); } catch (e) {} }
    $("linkdlg-copy").textContent = ok ? "Copied" : "Selected: copy it";
  });

  menu.addEventListener("click", async e => {
    const act = e.target.closest("[data-act]")?.dataset.act;
    if (!act) return;
    open(false);
    if (act === "device") addDevice();
    if (act === "invite") invite();
    if (act === "signout") {
      if (!confirm(menu.dataset.role === "guest" ? "Leave guest mode?" : "Sign out on this device? You'll need a new device link to sign back in.")) return;
      await post("/api/auth/signout"); location.href = "/";
    }
  });
})();
