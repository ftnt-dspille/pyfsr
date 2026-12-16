/* The page: one simple first view (the SOC questions, the answer card, four size cards) and collapsed
 * sections for everything else. All figures come from TuneCalc (calc.js); this file does no sizing
 * arithmetic of its own. */
(function () {
  "use strict";

  var P = DATA;
  var COEF = P.coefficients;
  var BY = {};
  COEF.forEach(function (c) { BY[c.key] = c; });
  var DEFAULTS = JSON.parse(JSON.stringify(P.inputs));
  var GROUP_ORDER = ["CPU", "RAM", "Disk", "Latency", "HA", "Targets", "Workload", "Settings", "Other"];
  var MAX_PINS = 3;
  var BOX_KEYS = ["vcpu", "ram_gb", "disk_floor_gb"];
  var SIZE_ORDER = ["lab", "standard", "recommended", "large-ha"];
  var SIZE_NAME = { "lab": "Lab", "standard": "Standard", "recommended": "Medium", "large-ha": "Large" };
  var SIZE_NOTE = {
    "lab": "Labs and demos only",
    "standard": "Fortinet's guide minimum",
    "recommended": "Fortinet's guide recommendation",
    "large-ha": "Above the guide; one node of an HA pair"
  };
  var PLAIN = {
    "CPU": "CPU",
    "RAM": "memory",
    "UI users (5% error rule)": "concurrent users",
    "run latency (p95 vs SLA)": "playbook run time"
  };
  var PRESET = {};
  P.presets.forEach(function (p) { PRESET[p.key] = p; });

  var state = {
    inputs: clone(DEFAULTS), coeff: {}, pins: [], view: { mode: "auto" }, use: "prod",
    tier: "custom", prodSnap: null, tierBeforeLab: "custom"
  };
  var controls = {};

  function clone(o) { return JSON.parse(JSON.stringify(o)); }
  function $(sel) { return document.querySelector(sel); }
  function esc(s) {
    return String(s).replace(/[&<>"']/g, function (ch) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch];
    });
  }
  function el(tag, attrs, html) {
    var n = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) { n.setAttribute(k, attrs[k]); });
    if (html !== undefined) n.innerHTML = html;
    return n;
  }
  function notice(msg, isErr) {
    var n = $("#notice");
    n.textContent = msg;
    n.className = "notice" + (isErr ? " err" : "");
    if (msg) setTimeout(function () { if (n.textContent === msg) n.textContent = ""; }, 4000);
  }
  function num(n) { return Math.round(n).toLocaleString("en-US"); }
  function diskText(gb) { return gb >= 1000 ? (gb / 1000).toFixed(gb % 1000 ? 1 : 0) + " TB" : gb + " GB"; }

  // --- coefficients ---------------------------------------------------------------------------
  function coeffValue(key) {
    return Object.prototype.hasOwnProperty.call(state.coeff, key) ? state.coeff[key] : BY[key].default;
  }
  function buildC(coeff) {
    var C = { data: {}, size: {}, t: {} };
    COEF.forEach(function (c) {
      C[c.ns][c.name] = Object.prototype.hasOwnProperty.call(coeff, c.key) ? coeff[c.key] : c.default;
      if (c.t) C.t[c.key] = c.t;
    });
    return C;
  }
  function calcWith(inputs) {
    try {
      return { inputs: inputs, r: TuneCalc.calc(inputs, buildC(state.coeff)) };
    } catch (e) {
      return { inputs: inputs, err: e.message };
    }
  }

  // --- basis badges and tooltips (Full breakdown and Assumptions only) ------------------------
  function badge(basis) {
    var shown = { measured: "measured", stock: "stock", docs: "docs", fortinet: "docs", model: "model", extrapolated: "model" }[basis] || "model";
    var title = basis === shown ? "" : ' title="model basis: ' + esc(basis) + '"';
    return '<span class="badge b-' + shown + '"' + title + ">" + shown + "</span>";
  }
  function why(reason) {
    return '<span class="why" tabindex="0" data-tip="' + esc(reason) + '" aria-label="' + esc(reason) + '">?</span>';
  }
  function statusOf(ratio) {
    if (ratio <= 0.9) return "ok";
    if (ratio <= 1) return "tight";
    return "over";
  }

  // --- the SOC questions, the box and the detail fields ---------------------------------------
  var SOC_SPECS = [
    { k: "users", label: "Analysts signed in at once", min: 0, max: 100, step: 1,
      help: "The most people using the console at the same moment." },
    { k: "alerts_per_day", label: "Alerts per day", min: 0, max: 60000, step: 10,
      help: "New alerts your SOC receives in a day." },
    { k: "playbooks_per_alert", label: "Playbook runs per alert", min: 0, max: 20, step: 0.5,
      help: "How many playbooks run for each alert, enrichment and triage together." },
    { k: "steps_per_playbook", type: "select", numeric: true, label: "Playbook size",
      options: [["5", "Simple: about 5 steps"], ["12", "Typical: about 12 steps"], ["25", "Heavy: about 25 steps"]],
      help: "A typical playbook is a measured 12-step triage playbook: lookups, a connector, code, a decision, updates." },
    { k: "connectors", label: "Polling connectors", min: 0, max: 50, step: 1,
      help: "Connectors that fetch records on a schedule (a SIEM, a mailbox). Records they bring in count as alerts." }
  ];
  var MORE_SOC_SPECS = [
    { k: "ai_per_day", label: "AI investigations per day", min: 0, max: 5000, step: 1,
      help: "Automated investigations started each day. Zero if you do not use them. Estimated, not measured." },
    { k: "ha", type: "select", label: "High availability",
      options: [["single", "None: one box"], ["ha2", "2 nodes"], ["ha3", "3 nodes"]],
      help: "Two or three boxes that share the work." },
    { k: "rtt_ms", label: "Latency between the nodes (ms)", min: 0, max: 300, step: 1,
      help: "Round-trip time between the nodes. Playbooks take longer the further apart they are. Shown with HA only." },
    { k: "elasticsearch", type: "bool", label: "Global search (Elasticsearch)",
      help: "Search across all records. Adds a disk partition." }
  ];
  var BOX_SPECS = [
    { k: "vcpu", label: "vCPU", min: 2, max: 64, step: 1, help: "Virtual CPUs of the box. The guide minimum is 8." },
    { k: "ram_gb", label: "RAM (GB)", min: 8, max: 256, step: 1, help: "Memory of the box. The guide minimum is 32 GB." },
    { k: "disk_floor_gb", label: "Disk (GB)", min: 100, max: 4000, step: 10, help: "" }
  ];
  var DETAIL_SPECS = [
    { k: "incidents_per_day", label: "Incidents per day", min: 0, max: 5000, step: 1,
      help: "Each incident keeps two alert-sizes of storage (model)." },
    { k: "polls_per_hour", label: "Polls per connector per hour", min: 0, max: 240, step: 1,
      help: "Each poll that returns records costs about 0.5 vCPU-seconds (model)." },
    { k: "alert_days", label: "Alert retention (days)", min: 1, max: 730, step: 1,
      help: "Disk grows until this window is full." },
    { k: "log_days", label: "Playbook log retention (days)", min: 1, max: 365, step: 1,
      help: "Executed playbook logs, about 5 KB per run (docs)." },
    { k: "audit_days", label: "Audit log retention (days)", min: 1, max: 730, step: 1,
      help: "Audit rows kept (docs: sizing guide)." },
    { k: "mb_per_alert", label: "MB stored per alert", min: 0, max: 5, step: 0.01,
      help: "Measured default 0.1 MB: about 25 KB per FortiSIEM alert as API records, times 4 for indexes and copies. Raise it when alerts carry attachments." },
    { k: "sla_run_p95_s", label: "Playbook time your team expects (s)", min: 5, max: 600, step: 5,
      help: "How long a playbook run may take before it counts as too slow." }
  ];

  function clampTo(spec, v) { return Math.min(spec.max, Math.max(spec.min, v)); }

  function fillFields(host, specs) {
    host.innerHTML = "";
    specs.forEach(function (spec) { host.appendChild(makeInput(spec)); });
  }

  // A numeric control (range and number box), a select, or a checkbox. The playbook-runs field
  // (spec.optional) is a number that is off until its own switch is set.
  function makeInput(spec) {
    var row = el("div", { class: "field" + (spec.wide ? " wide" : ""), "data-key": spec.k });
    if (spec.type === "bool") {
      var lab = el("label", { class: "check", for: "in-" + spec.k }, "");
      var cb = el("input", { type: "checkbox", id: "in-" + spec.k });
      lab.appendChild(cb);
      lab.appendChild(document.createTextNode(spec.label));
      row.appendChild(lab);
      cb.addEventListener("change", function () { setInput(spec.k, cb.checked); });
      controls[spec.k] = { input: cb, spec: spec };
    } else if (spec.type === "select") {
      row.appendChild(el("label", { class: "lbl", for: "in-" + spec.k }, esc(spec.label)));
      var sel = el("select", { id: "in-" + spec.k });
      spec.options.forEach(function (o) { sel.appendChild(el("option", { value: o[0] }, esc(o[1]))); });
      sel.addEventListener("change", function () { setInput(spec.k, spec.numeric ? Number(sel.value) : sel.value); });
      row.appendChild(sel);
      controls[spec.k] = { input: sel, spec: spec };
    } else {
      row.appendChild(el("label", { class: "lbl", for: "in-" + spec.k }, esc(spec.label)));
      var ctl = el("div", { class: "ctl" });
      var range = el("input", { type: "range", min: spec.min, max: spec.max, step: spec.step, "aria-label": spec.label });
      var numIn = el("input", { type: "number", id: "in-" + spec.k, min: spec.min, max: spec.max, step: spec.step });
      ctl.appendChild(range);
      ctl.appendChild(numIn);
      var entry = { range: range, number: numIn, spec: spec };
      if (spec.optional) {
        var off = el("label", { class: "check" }, "");
        var on = el("input", { type: "checkbox" });
        off.appendChild(on);
        off.appendChild(document.createTextNode("Set my own number"));
        row.appendChild(off);
        on.addEventListener("change", function () {
          setInput(spec.k, on.checked ? Math.round(state.inputs.alerts_per_day * 4) : null);
        });
        entry.toggle = on;
      }
      controls[spec.k] = entry;
      range.addEventListener("input", function () { setInput(spec.k, Number(range.value)); });
      numIn.addEventListener("input", function () {
        if (numIn.value === "" && spec.optional) return setInput(spec.k, null);
        var v = Number(numIn.value);
        if (numIn.value !== "" && isFinite(v)) setInput(spec.k, v);
      });
      row.appendChild(ctl);
    }
    if (spec.help) row.appendChild(el("p", { class: "help" }, esc(spec.help)));
    controls[spec.k].row = row;
    return row;
  }

  function setInput(k, v) {
    state.inputs[k] = v;
    if (isWorkloadKey(k)) state.tier = "custom";
    if (BOX_KEYS.indexOf(k) >= 0) state.view = { mode: "own" };
    changed();
  }

  // Assumptions: one row per coefficient; edited values are kept in state.coeff.
  function setCoeff(key, v) {
    var def = BY[key].default;
    if (v === def) delete state.coeff[key];
    else state.coeff[key] = v;
    changed();
  }

  function coefRange(v) {
    var max = v > 0 ? v * 3 : v < 0 ? v * 3 : 1;
    var min = v < 0 ? max : 0;
    var hi = max > min ? max : min + 1;
    return { min: min, max: hi, step: Number.isInteger(v) ? 1 : Number((hi / 1000).toPrecision(2)) };
  }

  function buildAssumptions() {
    var host = $("#assump-groups");
    host.innerHTML = "";
    GROUP_ORDER.forEach(function (g) {
      var rows = COEF.filter(function (c) { return c.group === g; });
      if (!rows.length) return;
      var wrap = el("div", { class: "group" }, "<h3>" + esc(g) + "</h3>");
      rows.forEach(function (c) { wrap.appendChild(makeAssumption(c)); });
      host.appendChild(wrap);
    });
  }

  function makeAssumption(c) {
    var row = el("div", { class: "assump-row", "data-key": c.key });
    var ns = c.ns === "data" ? "tune_size_data" : "tune_size (settings table)";
    var head = '<div class="assump-head"><span class="name">' + esc(c.name) + "</span>" + badge(c.basis) +
      (c.used ? "" : ' <span class="badge b-model">not used by the figures</span>') + "</div>";
    var meta = '<div class="assump-meta">' + esc(ns) + " · default <span class=\"mono\">" +
      esc(JSON.stringify(c.default)) + "</span></div>";
    row.innerHTML = head + meta;
    if (c.editable) {
      var spec = coefRange(c.default);
      var ctl = el("div", { class: "ctl" });
      var range = el("input", { type: "range", min: spec.min, max: spec.max, step: spec.step, "aria-label": c.name });
      var numIn = el("input", { type: "number", step: "any", "aria-label": c.name + " value" });
      var reset = el("button", { type: "button", class: "small", title: "Reset to the default" }, "reset");
      ctl.appendChild(range);
      ctl.appendChild(numIn);
      ctl.appendChild(reset);
      row.appendChild(ctl);
      range.addEventListener("input", function () { setCoeff(c.key, Number(range.value)); });
      numIn.addEventListener("input", function () {
        var v = Number(numIn.value);
        if (numIn.value !== "" && isFinite(v)) setCoeff(c.key, v);
      });
      reset.addEventListener("click", function () { delete state.coeff[c.key]; changed(); });
      controls["c:" + c.key] = { range: range, number: numIn, spec: spec, row: row, coeff: true };
    } else {
      row.appendChild(el("div", { class: "readonly" }, esc(JSON.stringify(c.default))));
    }
    row.appendChild(el("div", { class: "assump-src", title: c.source }, esc(c.source.length > 220 ? c.source.slice(0, 217) + "..." : c.source)));
    return row;
  }

  function syncControls() {
    Object.keys(controls).forEach(function (k) {
      var ctl = controls[k];
      if (ctl.coeff) {
        var key = k.slice(2);
        var v = coeffValue(key);
        if (document.activeElement !== ctl.number) ctl.number.value = String(v);
        ctl.range.value = String(clampTo(ctl.spec, v));
        ctl.row.classList.toggle("edited", Object.prototype.hasOwnProperty.call(state.coeff, key));
        return;
      }
      var val = state.inputs[k];
      if (ctl.input) {
        if (ctl.spec.type === "bool") ctl.input.checked = !!val;
        else {
          if (ctl.spec.type === "select" && ctl.spec.numeric &&
              !ctl.spec.options.some(function (o) { return o[0] === String(val); })) {
            ctl.input.appendChild(el("option", { value: String(val) }, esc("Custom: " + val + " steps")));
            ctl.spec.options.push([String(val), "Custom: " + val + " steps"]);
          }
          ctl.input.value = String(val);
        }
        return;
      }
      var spec = ctl.spec;
      if (spec.optional) {
        ctl.toggle.checked = val !== null && val !== undefined;
        ctl.number.disabled = val === null || val === undefined;
      }
      if (val === null || val === undefined) ctl.number.value = "";
      else if (document.activeElement !== ctl.number) ctl.number.value = String(val);
      if (val !== null && val !== undefined) ctl.range.value = String(clampTo(spec, val));
    });
    // Round-trip time only means something with HA on.
    if (controls.rtt_ms) controls.rtt_ms.row.hidden = state.inputs.ha === "single";
    var edited = Object.keys(state.coeff).length;
    $("#assump-count").textContent = edited ? edited + " edited of " + COEF.filter(function (c) { return c.editable; }).length : "all at defaults";
  }

  // --- what the answer is for -----------------------------------------------------------------
  // Three views: "auto" (the recommended box for the workload), "size" (one of the four named sizes)
  // and "own" (the box typed under Use my own box). Each gives the box to evaluate.
  // --- workload fills: typical tiers (Production) and the Lab or demo values -----------------
  function pickWorkload(inputs) {
    var out = {};
    P.workload_keys.forEach(function (k) { out[k] = inputs[k]; });
    return out;
  }
  function mergeWorkload(inputs, fill) {
    var out = clone(inputs);
    P.workload_keys.forEach(function (k) { if (fill[k] !== undefined) out[k] = clone(fill[k]); });
    return out;
  }
  function isWorkloadKey(k) { return P.workload_keys.indexOf(k) >= 0; }
  function validTier(t) { return t === "custom" || Object.prototype.hasOwnProperty.call(P.fills.tiers, t) ? t : "custom"; }

  function fillTier(key) {
    state.inputs = mergeWorkload(state.inputs, P.fills.tiers[key].inputs);
    state.tier = key;
    notice(P.fills.tiers[key].label + " values filled in. Editing any field makes it Custom.");
    changed();
  }

  // Switching to Lab or demo fills the lab values and keeps the production workload; switching back
  // restores it.
  function setMode(use) {
    if (use === state.use) return;
    if (use === "lab") {
      state.prodSnap = pickWorkload(state.inputs);
      state.tierBeforeLab = state.tier;
      state.inputs = mergeWorkload(state.inputs, P.fills.lab.inputs);
      state.use = "lab";
      notice("Lab or demo values filled in. Editing any field makes it Custom.");
    } else {
      if (state.prodSnap) state.inputs = mergeWorkload(state.inputs, state.prodSnap);
      state.tier = state.tierBeforeLab || "custom";
      state.use = "prod";
    }
    changed();
  }

  function diskMode() { return state.use === "lab" ? "lab" : "guide"; }

  // Production: never below the guide minimum. Lab or demo: the Lab size is the floor (no guide floor).
  function floorFor(use) {
    if (use === "lab") return { vcpu: P.lab.vcpu, ram_gb: P.lab.ram_gb, disk_gb: P.lab.disk_gb, disk_model: false };
    return {
      vcpu: BY["data.GUIDE_MIN_VCPU"].default,
      ram_gb: BY["data.GUIDE_MIN_RAM_GB"].default,
      disk_gb: BY["data.GUIDE_MIN_DISK_GB"].default,
      disk_model: true
    };
  }

  // The largest size: the box shown, flagged beyond, when no box keeps every limit within target.
  function recommendation() {
    var large = PRESET["large-ha"].inputs;
    var rec = TuneCalc.chooseBox(Object.assign({}, state.inputs, { disk_mode: diskMode() }), buildC(state.coeff),
      floorFor(state.use), { vcpu: large.vcpu, ram_gb: large.ram_gb, disk_gb: large.disk_floor_gb });
    if (!rec) return { mode: "auto", none: true };
    return {
      mode: "auto",
      box: { vcpu: rec.vcpu, ram_gb: rec.ram_gb, disk_gb: rec.disk_gb },
      floored: rec.floored,
      why: rec.why || [],
      lab: state.use === "lab",
      beyond: rec.beyond
    };
  }

  function evaluation() {
    var v = state.view || { mode: "auto" };
    if (v.mode === "size" && PRESET[v.key]) {
      var pi = PRESET[v.key].inputs;
      return { mode: "size", key: v.key, name: SIZE_NAME[v.key], box: { vcpu: pi.vcpu, ram_gb: pi.ram_gb, disk_gb: pi.disk_floor_gb } };
    }
    if (v.mode === "own") {
      return { mode: "own", box: { vcpu: state.inputs.vcpu, ram_gb: state.inputs.ram_gb, disk_gb: state.inputs.disk_floor_gb } };
    }
    return recommendation();
  }

  // The named size that is the smallest one at least as big as the box (null when none is).
  // A box is a named size only when its vCPU and RAM are that size's; anything else is a custom box.
  function namedSize(box) {
    for (var i = 0; i < SIZE_ORDER.length; i++) {
      var p = PRESET[SIZE_ORDER[i]].inputs;
      if (p.vcpu === box.vcpu && p.ram_gb === box.ram_gb) return SIZE_ORDER[i];
    }
    return null;
  }

  // The figures for an evaluation: the workload from the questions, on that evaluation's box.
  function evaluate(ev) {
    if (ev.none) return null;
    var inputs = Object.assign({}, state.inputs, {
      vcpu: ev.box.vcpu, ram_gb: ev.box.ram_gb, disk_floor_gb: ev.box.disk_gb, disk_mode: diskMode()
    });
    return calcWith(inputs);
  }

  function currentInputs() {
    var out = evaluate(evaluation());
    return out && out.r ? out.inputs : state.inputs;
  }

  function verdict(r, box) {
    var over = Object.keys(r.utils).filter(function (k) { return r.utils[k] > 1; });
    if (!over.length) {
      return { ok: true, text: "Fits your SOC. The tightest limit is " + PLAIN[r.bindingKey] + " at " +
        Math.round(r.utils[r.bindingKey] * 100) + "% of its target." };
    }
    var worst = r.bindingKey;
    return { ok: false, text: "Too small for your SOC: " + PLAIN[worst] + " would run at " +
      Math.round(r.utils[worst] * 100) + "% of its target." };
  }

  function shortWarning(w) {
    if (w.indexOf("Below the FortiSOAR") === 0) return "Below the guide minimum: lab and small-profile use only.";
    return w;
  }

  // Traffic lights for the three answer metrics.
  function statusWord(st) { return st === "ok" ? "Within target" : st === "tight" ? "Close to target" : "Over target"; }

  function renderAnswer() {
    var ev = evaluation();
    var eyebrow = $("#answer-eyebrow");
    var body = $("#answer-body");
    var back = $("#btn-back");
    back.hidden = ev.mode === "auto";
    if (ev.none) {
      eyebrow.textContent = "Recommended for your SOC";
      body.innerHTML = '<p class="notice err">No box up to 64 vCPU and 128 GB keeps every limit within target for this workload. Try fewer alerts or runs.</p>';
      return;
    }
    var out = evaluate(ev);
    if (out.err) {
      body.innerHTML = '<p class="notice err">' + esc(out.err) + "</p>";
      return;
    }
    var r = out.r;
    var n = r.numbers;
    var heading, whyText, whyClass = "";
    var reasons = TuneCalc.envelopeReasons(out.inputs, P.envelope);
    if (ev.mode === "auto" && ev.beyond) {
      heading = "Large";
      eyebrow.textContent = "Beyond one appliance";
      whyText = "No size keeps every limit within target for this workload. The largest size is shown for reference.";
    } else if (ev.mode === "auto") {
      var key = namedSize(ev.box);
      heading = key ? SIZE_NAME[key] : "Custom box";
      eyebrow.textContent = ev.lab ? "Recommended for a lab or demo" : "Recommended for your SOC";
      whyText = ev.why && ev.why.length
        ? "Above " + (ev.lab ? "the Lab size" : "Standard") + " because " + ev.why.join("; ") + "."
        : ev.lab ? "The Lab size holds this workload. Labs and demos only."
          : "Standard (the guide minimum) holds this workload: no measured limit is exceeded.";
    } else {
      var vd = verdict(r, ev.box);
      heading = ev.mode === "size" ? ev.name : "Your box";
      eyebrow.textContent = ev.mode === "size"
        ? "How " + ev.name + " would cope with your SOC"
        : "How your own box would cope with your SOC";
      whyText = vd.text;
      whyClass = vd.ok ? "verdict-ok" : "verdict-over";
    }

    // Metric 1: pages. Colour follows the concurrent-user limit.
    var pageSt = statusOf(r.utils["UI users (5% error rule)"]);
    var pages = '<div class="metric st-' + pageSt + '"><span class="dot"></span><div>' +
      '<div class="m-head">Pages load in about ' + (n.p50UiMs / 1000).toFixed(1) + " s</div>" +
      '<div class="m-sub">With ' + num(state.inputs.users) + " analysts signed in. " + statusWord(pageSt) + ".</div></div></div>";

    // Metric 2: playbooks. Colour follows the run-time target; far-node figure when HA is on.
    var runSt = statusOf(r.utils["run latency (p95 vs SLA)"]);
    var far = state.inputs.ha !== "single" && state.inputs.rtt_ms > 0 && n.p95RunS > n.nearRunS + 0.05;
    var runSub = far
      ? "On the far node about " + n.p95RunS.toFixed(1) + " s, " + state.inputs.rtt_ms + " ms apart. " + statusWord(runSt) + "."
      : "On a single node. " + statusWord(runSt) + ".";
    var runs = '<div class="metric st-' + runSt + '"><span class="dot"></span><div>' +
      '<div class="m-head">Playbooks finish in about ' + n.nearRunS.toFixed(1) + " s</div>" +
      '<div class="m-sub">' + runSub + "</div></div></div>";

    // Metric 3: room to grow. Worst of the analyst room and the disk months.
    var analysts = Math.max(0, Math.floor(n.uiLimit - state.inputs.users));
    var months = n.monthsToFill;
    var roomSt = statusOf(r.utils["UI users (5% error rule)"]);
    var diskSt = !isFinite(months) ? "ok" : months < 12 ? "over" : months < 24 ? "tight" : "ok";
    var growSt = roomSt === "over" || diskSt === "over" ? "over" : roomSt === "tight" || diskSt === "tight" ? "tight" : "ok";
    var monthText = !isFinite(months) ? "no growth to fill the disk" : months >= 36 ? "over 3 years of disk" : Math.round(months) + " months of disk";
    var room = '<div class="metric st-' + growSt + '"><span class="dot"></span><div>' +
      '<div class="m-head">Room to grow: about ' + num(analysts) + " more analysts, " + monthText + "</div>" +
      '<div class="m-sub">Planning limit ' + num(n.uiLimit) + " analysts on this box. " + statusWord(growSt) + ".</div></div></div>";

    var needGb = TuneCalc.calc(Object.assign({}, out.inputs, { disk_floor_gb: 0 }), buildC(state.coeff)).numbers.diskTotal;
    var warns = [];
    if (state.use !== "lab" && needGb > out.inputs.disk_floor_gb) {
      warns.push("The sizing model asks for " + num(needGb) + " GB of disk for this workload; this box has " +
        num(out.inputs.disk_floor_gb) + " GB. The model's disk figures are for a standard install.");
    }
    warns = warns.concat(r.warnings.filter(function (w) { return w.indexOf("Below the FortiSOAR") !== 0; }).map(shortWarning));
    var belowMin = out.inputs.vcpu < BY["data.GUIDE_MIN_VCPU"].default || out.inputs.ram_gb < BY["data.GUIDE_MIN_RAM_GB"].default ||
      out.inputs.disk_floor_gb < BY["data.GUIDE_MIN_DISK_GB"].default;
    var noteHtml = belowMin ? '<p class="lab-note">Lab size: below Fortinet\'s minimum; for labs and demos, not production.</p>' : "";
    var beyondHtml = reasons.length || (ev.mode === "auto" && ev.beyond)
      ? '<div class="beyond"><p><b>Beyond one appliance:</b> consider multiple nodes, external DB and dedicated workers; talk to Fortinet sizing.</p>' +
        (reasons.length ? "<ul>" + reasons.map(function (r0) { return "<li>" + esc(r0) + "</li>"; }).join("") + "</ul>" : "") +
        "</div>"
      : "";
    var warnHtml = beyondHtml + noteHtml;
    if (warns.length) {
      warnHtml = '<ul class="warn-list">' + warns.slice(0, 2).map(function (w) { return "<li>" + esc(w) + "</li>"; }).join("") + "</ul>";
      if (warns.length > 2) warnHtml += '<p class="warn-more">+' + (warns.length - 2) + ' more in <a href="#d-full">Full breakdown</a>.</p>';
    }

    // Each resource against its own target; the fullest one decides the box.
    var RES = [
      ["CPU", "CPU (80% target)"],
      ["UI users (5% error rule)", "Analyst page throughput (" + num(n.uiLimit) + " analysts)"],
      ["RAM", "Memory (85% target)"],
      ["run latency (p95 vs SLA)", "Playbook run time (target " + num(out.inputs.sla_run_p95_s) + " s)"]
    ];
    var resHtml = '<div class="res"><p class="res-head">Resource use, each against its target. Binding: <b>' +
      esc(PLAIN[r.bindingKey]) + "</b></p>" + RES.map(function (x) {
        var u = r.utils[x[0]], st = statusOf(u), w = Math.min(100, Math.round(u * 100));
        return '<div class="res-row' + (x[0] === r.bindingKey ? " res-bind" : "") + '"><span class="res-k">' + esc(x[1]) +
          '</span><span class="bar"><span class="fill st-' + st + '" style="width:' + w + '%"></span></span>' +
          '<span class="res-v">' + Math.round(u * 100) + "%</span></div>";
      }).join("") + "</div>";

    var specLine = out.inputs.vcpu + " vCPU · " + out.inputs.ram_gb + " GB RAM · " + diskText(out.inputs.disk_floor_gb) + " disk";
    body.innerHTML =
      '<h2 class="box-name" id="answer-name">' + esc(heading) + "</h2>" +
      '<p class="box-spec">' + esc(specLine) + "</p>" +
      '<p class="box-why ' + whyClass + '">' + esc(whyText) + "</p>" +
      '<div class="metrics">' + pages + runs + room + "</div>" +
      resHtml +
      warnHtml +
      '<div class="answer-foot"><button type="button" class="small" id="btn-use-box">Use this box as my own box</button></div>';
    $("#btn-use-box").addEventListener("click", function () {
      state.inputs.vcpu = out.inputs.vcpu;
      state.inputs.ram_gb = out.inputs.ram_gb;
      state.inputs.disk_floor_gb = out.inputs.disk_floor_gb;
      state.view = { mode: "own" };
      notice("This box is now your own box.");
      changed();
    });
  }

  // Analysts the model allows at the Lab size under the 80% CPU target (CPU and RAM within target), with the
  // workload in the questions. The same CPU rule as every other size: no separate lab rule.
  function labAnalystCount() {
    var best = 0;
    for (var u = 0; u <= 100; u++) {
      var out = calcWith(Object.assign({}, state.inputs, {
        vcpu: P.lab.vcpu, ram_gb: P.lab.ram_gb, disk_floor_gb: P.lab.disk_gb, users: u
      }));
      if (out.err || out.r.utils.CPU > 1 || out.r.utils.RAM > 1) break;
      best = u;
    }
    return best;
  }

  // The selected size's detail, one panel under the cards: short groups, every figure measured or marked.
  function measuredTable(rows, withP95) {
    return '<div class="table-wrap"><table class="mini"><thead><tr><th class="num">Analysts</th><th class="num">p50</th>' +
      (withP95 ? '<th class="num">p95</th>' : "") + '<th class="num">Errors</th></tr></thead><tbody>' +
      rows.map(function (r) {
        return '<tr><td class="num">' + r.users + '</td><td class="num">' + r.p50.toFixed(1) + " s</td>" +
          (withP95 ? '<td class="num">' + r.p95.toFixed(1) + " s</td>" : "") +
          '<td class="num' + (r.err > 5 ? " txt-over" : "") + '">' + r.err.toFixed(1) + "%</td></tr>";
      }).join("") + "</tbody></table></div>";
  }
  function group(title, body) {
    return '<div class="dgroup"><h4>' + esc(title) + "</h4>" + body + "</div>";
  }
  function list(items) { return "<ul>" + items.map(function (t) { return "<li>" + esc(t) + "</li>"; }).join("") + "</ul>"; }

  function sizeDetail(key) {
    var p = PRESET[key].inputs;
    var D = buildC(state.coeff).data;
    var parts = [];
    if (key === "lab") {
      var L = P.lab;
      var lab = function (run) {
        return run.map(function (lv) { return { users: lv.users, p50: lv.p50_s, err: lv.error_pct }; });
      };
      parts.push(group("Measured at " + L.vcpu + " vCPU (small profile)", measuredTable(lab(L.run_4vcpu), false)));
      if (L.run_6vcpu.length) parts.push(group("Measured at " + L.tested_vcpu + " vCPU (small profile)", measuredTable(lab(L.run_6vcpu), false)));
      parts.push(group("Not tested", list([
        "RAM below " + L.ram_gb + " GB",
        "Playbook throughput at " + L.vcpu + " vCPU",
        "The " + L.disk_gb + " GB disk floor on a fresh build"
      ])));
      parts.push(group("Turned off at this size", list(["Elasticsearch: no global search, no FortiAI knowledge base"])));
      var tun = Object.keys(L.tunables).map(function (k) {
        return "<tr><td class=\"mono\">" + esc(k) + '</td><td class="mono">' + esc(String(L.tunables[k])) + "</td></tr>";
      }).join("");
      parts.push('<details class="dgroup"><summary>Tunables (FSR_PROFILE=small)</summary><div class="table-wrap"><table class="mini"><tbody>' +
        tun + "</tbody></table></div></details>");
    } else {
      var lv = (D.UI_STANDARD_LEVELS || {})[String(p.vcpu)] || {};
      var rows = Object.keys(lv).map(Number).sort(function (a, b) { return a - b; }).map(function (u) {
        var r = lv[String(u)];
        return { users: u, p50: r[0], p95: r[1], err: r[2] * 100 };
      });
      parts.push(group("Measured at " + p.vcpu + " vCPU (standard install)",
        rows.length ? measuredTable(rows, true) : '<p class="muted">Not measured at this size.</p>'));
      var nt = ["AI assistant load (the bench box had no AI quota)"];
      if (key === "large-ha") nt.push("A full HA pair under analyst load; the cost of distance between nodes is measured on its own");
      parts.push(group("Not tested", list(nt)));
    }
    return '<h3 class="detail-title">' + esc(SIZE_NAME[key]) + " · " + p.vcpu + " vCPU · " + p.ram_gb + " GB · " +
      diskText(p.disk_floor_gb) + '</h3><div class="dgroups">' + parts.join("") + "</div>";
  }

  // One line per size card: the measured analyst planning limit (the same figure the model uses), and for the
  // Lab size whether the questions' alert and playbook load fits at all.
  function sizeCardAnalysts(key, p) {
    var limit = TuneCalc.uiSupportedUsers(p.vcpu, buildC(state.coeff).data);
    if (key === "lab") {
      var fit = labAnalystCount();
      return fit > 0
        ? "Up to " + Math.min(fit, limit) + " analysts with your load"
        : "Too small for your alert and playbook load";
    }
    return "Up to " + limit + " analysts at once";
  }

  function renderSizeCards() {
    var host = $("#size-cards");
    var sel = evaluation();
    var recKey = null;
    var rec = recommendation();
    if (!rec.none) recKey = namedSize(rec.box);
    host.innerHTML = "";
    SIZE_ORDER.forEach(function (key) {
      var p = PRESET[key].inputs;
      var pressed = sel.mode === "size" && sel.key === key;
      var card = el("button", {
        type: "button",
        class: "size-card" + (recKey === key ? " rec" : ""),
        "aria-pressed": pressed ? "true" : "false",
        "data-size": key
      });
      var good = sizeCardAnalysts(key, p);
      card.innerHTML =
        (recKey === key ? '<span class="tag">Recommended</span>' : "") +
        '<span class="name">' + esc(SIZE_NAME[key]) + "</span>" +
        '<span class="spec">' + p.vcpu + " vCPU · " + p.ram_gb + " GB · " + diskText(p.disk_floor_gb) + "</span>" +
        '<span class="good">' + esc(good) + "</span>" +
        '<span class="note">' + esc(SIZE_NOTE[key]) + "</span>";
      card.addEventListener("click", function () {
        state.view = { mode: "size", key: key };
        changed();
      });
      host.appendChild(card);
    });
    var shown = sel.mode === "size" ? sel.key : recKey || "standard";
    $("#size-detail").innerHTML = sizeDetail(shown);
  }

  function renderTierRow() {
    var lab = state.use === "lab";
    var host = $("#tier-toggle");
    host.innerHTML = "";
    if (lab) {
      $("#tier-note").textContent = P.fills.lab.rationale + " Edit any field.";
      return;
    }
    P.fills.tier_order.forEach(function (key) {
      var b = el("button", { type: "button", class: "seg-btn", "aria-pressed": state.tier === key ? "true" : "false" }, esc(P.fills.tiers[key].label));
      b.addEventListener("click", function () { fillTier(key); });
      host.appendChild(b);
    });
    $("#tier-note").textContent = state.tier === "custom"
      ? "Custom. Pick a typical size to fill every field; editing any field makes it Custom."
      : P.fills.tiers[state.tier].rationale + " Editing any field makes it Custom.";
  }

  function renderModeToggle() {
    var host = $("#mode-toggle");
    host.innerHTML = "";
    [["prod", "Production"], ["lab", "Lab or demo"]].forEach(function (o) {
      var b = el("button", { type: "button", class: "seg-btn", "aria-pressed": state.use === o[0] ? "true" : "false" }, esc(o[1]));
      b.addEventListener("click", function () {
        setMode(o[0]);
      });
      host.appendChild(b);
    });
  }

  // --- Use my own box, More workload detail ----------------------------------------------------
  function buildSections() {
    // The guide text says 500 GB minimum / 1 TB recommended; the partition table is the sizing basis.
    BOX_SPECS[2].help = "Disk of the box. The database takes the rest; the guide partition table total is " +
      BY["data.GUIDE_TABLE_TOTAL_GB"].default + " GB (its text says 500 GB minimum / 1 TB recommended).";
    fillFields($("#soc-fields"), SOC_SPECS);
    fillFields($("#own-fields"), BOX_SPECS);
    fillFields($("#detail-fields"), MORE_SOC_SPECS.concat(DETAIL_SPECS));
    $("#btn-evaluate-own").addEventListener("click", function () {
      state.view = { mode: "own" };
      changed();
    });
  }

  // --- Full breakdown (the old results, with badges and reasons) -------------------------------
  function barRow(label, util, target, ratio, item) {
    var scale = 1.25;
    var st = statusOf(ratio);
    var w = Math.min(util / scale, 1) * 100;
    var m = Math.min(target / scale, 1) * 100;
    return '<div class="bar" role="img" aria-label="' + esc(label) + " " + Math.round(util * 100) + '% of box"><div class="fill st-' + st +
      '" style="width:' + w.toFixed(1) + '%"></div><div class="mark" style="left:' + m.toFixed(1) + '%"></div></div>' +
      '<div class="muted">' + esc(item.value) + " " + badge(item.basis) + why(item.reason) + "</div>";
  }

  function figRow(label, item) {
    return "<tr><td>" + esc(label) + "</td><td>" + esc(item.value) + "</td><td>" + badge(item.basis) + "</td><td>" +
      why(item.reason) + "</td></tr>";
  }

  // The CLI line that reproduces these inputs: `tune size` prints the same settings table, plans it against
  // a named box (dry run), and sets it with --apply.
  // The box this page shows and its settings, carried in the link and the export so pyfsr can compare.
  function pageRec() {
    var ev = evaluation();
    var out = ev.none ? null : evaluate(ev);
    if (!out || !out.r) return null;
    var st = {};
    Object.keys(out.r.settings).forEach(function (k) { st[k] = out.r.settings[k].value; });
    return { box: ev.box, settings: st };
  }
  function applyBlock() {
    return '<div class="rcard"><h3>Apply to a box</h3>' +
      '<p class="note">Copies this sizing, with any assumptions you edited, for pyfsr. Paste it into:</p>' +
      '<div class="cli-line"><code>pyfsr appliance tune apply --from \'&lt;paste&gt;\' --host &lt;your-box&gt;</code>' +
      '<button type="button" class="small primary" id="btn-copy-pyfsr">Copy for pyfsr</button></div>' +
      '<ul class="note"><li>Without <code>--apply</code> it is a dry run: it shows what would change and checks the box ' +
      "(vCPU, RAM, disk, Elasticsearch, version, licence) against this recommendation.</li>" +
      "<li>Add <code>--apply</code> to set the values (backs up, edits, restarts, verifies; undo with <code>tune rollback</code>).</li>" +
      "<li>An exported scenario file works too: <code>--from fortisoar-sizing-scenario.json</code>, or <code>--from -</code> to read stdin.</li></ul></div>";
  }

  function renderFull() {
    var host = $("#full");
    var ev = evaluation();
    var out = ev.none ? null : evaluate(ev);
    if (!out) {
      host.innerHTML = '<p class="notice err">No box to break down for this workload.</p>';
      return;
    }
    if (out.err) {
      host.innerHTML = '<p class="notice err">' + esc(out.err) + "</p>";
      return;
    }
    var r = out.r;
    var i = out.inputs;
    var cpuT = BY["data.CPU_TARGET_UTILISATION"].default;
    var ramT = BY["data.RAM_TARGET_UTILISATION"].default;
    var s = '<div class="summary">' +
      '<div class="stat"><div class="k">Binding constraint</div><div class="v">' + esc(r.binding) + "</div></div>" +
      '<div class="stat"><div class="k">Box</div><div class="v">' + i.vcpu + " vCPU, " + i.ram_gb + " GB, " + i.disk_floor_gb + " GB disk</div></div>" +
      '<div class="stat"><div class="k">Disk needed</div><div class="v">' + r.numbers.diskTotal + " GB</div></div>" +
      '<div class="stat"><div class="k">Warnings</div><div class="v">' + r.warnings.length + "</div></div></div>";

    s += '<div class="grid2">';
    s += '<div class="rcard"><h3>CPU</h3>' +
      barRow("CPU", r.numbers.cpuUtil, cpuT, r.utils.CPU, r.cpu) +
      '<p class="muted">Target ' + Math.round(cpuT * 100) + "% of the box.</p></div>";
    s += '<div class="rcard"><h3>RAM</h3>' +
      barRow("RAM", r.numbers.ramUtil, ramT, r.utils.RAM, r.ram) +
      '<p class="muted">Target ' + Math.round(ramT * 100) + "% of the box.</p></div>";
    s += '<div class="rcard"><h3>Disk</h3><table><tbody>' + figRow("Total needed", r.disk) +
      Object.keys(r.partitions).map(function (k) { return figRow(k, r.partitions[k]); }).join("") +
      "</tbody></table></div>";
    s += '<div class="rcard"><h3>Growth and retention</h3><table><tbody>' + figRow("Growth", r.growth) +
      figRow("DB partition fill", r.headroom["DB partition fill"]) + "</tbody></table></div>";
    s += '<div class="rcard"><h3>Latency</h3><table><tbody>' + figRow("p50 UI page", r.p50Ui) +
      figRow("p95 UI page", r.p95Ui) + figRow("p50 playbook run", r.p50Run) + figRow("p95 playbook run", r.p95Run) +
      "</tbody></table></div>";
    s += '<div class="rcard"><h3>Headroom</h3><table><tbody>' + ["CPU", "RAM", "UI users", "DB partition fill"].map(function (k) {
      return figRow(k, r.headroom[k]);
    }).join("") + "</tbody></table></div>";
    s += "</div>";
    s += '<div class="rcard"><h3>Settings to apply (tune size --apply)</h3><table><thead><tr><th>Setting</th><th>Value</th><th>Basis</th><th>Why</th></tr></thead><tbody>' +
      Object.keys(r.settings).map(function (k) {
        var it = r.settings[k];
        return "<tr><td class=\"mono\">" + esc(k) + "</td><td class=\"mono\">" + esc(it.value) + "</td><td>" + badge(it.basis) +
          "</td><td>" + esc(it.reason) + "</td></tr>";
      }).join("") + "</tbody></table></div>";
    s += applyBlock();
    s += '<div class="rcard"><h3>Warnings</h3>' + (r.warnings.length
      ? '<ul class="warn">' + r.warnings.map(function (w) { return "<li>" + esc(w) + "</li>"; }).join("") + "</ul>"
      : '<p class="muted">None for this workload.</p>') + "</div>";
    host.innerHTML = s;
    $("#btn-copy-pyfsr").addEventListener("click", function () {
      saveHash();
      var link = location.href.split("#")[0] + "#s=" + encodeState();
      var done = function () { notice("Copied for pyfsr: paste it after tune apply --from."); };
      if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(link).then(done, function () { fallbackCopy(link, done); });
      else fallbackCopy(link, done);
    });
  }

  // --- presets (workload buttons) and compare -------------------------------------------------
  function presetTitle(key) { return SIZE_NAME[key] || key; }

  function renderPresetButtons() {
    var host = $("#preset-buttons");
    host.innerHTML = "";
    SIZE_ORDER.forEach(function (key) {
      var b = el("button", { type: "button", class: "small" }, "Load the " + presetTitle(key) + " workload");
      b.addEventListener("click", function () { loadPreset(PRESET[key]); });
      host.appendChild(b);
    });
  }

  function loadPreset(p) {
    state.inputs = mergeInputs(p.inputs);
    state.view = { mode: "auto" };
    notice("Loaded the " + presetTitle(p.key) + " workload.");
    changed();
  }

  function renderCompare() {
    var cur = currentInputs();
    var cols = [{ name: "Current", inputs: cur, coeff: state.coeff, current: true }].concat(
      state.pins.map(function (p, idx) { return { name: p.name, inputs: p.inputs, coeff: p.coeff, idx: idx }; })
    );
    $("#pin-count").textContent = state.pins.length + " of " + MAX_PINS + " pinned";
    $("#btn-pin").disabled = state.pins.length >= MAX_PINS;
    var runs = cols.map(function (c) { return runFor(c.inputs, c.coeff); });
    var head = "<tr><th>Scenario</th>" + cols.map(function (c) {
      if (c.current) return '<th class="num">Current (editing)</th>';
      return '<th><input type="text" value="' + esc(c.name) + '" data-pin="' + c.idx + '" aria-label="Scenario name"><div class="actions-row" style="margin-top:4px"><button type="button" class="small" data-load="' + c.idx + '">Load</button><button type="button" class="small" data-remove="' + c.idx + '">Remove</button></div></th>';
    }).join("") + "</tr>";
    var rows = [
      ["Box (vCPU / RAM / disk)", function (c) { return c.inputs.vcpu + " / " + c.inputs.ram_gb + " GB / " + c.inputs.disk_floor_gb + " GB"; }],
      ["Users, alerts per day", function (c) { return c.inputs.users + ", " + c.inputs.alerts_per_day; }],
      ["CPU utilisation", function (cl, rs) { return statusCell(pct(rs.numbers.cpuUtil), rs.utils.CPU); }],
      ["RAM utilisation", function (cl, rs) { return statusCell(pct(rs.numbers.ramUtil), rs.utils.RAM); }],
      ["Disk needed (GB)", function (cl, rs) { return String(rs.numbers.diskTotal); }],
      ["Growth", function (cl, rs) { return rs.growth.value; }],
      ["p50 / p95 UI page", function (cl, rs) { return rs.p50Ui.value + " / " + rs.p95Ui.value; }],
      ["p50 / p95 playbook run", function (cl, rs) { return rs.p50Run.value + " / " + rs.p95Run.value; }],
      ["UI users headroom", function (cl, rs) { return rs.headroom["UI users"].value; }],
      ["Binding constraint", function (cl, rs) { return rs.binding; }],
      ["Warnings", function (cl, rs) { return String(rs.warnings.length); }]
    ];
    var body = rows.map(function (row) {
      return "<tr><td>" + esc(row[0]) + "</td>" + cols.map(function (c, n) {
        var o = runs[n];
        if (o.err) return '<td class="num txt-over">' + esc(o.err) + "</td>";
        return '<td class="num">' + row[1].call(null, c, o.r) + "</td>";
      }).join("") + "</tr>";
    }).join("");
    $("#compare").innerHTML = '<table class="cmp"><thead>' + head + "</thead><tbody>" + body + "</tbody></table>";
    Array.prototype.forEach.call(document.querySelectorAll("[data-pin]"), function (inp) {
      inp.addEventListener("change", function () {
        state.pins[Number(inp.getAttribute("data-pin"))].name = inp.value || "Scenario";
        saveHash();
      });
    });
    Array.prototype.forEach.call(document.querySelectorAll("[data-load]"), function (b) {
      b.addEventListener("click", function () {
        var p = state.pins[Number(b.getAttribute("data-load"))];
        state.inputs = mergeInputs(p.inputs);
        state.coeff = filterCoeff(p.coeff);
        state.view = { mode: "own" };
        changed();
      });
    });
    Array.prototype.forEach.call(document.querySelectorAll("[data-remove]"), function (b) {
      b.addEventListener("click", function () {
        state.pins.splice(Number(b.getAttribute("data-remove")), 1);
        changed();
      });
    });
  }

  function runFor(inputs, coeff) {
    try {
      return { r: TuneCalc.calc(inputs, buildC(coeff)) };
    } catch (e) {
      return { err: e.message };
    }
  }

  function pct(x) { return (x * 100).toFixed(0) + "%"; }
  function statusCell(text, ratio) { return '<span class="txt-' + statusOf(ratio) + '">' + esc(text) + "</span>"; }

  function pinCurrent() {
    if (state.pins.length >= MAX_PINS) {
      notice("Three scenarios are pinned; remove one first.", true);
      return;
    }
    state.pins.push({ name: "Scenario " + (state.pins.length + 2), inputs: clone(currentInputs()), coeff: clone(state.coeff) });
    changed();
  }

  function mergeInputs(src) {
    var out = clone(DEFAULTS);
    if (!src || typeof src !== "object") return out;
    Object.keys(DEFAULTS).forEach(function (k) {
      if (!Object.prototype.hasOwnProperty.call(src, k)) return;
      var v = src[k];
      var d = DEFAULTS[k];
      if (k === "playbooks_per_day") { if (v === null || typeof v === "number") out[k] = v; return; }
      if (typeof d === "number" && typeof v === "number" && isFinite(v)) out[k] = v;
      else if (typeof d === "boolean" && typeof v === "boolean") out[k] = v;
      else if (typeof d === "string" && typeof v === "string") out[k] = v;
    });
    return out;
  }

  function filterCoeff(src) {
    var out = {};
    if (!src || typeof src !== "object") return out;
    Object.keys(src).forEach(function (k) {
      if (BY[k] && BY[k].editable && typeof src[k] === "number" && isFinite(src[k]) && src[k] !== BY[k].default) {
        out[k] = src[k];
      }
    });
    return out;
  }

  function validView(v) {
    if (!v || typeof v !== "object") return { mode: "auto" };
    if (v.mode === "own") return { mode: "own" };
    if (v.mode === "size" && PRESET[v.key]) return { mode: "size", key: v.key };
    return { mode: "auto" };
  }

  function scenarioNow() {
    return { inputs: clone(state.inputs), coeff: clone(state.coeff) };
  }

  // --- URL state (the same #s= format, plus the view) ------------------------------------------
  var lastHash = "";
  function encodeState() {
    var payload = {
      v: 1,
      s: scenarioNow(),
      p: state.pins.map(function (p) { return { name: p.name, inputs: p.inputs, coeff: p.coeff }; }),
      view: state.view,
      use: state.use,
      tier: state.tier,
      snap: state.prodSnap,
      tbl: state.tierBeforeLab,
      rec: pageRec()
    };
    var bytes = new TextEncoder().encode(JSON.stringify(payload));
    var bin = "";
    bytes.forEach(function (b) { bin += String.fromCharCode(b); });
    return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }
  function decodeState(s) {
    s = s.replace(/-/g, "+").replace(/_/g, "/");
    while (s.length % 4) s += "=";
    var bin = atob(s);
    var bytes = new Uint8Array(bin.length);
    for (var i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    return JSON.parse(new TextDecoder().decode(bytes));
  }
  function saveHash() {
    var h = "#s=" + encodeState();
    if (h === lastHash) return;
    lastHash = h;
    try { history.replaceState(null, "", h); } catch (e) { /* file or sandboxed: keep the hash off */ }
  }
  function loadHash() {
    if (location.hash.indexOf("#s=") !== 0) return;
    try {
      var obj = decodeState(location.hash.slice(3));
      if (!obj || obj.v !== 1 || !obj.s) throw new Error("unknown format");
      state.inputs = mergeInputs(obj.s.inputs);
      state.coeff = filterCoeff(obj.s.coeff);
      state.view = validView(obj.view);
      state.use = obj.use === "lab" ? "lab" : "prod";
      state.tier = validTier(obj.tier);
      state.prodSnap = obj.snap ? pickWorkload(mergeInputs(obj.snap)) : null;
      state.tierBeforeLab = validTier(obj.tbl);
      state.pins = (Array.isArray(obj.p) ? obj.p : []).slice(0, MAX_PINS).map(function (p, n) {
        return { name: typeof p.name === "string" ? p.name : "Scenario " + (n + 2), inputs: mergeInputs(p.inputs), coeff: filterCoeff(p.coeff) };
      });
    } catch (e) {
      notice("The link in the address bar could not be read; the defaults are loaded.", true);
    }
  }

  function changed() {
    renderModeToggle();
    renderTierRow();
    syncControls();
    renderAnswer();
    renderSizeCards();
    renderFull();
    renderCompare();
    saveHash();
  }

  // --- benchmarks ------------------------------------------------------------------------------
  var SERIES = ["var(--accent)", "var(--muted)", "var(--tight)", "var(--ok)"];
  // One colour per standard box size, the same in every chart.
  var SIZE_COLOR = { "4": "var(--c6)", "6": "var(--c7)", "8": "var(--c1)", "12": "var(--c2)", "16": "var(--c3)", "24": "var(--c4)", "32": "var(--c5)" };

  function lineChart(cfg) {
    var W = 520, H = 260, L = 50, R = 14, T = 12, B = 36;
    var xmax = cfg.xmax, ymax = cfg.ymax;
    function sx(x) { return L + (x / xmax) * (W - L - R); }
    function sy(y) { return H - B - (y / ymax) * (H - T - B); }
    var o = ['<svg viewBox="0 0 ' + W + " " + H + '" role="img" aria-label="' + esc(cfg.title) + '">'];
    for (var i = 0; i <= 4; i++) {
      var v = (ymax * i) / 4;
      o.push('<line class="svggrid" x1="' + L + '" x2="' + (W - R) + '" y1="' + sy(v).toFixed(1) + '" y2="' + sy(v).toFixed(1) + '"/>');
      o.push('<text class="svgtxt" x="' + (L - 6) + '" y="' + (sy(v) + 4).toFixed(1) + '" text-anchor="end">' + tick(v) + "</text>");
    }
    for (var x = 0; x <= xmax; x += cfg.xstep) {
      o.push('<text class="svgtxt" x="' + sx(x).toFixed(1) + '" y="' + (H - B + 14) + '" text-anchor="middle">' + x + "</text>");
    }
    o.push('<text class="svgtxt" x="' + (W - R) + '" y="' + (H - 4) + '" text-anchor="end">' + esc(cfg.xLabel) + "</text>");
    o.push('<text class="svgtxt" x="' + L + '" y="' + (T - 2) + '">' + esc(cfg.yLabel) + "</text>");
    (cfg.refs || []).forEach(function (ref) {
      o.push('<line class="svgref" x1="' + L + '" x2="' + (W - R) + '" y1="' + sy(ref.y).toFixed(1) + '" y2="' + sy(ref.y).toFixed(1) + '"/>');
      o.push('<text class="svgtxt" x="' + (W - R) + '" y="' + (sy(ref.y) - 4).toFixed(1) + '" text-anchor="end" style="fill:var(--over)">' + esc(ref.label) + "</text>");
    });
    cfg.series.forEach(function (s) {
      if (!s.pts.length) return;
      var pts = s.pts.map(function (p) { return sx(p[0]).toFixed(1) + "," + sy(p[1]).toFixed(1); }).join(" ");
      o.push('<polyline class="svgline" points="' + pts + '" style="stroke:' + s.color + '"' + (s.dash ? ' stroke-dasharray="5 4"' : "") + "/>");
      s.pts.forEach(function (p) {
        o.push('<circle class="svgpt" cx="' + sx(p[0]).toFixed(1) + '" cy="' + sy(p[1]).toFixed(1) + '" r="3" style="fill:' + s.color + '"/>');
      });
    });
    o.push("</svg>");
    return o.join("");
  }
  function tick(v) { return v >= 100 ? v.toFixed(0) : v >= 10 ? v.toFixed(0) : v.toFixed(1); }
  function niceMax(v) {
    if (v <= 0) return 1;
    var p = Math.pow(10, Math.floor(Math.log10(v)));
    return Math.ceil(v / p) * p;
  }
  function legend(items) {
    return '<div class="legend">' + items.map(function (it) {
      return '<span><i style="border-color:' + it.color + (it.dash ? ";border-top-style:dashed" : "") + '"></i>' + esc(it.name) + "</span>";
    }).join("") + "</div>";
  }
  function figure(title, svg, items, note) {
    return "<figure><figcaption>" + esc(title) + "</figcaption>" + svg + legend(items || []) +
      (note ? '<p class="note">' + esc(note) + "</p>" : "") + "</figure>";
  }

  function barChart(rows, unit) {
    var W = 420, rowH = 20, L = 150, R = 44, H = rows.length * rowH + 8;
    var max = niceMax(Math.max.apply(null, rows.map(function (r) { return r[1]; })));
    var o = ['<svg viewBox="0 0 ' + W + " " + H + '" role="img" aria-label="vCPU-seconds per step type">'];
    rows.forEach(function (r, i) {
      var y = 4 + i * rowH, w = (r[1] / max) * (W - L - R);
      o.push('<text class="svgtxt" x="' + (L - 8) + '" y="' + (y + 14) + '" text-anchor="end">' + esc(r[0]) + "</text>");
      o.push('<rect x="' + L + '" y="' + (y + 3) + '" width="' + w.toFixed(1) + '" height="' + (rowH - 8) + '" rx="3" style="fill:var(--c1)"/>');
      o.push('<text class="svgtxt" x="' + (L + w + 6).toFixed(1) + '" y="' + (y + 14) + '">' + r[1].toFixed(2) + "</text>");
    });
    o.push("</svg>");
    return o.join("");
  }

  // Standard install (8 to 32 vCPU): page time and errors per analyst level, one line per box size.
  function standardSection() {
    var D = buildC(state.coeff).data;
    var lv = D.UI_STANDARD_LEVELS || {};
    var sizes = Object.keys(lv).map(Number).sort(function (a, b) { return a - b; }).map(String);
    if (!sizes.length) return "";
    function series(idx, scale) {
      return sizes.map(function (v) {
        var users = Object.keys(lv[v]).map(Number).sort(function (a, b) { return a - b; });
        return { color: SIZE_COLOR[v] || "var(--muted)", pts: users.map(function (u) { return [u, lv[v][String(u)][idx] * scale]; }) };
      });
    }
    var items = sizes.map(function (v) { return { name: v + " vCPU", color: SIZE_COLOR[v] || "var(--muted)" }; });
    function maxOf(ser) {
      return niceMax(Math.max.apply(null, [1].concat(ser.reduce(function (a, x) { return a.concat(x.pts.map(function (q) { return q[1]; })); }, []))));
    }
    var p50 = series(0, 1), p95 = series(1, 1), err = series(2, 100);
    var chart = function (ser, label) {
      return lineChart({ title: label, xmax: 80, xstep: 20, xLabel: "analysts signed in", yLabel: "seconds", ymax: maxOf(ser), series: ser });
    };
    var steps = D.VCPU_SECONDS_PER_STEP_TYPE || {};
    var bars = [["Each run (trigger, end)", D.VCPU_SECONDS_PER_RUN_STANDARD]].concat(
      Object.keys(steps).map(function (k) { return [k.replace(/_/g, " "), steps[k]]; })
    ).sort(function (a, b) { return a[1] - b[1]; });
    var h = '<h3>Standard install, 8 to 32 vCPU</h3><div class="charts charts2">';
    h += '<figure><figcaption>Page time vs analysts <label class="toggle"><input type="checkbox" id="p95-toggle"> show p95</label></figcaption>' +
      '<div id="pt-p50">' + chart(p50, "Page time p50") + '</div><div id="pt-p95" hidden>' + chart(p95, "Page time p95") + "</div>" +
      legend(items) + '<p class="note">Median page time (p50); tick the box for the slowest 5% (p95).</p></figure>';
    h += figure("Errors vs analysts",
      lineChart({ title: "Errors", xmax: 80, xstep: 20, xLabel: "analysts signed in", yLabel: "error %", ymax: maxOf(err),
        refs: [{ y: 5, label: "5% limit" }], series: err }),
      items, "More vCPU does not move the limit: about 40 analysts at every size.");
    h += '<figure><figcaption>Playbook CPU per step type</figcaption>' + barChart(bars) +
      '<p class="note">vCPU-seconds per step, mean over 12, 16, 24 and 32 vCPU. A realistic 12-step triage playbook measured 23 to 24 per run.</p></figure>';
    return h;
  }

  function wireP95Toggle() {
    var t = $("#p95-toggle");
    if (!t) return;
    t.addEventListener("change", function () {
      $("#pt-p50").hidden = t.checked;
      $("#pt-p95").hidden = !t.checked;
    });
  }

  function renderBench() {
    var bench = P.bench || { ramp: [], netem: [] };
    var sweeps = bench.ramp.filter(function (r) { return r.levels.length >= 3; });
    var host = $("#bench");
    if (!bench.ramp.length) {
      host.innerHTML = '<p class="muted">No benchmark runs were found when this page was generated.</p>';
      return;
    }
    var maxUsers = 0;
    bench.ramp.forEach(function (r) { r.levels.forEach(function (l) { maxUsers = Math.max(maxUsers, l.users); }); });
    var xmax = Math.ceil(maxUsers / 10) * 10 || 10;

    // 1. Latency vs users (sweeps only).
    var lat = [], latItems = [];
    // The vCPU sweeps of the small profile (4, 6, 8, 12 vCPU), p50 only: one line per box size.
    sweeps = bench.ramp.filter(function (r) { return /^vcpu\d+/.test(r.label); })
      .sort(function (a, b) { return parseInt(a.label.slice(4), 10) - parseInt(b.label.slice(4), 10); });
    sweeps.forEach(function (r) {
      var v = String(parseInt(r.label.slice(4), 10));
      lat.push({ color: SIZE_COLOR[v] || "var(--muted)", pts: r.levels.map(function (l) { return [l.users, l.p50_ms / 1000]; }) });
      latItems.push({ name: v + " vCPU", color: SIZE_COLOR[v] || "var(--muted)" });
    });
    var latYmax = niceMax(Math.max.apply(null, [1].concat(sweeps.reduce(function (a, r) {
      return a.concat(r.levels.map(function (l) { return l.p50_ms / 1000; }));
    }, []))));

    // 2. Error rate vs users, with the 5% rule.
    var err = sweeps.map(function (r) {
      return { color: SIZE_COLOR[String(parseInt(r.label.slice(4), 10))] || "var(--muted)", pts: r.levels.map(function (l) { return [l.users, l.error_rate * 100]; }) };
    });
    var errItems = latItems;

    // 4. HA: RTT vs run time, with the linear fit.
    var pts = [];
    var steps = 0;
    bench.netem.forEach(function (n) { steps = n.steps || steps; n.seconds.forEach(function (s) { pts.push([n.rtt_ms, s]); }); });
    var fit = linFit(pts);
    var haMax = Math.max.apply(null, [1].concat(pts.map(function (p) { return p[1]; })));
    var rtMax = Math.max.apply(null, [10].concat(pts.map(function (p) { return p[0]; })));
    var haXmax = Math.ceil((rtMax + 10) / 10) * 10;
    var haSvg = lineChart({
      title: "RTT vs run time",
      xmax: haXmax, xstep: 10, xLabel: "RTT (ms)", yLabel: "run time (s)", ymax: niceMax(haMax * 1.1),
      series: [
        { color: "var(--muted)", dash: true, pts: [[0, fit.a], [haXmax, fit.a + fit.b * haXmax]] },
        { color: "var(--c1)", pts: pts }
      ]
    });
    var perRun = fit.b * 1000;
    var haNote = "Fit: run time = " + fit.a.toFixed(2) + " s + " + fit.b.toFixed(3) + " s per RTT-ms, about " +
      Math.round(perRun) + " sequential round trips per run, " + (steps ? Math.round(perRun / steps) : "?") +
      " per find_record step (" + steps + " steps).";

    var html = "<h3>Method</h3><ul class=\"method-list\">" +
      "<li>Analysts pause 15 to 45 s between pages, like people reading.</li>" +
      "<li>Sign-ins are spread over 90 s, not all at once.</li>" +
      "<li>Each analyst level is held for 5 minutes.</li>" +
      "<li>Load comes from Linux load generators in the lab, never from the box itself.</li>" +
      "<li>A level passes when fewer than 5% of requests fail.</li></ul>";
    html += standardSection();
    html += figure("HA: round-trip time between nodes vs playbook run time", haSvg,
      [{ name: "measured", color: "var(--c1)" }, { name: "linear fit", color: "var(--muted)", dash: true }], haNote);
    html += "</div>";
    html += '<details class="section sub"><summary>Small lab profile (6 vCPU) experiments<small>Earlier sweeps and tunable tests on the small profile</small></summary><div class="section-body">';
    html += '<p class="note">' + bench.ramp.length + " runs, " + dateRange(bench.ramp) + ". Shorter 3-minute holds; the analyst limit for small boxes (15) comes from these.</p>";
    html += '<div class="charts charts2">';
    html += figure("Page time vs users",
      lineChart({ title: "Page latency", xmax: 20, xstep: 5, xLabel: "signed-in users", yLabel: "seconds", ymax: latYmax, series: lat }),
      latItems, "Median page time (p50), small profile.");
    html += figure("Errors vs users",
      lineChart({ title: "Error rate", xmax: 20, xstep: 5, xLabel: "signed-in users", yLabel: "error %", ymax: niceMax(Math.max.apply(null, [6].concat(err.reduce(function (a, s) { return a.concat(s.pts.map(function (p) { return p[1]; })); }, [])))),
        refs: [{ y: 5, label: "5% limit" }], series: err }),
      errItems);
    html += "</div>";
    html += "<h3>Tunables at 15 users</h3>" + tunableTable(bench.ramp);
    html += '<div class="docs-cite">Docs, not plotted: at about 300 ms RTT the connectors list took about 35 s against about 3 s near the primary; a 103 ms RTT made one <code>select 1</code> take 103 ms against 0.76 ms near.</div>';
    html += "<h3>All sweep levels</h3>" + sweepTable(bench.ramp.filter(function (r) { return r.levels.length >= 3; }));
    html += "</div></details>";
    host.innerHTML = html;
    wireP95Toggle();
  }

  function linFit(pts) {
    var n = pts.length;
    if (n < 2) return { a: 0, b: 0 };
    var sx = 0, sy = 0, sxx = 0, sxy = 0;
    pts.forEach(function (p) { sx += p[0]; sy += p[1]; sxx += p[0] * p[0]; sxy += p[0] * p[1]; });
    var b = (n * sxy - sx * sy) / (n * sxx - sx * sx);
    return { a: (sy - b * sx) / n, b: b };
  }

  function dateRange(ramp) {
    var ds = ramp.map(function (r) { return r.date; }).filter(Boolean).sort();
    if (!ds.length) return "not recorded";
    return ds[0] === ds[ds.length - 1] ? ds[0] : ds[0] + " to " + ds[ds.length - 1];
  }

  function tunableTable(ramp) {
    var runs = ramp.filter(function (r) { return r.levels.some(function (l) { return l.users === 15; }); });
    if (!runs.length) return '<p class="muted">No 15-user level was recorded.</p>';
    var control = runs.filter(function (r) { return r.label === "b15-rep"; })[0] || runs[0];
    var cl = control.levels.filter(function (l) { return l.users === 15; })[0];
    function verdict(lv) {
      // Baseline p50 ranged 3.3 to 4.0 s run to run, so only a 20% move counts.
      if (lv.error_rate > 0.05 || lv.p50_ms > cl.p50_ms * 1.2) return '<span class="txt-over">worse</span>';
      if (lv.p50_ms < cl.p50_ms * 0.8 && lv.error_rate <= cl.error_rate + 0.01) return '<span class="txt-ok">better</span>';
      return '<span class="muted">no effect</span>';
    }
    var rows = runs.map(function (r) {
      var lv = r.levels.filter(function (l) { return l.users === 15; })[0];
      var keys = Object.keys(Object.assign({}, control.settings, r.settings));
      var diffs = keys.filter(function (k) { return String(control.settings[k]) !== String(r.settings[k]); })
        .map(function (k) { return esc(k) + " " + esc(String(control.settings[k])) + ' → <mark>' + esc(String(r.settings[k])) + "</mark>"; });
      var what = r === control ? "control" : diffs.length ? diffs.join("; ") : "no change";
      return "<tr><td>" + what + '</td><td class="num">' + (lv.p50_ms / 1000).toFixed(1) +
        '</td><td class="num">' + (lv.error_rate * 100).toFixed(1) + "%</td><td>" + (r === control ? "" : verdict(lv)) + "</td></tr>";
    }).join("");
    return '<div class="table-wrap"><table><thead><tr><th>Change from the control</th><th class="num">p50</th><th class="num">Errors</th><th>Verdict</th></tr></thead><tbody>' +
      rows + "</tbody></table></div>";
  }

  function sweepTable(sweeps) {
    if (!sweeps.length) return '<p class="muted">No sweep with three or more levels.</p>';
    var rows = [];
    sweeps.forEach(function (r) {
      r.levels.forEach(function (l) {
        rows.push("<tr><td class=\"mono\">" + esc(r.label) + '</td><td class="num">' + l.users + '</td><td class="num">' + l.requests +
          '</td><td class="num">' + (l.error_rate * 100).toFixed(1) + '%</td><td class="num">' + l.failed_sign_ins +
          '</td><td class="num">' + (l.p50_ms / 1000).toFixed(1) + '</td><td class="num">' + (l.p95_ms / 1000).toFixed(1) +
          '</td><td class="num">' + (l.cpu_peak != null ? l.cpu_peak.toFixed(0) + "%" : "n/a") + "</td></tr>");
      });
    });
    return '<div class="table-wrap"><table><thead><tr><th>Run</th><th class="num">Users</th><th class="num">Requests</th><th class="num">Errors</th><th class="num">Failed sign-ins</th><th class="num">p50 s</th><th class="num">p95 s</th><th class="num">CPU peak</th></tr></thead><tbody>' +
      rows.join("") + "</tbody></table></div>";
  }

  function renderSources() {
    var g = function (k) { return BY[k].default; };
    var fixedTotal = 0;
    Object.keys(g("data.GUIDE_FIXED_PARTITIONS_GB")).forEach(function (k) {
      fixedTotal += g("data.GUIDE_FIXED_PARTITIONS_GB")[k];
    });
    var host = $("#sources");
    host.innerHTML =
      '<ul class="note" style="padding-left:18px">' +
      '<li><strong>FortiSOAR 8.0.1 deployment guide</strong>, "Recommended Resource Requirements" and the disk table: <span id="guide-link"></span>. ' +
      "Guide minimum " + g("data.GUIDE_MIN_VCPU") + " vCPU, " + g("data.GUIDE_MIN_RAM_GB") + " GB RAM; recommended " +
      g("data.GUIDE_REC_VCPU") + " vCPU, " + g("data.GUIDE_REC_RAM_GB") + " GB RAM (SSD preferred). Disk is the table's total, " +
      g("data.GUIDE_TABLE_TOTAL_GB") + " GB: the fixed partitions " + fixedTotal + " GB, Elasticsearch " +
      g("data.GUIDE_ES_PARTITION_GB") + " GB, pgsql " + g("data.GUIDE_PGSQL_PARTITION_GB") + " GB. The guide text says " +
      "500 GB minimum / 1 TB recommended; the text and the table disagree, and the table is the sizing basis. " +
      "Only the pgsql and Elasticsearch rows shrink on a lab or small install.</li>" +
      "<li><strong>HA findings</strong>: the setup reference's latency figures, cited in the Benchmarks section. The measured RTT sweep on the bench is the basis of the HA model.</li>" +
      "<li><strong>FortiSOAR alert size</strong>: a sample of 23,000 FortiSIEM alerts from a production SOC tenant averaged about 25 KB each as API records; the model stores 0.1 MB per alert (times 4 for indexes, history and search copies).</li>" +
      "<li><strong>Bench data</strong>: the run labels, dates and numbers in the Benchmarks section (sanitised; no addresses or accounts).</li>" +
      "</ul>";
    var link = el("a", {}, "");
    link.setAttribute("href", P.guide_url);
    link.textContent = P.guide_url;
    var slot = $("#guide-link");
    if (slot) slot.parentNode.replaceChild(link, slot);
  }

  // --- export, import, copy -------------------------------------------------------------------
  function exportJson() {
    var doc = {
      format: "pyfsr-tune-scenario",
      version: 1,
      inputs: state.inputs,
      coefficients: state.coeff,
      view: state.view,
      use: state.use,
      tier: state.tier,
      snap: state.prodSnap,
      tbl: state.tierBeforeLab,
      rec: pageRec()
    };
    var blob = new Blob([JSON.stringify(doc, null, 2) + "\n"], { type: "application/json" });
    var a = el("a", { href: URL.createObjectURL(blob), download: "fortisoar-sizing-scenario.json" });
    document.body.appendChild(a);
    a.click();
    setTimeout(function () { URL.revokeObjectURL(a.href); a.remove(); }, 1000);
    notice("Scenario exported.");
  }

  function importJson(file) {
    var reader = new FileReader();
    reader.onload = function () {
      try {
        var doc = JSON.parse(String(reader.result));
        if (doc.format !== "pyfsr-tune-scenario" || doc.version !== 1) throw new Error("not a sizing scenario (version 1)");
        state.inputs = mergeInputs(doc.inputs);
        state.coeff = filterCoeff(doc.coefficients);
        state.view = validView(doc.view);
        state.use = doc.use === "lab" ? "lab" : "prod";
        state.tier = validTier(doc.tier);
        state.prodSnap = doc.snap ? pickWorkload(mergeInputs(doc.snap)) : null;
        state.tierBeforeLab = validTier(doc.tbl);
        notice("Scenario imported.");
        changed();
      } catch (e) {
        notice("Import failed: " + e.message, true);
      }
    };
    reader.readAsText(file);
  }

  function copyLink() {
    var url = location.href;
    var done = function () { notice("Link copied."); };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(url).then(done, function () { fallbackCopy(url, done); });
    } else {
      fallbackCopy(url, done);
    }
  }
  function fallbackCopy(text, done) {
    var t = el("textarea", { readonly: "readonly" });
    t.value = text;
    t.style.position = "fixed";
    t.style.opacity = "0";
    document.body.appendChild(t);
    t.select();
    try { document.execCommand("copy"); done(); } catch (e) { notice("Copy failed: select the address bar instead.", true); }
    t.remove();
  }

  // --- boot -------------------------------------------------------------------------------------
  function init() {
    loadHash();
    buildSections();
    buildAssumptions();
    renderPresetButtons();
    renderSources();
    renderBench();
    $("#btn-copy").addEventListener("click", copyLink);
    $("#btn-export").addEventListener("click", exportJson);
    $("#btn-import").addEventListener("click", function () { $("#file-import").click(); });
    $("#file-import").addEventListener("change", function (e) {
      var f = e.target.files && e.target.files[0];
      if (f) importJson(f);
      e.target.value = "";
    });
    $("#btn-reset").addEventListener("click", function () {
      state.inputs = clone(DEFAULTS);
      state.coeff = {};
      state.view = { mode: "auto" };
      state.tier = "custom";
      state.prodSnap = null;
      state.use = "prod";
      notice("Inputs and assumptions reset to the defaults.");
      changed();
    });
    $("#btn-reset-assump").addEventListener("click", function () {
      state.coeff = {};
      notice("Assumptions reset to the defaults.");
      changed();
    });
    $("#btn-back").addEventListener("click", function () {
      state.view = { mode: "auto" };
      changed();
    });
    $("#btn-pin").addEventListener("click", pinCurrent);
    window.addEventListener("hashchange", function () {
      if (location.hash === lastHash) return;
      loadHash();
      changed();
    });
    changed();
  }

  init();
})();
