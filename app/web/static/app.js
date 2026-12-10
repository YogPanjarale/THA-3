// HeronDesk — the only hand-written JS: tabs, sticky auto-scroll, dropdown closing.
(function () {
  // Tabs in the center column (panels stay in the DOM so SSE keeps swapping into the trace).
  document.addEventListener("click", function (e) {
    var btn = e.target.closest("[data-tab]");
    if (btn) {
      var name = btn.dataset.tab, bar = btn.closest("[data-tabs]");
      bar.querySelectorAll("[data-tab]").forEach(function (b) { b.classList.toggle("tab-active", b === btn); });
      bar.querySelectorAll("[data-show-on]").forEach(function (el) { el.classList.toggle("invisible", el.dataset.showOn !== name); });
      document.querySelectorAll("[data-tabpanel]").forEach(function (p) { p.classList.toggle("hidden", p.dataset.tabpanel !== name); });
      return;
    }
    // Close open dropdowns when clicking elsewhere.
    document.querySelectorAll("details[data-dropdown][open]").forEach(function (d) {
      if (!d.contains(e.target)) d.removeAttribute("open");
    });
  });

  // Keep [data-autoscroll] containers pinned to the bottom while the user hasn't scrolled up.
  function setup(el) {
    if (el._hdScroll) return;
    el._hdScroll = true;
    var stick = true;
    el.scrollTop = el.scrollHeight;
    el.addEventListener("scroll", function () { stick = el.scrollHeight - el.scrollTop - el.clientHeight < 60; });
    new MutationObserver(function (muts) {
      muts.forEach(function (m) {
        m.addedNodes.forEach(function (n) { if (n.classList && n.classList.contains("trace-row")) n.classList.add("is-new"); });
      });
      var empty = el.querySelector("#trace-empty");
      if (empty && el.querySelector(".trace-row")) empty.remove();
      if (el.dataset.follow === "0") return;
      if (stick) requestAnimationFrame(function () { el.scrollTop = el.scrollHeight; });
    }).observe(el, { childList: true, subtree: true });
  }
  function init() { document.querySelectorAll("[data-autoscroll]").forEach(setup); }
  document.addEventListener("DOMContentLoaded", init);
  document.addEventListener("htmx:load", init);
})();
