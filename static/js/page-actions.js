(function () {
  var DEFAULT_PENDING_LABEL = "Working…";
  // Each busy button's own content, so that icons come back together with the text.
  var idleContent = new WeakMap();

  function isBusy(form) {
    return form.getAttribute("aria-busy") === "true";
  }

  // Attributes, not properties: a field named "method" would shadow form.method. The pressed
  // button's formmethod wins over the form's own, as with Cancel in a dialog's POST form.
  function sendsPost(form, submitter) {
    var method = (submitter && submitter.getAttribute("formmethod")) || form.getAttribute("method") || "";
    return method.toLowerCase() === "post";
  }

  function showPending(button, label) {
    idleContent.set(button, Array.from(button.childNodes));
    button.classList.add("btn-disabled");
    // Not disabled: the browser would leave the pressed button's name and value out of the send.
    button.setAttribute("aria-disabled", "true");
    var spinner = document.createElement("span");
    spinner.className = "loading loading-spinner loading-sm";
    spinner.setAttribute("aria-hidden", "true");
    button.replaceChildren(spinner);
    if (label) button.append(" " + label);
  }

  function showIdle(button) {
    if (!idleContent.has(button)) return;
    button.replaceChildren.apply(button, idleContent.get(button));
    idleContent.delete(button);
    button.classList.remove("btn-disabled");
    button.removeAttribute("aria-disabled");
  }

  function submitButtons(form) {
    return form.querySelectorAll("button[type=submit], button:not([type])");
  }

  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (!(form instanceof HTMLFormElement) || isBusy(form)) return;
    var message = form.getAttribute("data-confirm");
    if (message && !window.confirm(message)) event.preventDefault();
  });

  // Every POST form refuses a second send while the first is still waiting (#960). A form that
  // downloads a file leaves the page in place, so it opts out with data-no-submit-guard.
  // data-pending-label replaces the default label. This listens on window, after every listener on
  // the form and the document: a cancelled confirm or a form that a script sends is already
  // default-prevented here and stays as it is.
  window.addEventListener("submit", function (event) {
    var form = event.target;
    if (!(form instanceof HTMLFormElement) || event.defaultPrevented) return;
    if (form.hasAttribute("data-no-submit-guard") || !sendsPost(form, event.submitter)) return;
    if (isBusy(form)) {
      event.preventDefault();
      return;
    }
    form.setAttribute("aria-busy", "true");
    var label = form.getAttribute("data-pending-label");
    submitButtons(form).forEach(function (button) {
      // A button named by aria-label is an icon with no room for text; its name stays readable.
      showPending(button, label || (button.hasAttribute("aria-label") ? "" : DEFAULT_PENDING_LABEL));
    });
  });

  // Coming back to the page from the browser cache must not leave a form stuck.
  window.addEventListener("pageshow", function () {
    document.querySelectorAll("form[aria-busy=true]").forEach(function (form) {
      form.removeAttribute("aria-busy");
      submitButtons(form).forEach(showIdle);
    });
  });

  document.addEventListener("click", function (event) {
    var opener = event.target instanceof Element ? event.target.closest("[data-open-dialog]") : null;
    if (!opener) return;
    var dialog = document.getElementById(opener.getAttribute("data-open-dialog"));
    if (dialog && typeof dialog.showModal === "function") {
      dialog.showModal();
    }
  });
})();
