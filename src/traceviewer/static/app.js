// Span tree expand/collapse, side panel, list auto-refresh.
document.querySelectorAll(".toggle").forEach(function (btn) {
  btn.addEventListener("click", function () {
    var row = btn.closest(".row"), collapsed = btn.textContent === "-";
    btn.textContent = collapsed ? "+" : "-";
    (function walk(id) {
      document.querySelectorAll('.row[data-parent="' + id + '"]').forEach(function (c) {
        c.classList.toggle("hidden", collapsed);
        if (collapsed) walk(c.dataset.id);
        else if (c.querySelector(".toggle") && c.querySelector(".toggle").textContent === "-") walk(c.dataset.id);
      });
    })(row.dataset.id);
  });
});
// Trajectory view: view switch, turn/step collapse, toolbar toggles.
(function () {
  var views = document.getElementById("views");
  if (!views || !document.getElementById("trajectory")) return;
  document.querySelectorAll("[data-set-view]").forEach(function (b) {
    b.addEventListener("click", function () {
      views.dataset.view = b.dataset.setView;
      document.querySelectorAll("[data-set-view]").forEach(function (o) { o.setAttribute("aria-pressed", String(o === b)); });
    });
  });
  var flip = function (h, open) { h.setAttribute("aria-expanded", String(open)); h.parentElement.toggleAttribute("data-collapsed", !open); };
  document.getElementById("trajectory").addEventListener("click", function (e) {
    var h = e.target.closest(".turn-head, .step-head");
    if (h) flip(h, h.getAttribute("aria-expanded") !== "true");
  });
  [["tb-turns", ".turn-head", "turns"], ["tb-steps", ".step-head", "steps"]].forEach(function (c) {
    var b = document.getElementById(c[0]);
    b.addEventListener("click", function () {
      var collapse = b.getAttribute("aria-pressed") !== "true";
      document.querySelectorAll(c[1]).forEach(function (h) { flip(h, !collapse); });
      b.setAttribute("aria-pressed", String(collapse));
      b.textContent = (collapse ? "Expand " : "Collapse ") + c[2];
    });
  });
})();
var poll = document.getElementById("poll");
if (poll) setInterval(function () { if (poll.checked) location.reload(); }, 5000);

var frame = document.getElementById("frame");
if (frame) (function () {
  var panel = document.getElementById("panel"), pane = document.getElementById("pane"),
      handle = document.getElementById("handle"), KEY = "tv.panelW", MIN = 300, token = 0;
  var clamp = function (w) { return Math.max(MIN, Math.min(w, innerWidth * 0.7)); };
  var saved = null;
  try { saved = parseFloat(localStorage.getItem(KEY)); } catch (e) {}
  var width = clamp(saved > 0 ? saved : innerWidth * 0.45);
  var apply = function () { frame.style.setProperty("--panel-w", width + "px"); handle.style.left = (innerWidth - width - 4) + "px"; };
  apply();
  addEventListener("resize", function () { width = clamp(width); apply(); });
  function setOpen(open) {
    frame.classList.add("animating");
    frame.toggleAttribute("data-open", open);
    setTimeout(function () { frame.classList.remove("animating"); }, 320);
    if (!open) document.querySelectorAll(".selected").forEach(function (r) { r.classList.remove("selected"); });
  }
  function show(a) {
    var my = ++token;
    document.querySelectorAll(".selected").forEach(function (r) { r.classList.remove("selected"); });
    a.closest(".row, .cell, .turn-open").classList.add("selected");
    pane.innerHTML = '<div class="empty">Loading...</div>';
    setOpen(true);
    fetch(a.dataset.fragment).then(function (r) { if (!r.ok) throw 0; return r.text(); })
      .then(function (h) { if (my === token) pane.innerHTML = h; })
      .catch(function () { if (my === token) pane.innerHTML = '<div class="empty">Could not load span.</div>'; });
  }
  document.getElementById("views").addEventListener("click", function (e) {
    var a = e.target.closest("a.spanlink");
    if (!a || e.metaKey || e.ctrlKey || e.shiftKey || e.button) return; // keep open-in-new-tab working
    e.preventDefault(); show(a);
  });
  document.getElementById("close").addEventListener("click", function () { setOpen(false); });
  addEventListener("keydown", function (e) { if (e.key === "Escape") setOpen(false); });
  var drag = null, raf = 0;
  handle.addEventListener("pointerdown", function (e) {
    drag = { x: e.clientX, w: width }; handle.setPointerCapture(e.pointerId); frame.classList.add("dragging");
  });
  handle.addEventListener("pointermove", function (e) {
    if (!drag) return;
    var x = e.clientX; cancelAnimationFrame(raf);
    raf = requestAnimationFrame(function () { width = clamp(drag.w - (x - drag.x)); apply(); });
  });
  function end() {
    if (!drag) return; drag = null; frame.classList.remove("dragging");
    try { localStorage.setItem(KEY, String(width)); } catch (e) {}
  }
  handle.addEventListener("pointerup", end); handle.addEventListener("pointercancel", end);
})();

// Embedded session page: refresh in place so collapsed turns, selection and scroll survive.
(function () {
  var traj = document.getElementById("trajectory"), empty = document.getElementById("empty");
  if (!traj && !empty) return;
  var collapsed = function () {
    var out = [];
    document.querySelectorAll(".turn").forEach(function (t, i) {
      if (t.hasAttribute("data-collapsed")) out.push("t" + i);
      t.querySelectorAll(".step").forEach(function (s, j) { if (s.hasAttribute("data-collapsed")) out.push("t" + i + "s" + j); });
    });
    return out;
  };
  var busy = false;
  setInterval(function () {
    if (document.hidden || busy) return;
    busy = true;
    fetch(location.href, { cache: "no-store" }).then(function (r) { return r.ok ? r.text() : Promise.reject(); }).then(function (h) {
      var next = new DOMParser().parseFromString(h, "text/html"), nt = next.getElementById("turns");
      if (!traj) { if (nt) location.reload(); return; }
      var cur = document.getElementById("turns");
      if (!nt || nt.innerHTML === cur.innerHTML) return;
      var host = traj.closest(".center"), atEnd = host.scrollHeight - host.scrollTop - host.clientHeight < 40;
      var keep = collapsed(), sel = document.querySelector(".cell.selected, .turn-open.selected");
      var selId = sel && (sel.dataset.id || (sel.getAttribute("href") || ""));
      cur.innerHTML = nt.innerHTML;
      document.querySelectorAll(".turn").forEach(function (t, i) {
        var flip = function (el, k) { if (keep.indexOf(k) >= 0) { el.setAttribute("data-collapsed", ""); el.firstElementChild.setAttribute("aria-expanded", "false"); } };
        flip(t, "t" + i);
        t.querySelectorAll(".step").forEach(function (s, j) { flip(s, "t" + i + "s" + j); });
      });
      if (selId) document.querySelectorAll(".cell, .turn-open").forEach(function (c) {
        if ((c.dataset.id || c.getAttribute("href")) === selId) c.classList.add("selected");
      });
      if (atEnd) host.scrollTop = host.scrollHeight;
      var meta = next.querySelector(".meta"); if (meta) document.querySelector(".meta").textContent = meta.textContent;
    }).catch(function () {}).then(function () { busy = false; });
  }, 3000);
})();
