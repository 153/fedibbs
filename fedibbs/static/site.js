// Progressive enhancements. Every feature here also works (more plainly) without JavaScript.
(function () {
  "use strict";

  // Text in the reader's language: the page brings the translations (see i18n.script_texts).
  var texts = {};
  var textsEl = document.getElementById("js-text");
  if (textsEl) try { texts = JSON.parse(textsEl.textContent); } catch (e) { /* English, then */ }
  function _(text, values) {
    return (texts[text] || text).replace(/%\((\w+)\)s/g, function (all, name) {
      return values && name in values ? values[name] : all;
    });
  }

  function selectedFormat(form) {
    var r = form && form.querySelector('input[name="format"]:checked');
    return r ? r.value : "markdown";
  }

  // ---- live preview ------------------------------------------------------------------
  // Any <textarea data-preview="ID"> gets #ID filled with the server-rendered (sanitized)
  // HTML of its contents, in the syntax picked by the form's Markdown/BBCode toggle.
  // Only the blocks that changed are replaced, so pictures, smilies and opened spoilers
  // elsewhere in the draft stay put instead of being rebuilt (which made the box blink).
  // The form's "View live preview of post" switch stops it following your typing (the
  // choice is remembered); while it's off, the form's Preview button renders it on demand.
  var DELAY = 400;
  var PREVIEW_KEY = "fedibbs-preview";

  function previewWanted() {
    try { return localStorage.getItem(PREVIEW_KEY) !== "off"; } catch (err) { return true; }
  }

  // Swap out.childNodes for those of `html`, keeping the unchanged ones at both ends.
  function patchChildren(out, html) {
    var tpl = document.createElement("template");
    tpl.innerHTML = html;
    var next = Array.prototype.slice.call(tpl.content.childNodes);
    var old = Array.prototype.slice.call(out.childNodes);
    var head = 0;
    while (head < old.length && head < next.length && old[head].isEqualNode(next[head])) head++;
    var tail = 0;
    while (tail < old.length - head && tail < next.length - head &&
           old[old.length - 1 - tail].isEqualNode(next[next.length - 1 - tail])) tail++;
    var before = tail ? old[old.length - tail] : null;
    old.slice(head, old.length - tail).forEach(function (n) { out.removeChild(n); });
    next.slice(head, next.length - tail).forEach(function (n) { out.insertBefore(n, before); });
  }

  document.querySelectorAll("textarea[data-preview]").forEach(function (ta) {
    var box = document.getElementById(ta.dataset.preview);
    var out = box && box.querySelector(".preview-body");
    var csrf = ta.form && ta.form.querySelector('input[name="csrf"]');
    if (!out || !csrf) return;

    var timer = null;
    var seq = 0;      // ignore responses that arrive after a newer request
    var shown = "";   // the text + syntax the preview currently shows
    var live = previewWanted();
    var toggle = ta.form.querySelector(".preview-toggle");
    var now = ta.form.querySelector(".preview-now");
    if (!toggle || !now) live = true;   // a form without the switch always previews live

    if (toggle) {
      var check = toggle.querySelector("input");
      check.checked = live;
      toggle.hidden = false;
      if (now) now.hidden = live;
      check.addEventListener("change", function () {
        live = check.checked;
        try { localStorage.setItem(PREVIEW_KEY, live ? "on" : "off"); } catch (err) { /* private mode */ }
        if (now) now.hidden = live;
        if (live) update();
      });
    }
    if (now) now.addEventListener("click", function () { update(true); });

    // `asked`: the Preview button, which works while live preview is off.
    function update(asked) {
      if (!live && asked !== true) return;
      var text = ta.value;
      var fmt = selectedFormat(ta.form);
      var key = fmt + "\n" + text;
      if (!text.trim()) {
        seq++;
        shown = "";
        box.hidden = true;
        out.textContent = "";
        return;
      }
      if (key === shown) return;
      var mine = ++seq;
      fetch("/preview", {
        method: "POST",
        credentials: "same-origin",
        body: new URLSearchParams({ csrf: csrf.value, body: text, format: fmt })
      }).then(function (r) {
        return r.ok ? r.text() : Promise.reject(r.status);
      }).then(function (html) {
        if (mine !== seq) return;
        patchChildren(out, html);   // already sanitized server-side, same as a posted message
        shown = key;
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
    // One listener for the whole page, so posts added by "load more" work too.
    document.addEventListener("click", function (ev) {
      var a = ev.target.closest && ev.target.closest("a.quote-link[data-quote]");
      if (!a) return;
      (function () {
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
          // Quoting a reply answers it: make it the parent (so Lemmy threads this under it),
          // unless the reply already answers a post. Quoting the opening post changes nothing.
          if (/^\d+$/.test(a.dataset.quote) && !replyForm.querySelector("input[name=parent_id]")) {
            var parent = document.createElement("input");
            parent.type = "hidden";
            parent.name = "parent_id";
            parent.value = a.dataset.quote;
            replyForm.appendChild(parent);
            var heading = document.querySelector("#reply .reply-heading");
            if (heading) heading.textContent = _("Reply to post #%(num)s", { num: a.dataset.quote });
          }
          replyBox.scrollIntoView({ block: "center" });
          replyBox.focus();
          replyBox.setSelectionRange(replyBox.value.length, replyBox.value.length);
        }).catch(function () { window.location = a.href; });
      })();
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
  function setUpCopyButtons(root) {
  root.querySelectorAll("button[data-copy], button[data-copy-text]").forEach(function (btn) {
    if (btn.dataset.copyReady) return;
    btn.dataset.copyReady = "1";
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
        btn.textContent = btn.dataset.copied || _("Copied");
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
        else if (!input) window.prompt(_("Copy this address:"), text);
      };
      if (navigator.clipboard) navigator.clipboard.writeText(text).then(done, fallback);
      else fallback();
    });
  });
  }
  setUpCopyButtons(document);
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
    btn.textContent = _("Long quote: show all");
    btn.setAttribute("aria-expanded", "false");
    btn.addEventListener("click", function () {
      var open = q.classList.toggle("clamped") === false;
      btn.textContent = open ? _("Show less") : _("Long quote: show all");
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
        remove.textContent = _("Remove");
        remove.addEventListener("click", function () { chosen.splice(i, 1); sync(); });
        li.append(name, size, remove);
        list.appendChild(li);
      });
      if (chosen.length > max) {
        var warn = document.createElement("li");
        warn.className = "field-error";
        warn.textContent = _("Only %(max)s can be attached here: remove %(num)s.", { max: max, num: chosen.length - max });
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
    showThemeAccent();
  }

  // Post just `fields` (plus the form's csrf and back) to /theme in the background.
  function saveTheme(form, fields) {
    var body = new URLSearchParams();
    ["csrf", "back"].forEach(function (k) {
      var el = form.querySelector('[name="' + k + '"]');
      if (el) body.set(k, el.value);
    });
    Object.keys(fields).forEach(function (k) { body.set(k, fields[k]); });
    fetch(form.action, {
      method: "POST", credentials: "same-origin", body: body,
      headers: { "X-Requested-With": "fetch" }
    }).then(function (r) {
      if (!r.ok) return Promise.reject(r.status);
    }).catch(function () {
      // Couldn't save in the background: do it the plain way.
      var f = document.createElement("form");
      f.method = "post"; f.action = form.action; f.hidden = true;
      body.forEach(function (value, key) {
        var input = document.createElement("input");
        input.type = "hidden"; input.name = key; input.value = value;
        f.appendChild(input);
      });
      document.body.appendChild(f);
      f.submit();
    });
  }

  document.querySelectorAll(".theme-toggle").forEach(function (form) {
    form.addEventListener("submit", function (ev) {
      ev.preventDefault();
      var theme = looksDark(root.dataset.theme) ? "light" : "dark";
      showTheme(theme);
      saveTheme(form, { theme: theme });
    });
  });
  document.querySelectorAll(".theme-pick select").forEach(function (select) {
    select.addEventListener("change", function () {
      showTheme(select.value);
      saveTheme(select.form, { theme: select.value });
    });
  });
  document.querySelectorAll(".language-pick select").forEach(function (select) {
    select.addEventListener("change", function () { select.form.submit(); });
  });
  document.querySelectorAll('.theme-choices input[name="theme"]').forEach(function (radio) {
    radio.addEventListener("change", function () {
      if (radio.checked) showTheme(radio.value || root.dataset.defaultTheme || "auto");
    });
  });

  // Accent colour: the server makes a stylesheet for each colour, adjusted to every theme.
  function showAccent(hex) {   // "3d7cff", or "" for the theme's own
    var link = document.getElementById("accent-css");
    if (!hex) { if (link) link.remove(); return; }
    if (!link) {
      link = document.createElement("link");
      link.rel = "stylesheet"; link.id = "accent-css";
      document.head.appendChild(link);
    }
    link.href = "/accent/" + hex + ".css";
  }
  function hexOf(input) { return input.value.replace("#", "").toLowerCase(); }

  // The colour the page's accent comes out as right now, as "#rrggbb".
  var probe = null;
  function currentAccent() {
    if (!probe) {
      probe = document.createElement("span");
      probe.hidden = true;
      document.body.appendChild(probe);
    }
    probe.style.color = "var(--accent)";
    var rgb = (getComputedStyle(probe).color.match(/[\d.]+/g) || []).slice(0, 3);
    if (rgb.length < 3) return null;
    return "#" + rgb.map(function (n) { return ("0" + Math.round(+n).toString(16)).slice(-2); }).join("");
  }
  // With no accent of their own, the footer's colour box shows the theme's (it differs per theme).
  function showThemeAccent() {
    if (document.getElementById("accent-css")) return;
    var colour = currentAccent();
    if (!colour) return;
    document.querySelectorAll('.accent-pick input[type="color"]').forEach(function (input) {
      input.value = colour;
    });
  }

  document.querySelectorAll(".accent-pick").forEach(function (form) {
    var input = form.querySelector('input[type="color"]');
    var reset = form.querySelector(".accent-reset");
    var timer = null;
    input.addEventListener("input", function () {   // while dragging: preview, a little behind
      clearTimeout(timer);
      timer = setTimeout(function () { showAccent(hexOf(input)); }, 60);
    });
    input.addEventListener("change", function () {
      showAccent(hexOf(input));
      reset.hidden = false;
      saveTheme(form, { accent: hexOf(input) });
    });
    form.addEventListener("submit", function (ev) {   // only the reset button submits it
      ev.preventDefault();
      clearTimeout(timer);   // a preview still waiting would bring the old colour back
      showAccent("");
      showThemeAccent();
      reset.hidden = true;
      saveTheme(form, { accent_reset: "1" });
    });
  });

  var accentChoices = document.querySelector(".accent-choices");
  if (accentChoices) {
    var custom = accentChoices.querySelector('input[name="accent_custom"]');
    var previewChoice = function () {
      var picked = accentChoices.querySelector('input[name="accent"]:checked');
      if (!picked) return;
      showAccent(picked.value === "custom" ? hexOf(custom) : picked.value);
    };
    accentChoices.addEventListener("change", previewChoice);
    custom.addEventListener("input", function () {
      accentChoices.querySelector('input[name="accent"][value="custom"]').checked = true;
      previewChoice();
    });
  }

  showThemeAccent();
  window.addEventListener("pageshow", showThemeAccent);   // after the browser refills fields on Back
  if (systemDark && systemDark.addEventListener) {
    systemDark.addEventListener("change", function () { showTheme(root.dataset.theme); });
  }
  // ---- editor toolbar ----------------------------------------------------------------
  // Buttons that insert Markdown or BBCode (whichever the form's toggle says) around the
  // selection, and a picker for smilies and emoji. Without scripts the toolbar stays hidden.
  var EMOJI = ("😀 😃 😄 😁 😆 😅 🤣 😂 🙂 🙃 😉 😊 😇 🥰 😍 🤩 😘 😋 😛 😜 🤪 😝 🤗 🤭 🤫 🤔 🤐 🤨 😐 😑 " +
    "😶 😏 😒 🙄 😬 😌 😔 😪 😴 😷 🤒 🤕 🤢 🥵 🥶 🥴 😵 🤯 🤠 🥳 😎 🤓 🧐 😕 😟 🙁 😮 😯 😲 😳 🥺 " +
    "😦 😧 😨 😰 😥 😢 😭 😱 😖 😣 😞 😓 😩 😫 🥱 😤 😡 😠 🤬 😈 💀 💩 🤡 👻 👽 🤖 😺 😸 😹 😻 😼 " +
    "👍 👎 👌 ✌️ 🤞 🤟 🤘 👈 👉 👆 👇 ☝️ 👋 🤙 💪 🙏 👏 🙌 🤝 ✍️ 👀 🧠 " +
    "❤️ 🧡 💛 💚 💙 💜 🖤 🤍 💔 💕 💯 💢 💥 💫 💤 💬 " +
    "🐶 🐱 🐭 🐰 🦊 🐻 🐼 🐨 🐯 🦁 🐮 🐷 🐸 🐵 🐔 🐧 🐦 🦆 🦉 🐝 🦋 🐌 🐢 🐍 🐙 🐬 🐳 🦀 " +
    "🌹 🌻 🌲 🌵 🍀 🍁 🌍 🌙 ⭐ 🌟 ☀️ ⛅ 🌧️ ⛄ 🔥 🌈 💧 🌊 " +
    "🍎 🍌 🍉 🍇 🍓 🍒 🍑 🥑 🌶️ 🥕 🍞 🧀 🍔 🍟 🍕 🌮 🍜 🍣 🍰 🎂 🍪 🍩 🍫 🍿 ☕ 🍵 🍺 🍷 🍸 " +
    "⚽ 🏀 🎾 🎮 🎲 🎯 🎸 🎹 🎧 🎬 🎨 📚 📷 💻 📱 💡 🔧 🔨 ⚙️ 🔒 🔑 📌 📎 ✏️ 📝 📅 ⏰ 💰 🎁 🎉 🎈 🏆 🚀 ✈️ 🚗 🏠 " +
    "✅ ❌ ❓ ❗ ⚠️ 🚫 ♻️ ➕ ➖ ✔️ 🔴 🟢 🔵 ⬆️ ⬇️ ➡️ ⬅️ 🆗 🆕 🔝").split(" ");

  function replaceSelection(ta, text, selStart, selEnd) {
    // Through execCommand where it works, so Undo can take it back; otherwise directly.
    ta.focus();
    var start = ta.selectionStart;
    var ok = false;
    try { ok = document.execCommand("insertText", false, text); } catch (e) { ok = false; }
    if (!ok || ta.value.substr(start, text.length) !== text) {
      ta.setRangeText(text, start, ta.selectionEnd, "end");
    }
    if (selStart !== undefined) ta.setSelectionRange(start + selStart, start + selEnd);
    ta.dispatchEvent(new Event("input", { bubbles: true }));
  }

  function wrap(ta, before, after, placeholder) {
    var sel = ta.value.slice(ta.selectionStart, ta.selectionEnd);
    var inner = sel || placeholder;
    replaceSelection(ta, before + inner + after, before.length, before.length + inner.length);
  }

  function blockGap(ta, start) {
    // Markdown lists and quotes need a blank line before them, unless they start the post.
    var before = ta.value.slice(0, start);
    return before && !/\n\s*\n$/.test(before) ? "\n" : "";
  }

  function linePrefix(ta, prefix, placeholder) {
    // Start each selected line with `prefix` (on a line of its own).
    var start = ta.value.lastIndexOf("\n", ta.selectionStart - 1) + 1;
    ta.setSelectionRange(start, ta.selectionEnd);
    var sel = ta.value.slice(start, ta.selectionEnd) || placeholder;
    var gap = blockGap(ta, start);
    var text = gap + sel.split("\n").map(function (l) { return prefix + l; }).join("\n");
    replaceSelection(ta, text, gap.length + prefix.length, text.length);
  }

  function numberLines(ta, placeholder) {
    // Number each selected line (on lines of their own): "1. ", "2. ", ...
    var start = ta.value.lastIndexOf("\n", ta.selectionStart - 1) + 1;
    ta.setSelectionRange(start, ta.selectionEnd);
    var sel = ta.value.slice(start, ta.selectionEnd) || placeholder;
    var gap = blockGap(ta, start);
    var text = gap + sel.split("\n").map(function (l, i) { return (i + 1) + ". " + l; }).join("\n");
    replaceSelection(ta, text, gap.length + 3, text.length);
  }

  function onOwnLine(ta, text) {
    // `text` as a paragraph of its own: blank lines around it where needed.
    var before = ta.value.slice(0, ta.selectionStart), after = ta.value.slice(ta.selectionEnd);
    var lead = !before ? "" : /\n\n$/.test(before) ? "" : /\n$/.test(before) ? "\n" : "\n\n";
    var tail = /^\n/.test(after) ? "\n" : "\n\n";
    replaceSelection(ta, lead + text + tail);
  }

  var YOUTUBE_RE = /^https?:\/\/(?:www\.|m\.|music\.)?(?:youtube\.com\/|youtu\.be\/)\S+$/i;

  function insertAtCursor(ta, text) {
    var before = ta.value.slice(0, ta.selectionStart);
    var pad = before && !/\s$/.test(before) ? " " : "";
    replaceSelection(ta, pad + text + " ");
  }

  function askUrl(label) {
    var url = window.prompt(label, "https://");
    if (!url || url === "https://") return null;
    return url.trim();
  }

  function runTool(ta, tool) {
    var bb = selectedFormat(ta.form) === "bbcode";
    var sel = ta.value.slice(ta.selectionStart, ta.selectionEnd);
    var multi = sel.indexOf("\n") >= 0;
    switch (tool) {
      case "bold": return bb ? wrap(ta, "[b]", "[/b]", _("bold text")) : wrap(ta, "**", "**", _("bold text"));
      case "italic": return bb ? wrap(ta, "[i]", "[/i]", _("italic text")) : wrap(ta, "*", "*", _("italic text"));
      case "underline": return bb ? wrap(ta, "[u]", "[/u]", _("underlined text")) : null;
      case "strike": return bb ? wrap(ta, "[s]", "[/s]", _("struck text")) : wrap(ta, "~~", "~~", _("struck text"));
      case "link": {
        var url = askUrl(_("Link to which address?"));
        if (!url) return;
        return bb ? wrap(ta, "[url=" + url + "]", "[/url]", _("link text")) : wrap(ta, "[", "](" + url + ")", _("link text"));
      }
      case "image": {
        var src = askUrl(_("Address of the picture?"));
        if (!src) return;
        return bb ? wrap(ta, "[img]", "[/img]", src) : wrap(ta, "![", "](" + src + ")", "description");
      }
      case "quote": return bb ? wrap(ta, "[quote]\n", "\n[/quote]\n", _("quoted text")) : linePrefix(ta, "> ", _("quoted text"));
      case "code":
        if (bb) return wrap(ta, "[code]", "[/code]", "code");
        return multi ? wrap(ta, "```\n", "\n```\n", "code") : wrap(ta, "`", "`", "code");
      case "spoiler":
        if (bb) return wrap(ta, "[spoiler]", "[/spoiler]", _("hidden text"));
        return multi ? wrap(ta, "::: spoiler\n", "\n:::\n", _("hidden text")) : wrap(ta, "||", "||", _("hidden text"));
      case "list":
        if (bb) {
          var items = (sel || "first item\nsecond item").split("\n").map(function (l) { return "[*]" + l; }).join("\n");
          return replaceSelection(ta, "[list]\n" + items + "\n[/list]\n");
        }
        return linePrefix(ta, "- ", _("first item"));
      case "heading": {
        if (bb) return;
        // The current line (or the selection's first) becomes a heading, as a block of its own.
        var lineStart = ta.value.lastIndexOf("\n", ta.selectionStart - 1) + 1;
        var lineEnd = ta.value.indexOf("\n", ta.selectionStart);
        if (lineEnd < 0) lineEnd = ta.value.length;
        var line = ta.value.slice(lineStart, lineEnd).replace(/^#+\s*/, "");
        ta.setSelectionRange(lineStart, lineEnd);
        var gap = blockGap(ta, lineStart);
        var after = ta.value.slice(lineEnd);
        var tail = !after || /^\n\s*\n/.test(after) ? "" : /^\n/.test(after) ? "\n" : "\n\n";
        var words = line || _("Heading");
        return replaceSelection(ta, gap + "## " + words + tail, gap.length + 3, gap.length + 3 + words.length);
      }
      case "rule":
        if (bb) return;
        return onOwnLine(ta, "---");
      case "numbered":
        if (bb) {
          var steps = (sel || "first item\nsecond item").split("\n").map(function (l) { return "[*]" + l; }).join("\n");
          return replaceSelection(ta, "[list=1]\n" + steps + "\n[/list]\n");
        }
        return numberLines(ta, _("first item"));
      case "video": {
        var video = askUrl(_("Address of the YouTube video? (Only a post's first video is shown as a player.)"));
        if (!video) return;
        if (!/^https?:\/\//i.test(video)) video = "https://" + video;
        if (!YOUTUBE_RE.test(video)) {
          window.alert(_("That doesn't look like a YouTube address (youtube.com/… or youtu.be/…)."));
          return;
        }
        return onOwnLine(ta, video);
      }
    }
  }

  document.querySelectorAll(".editor").forEach(function (ed) {
    var bar = ed.querySelector(".editor-tools");
    var ta = ed.querySelector("textarea");
    var panel = ed.querySelector(".smilie-panel");
    if (!bar || !ta || !ta.form) return;
    bar.hidden = false;

    function syncFormat() {
      var bb = selectedFormat(ta.form) === "bbcode";
      bar.querySelectorAll('[data-only="bbcode"]').forEach(function (b) { b.hidden = !bb; });
      bar.querySelectorAll('[data-only="markdown"]').forEach(function (b) { b.hidden = bb; });
    }
    ta.form.querySelectorAll('input[name="format"]').forEach(function (r) { r.addEventListener("change", syncFormat); });
    syncFormat();

    bar.addEventListener("mousedown", function (ev) {
      if (ev.target.closest("button")) ev.preventDefault();   // keep the textarea's selection
    });
    bar.addEventListener("click", function (ev) {
      var b = ev.target.closest("button[data-tool]");
      if (!b) return;
      if (b.dataset.tool === "smilies") {
        panel.hidden = !panel.hidden;
        b.setAttribute("aria-expanded", String(!panel.hidden));
        return;
      }
      runTool(ta, b.dataset.tool);
    });
    ta.addEventListener("keydown", function (ev) {
      if (!(ev.ctrlKey || ev.metaKey) || ev.altKey || ev.shiftKey) return;
      var tool = { b: "bold", i: "italic", k: "link" }[ev.key.toLowerCase()];
      if (tool) {
        ev.preventDefault();
        runTool(ta, tool);
      }
    });

    if (!panel) return;
    var emojiPane = panel.querySelector('[data-pane="emoji"]');
    EMOJI.forEach(function (e) {
      var b = document.createElement("button");
      b.type = "button";
      b.dataset.insert = e;
      b.textContent = e;
      emojiPane.appendChild(b);
    });
    panel.addEventListener("mousedown", function (ev) {
      if (ev.target.closest("button")) ev.preventDefault();
    });
    panel.addEventListener("click", function (ev) {
      var tab = ev.target.closest("[data-tab]");
      if (tab) {
        panel.querySelectorAll("[data-tab]").forEach(function (t) {
          t.setAttribute("aria-selected", String(t === tab));
        });
        panel.querySelectorAll("[data-pane]").forEach(function (p) { p.hidden = p.dataset.pane !== tab.dataset.tab; });
        return;
      }
      var b = ev.target.closest("[data-insert]");
      if (b) insertAtCursor(ta, b.dataset.insert);
    });
    document.addEventListener("click", function (ev) {
      if (!panel.hidden && !panel.contains(ev.target) && !ev.target.closest('[data-tool="smilies"]')) {
        panel.hidden = true;
        bar.querySelector('[data-tool="smilies"]').setAttribute("aria-expanded", "false");
      }
    });
  });

  // ---- @mention suggestions ----------------------------------------------------------
  // Typing @ and a few letters lists matching people (those in this thread first); arrow
  // keys and Enter or Tab pick one, Escape closes the list.
  document.querySelectorAll("textarea[name=body]").forEach(function (ta) {
    if (!ta.form || !document.body.dataset.signedIn) return;
    var list = document.createElement("ul");
    list.className = "mention-list";
    list.setAttribute("role", "listbox");
    list.hidden = true;
    ta.parentNode.insertBefore(list, ta.nextSibling);
    var thread = ((ta.form.getAttribute("action") || "").match(/\/t\/(\d+)\//) || [])[1] || "";
    var items = [], active = 0, timer = null, seq = 0, started = -1;

    function close() { list.hidden = true; items = []; started = -1; }

    function show(found) {
      list.innerHTML = "";
      items = found;
      active = 0;
      found.forEach(function (u, i) {
        var li = document.createElement("li");
        li.setAttribute("role", "option");
        li.dataset.index = i;
        var name = document.createElement("strong");
        name.textContent = u.name;
        var handle = document.createElement("span");
        handle.className = "meta";
        handle.textContent = "@" + u.handle;
        li.append(name, " ", handle);
        list.appendChild(li);
      });
      list.hidden = found.length === 0;
      highlight();
    }

    function highlight() {
      Array.prototype.forEach.call(list.children, function (li, i) {
        li.classList.toggle("active", i === active);
        li.setAttribute("aria-selected", String(i === active));
      });
    }

    function pick(i) {
      var u = items[i];
      if (!u || started < 0) return close();
      ta.focus();
      ta.setSelectionRange(started, ta.selectionStart);
      replaceSelection(ta, "@" + u.handle + " ");
      close();
    }

    function lookup() {
      var upto = ta.value.slice(0, ta.selectionStart);
      var m = upto.match(/(^|[\s(>])@([A-Za-z0-9_.\-]*(?:@[A-Za-z0-9.\-]*)?)$/);
      if (!m || m[2].length < 1) return close();
      started = ta.selectionStart - m[2].length - 1;
      var mine = ++seq;
      fetch("/api/mentions?" + new URLSearchParams({ q: m[2], thread: thread }), { credentials: "same-origin" })
        .then(function (r) { return r.ok ? r.json() : []; })
        .then(function (found) { if (mine === seq) show(found); })
        .catch(close);
    }

    ta.addEventListener("input", function () {
      clearTimeout(timer);
      timer = setTimeout(lookup, 150);
    });
    ta.addEventListener("keydown", function (ev) {
      if (list.hidden) return;
      if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
        ev.preventDefault();
        active = (active + (ev.key === "ArrowDown" ? 1 : items.length - 1)) % items.length;
        highlight();
      } else if (ev.key === "Enter" || ev.key === "Tab") {
        ev.preventDefault();
        pick(active);
      } else if (ev.key === "Escape") {
        ev.preventDefault();
        close();
      }
    });
    ta.addEventListener("blur", function () { setTimeout(close, 150); });
    list.addEventListener("mousedown", function (ev) {
      var li = ev.target.closest("li");
      if (!li) return;
      ev.preventDefault();
      pick(parseInt(li.dataset.index, 10));
    });
  });

  // ---- automatic drafts --------------------------------------------------------------
  // Once a post is longer than a few words, it's saved as a draft a few seconds after you
  // stop typing (the "Save draft" button does the same by hand). Not while an older draft is
  // waiting to be loaded, so it is never overwritten without asking.
  var AUTOSAVE_MIN = 50, AUTOSAVE_DELAY = 3000;
  document.querySelectorAll("button[data-draft-key]").forEach(function (btn) {
    var form = btn.form;
    var ta = form && form.querySelector("textarea[name=body]");
    var csrf = form && form.querySelector('input[name="csrf"]');
    if (!ta || !csrf) return;
    var status = document.createElement("span");
    status.className = "autosave-status meta";
    status.setAttribute("aria-live", "polite");
    btn.parentNode.appendChild(status);   // its own line under the form's buttons
    if (btn.hasAttribute("data-draft-pending")) {
      status.textContent = _("Not saving automatically while an older draft is waiting: load or discard it.");
      return;
    }
    var title = form.querySelector('input[name="title"]');
    var timer = null, lastSaved = ta.value + "\u0000" + (title ? title.value : ""), busy = false;

    function save() {
      var now = ta.value + "\u0000" + (title ? title.value : "");
      if (busy || now === lastSaved || ta.value.trim().length < AUTOSAVE_MIN) return;
      busy = true;
      var body = new URLSearchParams({ csrf: csrf.value, key: btn.dataset.draftKey, body: ta.value,
                                       format: selectedFormat(form) });
      if (title) body.set("title", title.value);
      fetch("/drafts/autosave", { method: "POST", credentials: "same-origin", body: body })
        .then(function (r) { return r.ok ? r.json() : r.json().then(function (j) { return Promise.reject(j); }); })
        .then(function (j) {
          lastSaved = now;
          status.textContent = _("Draft saved at %(time)s.", { time: j.time });
        })
        .catch(function (j) { status.textContent = (j && j.error) || _("Couldn't save the draft."); })
        .then(function () { busy = false; });
    }
    function soon() {
      clearTimeout(timer);
      timer = setTimeout(save, AUTOSAVE_DELAY);
    }
    ta.addEventListener("input", soon);
    if (title) title.addEventListener("input", soon);
    form.addEventListener("submit", function () { clearTimeout(timer); });
  });
  // ---- more of a list as you reach its end -------------------------------------------
  // A list split into pages ([data-page-items]) gets a _("Load more") button after it, which
  // brings in the next page's items without leaving this one. It presses itself when you
  // scroll near it, unless you untick "automatically" (remembered in this browser). The
  // page links follow along; the address stays the page you opened.
  var AUTO_KEY = "fedibbs.autoload";
  function setUpLoadMore(root) {
  root.querySelectorAll("[data-page-items]").forEach(function (list) {
    var kind = list.dataset.pageItems;
    function nextLink(doc) {
      var links = doc.querySelectorAll(".pager a[rel=next]");
      return links.length ? links[links.length - 1].href : null;
    }
    var next = nextLink(document);
    if (!next || !window.fetch || !window.DOMParser) return;

    var bar = document.createElement("div");
    bar.className = "load-more";
    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn secondary";
    btn.textContent = _("Load more");
    var auto = document.createElement("label");
    auto.className = "check inline-check meta";
    var box = document.createElement("input");
    box.type = "checkbox";
    box.checked = localStorage.getItem(AUTO_KEY) !== "off";
    box.addEventListener("change", function () { localStorage.setItem(AUTO_KEY, box.checked ? "on" : "off"); });
    auto.append(box, " automatically");
    bar.append(btn, auto);
    list.insertAdjacentElement("afterend", bar);

    var loading = false, loads = 0;
    function load() {
      if (loading || !next) return;
      loading = true;
      btn.disabled = true;
      btn.textContent = _("Loading…");
      var url = next;
      fetch(url, { credentials: "same-origin" })
        .then(function (r) { return r.ok ? r.text() : Promise.reject(r.status); })
        .then(function (text) {
          var doc = new DOMParser().parseFromString(text, "text/html");
          var more = doc.querySelector('[data-page-items="' + kind + '"]');
          if (!more) throw new Error("no list");
          var added = [];
          Array.prototype.slice.call(more.children).forEach(function (child) {
            var node = document.importNode(child, true);
            list.appendChild(node);
            added.push(node);
          });
          // The page links now describe the page just added.
          var fresh = doc.querySelectorAll(".pager");
          document.querySelectorAll(".pager").forEach(function (old, i) {
            var repl = fresh[Math.min(i, fresh.length - 1)];
            if (repl) old.replaceWith(document.importNode(repl, true));
          });
          next = nextLink(doc);
          loads += 1;
          added.forEach(function (node) { setUpCopyButtons(node); });
          clampQuotes();
          document.dispatchEvent(new CustomEvent("fedibbs:added", { detail: added }));
        })
        .catch(function () { window.location = url; })
        .then(function () {
          loading = false;
          btn.disabled = false;
          btn.textContent = _("Load more");
          if (!next) bar.remove();
        });
    }
    btn.addEventListener("click", load);
    if ("IntersectionObserver" in window) {
      // Only press itself once you scroll: a short page that already shows the button
      // shouldn't jump to page 2 (and change the address) as soon as it opens.
      // Stop pressing itself after a while, so the page's footer can still be reached.
      var near = false, scrolled = false;
      function maybeLoad() {
        if (near && scrolled && box.checked && loads < 10) load();
      }
      new IntersectionObserver(function (entries) {
        near = entries[0].isIntersecting;
        maybeLoad();
      }, { rootMargin: "400px 0px" }).observe(bar);
      window.addEventListener("scroll", function () {
        scrolled = true;
        maybeLoad();
      }, { passive: true });
    }
  });
  }
  setUpLoadMore(document);

  // Bulk moderation: tick threads in a subforum's list, then choose what to do with them.
  // Rows added by _("Load more") work too, as everything is looked up when needed.
  var bulk = document.querySelector("form[data-bulk]");
  if (bulk) {
    var picks = function () { return Array.prototype.slice.call(document.querySelectorAll("input.bulk-pick")); };
    var countEl = bulk.querySelector("[data-bulk-count]");
    var allBox = bulk.querySelector("[data-bulk-all]");
    var go = bulk.querySelector("[data-bulk-go]");
    var actionSel = bulk.querySelector("select[name=action]");
    var refresh = function () {
      var all = picks(), n = all.filter(function (c) { return c.checked; }).length;
      countEl.textContent = n ? _("%(num)s selected", { num: n }) : _("None selected");
      go.disabled = !n;
      allBox.checked = n > 0 && n === all.length;
      allBox.indeterminate = n > 0 && n < all.length;
      all.forEach(function (c) { c.closest("li, article").classList.toggle("picked", c.checked); });
      var act = actionSel.value;
      bulk.querySelectorAll("[data-bulk-for]").forEach(function (el) {
        var on = el.dataset.bulkFor.split(" ").indexOf(act) >= 0;
        el.hidden = !on;
        if (el.name === "to" || el.name === "title") el.required = on;
      });
    };
    document.addEventListener("change", function (e) {
      if (e.target.classList && e.target.classList.contains("bulk-pick")) refresh();
    });
    allBox.addEventListener("change", function () {
      picks().forEach(function (c) { c.checked = allBox.checked; });
      refresh();
    });
    actionSel.addEventListener("change", refresh);
    // The toolbar and the row checkboxes stay hidden until the moderator opens them with the
    // icon by the heading; the browser remembers whether they're open.
    var scope = document.querySelector("[data-bulk-scope]");
    var toggle = document.querySelector("[data-bulk-toggle]");
    var setOpen = function (open) {
      scope.classList.toggle("bulk-closed", !open);
      toggle.setAttribute("aria-expanded", open ? "true" : "false");
      try { localStorage.setItem("fedibbs-bulk-open", open ? "1" : "0"); } catch (err) { /* private mode */ }
      if (!open) { picks().forEach(function (c) { c.checked = false; }); refresh(); }
    };
    if (scope && toggle) {
      try { if (localStorage.getItem("fedibbs-bulk-open") === "1") setOpen(true); } catch (err) { /* ignore */ }
      toggle.addEventListener("click", function (e) {
        e.preventDefault();
        setOpen(scope.classList.contains("bulk-closed"));
      });
    }
    bulk.addEventListener("submit", function (e) {
      var n = picks().filter(function (c) { return c.checked; }).length;
      if (actionSel.value === "delete" && !window.confirm(bulk.dataset.bulkOf === "replies"
          ? _("Delete the selected replies (%(num)s)?", { num: n }) : _("Delete the selected threads (%(num)s)?", { num: n }))) {
        e.preventDefault();
      }
    });
    refresh();
  }
  // ---- ticked boxes that need a second thought -------------------------------------------
  document.addEventListener("submit", function (e) {
    var box = e.target.querySelector("input[type=checkbox][data-confirm]:checked");
    if (box && !window.confirm(box.dataset.confirm)) e.preventDefault();
  });
  // ---- buttons on a cooldown ---------------------------------------------------------
  // <button disabled data-ready-in="SECONDS">: enabled again once the wait is over.
  document.querySelectorAll("button[data-ready-in]").forEach(function (btn) {
    var secs = parseInt(btn.dataset.readyIn, 10);
    if (!(secs > 0)) return;
    setTimeout(function () {
      btn.disabled = false;
      btn.removeAttribute("title");
    }, secs * 1000 + 500);
  });
  // ---- a remote forum's threads being fetched ---------------------------------------
  // The notice asks the server every few seconds whether the fetch is done; then it goes away
  // and the thread list (with its page links) is replaced by the new one, without a reload.
  var fetching = document.querySelector("[data-refresh-status]");
  if (fetching && window.fetch) {
    var statusUrl = fetching.dataset.refreshStatus, tries = 0, POLL_MS = 2500, MAX_TRIES = 72;   // 3 minutes
    var link = fetching.querySelector("a");
    if (link) link.remove();
    fetching.lastChild.textContent = fetching.lastChild.textContent.replace(/\s*in a moment to see them\.\s*$/, "");
    var check = function () {
      tries += 1;
      fetch(statusUrl, { credentials: "same-origin", cache: "no-store" })
        .then(function (r) { return r.ok ? r.json() : Promise.reject(r.status); })
        .then(function (s) {
          if (s.running) {
            if (tries < MAX_TRIES) setTimeout(check, POLL_MS);
            else fetching.textContent = _("This is taking a while. Reload the page later to see new threads.");
            return;
          }
          return fetch(location.href, { credentials: "same-origin", cache: "no-store" })
            .then(function (r) { return r.ok ? r.text() : Promise.reject(r.status); })
            .then(function (html) {
              var fresh = new DOMParser().parseFromString(html, "text/html").querySelector("section.primary");
              var here = document.querySelector("section.primary");
              if (!fresh || !here) { location.reload(); return; }
              var notice = fresh.querySelector("[data-refresh-status]");
              if (notice) notice.remove();
              var added = document.importNode(fresh, true);
              here.replaceWith(added);
              setUpCopyButtons(added);
              setUpLoadMore(added);
            });
        })
        .catch(function () { if (tries < MAX_TRIES) setTimeout(check, POLL_MS * 2); });
    };
    setTimeout(check, POLL_MS);
  }
})();
