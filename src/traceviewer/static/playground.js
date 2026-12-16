// Playground: build an OpenAI-style request, send it through this project's gateway, keep the conversation. All text goes in with textContent.
(function () {
  var root = document.querySelector(".pg"); if (!root || !document.getElementById("send")) return;
  var base = root.dataset.base, tq = root.dataset.tq || "", $ = function (i) { return document.getElementById(i); };
  var thread = $("thread"), err = $("err"), stat = $("stat"), history = [];
  var EX = {
    helpful: { sys: "You are a helpful assistant. Answer briefly.", msg: "Explain what an OpenTelemetry trace is in two sentences." },
    tools: { sys: "Use the tools when they help.", msg: "What is the weather in Paris?", tools: '[{"type":"function","function":{"name":"get_weather","description":"Current weather for a city","parameters":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}}}]' },
    agent: { sys: "Use the tools to answer. After a tool result arrives, answer in one sentence.", msg: "Is it raining in Paris right now?", tools: '[{"type":"function","function":{"name":"get_weather","description":"Current weather for a city","parameters":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}}}]' },
    reason: { sys: "Think step by step, then give the final answer on its own line.", msg: "A bat and a ball cost $1.10 together. The bat costs $1.00 more than the ball. How much is the ball?" },
    rag: { sys: "Answer only from the context below. If the answer is not there, say you do not know.\n\nContext: OpenLogFire stores traces in SQLite, one file per project and month.", msg: "Which database does OpenLogFire use, and what is the CEO's name?" },
    extract: { sys: "Extract the person's details.", msg: "Maria Lopez, 34, lives in Madrid.", schema: '{"type":"object","properties":{"name":{"type":"string"},"age":{"type":"integer"},"city":{"type":"string"}},"required":["name","age","city"],"additionalProperties":false}' }
  };
  function show(m) { err.hidden = !m; err.textContent = m || ""; }
  var PERSON = '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><circle cx="8" cy="5.5" r="2.5" fill="transparent" stroke="currentColor" stroke-width="1.4"/><path d="M3 13.5c.6-2.6 2.6-3.8 5-3.8s4.4 1.2 5 3.8" fill="transparent" stroke="currentColor" stroke-width="1.4"/></svg>';
  function bubble(role, text, meta) {  // same markup as the span panel's Model Run conversation
    var d = document.createElement("div"); d.className = "cvturn " + role;
    var av = document.createElement("span"); av.className = "cvav"; av.title = role; if (role === "assistant") av.textContent = "\u2728"; else av.innerHTML = PERSON; d.appendChild(av);
    var col = document.createElement("div"); col.className = "cvcol"; d.appendChild(col);
    var b = document.createElement("div"); b.className = "cvbub"; b.textContent = text; col.appendChild(b);
    if (meta) { var m = document.createElement("div"); m.className = "cvmeta"; var t = document.createElement("span"); t.textContent = "\u23F1 " + meta.text; m.appendChild(t); if (meta.trace) { var a = document.createElement("a"); a.href = base + "/traces/" + meta.trace + tq; a.textContent = "View trace"; m.appendChild(a); } col.appendChild(m); }
    var hint = $("hint"); if (hint) hint.remove(); thread.appendChild(d); d.scrollIntoView({ block: "nearest" });
  }
  Array.prototype.forEach.call(document.querySelectorAll("[data-tab]"), function (a) {
    a.addEventListener("click", function (e) {
      e.preventDefault();
      Array.prototype.forEach.call(document.querySelectorAll("[data-tab]"), function (x) { x.removeAttribute("aria-current"); $("t-" + x.dataset.tab).hidden = true; });
      a.setAttribute("aria-current", "page"); $("t-" + a.dataset.tab).hidden = false;
    });
  });
  Array.prototype.forEach.call(document.querySelectorAll("[data-ex]"), function (b) {
    b.addEventListener("click", function () {
      var x = EX[b.dataset.ex]; $("t-sys").value = x.sys || ""; $("t-tools").value = x.tools || ""; $("t-schema").value = x.schema || ""; $("msg").value = x.msg || "";
      var d = b.closest("details"); if (d) d.open = false;
    });
  });
  function json(id, what) { var v = $(id).value.trim(); if (!v) return null; try { return JSON.parse(v); } catch (e) { throw new Error(what + " must be valid JSON"); } }
  function send() {
    var text = $("msg").value.trim(); if (!text) return; show("");
    var body;
    try {
      var msgs = []; var sys = $("t-sys").value.trim(); if (sys) msgs.push({ role: "system", content: sys });
      msgs = msgs.concat(history, [{ role: "user", content: text }]);
      body = { model: $("model").value, messages: msgs };
      var t = parseFloat($("temp").value); if (!isNaN(t)) body.temperature = t;
      var mt = parseInt($("maxt").value, 10); if (mt > 0) body.max_tokens = mt;
      var tools = json("t-tools", "Tools"); if (tools) body.tools = tools;
      var schema = json("t-schema", "Structured output"); if (schema) body.response_format = { type: "json_schema", json_schema: { name: "output", schema: schema, strict: true } };
    } catch (e) { show(e.message); return; }
    bubble("user", text); history.push({ role: "user", content: text }); $("msg").value = ""; stat.textContent = "Running..."; $("send").disabled = true;
    var t0 = performance.now(), trace = null;
    fetch(base + "/gateway/v1/chat/completions" + tq, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) })
      .then(function (r) { trace = r.headers.get("x-openlogfire-trace-id"); return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (x) {
        $("send").disabled = false; stat.textContent = "";
        if (!x.ok) { show((x.j.error && x.j.error.message) || x.j.detail || "The request failed."); history.pop(); return; }
        var m = (x.j.choices && x.j.choices[0] && x.j.choices[0].message) || {}, u = x.j.usage || {};
        var out = m.content || ""; if (m.tool_calls) out += (out ? "\n" : "") + JSON.stringify(m.tool_calls, null, 2);
        history.push({ role: "assistant", content: m.content || "" });
        bubble("assistant", out || "(empty reply)", { text: Math.round(performance.now() - t0) + " ms" + (u.prompt_tokens != null ? " - " + u.prompt_tokens + " in / " + u.completion_tokens + " out tokens" : ""), trace: trace });
      })
      .catch(function () { $("send").disabled = false; stat.textContent = ""; show("Could not reach the server."); history.pop(); });
  }
  $("send").addEventListener("click", send);
  $("msg").addEventListener("keydown", function (e) { if ((e.ctrlKey || e.metaKey) && e.key === "Enter") { e.preventDefault(); send(); } });
  $("clear").addEventListener("click", function () { history = []; thread.textContent = ""; var p = document.createElement("p"); p.id = "hint"; p.className = "muted"; p.textContent = "Start chatting, pick a sample, or build the conversation by hand."; thread.appendChild(p); show(""); });
})();
