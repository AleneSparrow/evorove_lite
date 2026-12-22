(function () {
  // "Select your industry": sectors -> ... -> a 6-digit national industry,
  // or search by name. Fetches the NAICS tree once (lazily, on first open)
  // and a flat search list from the server as the owner types.
  var picker = document.getElementById("naics-picker");
  var trigger = document.getElementById("naics-trigger");
  var panel = document.getElementById("naics-panel");
  var search = document.getElementById("naics-search");
  var results = document.getElementById("naics-results");
  var browse = document.getElementById("naics-browse");
  var hidden = document.getElementById("naics-code");
  var hint = document.getElementById("naics-hint");
  if (!picker || !trigger || !panel || !search || !results || !browse || !hidden) return;

  var tree = null;
  var searchTimer = null;

  function open() {
    panel.hidden = false;
    trigger.setAttribute("aria-expanded", "true");
    search.value = "";
    results.hidden = true;
    browse.hidden = false;
    search.focus();
    loadTree();
  }
  function close() {
    panel.hidden = true;
    trigger.setAttribute("aria-expanded", "false");
  }
  function toggle() {
    if (panel.hidden) open(); else close();
  }

  function leafButton(node, path) {
    var button = document.createElement("button");
    button.type = "button";
    button.className = "naics-leaf";
    button.textContent = node.title;
    button.dataset.code = node.code;
    button.dataset.path = path;
    button.addEventListener("click", function () { choose(node.code, path, node.title); });
    return button;
  }

  function branch(node, path) {
    var details = document.createElement("details");
    details.className = "naics-branch";
    var summary = document.createElement("summary");
    summary.textContent = node.title;
    details.appendChild(summary);
    var list = document.createElement("div");
    list.className = "naics-children";
    (node.children || []).forEach(function (child) {
      list.appendChild(renderNode(child, path));
    });
    details.appendChild(list);
    return details;
  }

  function renderNode(node, parentPath) {
    var path = parentPath ? parentPath + " \u2192 " + node.title : node.title;
    if (node.children && node.children.length) return branch(node, parentPath);
    return leafButton(node, path);
  }

  function renderBrowse() {
    while (browse.firstChild) browse.removeChild(browse.firstChild);
    (tree || []).forEach(function (sector) {
      browse.appendChild(renderNode(sector, ""));
    });
  }

  function loadTree() {
    if (tree) { renderBrowse(); return; }
    browse.textContent = "Loading…";
    fetch("/app/settings/naics/tree")
      .then(function (response) { return response.json(); })
      .then(function (data) { tree = data; renderBrowse(); })
      .catch(function () { browse.textContent = "Could not load the industry list."; });
  }

  function renderResults(hits) {
    while (results.firstChild) results.removeChild(results.firstChild);
    if (!hits.length) {
      var none = document.createElement("p");
      none.className = "field-hint";
      none.textContent = "No match. Try a different word, or browse below.";
      results.appendChild(none);
      return;
    }
    hits.forEach(function (hit) {
      var button = document.createElement("button");
      button.type = "button";
      button.className = "naics-leaf naics-hit";
      button.innerHTML = "<strong></strong><span class=\"naics-hit-path\"></span>";
      button.querySelector("strong").textContent = hit.title;
      button.querySelector(".naics-hit-path").textContent = hit.path;
      button.addEventListener("click", function () { choose(hit.code, hit.path, hit.title); });
      results.appendChild(button);
    });
  }

  function runSearch(query) {
    fetch("/app/settings/naics/search?q=" + encodeURIComponent(query))
      .then(function (response) { return response.json(); })
      .then(renderResults)
      .catch(function () { results.textContent = "Search failed."; });
  }

  function parentFromPath(path) {
    var parts = (path || "").split(" \u2192 ");
    return parts.length >= 2 ? parts[parts.length - 2] : "";
  }

  function choose(code, path, title) {
    hidden.value = code;
    trigger.textContent = title;
    if (hint) {
      var parent = parentFromPath(path);
      hint.textContent = (parent && parent !== title) ? parent : "";
    }
    close();
    trigger.focus();
    picker.dispatchEvent(new CustomEvent("naics:change", {detail: {code: code, path: path, title: title}}));
  }

  trigger.addEventListener("click", toggle);
  search.addEventListener("input", function () {
    var query = search.value.trim();
    window.clearTimeout(searchTimer);
    if (!query) {
      results.hidden = true;
      browse.hidden = false;
      return;
    }
    searchTimer = window.setTimeout(function () {
      browse.hidden = true;
      results.hidden = false;
      runSearch(query);
    }, 200);
  });
  document.addEventListener("click", function (event) {
    if (!panel.hidden && !picker.contains(event.target)) close();
  });
  document.addEventListener("keydown", function (event) {
    if (event.key === "Escape" && !panel.hidden) { close(); trigger.focus(); }
  });
})();
