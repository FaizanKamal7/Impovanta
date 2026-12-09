// Dialogs, live job progress, small form helpers. No inline scripts (CSP).
(function () {
  "use strict";

  // ---- confirmation dialogs ------------------------------------------------
  document.addEventListener("click", function (e) {
    var opener = e.target.closest("[data-open-dialog]");
    if (opener) {
      var dlg = document.getElementById(opener.dataset.openDialog);
      if (dlg && typeof dlg.showModal === "function") dlg.showModal();
      return;
    }
    var closer = e.target.closest("[data-close-dialog]");
    if (closer) closer.closest("dialog").close();
  });

  // warn when the approved budget is below the estimate
  document.querySelectorAll("input[data-estimate]").forEach(function (input) {
    var warn = input.closest("form").querySelector("[data-budget-warning]");
    function check() {
      if (warn) warn.hidden = !(parseFloat(input.value || "0") < parseFloat(input.dataset.estimate));
    }
    input.addEventListener("input", check);
    check();
  });

  // confirm destructive forms
  document.querySelectorAll("form[data-confirm]").forEach(function (form) {
    form.addEventListener("submit", function (e) {
      if (!window.confirm(form.dataset.confirm)) e.preventDefault();
    });
  });

  // ---- weight sum on the settings page --------------------------------------
  var weights = document.querySelectorAll("input[data-weight]");
  var sumEl = document.querySelector("[data-weight-sum]");
  if (weights.length && sumEl) {
    var update = function () {
      var sum = 0;
      weights.forEach(function (w) { sum += parseFloat((w.value || "0").replace(",", ".")) || 0; });
      sumEl.textContent = "(total " + Math.round(sum * 100) / 100 + (Math.abs(sum - 100) < 1e-6 ? " ✓)" : " — will be normalised)");
    };
    weights.forEach(function (w) { w.addEventListener("input", update); });
    update();
  }

  // ---- live updates ----------------------------------------------------------
  function setStatusClass(el, status) {
    el.className = el.className.replace(/\bstatus-\S+/g, "").trim() + " status-" + status;
  }

  function fill(root, run) {
    var f = function (name) { return root.querySelector('[data-f="' + name + '"]'); };
    if (!run) return;
    var st = f("status"); if (st) { st.textContent = run.status; setStatusClass(st, run.status); }
    var bar = f("bar"); if (bar) { bar.style.width = run.pct + "%"; setStatusClass(bar, run.status); }
    ["progress", "started", "finished", "duration", "cost", "trigger"].forEach(function (k) {
      var el = f(k); if (el && run[k] !== undefined) el.textContent = run[k];
    });
    var err = f("error"); if (err) { err.textContent = run.error; err.hidden = !run.error; }
    var log = f("log");
    if (log && run.log_tail) {
      var atBottom = log.scrollTop + log.clientHeight >= log.scrollHeight - 10;
      log.textContent = run.log_tail;
      if (atBottom) log.scrollTop = log.scrollHeight;
    }
    var btn = f("runbtn"); if (btn) btn.disabled = run.active;
  }

  function poll(url, onData, intervalMs) {
    var timer = null;
    var tick = function () {
      fetch(url, { headers: { "Accept": "application/json" }, credentials: "same-origin" })
        .then(function (r) { if (r.status === 401) { location.href = "/login"; } return r.json(); })
        .then(function (data) { if (onData(data) !== false) timer = setTimeout(tick, intervalMs); })
        .catch(function () { timer = setTimeout(tick, intervalMs * 3); });
    };
    tick();
    return function () { clearTimeout(timer); };
  }

  var jobsRoot = document.querySelector("[data-poll-jobs]");
  if (jobsRoot) {
    var wasActive = {};
    poll(jobsRoot.dataset.pollJobs, function (data) {
      var anyActive = false;
      Object.keys(data).forEach(function (name) {
        var card = jobsRoot.querySelector('[data-job="' + name + '"]');
        if (card && data[name]) fill(card, data[name]);
        var active = !!(data[name] && data[name].active);
        // a run just finished: reload once so estimates and budgets refresh
        if (wasActive[name] && !active && !document.querySelector("dialog[open]")) {
          setTimeout(function () { location.reload(); }, 800);
        }
        wasActive[name] = active;
        anyActive = anyActive || active;
      });
      return true;
    }, 3000);
  }

  var runRoot = document.querySelector("[data-poll-run]");
  if (runRoot && runRoot.dataset.active === "yes") {
    poll(runRoot.dataset.pollRun, function (run) {
      fill(runRoot, run);
      return run.active;  // stop polling when the run is done
    }, 2000);
  }
})();
