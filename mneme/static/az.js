// The A-Z gutter on the library's lists (albums, artists, singles).
// tap a letter to jump; or drag down the bar to scrub through the alphabet, as on a phone
(function () {
  const bar = document.getElementById("azbar"); if (!bar) return;
  let last = null, dragging = false;
  function go(el) {
    if (!el || !el.dataset || !el.dataset.l || el === last) return;
    last = el;
    const t = document.getElementById("az-" + (el.dataset.l === "#" ? "num" : el.dataset.l));
    if (t) t.scrollIntoView({block: "start"});
    bar.querySelectorAll("a.on").forEach(a => a.classList.remove("on")); el.classList.add("on");
  }
  const under = e => { const el = document.elementFromPoint(bar.getBoundingClientRect().left + bar.offsetWidth / 2, e.clientY); return el && el.closest("#azbar a"); };
  bar.addEventListener("pointerdown", e => { dragging = true; last = null; bar.setPointerCapture(e.pointerId); go(under(e)); e.preventDefault(); });
  bar.addEventListener("pointermove", e => { if (dragging) go(under(e)); });
  const end = () => { dragging = false; last = null; };
  bar.addEventListener("pointerup", end); bar.addEventListener("pointercancel", end);
  bar.addEventListener("click", e => e.preventDefault());  // the pointer handlers already jumped
  // light the letter you're in while scrolling
  const heads = [...document.querySelectorAll(".azhead")];
  const seen = new IntersectionObserver(entries => {
    if (dragging) return;
    const top = heads.filter(h => h.getBoundingClientRect().top < window.innerHeight * 0.4).pop();
    if (!top) return;
    const L = top.textContent.trim();
    bar.querySelectorAll("a").forEach(a => a.classList.toggle("on", a.dataset.l === L));
  }, {rootMargin: "0px 0px -60% 0px"});
  heads.forEach(h => seen.observe(h));
})();
