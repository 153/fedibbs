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
  // <button data-copy-text="text">: copies the text (e.g. a thread's canonical address).
  document.querySelectorAll("button[data-copy], button[data-copy-text]").forEach(function (btn) {
    btn.hidden = false;  // only useful with scripts on
    var label = btn.textContent;
    btn.addEventListener("click", function () {
      var text = btn.dataset.copyText, input = null;
      if (text === undefined) {
        input = document.getElementById(btn.dataset.copy);
        if (!input) return;
        input.select();
        text = input.value;
      }
      var done = function () {
        btn.textContent = btn.dataset.copied || "Copied";
        if (!input) setTimeout(function () { btn.textContent = label; }, 1500);
      };
      // When the clipboard is refused, try the old copy command, then show the text to copy.
      var fallback = function () {
        var field = input;
        if (!field) {
          field = document.createElement("textarea");
          field.value = text;
          field.setAttribute("readonly", "");
          field.style.position = "fixed";
          field.style.opacity = "0";
          document.body.appendChild(field);
          field.select();
        }
        var ok = false;
        try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
        if (field !== input) field.remove();
        if (ok) done();
        else if (!input) window.prompt("Copy this address:", text);
      };
      if (navigator.clipboard) navigator.clipboard.writeText(text).then(done, fallback);
      else fallback();
    });
  });
  // ---- long quotes -------------------------------------------------------------------
  // A reply's quote of its parent is shown whole without scripts. With them, a quote much
  // taller than CLAMP_EM is cut to that height (faded at the bottom) with a button to open
  // it. Quotes only a little over the limit are left alone: hiding two lines helps nobody.
  var CLAMP_EM = 20, SLACK = 1.5;

  function clampQuote(q) {
    if (q.dataset.clamp) return;
    var em = parseFloat(getComputedStyle(q).fontSize) || 16;
    if (q.scrollHeight <= CLAMP_EM * SLACK * em) return;
    q.dataset.clamp = "1";
    q.classList.add("clamped");
    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = "link quote-toggle";
    btn.textContent = "Long quote: show all";
    btn.setAttribute("aria-expanded", "false");
    btn.addEventListener("click", function () {
      var open = q.classList.toggle("clamped") === false;
      btn.textContent = open ? "Show less" : "Long quote: show all";
      btn.setAttribute("aria-expanded", open ? "true" : "false");
      if (!open && q.getBoundingClientRect().top < 0) q.scrollIntoView({ block: "start" });
    });
    q.insertAdjacentElement("afterend", btn);
  }
  function clampQuotes() { document.querySelectorAll("blockquote.quote").forEach(clampQuote); }
  clampQuotes();
  window.addEventListener("load", clampQuotes);  // images may have made a quote taller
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
  // ---- attachments: several files, paste and drop -------------------------------------
  // The file input keeps working on its own (pick several at once). With scripts on, picking
  // again adds to the list instead of replacing it, each chosen file can be taken off, and
  // images pasted into the text box, or files dropped on it, are added too.
  document.querySelectorAll("input[type=file][data-attach]").forEach(function (input) {
    var field = input.closest(".attach-field");
    var form = input.form;
    var list = field && field.querySelector(".chosen-files");
    var box = form && form.querySelector("textarea[name=body]");
    if (!list || typeof DataTransfer === "undefined") return;
    var max = parseInt(input.dataset.max || "1", 10);
    var chosen = [];
    var hint = field.querySelector(".attach-js-hint");
    if (hint && box) hint.hidden = false;

    function sizeText(n) {
      return n < 1024 * 1024 ? Math.max(1, Math.round(n / 1024)) + " KB" : (n / 1024 / 1024).toFixed(1) + " MB";
    }
    function sync() {
      var dt = new DataTransfer();
      chosen.forEach(function (f) { dt.items.add(f); });
      input.files = dt.files;
      list.innerHTML = "";
      chosen.forEach(function (f, i) {
        var li = document.createElement("li");
        var name = document.createElement("span");
        name.textContent = f.name;
        var size = document.createElement("span");
        size.className = "meta";
        size.textContent = sizeText(f.size);
        var remove = document.createElement("button");
        remove.type = "button";
        remove.className = "link";
        remove.textContent = "Remove";
        remove.addEventListener("click", function () { chosen.splice(i, 1); sync(); });
        li.append(name, size, remove);
        list.appendChild(li);
      });
      if (chosen.length > max) {
        var warn = document.createElement("li");
        warn.className = "field-error";
        warn.textContent = "Only " + max + " can be attached here: remove " + (chosen.length - max) + ".";
        list.appendChild(warn);
      }
      list.hidden = chosen.length === 0;
    }
    function add(files) {
      Array.prototype.forEach.call(files, function (f) { chosen.push(f); });
      sync();
    }

    input.addEventListener("change", function () {
      // The browser replaced the input's files with the new pick; keep the earlier ones too.
      var picked = Array.prototype.slice.call(input.files);
      add(picked.filter(function (f) { return chosen.indexOf(f) < 0; }));
    });
    if (!box) return;
    box.addEventListener("paste", function (ev) {
      var files = ev.clipboardData && ev.clipboardData.files;
      if (!files || !files.length) return;
      ev.preventDefault();
      var stamp = new Date().toISOString().replace(/[-:T]/g, "").slice(0, 14);
      add(Array.prototype.map.call(files, function (f, i) {
        var ext = (f.type.split("/")[1] || "png").replace("jpeg", "jpg");
        return new File([f], "pasted-" + stamp + (i ? "-" + i : "") + "." + ext, { type: f.type });
      }));
    });
    function hasFiles(ev) {
      return ev.dataTransfer && Array.prototype.indexOf.call(ev.dataTransfer.types, "Files") >= 0;
    }
    box.addEventListener("dragover", function (ev) {
      if (!hasFiles(ev)) return;
      ev.preventDefault();
      box.classList.add("drop-target");
    });
    box.addEventListener("dragleave", function () { box.classList.remove("drop-target"); });
    box.addEventListener("drop", function (ev) {
      box.classList.remove("drop-target");
      if (!hasFiles(ev)) return;
      ev.preventDefault();
      add(ev.dataTransfer.files);
    });
  });

  // ---- themes ------------------------------------------------------------------------
  // The sun/moon button and the footer list switch at once and save in the background;
  // the choices in settings preview as you pick (Save keeps them). Without scripts, both
  // forms post to /theme and come back to the page.
  var root = document.documentElement;
  var DARK = ["dark", "terminal", "amber", "contrast"];
  var systemDark = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;

  function looksDark(theme) {
    if (theme === "auto") return !!(systemDark && systemDark.matches);
    return DARK.indexOf(theme) >= 0;
  }

  function showTheme(theme) {
    root.dataset.theme = theme;
    document.querySelectorAll(".theme-pick select").forEach(function (s) { s.value = theme; });
    document.querySelectorAll(".theme-toggle button").forEach(function (b) {
      b.value = looksDark(theme) ? "light" : "dark";
    });
  }

  function saveTheme(form, theme) {
    var body = new URLSearchParams(new FormData(form));
    body.set("theme", theme);
    fetch(form.action, {
      method: "POST", credentials: "same-origin", body: body,
      headers: { "X-Requested-With": "fetch" }
    }).then(function (r) {
      if (!r.ok) return Promise.reject(r.status);
    }).catch(function () {
      // Couldn't save in the background: do it the plain way.
      var f = form.cloneNode(true);
      f.querySelectorAll('[name="theme"]').forEach(function (el) { el.remove(); });
      var input = document.createElement("input");
      input.type = "hidden"; input.name = "theme"; input.value = theme;
      f.appendChild(input);
      f.hidden = true;
      document.body.appendChild(f);
      f.submit();
    });
  }

  document.querySelectorAll(".theme-toggle").forEach(function (form) {
    form.addEventListener("submit", function (ev) {
      ev.preventDefault();
      var theme = looksDark(root.dataset.theme) ? "light" : "dark";
      showTheme(theme);
      saveTheme(form, theme);
    });
  });
  document.querySelectorAll(".theme-pick select").forEach(function (select) {
    select.addEventListener("change", function () {
      showTheme(select.value);
      saveTheme(select.form, select.value);
    });
  });
  document.querySelectorAll('.theme-choices input[name="theme"]').forEach(function (radio) {
    radio.addEventListener("change", function () {
      if (radio.checked) showTheme(radio.value || root.dataset.defaultTheme || "auto");
    });
  });
  if (systemDark && systemDark.addEventListener) {
    systemDark.addEventListener("change", function () { showTheme(root.dataset.theme); });
  }
})();
