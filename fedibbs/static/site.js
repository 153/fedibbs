// Progressive enhancements. Every feature here also works (more plainly) without JavaScript.
(function () {
  "use strict";

  function selectedFormat(form) {
    var r = form && form.querySelector('input[name="format"]:checked');
    return r ? r.value : "markdown";
  }

  // ---- live preview ------------------------------------------------------------------
  // Any <textarea data-preview="ID"> gets #ID filled with the server-rendered (sanitized)
  // HTML of its contents, in the syntax picked by the form's Markdown/BBCode toggle.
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
        body: new URLSearchParams({ csrf: csrf.value, body: text, format: selectedFormat(ta.form) })
      }).then(function (r) {
        return r.ok ? r.text() : Promise.reject(r.status);
      }).then(function (html) {
        if (mine !== seq) return;
        out.innerHTML = html;   // already sanitized server-side, same as a posted message
        box.hidden = false;
      }).catch(function () { /* keep the last good preview */ });
    }

    function soon() {
      clearTimeout(timer);
      timer = setTimeout(update, DELAY);
    }
    ta.addEventListener("input", soon);
    ta.addEventListener("fedibbs:changed", update);
    ta.form.querySelectorAll('input[name="format"]').forEach(function (r) {
      r.addEventListener("change", update);
    });
    if (ta.value.trim()) update();   // e.g. the edit page, or a reply that starts with a quote
    if (ta.autofocus) {
      ta.focus();
      ta.setSelectionRange(ta.value.length, ta.value.length);
    }
  });

  // ---- quote buttons -----------------------------------------------------------------
  // Without JS, "Quote" reloads the page with the quote in the reply box. With JS it adds
  // the quote at the end of the reply box instead, so a draft isn't lost and several
  // posts can be quoted.
  var replyForm = document.querySelector("form[data-quote-url]");
  var replyBox = replyForm && replyForm.querySelector("textarea[name=body]");
  if (replyBox) {
    document.querySelectorAll("a.quote-link[data-quote]").forEach(function (a) {
      a.addEventListener("click", function (ev) {
        ev.preventDefault();
        var url = replyForm.dataset.quoteUrl + "?" + new URLSearchParams({
          which: a.dataset.quote, format: selectedFormat(replyForm)
        });
        fetch(url, { credentials: "same-origin" }).then(function (r) {
          return r.ok ? r.text() : Promise.reject(r.status);
        }).then(function (text) {
          var cur = replyBox.value.replace(/\s+$/, "");
          replyBox.value = (cur ? cur + "\n\n" : "") + text;
          replyBox.dispatchEvent(new Event("fedibbs:changed"));
          replyBox.scrollIntoView({ block: "center" });
          replyBox.focus();
          replyBox.setSelectionRange(replyBox.value.length, replyBox.value.length);
        }).catch(function () { window.location = a.href; });
      });
    });
  }

  // ---- inline spoilers ---------------------------------------------------------------
  // Hover reveals them; a click/tap toggles them (for touch screens).
  document.addEventListener("click", function (ev) {
    var s = ev.target.closest && ev.target.closest(".spoiler");
    if (s && s.tagName === "SPAN") s.classList.toggle("revealed");
  });

  // ---- copy buttons ------------------------------------------------------------------
  // <button data-copy="id-of-input">: copies that input's value.
  document.querySelectorAll("button[data-copy]").forEach(function (btn) {
    btn.hidden = false;  // only useful with scripts on
    btn.addEventListener("click", function () {
      var input = document.getElementById(btn.dataset.copy);
      if (!input) return;
      input.select();
      var done = function () { btn.textContent = "Copied"; };
      if (navigator.clipboard) navigator.clipboard.writeText(input.value).then(done, function () {});
      else if (document.execCommand("copy")) done();
    });
  });
  // ---- dropdown menus ----------------------------------------------------------------
  // <details class="menu"> opens and closes by itself; this closes it on a click elsewhere
  // or Escape, as people expect from a menu.
  document.addEventListener("click", function (ev) {
    document.querySelectorAll("details.menu[open]").forEach(function (d) {
      if (!d.contains(ev.target)) d.open = false;
    });
  });
  document.addEventListener("keydown", function (ev) {
    if (ev.key !== "Escape") return;
    document.querySelectorAll("details.menu[open]").forEach(function (d) {
      d.open = false;
      d.querySelector("summary").focus();
    });
  });
})();
