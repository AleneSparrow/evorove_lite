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
