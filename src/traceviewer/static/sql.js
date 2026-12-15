// SQL Workbench: run the query through POST /api/query and draw the result. Everything is inserted with textContent (no HTML from data).
(function () {
  var root = document.querySelector(".sqlwb");
  if (!root) return;
  var base = root.dataset.base, tq = root.dataset.tq || "";
  var $ = function (id) { return document.getElementById(id); };
  var ta = $("sql"), out = $("out"), err = $("err"), stat = $("stat"), csvBtn = $("csv"), last = null;

  function remember(sql) {
    try {
      var h = JSON.parse(localStorage.getItem("olf.sql.history") || "[]").filter(function (x) { return x !== sql; });
      h.unshift(sql); localStorage.setItem("olf.sql.history", JSON.stringify(h.slice(0, 15)));
    } catch (e) { /* storage may be unavailable: history is a convenience */ }
    drawHistory();
  }
  function drawHistory() {
    var ul = $("history"); if (!ul) return; ul.textContent = "";
    var h = []; try { h = JSON.parse(localStorage.getItem("olf.sql.history") || "[]"); } catch (e) { /* ignore */ }
    h.forEach(function (sql) {
      var li = document.createElement("li"), b = document.createElement("button");
      b.type = "button"; b.className = "linkbtn"; b.textContent = sql.replace(/\s+/g, " ").slice(0, 70); b.title = sql;
      b.addEventListener("click", function () { ta.value = sql; });
      li.appendChild(b); ul.appendChild(li);
    });
  }
  function show(msg) { err.hidden = !msg; err.textContent = msg || ""; }

  function draw(res) {
    out.textContent = ""; last = res;
    var t = document.createElement("table"), hd = document.createElement("thead"), hr = document.createElement("tr");
    res.columns.forEach(function (c) { var th = document.createElement("th"); th.textContent = c; hr.appendChild(th); });
    hd.appendChild(hr); t.appendChild(hd);
    var tb = document.createElement("tbody");
    res.rows.forEach(function (row) {
      var tr = document.createElement("tr");
      row.forEach(function (v, i) {
        var td = document.createElement("td"), col = res.columns[i];
        if (v === null) { td.textContent = "NULL"; td.className = "null"; }
        else if (col === "trace_id" && /^[0-9a-f]{32}$/.test(v)) { var a = document.createElement("a"); a.href = base + "/traces/" + v + tq; a.textContent = v; td.appendChild(a); td.className = "mono"; }
        else { td.textContent = String(v); if (typeof v === "number") td.className = "num"; else if (String(v).length > 120) { td.title = String(v).slice(0, 2000); td.className = "clip"; } }
        tr.appendChild(td);
      });
      tb.appendChild(tr);
    });
    t.appendChild(tb); out.appendChild(t);
    if (!res.rows.length) { var p = document.createElement("p"); p.className = "muted"; p.textContent = "No rows."; out.appendChild(p); }
    stat.textContent = res.rows.length + " row" + (res.rows.length === 1 ? "" : "s") + (res.truncated ? " (more available: raise the limit or add LIMIT)" : "") + " in " + res.ms + " ms";
    csvBtn.hidden = !res.rows.length;
  }

  function run(explain) {
    var sql = ta.value; show(""); stat.textContent = "Running...";
    fetch(base + "/api/query" + tq, { method: "POST", headers: { "content-type": "application/json" },
      body: JSON.stringify({ sql: sql, window: $("win").value, limit: Number($("lim").value), explain: !!explain }) })
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (x) { if (!x.ok) { out.textContent = ""; stat.textContent = ""; show(x.j.detail || "The query failed."); } else { draw(x.j); if (!explain) remember(sql); } })
      .catch(function () { stat.textContent = ""; show("Could not reach the server."); });
  }
  $("run").addEventListener("click", function () { run(false); });
  $("explain").addEventListener("click", function () { run(true); });
  ta.addEventListener("keydown", function (e) { if ((e.ctrlKey || e.metaKey) && e.key === "Enter") { e.preventDefault(); run(false); } });
  Array.prototype.forEach.call(document.querySelectorAll(".ex"), function (b) {
    b.addEventListener("click", function () { ta.value = b.dataset.sql; var d = b.closest("details"); if (d) d.open = false; ta.focus(); });
  });
  csvBtn.addEventListener("click", function () {
    if (!last) return;
    var q = function (v) { v = v === null ? "" : String(v); if (/^[=+\-@]/.test(v)) v = "'" + v; return '"' + v.replace(/"/g, '""') + '"'; };
    var csv = [last.columns.map(q).join(",")].concat(last.rows.map(function (r) { return r.map(q).join(","); })).join("\n");
    var a = document.createElement("a"); a.href = URL.createObjectURL(new Blob([csv], { type: "text/csv" })); a.download = "query.csv"; a.click();
  });
  drawHistory();
})();
