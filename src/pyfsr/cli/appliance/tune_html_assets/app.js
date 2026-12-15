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
  var SIZE_NAME = { "lab": "Lab", "standard": "Standard", "recommended": "Recommended", "large-ha": "Large" };
  var SIZE_NOTE = {
    "lab": "Below the guide minimum: lab use only",
    "standard": "The guide minimum",
    "recommended": "The guide recommendation",
    "large-ha": "Above the guide: an HA pair"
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
    var shown = { measured: "measured", docs: "docs", fortinet: "docs", model: "model", extrapolated: "model" }[basis] || "model";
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
    { k: "disk_floor_gb", label: "Disk (GB)", min: 100, max: 4000, step: 10,
      help: "Disk of the box. The database takes the rest; the guide minimum is 500 GB." }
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
  function namedSize(box) {
    if (box.vcpu <= P.lab.tested_vcpu && box.ram_gb <= P.lab.ram_gb && box.disk_gb <= P.lab.disk_gb) return "lab";
    for (var i = 0; i < SIZE_ORDER.length; i++) {
      var p = PRESET[SIZE_ORDER[i]].inputs;
      if (p.vcpu >= box.vcpu && p.ram_gb >= box.ram_gb && p.disk_floor_gb >= box.disk_gb) return SIZE_ORDER[i];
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
      heading = key ? SIZE_NAME[key] : "Larger than Large";
      eyebrow.textContent = ev.lab ? "Recommended for a lab or demo" : "Recommended for your SOC";
      whyText = "The smallest box that keeps CPU, memory, concurrent users and playbook time within target for this workload." +
        (ev.lab ? " Lab size, not sized to the guide." : ev.floored ? " Never sized below the guide minimum." : "");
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

    var specLine = out.inputs.vcpu + " vCPU · " + out.inputs.ram_gb + " GB RAM · " + diskText(out.inputs.disk_floor_gb) + " disk";
    body.innerHTML =
      '<h2 class="box-name" id="answer-name">' + esc(heading) + "</h2>" +
      '<p class="box-spec">' + esc(specLine) + "</p>" +
      '<p class="box-why ' + whyClass + '">' + esc(whyText) + "</p>" +
      '<div class="metrics">' + pages + runs + room + "</div>" +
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

  // Lab facts: every figure is measured on the bench, or untested, and says which.
  function labFacts() {
    var L = P.lab;
    function runLine(run) {
      return run.map(function (lv) {
        return lv.users + " analysts: p50 " + lv.p50_s.toFixed(1) + " s, " + lv.error_pct.toFixed(1) + "% errors" +
          (lv.failed_sign_ins ? " (" + lv.failed_sign_ins + " sign-in timed out)" : "");
      }).join("; ");
    }
    var items = [
      "<b>Minimum to run FortiSOAR in a lab:</b> " + L.vcpu + " vCPU / " + L.ram_gb + " GB / " + L.disk_gb +
        " GB. Below Fortinet's minimum; labs and demos only.",
      "<b>Measured</b> at " + L.vcpu + " vCPU, stress runs: " + runLine(L.run_4vcpu) + ".",
      "<b>Measured stress test</b>: held 15 analysts with no errors at 100% CPU; pages " +
        L.run_4vcpu.filter(function (lv) { return lv.users === 15; }).map(function (lv) { return lv.p50_s.toFixed(1) + " s"; })[0] +
        " (p50). Recommended analyst count below uses the 80% CPU target, not this run.",
      "<b>Measured</b>: at least " + (L.min_free_mb / 1024).toFixed(1) + " GB of RAM free under load.",
      "<b>Measured</b> at " + L.tested_vcpu + " vCPU (the tested lab profile, faster pages): " + runLine(L.run_6vcpu) + ".",
      "<b>Measured</b> at " + L.tested_vcpu + " vCPU: sustained 1,200 alerts an hour at 3 steps.",
      "<b>Untested</b>: RAM below " + L.ram_gb + " GB; playbook throughput at " + L.vcpu + " vCPU.",
      "<b>Disk</b>: about " + L.current_gb + " GB in use after the benches (measured), plus growth over retention " +
        "(model, " + L.mb_per_alert + " MB per alert and playbook logs), never below " + L.disk_gb +
        " GB (small-profile figure, not proven by a fresh build).",
      "<b>Off at this size</b>: Elasticsearch, so global search and the FortiAI knowledge base are off."
    ];
    var tun = Object.keys(L.tunables).map(function (k) { return k + " " + L.tunables[k]; }).join("; ");
    return '<div class="lab-facts"><ul>' + items.map(function (t) { return "<li>" + t + "</li>"; }).join("") +
      "</ul><details><summary>Small-profile tunables (FSR_PROFILE=small)</summary><p>" + esc(tun) + "</p></details></div>";
  }

  // One line per size card: the measured analyst planning limit (the same figure the model uses), and for the
  // Lab size whether the questions' alert and playbook load fits at all.
  function sizeCardAnalysts(key, p) {
    var limit = TuneCalc.uiSupportedUsers(p.vcpu, buildC(state.coeff).data);
    if (key === "lab") {
      var fit = labAnalystCount();
      return fit > 0
        ? "Up to " + Math.min(fit, limit) + " analysts at once with your alert load (measured limit " + limit + ")."
        : "Too small for your alert and playbook load; measured limit " + limit + " analysts with no playbooks.";
    }
    return "Up to " + limit + " analysts at once (measured planning limit).";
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
        (key === "lab"
          ? '<span class="good">Minimum to run FortiSOAR in a lab. Below Fortinet\'s minimum; labs and demos only.</span>' + labFacts()
          : '<span class="good">' + esc(SIZE_NOTE[key]) + "</span>");
      card.addEventListener("click", function () {
        state.view = { mode: "size", key: key };
        changed();
      });
      host.appendChild(card);
    });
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
    s += '<div class="rcard"><h3>Warnings</h3>' + (r.warnings.length
      ? '<ul class="warn">' + r.warnings.map(function (w) { return "<li>" + esc(w) + "</li>"; }).join("") + "</ul>"
      : '<p class="muted">None for this workload.</p>') + "</div>";
    host.innerHTML = s;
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
      tbl: state.tierBeforeLab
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
    sweeps.forEach(function (r, n) {
      var c = SERIES[n % SERIES.length];
      lat.push({ color: c, pts: r.levels.map(function (l) { return [l.users, l.p50_ms / 1000]; }) });
      lat.push({ color: c, dash: true, pts: r.levels.map(function (l) { return [l.users, l.p95_ms / 1000]; }) });
      latItems.push({ name: r.label + " p50", color: c }, { name: r.label + " p95", color: c, dash: true });
    });
    var latYmax = niceMax(Math.max.apply(null, [1].concat(sweeps.reduce(function (a, r) {
      return a.concat(r.levels.map(function (l) { return l.p95_ms / 1000; }));
    }, []))));

    // 2. Error rate vs users, with the 5% rule.
    var err = sweeps.map(function (r, n) {
      return { color: SERIES[n % SERIES.length], pts: r.levels.map(function (l) { return [l.users, l.error_rate * 100]; }) };
    });
    var errItems = sweeps.map(function (r, n) { return { name: r.label, color: SERIES[n % SERIES.length] }; });

    // 3. Box CPU vs users (every run with a CPU sample).
    var cpu = bench.ramp.filter(function (r) { return r.levels.some(function (l) { return l.cpu_peak !== null && l.cpu_peak !== undefined; }); });
    var cpuSeries = cpu.map(function (r, n) {
      return { color: SERIES[n % SERIES.length], pts: r.levels.filter(function (l) { return l.cpu_peak != null; }).map(function (l) { return [l.users, l.cpu_peak]; }) };
    });
    var cpuItems = cpu.map(function (r, n) { return { name: r.label, color: SERIES[n % SERIES.length] }; });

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
        { color: "var(--accent)", pts: pts }
      ]
    });
    var perRun = fit.b * 1000;
    var haNote = "Fit: run time = " + fit.a.toFixed(2) + " s + " + fit.b.toFixed(3) + " s per RTT-ms, about " +
      Math.round(perRun) + " sequential round trips per run, " + (steps ? Math.round(perRun / steps) : "?") +
      " per find_record step (" + steps + " steps).";

    var html = "";
    html += '<h3>Method</h3><details class="method" open><summary>How these runs were made</summary><p class="note">' +
      "The box is the small-profile FortiSOAR appliance: 6 vCPU, 12 GB, Elasticsearch off. Each UI level signs users in, " +
      "holds the stated time, and records page times and errors. The runs drive signed-in sessions from " +
      Math.max.apply(null, [1].concat(bench.ramp.map(function (r) { return r.client_hosts; }))) +
      " client hosts; each level holds " + (bench.ramp[0].hold_minutes || 3) + " minutes. Error rate is failed requests over all requests in the hold. " +
      "A level above 5% fails the 5% rule. Dates: " + dateRange(bench.ramp) + ". Run labels name the tunable changed in each run.</p></details>";
    html += '<h3>Users vs latency and errors</h3><div class="charts">';
    html += figure("Page latency vs users (sweeps)",
      lineChart({ title: "Page latency", xmax: xmax, xstep: 10, xLabel: "signed-in users", yLabel: "seconds", ymax: latYmax, series: lat }),
      latItems, "Solid p50, dashed p95, in seconds.");
    html += figure("Error rate vs users, with the 5% rule",
      lineChart({ title: "Error rate", xmax: xmax, xstep: 10, xLabel: "signed-in users", yLabel: "error %", ymax: niceMax(Math.max.apply(null, [6].concat(err.reduce(function (a, s) { return a.concat(s.pts.map(function (p) { return p[1]; })); }, [])))),
        refs: [{ y: 5, label: "5% rule" }], series: err }),
      errItems, "Each point is one level of a sweep.");
    html += figure("Box CPU vs users (peak busy)",
      lineChart({ title: "Box CPU", xmax: xmax, xstep: 10, xLabel: "signed-in users", yLabel: "CPU busy %", ymax: 100, series: cpuSeries }),
      cpuItems, "Guest CPU, peak of the samples in each level (6 vCPU).");
    html += "</div>";

    html += "<h3>Tunables at 15 users</h3>" + tunableTable(bench.ramp);
    html += "<h3>HA: round trips and run time</h3>" + '<div class="charts">' +
      figure("RTT vs playbook run time (10 find_record steps)", haSvg, [{ name: "measured runs", color: "var(--accent)" }, { name: "linear fit", color: "var(--muted)", dash: true }], haNote) +
      '<div><p class="note">Measured on the bench: 10 steps, 3 runs per RTT, the RTT applied to the database link only.</p>' +
      '<div class="docs-cite">Docs, cited as they stand and not plotted (they measure other steps): at about 300 ms RTT the connectors list took about 35 s against about 3 s near the primary (over a hundred sequential queries); a 103 ms RTT made one <code>select 1</code> take 103 ms against 0.76 ms near; a 20-step set_variable run took about 7.3 s per step on a far node at about 300 ms RTT, about 24 round trips per persisted step.</div>' +
      "<p class=\"note\">The corpus has no 25 to 30 ms threshold; the sweep is linear from 0 to 60 ms, so the model is linear.</p></div></div>";

    html += "<h3>Measured limits (sweeps)</h3>" + sweepTable(sweeps);
    host.innerHTML = html;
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
    var rows = runs.map(function (r) {
      var lv = r.levels.filter(function (l) { return l.users === 15; })[0];
      var keys = Object.keys(Object.assign({}, control.settings, r.settings));
      var diffs = keys.filter(function (k) { return String(control.settings[k]) !== String(r.settings[k]); })
        .map(function (k) { return k + " " + control.settings[k] + " → " + r.settings[k]; });
      var what = r === control ? "control" : diffs.length ? diffs.join("; ") : "no change (baseline)";
      var cpu = lv.cpu_peak != null ? lv.cpu_peak.toFixed(0) + "%" : "n/a";
      return "<tr><td class=\"mono\">" + esc(r.label) + "</td><td>" + esc(what) + '</td><td class="num">' + (lv.p50_ms / 1000).toFixed(1) +
        '</td><td class="num">' + (lv.p95_ms / 1000).toFixed(1) + '</td><td class="num">' + (lv.error_rate * 100).toFixed(1) +
        '%</td><td class="num">' + lv.failed_sign_ins + '</td><td class="num">' + cpu + "</td></tr>";
    }).join("");
    return '<div class="table-wrap"><table><thead><tr><th>Run</th><th>Change against the control</th><th class="num">p50 s</th><th class="num">p95 s</th><th class="num">Errors</th><th class="num">Failed sign-ins</th><th class="num">CPU peak</th></tr></thead><tbody>' +
      rows + "</tbody></table></div>" +
      '<p class="note">Each run is one 15-user level held for the stated time. Run-to-run noise is large (p50 at baseline ranged from 3.3 to 4.0 s), so only large differences mean something.</p>';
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
    var host = $("#sources");
    host.innerHTML =
      '<ul class="note" style="padding-left:18px">' +
      '<li><strong>FortiSOAR 8.0.1 deployment guide</strong>, "Recommended Resource Requirements" and the disk table: <span id="guide-link"></span>. ' +
      "Guide minimum " + g("data.GUIDE_MIN_VCPU") + " vCPU, " + g("data.GUIDE_MIN_RAM_GB") + " GB RAM, " + g("data.GUIDE_MIN_DISK_GB") +
      " GB disk; recommended " + g("data.GUIDE_REC_VCPU") + " vCPU, " + g("data.GUIDE_REC_RAM_GB") + " GB RAM, " + g("data.GUIDE_REC_DISK_GB") +
      " GB disk (SSD preferred). The disk table lists Elasticsearch at 150 GB and pgsql at 1000 GB.</li>" +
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
      tbl: state.tierBeforeLab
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
