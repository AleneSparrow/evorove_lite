(function () {
  var copy = document.getElementById("copy-widget-code");
  var snippet = document.getElementById("widget-snippet");
  if (copy && snippet) {
    copy.addEventListener("click", function () {
      snippet.focus();
      snippet.select();
      snippet.setSelectionRange(0, snippet.value.length);
      var done = false;
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(snippet.value).then(function () {
          copy.textContent = "Copied";
        }).catch(function () {
          done = document.execCommand("copy");
          if (done) copy.textContent = "Copied";
        });
      } else if (document.execCommand("copy")) {
        copy.textContent = "Copied";
      }
    });
  }
  var color = document.getElementById("widget-accent");
  var preview = document.getElementById("widget-preview");
  function paint() {
    if (!preview || !color) return;
    preview.style.setProperty("--preview-accent", color.value || "#ff4d1a");
  }
  if (color) color.addEventListener("input", paint);
  paint();
})();

(function () {
  // Search keywords: chips over one hidden field (one keyword per line), so the
  // form still posts the same value without JavaScript.
  var box = document.getElementById("keywords");
  var list = document.getElementById("keyword-chips");
  var hidden = document.getElementById("keywords-value");
  var input = document.getElementById("add-keyword");
  var add = document.getElementById("add-keyword-button");
  var note = document.getElementById("keyword-note");
  var empty = box && box.querySelector(".chips-empty");
  var suggestions = document.getElementById("keyword-suggestions");
  var picker = document.getElementById("naics-picker");
  var naicsCode = document.getElementById("naics-code");
  if (!box || !list || !hidden || !input || !add) return;
  var min = parseInt(box.dataset.min, 10) || 2;
  var max = parseInt(box.dataset.max, 10) || 60;
  var limit = parseInt(box.dataset.limit, 10) || 50;
  var hint = note ? note.textContent : "";
  var insufficientHint = "Type keywords — we'll suggest phrases found on real company sites.";
  // With JS, chips are added by Enter or by picking a suggestion; no visible Add button.
  input.removeAttribute("name");
  add.hidden = true;

  function words() {
    return hidden.value.split("\n").map(function (w) { return w.trim(); }).filter(Boolean);
  }
  function say(text) { if (note) note.textContent = text || hint; }
  function chip(word) {
    var li = document.createElement("li");
    li.className = "chip";
    var label = document.createElement("span");
    label.textContent = word;
    var remove = document.createElement("button");
    remove.type = "button";
    remove.className = "chip-remove";
    remove.dataset.keyword = word;
    remove.setAttribute("aria-label", "Remove " + word);
    remove.textContent = "×";
    li.appendChild(label);
    li.appendChild(remove);
    return li;
  }
  function render(list_) {
    hidden.value = list_.join("\n");
    while (list.firstChild) list.removeChild(list.firstChild);
    list_.forEach(function (w) { list.appendChild(chip(w)); });
    if (empty) empty.hidden = list_.length > 0;
  }
  function addWordValue(word) {
    word = word.replace(/\s+/g, " ").trim();
    if (!word) return false;
    var current = words();
    if (word.length < min || word.length > max) { say("Each keyword must be " + min + "–" + max + " characters."); return false; }
    if (current.some(function (w) { return w.toLowerCase() === word.toLowerCase(); })) { say("“" + word + "” is already in the list."); return false; }
    if (current.length >= limit) { say("You can keep up to " + limit + " keywords."); return false; }
    current.push(word);
    render(current);
    say("Added “" + word + "”. Save settings to keep it.");
    return true;
  }
  function addWord() {
    if (addWordValue(input.value)) input.value = "";
    closeSuggestions();
  }
  input.addEventListener("keydown", function (event) {
    if (event.key === "Enter") { event.preventDefault(); addWord(); }
    if (event.key === "Escape") closeSuggestions();
  });
  list.addEventListener("click", function (event) {
    var button = event.target.closest(".chip-remove");
    if (!button) return;
    var word = button.dataset.keyword;
    render(words().filter(function (w) { return w !== word; }));
    say("Removed “" + word + "”. Save settings to keep the change.");
    input.focus();
  });

  // Suggestions dropdown: the typed text on top, then phrases from the
  // site-phrase hint dictionary (stage 3/4) with how many sites used them.
  var hintTimer = null;
  function closeSuggestions() {
    if (!suggestions) return;
    suggestions.hidden = true;
    input.setAttribute("aria-expanded", "false");
    while (suggestions.firstChild) suggestions.removeChild(suggestions.firstChild);
  }
  function suggestionRow(label, detail, word) {
    var li = document.createElement("li");
    var button = document.createElement("button");
    button.type = "button";
    var text = document.createElement("span");
    text.textContent = label;
    button.appendChild(text);
    if (detail) {
      var count = document.createElement("span");
      count.className = "keyword-suggestion-count";
      count.textContent = detail;
      button.appendChild(count);
    }
    button.addEventListener("click", function () {
      if (addWordValue(word)) input.value = "";
      input.focus();
      closeSuggestions();
    });
    li.appendChild(button);
    return li;
  }
  function renderSuggestions(typed, hints) {
    if (!suggestions) return;
    while (suggestions.firstChild) suggestions.removeChild(suggestions.firstChild);
    if (typed) suggestions.appendChild(suggestionRow(typed, null, typed));
    hints.forEach(function (hit) {
      if (hit.phrase.toLowerCase() === typed.toLowerCase()) return;
      suggestions.appendChild(suggestionRow(hit.phrase, hit.sites + (hit.sites === 1 ? " site" : " sites"), hit.phrase));
    });
    suggestions.hidden = suggestions.children.length === 0;
    input.setAttribute("aria-expanded", suggestions.hidden ? "false" : "true");
  }
  if (suggestions) {
    input.addEventListener("input", function () {
      var typed = input.value.replace(/\s+/g, " ").trim();
      window.clearTimeout(hintTimer);
      if (!typed) { closeSuggestions(); return; }
      hintTimer = window.setTimeout(function () {
        fetch("/app/settings/keyword-hints?q=" + encodeURIComponent(typed))
          .then(function (response) { return response.ok ? response.json() : []; })
          .then(function (hints) { renderSuggestions(typed, hints || []); })
          .catch(function () { renderSuggestions(typed, []); });
      }, 200);
    });
    document.addEventListener("click", function (event) {
      if (!suggestions.hidden && !suggestions.contains(event.target) && event.target !== input) closeSuggestions();
    });
  }

  // Choosing an industry offers that NAICS code's catalog keywords as a
  // starting point (stage 3/4's per-NAICS catalog), or -- if the parser
  // hasn't reached it yet -- an empty box with a hint instead of silently
  // keeping unrelated defaults.
  if (picker) {
    picker.addEventListener("naics:change", function (event) {
      var code = event.detail && event.detail.code;
      if (!code) return;
      fetch("/app/settings/naics/" + encodeURIComponent(code) + "/keywords")
        .then(function (response) { return response.ok ? response.json() : {keywords: null}; })
        .then(function (data) {
          if (!data.keywords) { if (note) note.textContent = insufficientHint; return; }
          if (note) note.textContent = hint;
          var current = words();
          if (!current.length || window.confirm("Replace your keywords with the catalog defaults for this industry?")) {
            render(data.keywords.slice(0, limit));
            say("Keywords from the catalog for this industry. Save settings to keep them.");
          }
        })
        .catch(function () {});
    });
  }
  if (naicsCode && naicsCode.value && !words().length && note) {
    // On load, an already-chosen industry with no keywords yet and no catalog
    // entry shows the same "insufficient data" hint a fresh choice would.
    fetch("/app/settings/naics/" + encodeURIComponent(naicsCode.value) + "/keywords")
      .then(function (response) { return response.ok ? response.json() : {keywords: null}; })
      .then(function (data) { if (!data.keywords) note.textContent = insufficientHint; })
      .catch(function () {});
  }
})();

