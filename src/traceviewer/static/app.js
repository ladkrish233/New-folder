// Span tree: collapse, filter, detail panel (resizable), live refresh. No framework.
(function () {
  var $ = function (id) { return document.getElementById(id); };
  var poll = $("poll");
  if (poll) setInterval(function () { if (poll.checked) location.reload(); }, 5000);

  var frame = $("frame"), views = $("views");
  if (!frame) return;
  var collapsed = {}, selected = null, query = "", showAll = false;

  // One pass in row order: a row hides when its parent is hidden or collapsed; the filter wins over collapse.
  function layout() {
    var hide = {}, tree = $("tree");
    tree.classList.toggle("all", showAll);
    var tg = $("noise-toggle"); if (tg) tg.textContent = showAll ? "Hide noise" : "Show all";
    document.querySelectorAll("#tree .row").forEach(function (r) {
      var p = showAll ? r.dataset.parent : r.dataset.vparent, id = r.dataset.id, name = r.textContent.toLowerCase();
      hide[id] = !!p && (hide[p] || !!collapsed[p]);
      r.classList.toggle("hidden", !query && hide[id]);
      r.classList.toggle("nomatch", !!query && name.indexOf(query) < 0);
      r.classList.toggle("selected", r.dataset.id === selected);
      var t = r.querySelector("button.toggle");
      if (t) t.setAttribute("aria-expanded", String(!collapsed[id]));
    });
  }
  layout();
  var q = $("q");
  if (q) q.addEventListener("input", function () { query = q.value.trim().toLowerCase(); layout(); });

  var panel = $("panel"), pane = $("pane"), handle = $("handle"), KEY = "tv.panelW", MIN = 300, token = 0;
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
    setTimeout(function () { frame.classList.remove("animating"); }, 250);
    if (!open) { selected = null; layout(); }
  }
  function show(row) {
    var my = ++token;
    selected = row.dataset.id; layout();
    pane.innerHTML = '<div class="empty">Loading...</div>';
    setOpen(true);
    fetch(row.querySelector("a.spanlink").dataset.fragment).then(function (r) { if (!r.ok) throw 0; return r.text(); })
      .then(function (h) { if (my === token) pane.innerHTML = h; })
      .catch(function () { if (my === token) pane.innerHTML = '<div class="empty">Could not load span.</div>'; });
  }
  views.addEventListener("click", function (e) {
    if (e.target.closest("#noise-toggle")) { showAll = !showAll; layout(); return; }
    var tg = e.target.closest("button.toggle");
    if (tg) { var id = tg.closest(".row").dataset.id; collapsed[id] = !collapsed[id]; layout(); return; }
    var row = e.target.closest(".row");
    if (!row || e.metaKey || e.ctrlKey || e.shiftKey || e.button) return; // keep open-in-new-tab working
    e.preventDefault(); show(row);
  });
  $("close").addEventListener("click", function () { setOpen(false); });
  addEventListener("keydown", function (e) { if (e.key === "Escape") setOpen(false); });
  var drag = null, raf = 0;
  handle.addEventListener("pointerdown", function (e) { drag = { x: e.clientX, w: width }; handle.setPointerCapture(e.pointerId); frame.classList.add("dragging"); });
  handle.addEventListener("pointermove", function (e) {
    if (!drag) return;
    var x = e.clientX; cancelAnimationFrame(raf);
    raf = requestAnimationFrame(function () { width = clamp(drag.w - (x - drag.x)); apply(); });
  });
  function end() { if (!drag) return; drag = null; frame.classList.remove("dragging"); try { localStorage.setItem(KEY, String(width)); } catch (e) {} }
  handle.addEventListener("pointerup", end); handle.addEventListener("pointercancel", end);

  // Embed: swap the tree in place so collapse, filter, selection and scroll survive.
  if (!document.querySelector("[data-poll]")) return;
  var busy = false;
  setInterval(function () {
    if (document.hidden || busy) return;
    busy = true;
    fetch(location.href, { cache: "no-store" }).then(function (r) { return r.ok ? r.text() : Promise.reject(); }).then(function (h) {
      var next = new DOMParser().parseFromString(h, "text/html"), nt = next.getElementById("tree"), cur = $("tree");
      if (!cur) { if (nt) location.reload(); return; }
      if (!nt || nt.innerHTML === cur.innerHTML) return;
      var host = cur.closest(".center"), atEnd = host.scrollHeight - host.scrollTop - host.clientHeight < 40;
      cur.innerHTML = nt.innerHTML; layout();
      if (atEnd) host.scrollTop = host.scrollHeight;
      var m = next.querySelector(".meta"); if (m) document.querySelector(".meta").textContent = m.textContent;
    }).catch(function () {}).then(function () { busy = false; });
  }, 3000);
})();
