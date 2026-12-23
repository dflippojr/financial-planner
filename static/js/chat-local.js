(function () {
  var statusEl = document.getElementById("chat-local-status");
  var box = document.querySelector("[data-chat-warm]");
  var cancelBtn = document.getElementById("chat-local-cancel");
  if (!statusEl || !box) return;
  // At most 90 polls, two seconds apart: three minutes, the issue's "a few minutes". A model that
  // never loads must not keep an open page polling for good (#951); a reload asks again.
  var POLL_MS = 2000;
  var MAX_STATUS_POLLS = 90;
  var STILL_LOADING = "Local model: still loading in the background";
  var warmed = false;
  var timer = null;
  var ticks = 0;
  var csrf = document.querySelector("#chat-send-form [name=csrfmiddlewaretoken]");
  // Cancel and the bound both stop this page from watching; the harness keeps loading the model.
  function stopPolling(message) {
    if (timer) clearInterval(timer);
    timer = null;
    if (cancelBtn) cancelBtn.hidden = true;
    if (message) statusEl.textContent = message;
  }
  function render(data) {
    if (!data) return;
    if (data.ready) {
      statusEl.textContent = "Local model: loaded";
      stopPolling();
    } else if (data.loading) {
      statusEl.textContent = "Loading the local model (about " + (data.waking_seconds || 0) + " s)";
      if (cancelBtn && timer) cancelBtn.hidden = false;
    } else statusEl.textContent = "Local model: not loaded";
  }
  function poll() {
    ticks += 1;
    if (ticks > MAX_STATUS_POLLS) {
      stopPolling(STILL_LOADING);
      return;
    }
    fetch(statusEl.getAttribute("data-chat-status-url"), {headers: {"Accept": "application/json"}})
      .then(function (r) { return r.json(); })
      // An answer that arrives after the page stopped watching must not overwrite its message.
      .then(function (data) { if (timer) render(data); })
      .catch(function () {});
  }
  if (cancelBtn) {
    cancelBtn.addEventListener("click", function () {
      stopPolling(STILL_LOADING);
    });
  }
  box.addEventListener("input", function () {
    if (warmed) return;
    warmed = true;
    fetch(statusEl.getAttribute("data-chat-warm-url"), {
      method: "POST",
      headers: {"X-CSRFToken": csrf ? csrf.value : "", "Accept": "application/json"},
    }).then(function (r) { return r.json(); }).then(function (data) {
      if (!data.ok && data.error) statusEl.textContent = data.error;
      else {
        timer = setInterval(poll, POLL_MS);
        render(data);
      }
    }).catch(function () { statusEl.textContent = "The local model can't load right now."; });
  }, {once: true});
})();
