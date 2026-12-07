// Live preview for post editors. Any <textarea data-preview="ID"> gets the element #ID
// filled with the server-rendered (sanitized) HTML of its contents as the user types.
(function () {
  "use strict";
  var DELAY = 250;

  document.querySelectorAll("textarea[data-preview]").forEach(function (ta) {
    var box = document.getElementById(ta.dataset.preview);
    var out = box && box.querySelector(".preview-body");
    var csrf = ta.form && ta.form.querySelector('input[name="csrf"]');
    if (!out || !csrf) return;

    var timer = null;
    var seq = 0;   // ignore responses that arrive after a newer request

    function update() {
      var text = ta.value;
      var mine = ++seq;
      if (!text.trim()) {
        box.hidden = true;
        out.innerHTML = "";
        return;
      }
      fetch("/preview", {
        method: "POST",
        credentials: "same-origin",
        body: new URLSearchParams({ csrf: csrf.value, body: text })
      }).then(function (r) {
        return r.ok ? r.text() : Promise.reject(r.status);
      }).then(function (html) {
        if (mine !== seq) return;
        out.innerHTML = html;   // already sanitized server-side, same as a posted message
        box.hidden = false;
      }).catch(function () { /* keep the last good preview */ });
    }

    ta.addEventListener("input", function () {
      clearTimeout(timer);
      timer = setTimeout(update, DELAY);
    });
    if (ta.value.trim()) update();   // e.g. the edit page starts with text
  });
})();
