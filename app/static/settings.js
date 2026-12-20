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
  var niche = document.getElementById("niche-select");
  if (!box || !list || !hidden || !input || !add) return;
  var min = parseInt(box.dataset.min, 10) || 2;
  var max = parseInt(box.dataset.max, 10) || 60;
  var limit = parseInt(box.dataset.limit, 10) || 50;
  var hint = note ? note.textContent : "";
  // With JS the Add button only adds a chip; Save settings stays the form's default button.
  add.type = "button";
  input.removeAttribute("name");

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
  function addWord() {
    var word = input.value.replace(/\s+/g, " ").trim();
    if (!word) return;
    var current = words();
    if (word.length < min || word.length > max) { say("Each keyword must be " + min + "–" + max + " characters."); return; }
    if (current.some(function (w) { return w.toLowerCase() === word.toLowerCase(); })) { say("“" + word + "” is already in the list."); input.value = ""; return; }
    if (current.length >= limit) { say("You can keep up to " + limit + " keywords."); return; }
    current.push(word);
    render(current);
    input.value = "";
    say("Added “" + word + "”. Save settings to keep it.");
  }
  add.addEventListener("click", addWord);
  input.addEventListener("keydown", function (event) {
    if (event.key === "Enter") { event.preventDefault(); addWord(); }
  });
  list.addEventListener("click", function (event) {
    var button = event.target.closest(".chip-remove");
    if (!button) return;
    var word = button.dataset.keyword;
    render(words().filter(function (w) { return w !== word; }));
    say("Removed “" + word + "”. Save settings to keep the change.");
    input.focus();
  });
  if (niche) {
    var previous = niche.value;
    niche.addEventListener("change", function () {
      var option = niche.options[niche.selectedIndex];
      var defaults = [];
      try { defaults = JSON.parse(option.dataset.keywords || "[]"); } catch (e) { defaults = []; }
      if (!niche.value || !defaults.length) { previous = niche.value; return; }
      var current = words();
      var replace = !current.length || window.confirm("Replace your keywords with the defaults for " + option.textContent.trim() + "?");
      if (replace) {
        render(defaults.slice(0, limit));
        say("Keywords for " + option.textContent.trim() + ". Save settings to keep them.");
      }
      previous = niche.value;
    });
  }
})();
