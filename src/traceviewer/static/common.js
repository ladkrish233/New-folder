// Every page: send the CSRF token with same-origin writes (cookie-authenticated API calls need X-CSRF-Token),
// and submit forms whose <select data-autosubmit> changed (the CSP forbids inline handlers).
(function () {
  var m = document.querySelector('meta[name="csrf-token"]');
  var orig = window.fetch;
  if (m && orig) {
    window.fetch = function (input, init) {
      init = init || {};
      var method = (init.method || (input && input.method) || "GET").toUpperCase();
      if (method !== "GET" && method !== "HEAD") {
        var url = new URL(typeof input === "string" ? input : input.url, location.href);
        if (url.origin === location.origin) {
          var h = new Headers(init.headers || (input && input.headers) || {});
          if (!h.has("X-CSRF-Token")) h.set("X-CSRF-Token", m.content);
          init.headers = h;
        }
      }
      return orig.call(this, input, init);
    };
  }
  document.addEventListener("change", function (e) {
    var sel = e.target;
    if (sel && sel.hasAttribute && sel.hasAttribute("data-presets") && sel.form) {
      var url = sel.form.querySelector('input[name="base_url"]'), opt = sel.options[sel.selectedIndex];
      if (url && opt) url.value = opt.getAttribute("data-url") || "";
    }
    var t = e.target;
    if (t && t.hasAttribute && t.hasAttribute("data-autosubmit") && t.form) t.form.submit();
  });
})();
