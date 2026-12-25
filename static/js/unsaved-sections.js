// Saving one section of a page reloads it and drops what was typed in the others (#941). Before
// that, this asks: every form that names itself with data-unsaved-section is checked for changes,
// and the dialog lists what would be lost. Without this script each form saves on its own.
(function () {
  const dialog = document.getElementById("unsaved-sections");
  if (!dialog || typeof dialog.showModal !== "function") return;
  const list = document.getElementById("unsaved-sections-list");
  const back = dialog.querySelector("[data-unsaved-back]");
  let held = null;
  let confirmed = null;

  // A one-line input drops line breaks from its value but keeps them in defaultValue.
  function oneLine(text) {
    return text.replace(/[\r\n]/g, "");
  }

  function isChanged(field) {
    if (field instanceof HTMLTextAreaElement) return field.value !== field.defaultValue;
    if (field instanceof HTMLSelectElement) {
      const options = Array.from(field.options);
      const start = options.findIndex((option) => option.defaultSelected);
      return field.selectedIndex !== Math.max(start, 0);
    }
    if (!(field instanceof HTMLInputElement) || field.type === "hidden") return false;
    if (field.type === "checkbox" || field.type === "radio") return field.checked !== field.defaultChecked;
    if (field.type === "file") return field.files.length > 0;
    return field.value !== oneLine(field.defaultValue);
  }

  function fieldName(field) {
    const box = field.closest(".form-field");
    const label = box && box.querySelector(".label-text");
    return label ? label.textContent.trim() : "";
  }

  // "Note and tags: Note, Create tag", or "" when the form holds nothing unsaved.
  function unsavedText(form) {
    const section = form.getAttribute("data-unsaved-section");
    const changed = Array.from(form.elements).filter(isChanged);
    // A form the server sent back with an error shows refused text as its starting values.
    if (!changed.length && !form.hasAttribute("data-unsaved")) return "";
    const names = Array.from(new Set(changed.map(fieldName))).filter((name) => name && name !== section);
    return names.length ? section + ": " + names.join(", ") : section;
  }

  document.addEventListener("submit", function (event) {
    const form = event.target;
    if (event.defaultPrevented || !(form instanceof HTMLFormElement) || !form.closest("main")) return;
    if (form === confirmed || form.getAttribute("aria-busy") === "true") return;
    const lost = Array.from(document.querySelectorAll("form[data-unsaved-section]"))
      .filter((other) => other !== form)
      .map(unsavedText)
      .filter(Boolean);
    if (!lost.length) return;
    event.preventDefault();
    held = { form: form, submitter: event.submitter };
    list.replaceChildren(...lost.map(function (text) {
      const item = document.createElement("li");
      item.textContent = text;
      return item;
    }));
    dialog.showModal();
    back.focus(); // Safari does not focus a button by autofocus.
  });

  back.addEventListener("click", function () {
    dialog.close();
  });

  dialog.querySelector("[data-unsaved-continue]").addEventListener("click", function () {
    const send = held;
    dialog.close();
    if (!send) return;
    confirmed = send.form;
    send.form.requestSubmit(send.submitter);
    confirmed = null;
  });

  dialog.addEventListener("close", function () {
    held = null;
  });
})();