(function () {
  // "What the agent knows": the fact text is plain until clicked (a borderless
  // textarea sized to its own content via CSS field-sizing), Save only shows
  // once it actually changed, and delete sits behind a small x plus an
  // inline confirm step instead of a native confirm().
  document.querySelectorAll(".cabinet-fact-row").forEach(function (row) {
    var text = row.querySelector(".fact-text");
    var save = row.querySelector(".fact-save");
    if (text && save) {
      var original = text.value;
      text.addEventListener("input", function () { save.hidden = text.value === original; });
    }
    var del = row.querySelector(".fact-delete");
    var confirmRow = row.querySelector(".fact-delete-confirm");
    var cancel = row.querySelector(".fact-delete-cancel");
    if (del && confirmRow) {
      del.addEventListener("click", function () { confirmRow.hidden = false; del.hidden = true; });
    }
    if (cancel && confirmRow && del) {
      cancel.addEventListener("click", function () { confirmRow.hidden = true; del.hidden = false; });
    }
  });
})();

(function () {
  // A provider tile with no keys set yet: clicking it says so, without hiding the tile.
  document.querySelectorAll("[data-unavailable]").forEach(function (btn) {
    var msg = btn.querySelector(".provider-unavailable-msg");
    if (!msg) return;
    btn.addEventListener("click", function () { msg.hidden = false; });
  });
})();

(function () {
  // Documents drop zone: the "Browse" label already opens the file picker
  // with no JS (it targets the file input). This only adds drag-and-drop
  // and submitting as soon as a file is picked or dropped.
  var zone = document.getElementById("materials-drop");
  var form = document.getElementById("materials-upload-form");
  var input = document.getElementById("materials-file");
  var hint = document.getElementById("materials-drop-hint");
  if (!zone || !form || !input) return;

  function submitFile(files) {
    if (!files || !files.length) return;
    if (hint) hint.textContent = "Uploading " + files[0].name + "\u2026";
    form.requestSubmit ? form.requestSubmit() : form.submit();
  }

  input.addEventListener("change", function () { submitFile(input.files); });

  ["dragover", "dragenter"].forEach(function (evt) {
    zone.addEventListener(evt, function (e) {
      e.preventDefault();
      zone.classList.add("is-dragover");
    });
  });
  ["dragleave", "dragend"].forEach(function (evt) {
    zone.addEventListener(evt, function () { zone.classList.remove("is-dragover"); });
  });
  zone.addEventListener("drop", function (e) {
    e.preventDefault();
    zone.classList.remove("is-dragover");
    if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
      input.files = e.dataTransfer.files;
      submitFile(input.files);
    }
  });
})();
