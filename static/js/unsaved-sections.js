// Saving one section of a page reloads it and drops what was typed in the others (#941). Before
// that, this asks: every form that names itself with data-unsaved-section is checked for changes,
// and the dialog lists what would be lost. Without this script each form saves on its own.
//
// data-unsaved marks a form whose starting values are not saved: text the server refused, or a
// choice that sits only in the address and a hidden field. Its value names that choice.
// data-unsaved-group holds forms that work together and replace each other's input on purpose.
// data-unsaved-ask is for a link that loads this page again, as a form does.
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
    if (!changed.length && !form.hasAttribute("data-unsaved")) return "";
    const found = [form.getAttribute("data-unsaved")].concat(changed.map(fieldName));
    const names = Array.from(new Set(found)).filter((name) => name && name !== section);
    return names.length ? section + ": " + names.join(", ") : section;
  }

  function sameSection(source, form) {
    const group = source.closest("[data-unsaved-group]");
    return source === form || (group !== null && group.contains(form));
  }

  // Opens the dialog when leaving from source drops another section's input; false when nothing is lost.
  function asks(source, proceed) {
    const lost = Array.from(document.querySelectorAll("form[data-unsaved-section]"))
      .filter((form) => !sameSection(source, form))
      .map(unsavedText)
      .filter(Boolean);
    if (!lost.length) return false;
    held = proceed;
    list.replaceChildren(...lost.map(function (text) {
      const item = document.createElement("li");
      item.textContent = text;
      return item;
    }));
    dialog.showModal();
    back.focus(); // Safari does not focus a button by autofocus.
    return true;
  }

  document.addEventListener("submit", function (event) {
    const form = event.target;
    if (event.defaultPrevented || !(form instanceof HTMLFormElement) || !form.closest("main")) return;
    if (form === confirmed || form.getAttribute("aria-busy") === "true") return;
    const submitter = event.submitter;
    const asked = asks(form, function () {
      confirmed = form;
      form.requestSubmit(submitter);
      confirmed = null;
    });
    if (asked) event.preventDefault();
  });

  document.addEventListener("click", function (event) {
    const link = event.target instanceof Element ? event.target.closest("a[data-unsaved-ask]") : null;
    // A click that opens another tab or window leaves this page as it is.
    if (!link || event.defaultPrevented || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    if (asks(link, () => window.location.assign(link.href))) event.preventDefault();
  });

  back.addEventListener("click", function () {
    dialog.close();
  });

  dialog.querySelector("[data-unsaved-continue]").addEventListener("click", function () {
    const proceed = held;
    dialog.close();
    if (proceed) proceed();
  });

  dialog.addEventListener("close", function () {
    held = null;
  });
})();
