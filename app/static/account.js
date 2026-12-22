(function () {
  // "Change photo" is a label targeting the (visually hidden) file input, so
  // the picker opens with no JS. This only submits as soon as a photo is picked.
  var form = document.getElementById("photo-form");
  var input = document.getElementById("photo-file");
  if (!form || !input) return;
  input.addEventListener("change", function () {
    if (!input.files || !input.files.length) return;
    form.requestSubmit ? form.requestSubmit() : form.submit();
  });
})();
