// Expand/collapse of the span tree, and optional list auto-refresh.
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
var poll = document.getElementById("poll");
if (poll) setInterval(function () { if (poll.checked) location.reload(); }, 5000);
