/* The page: inputs, assumptions, results, presets, compare, URL state and the benchmark charts.
 * All figures come from TuneCalc (calc.js); this file does no sizing arithmetic of its own. */
(function () {
  "use strict";

  var P = DATA;
  var COEF = P.coefficients;
  var BY = {};
  COEF.forEach(function (c) { BY[c.key] = c; });
  var DEFAULTS = JSON.parse(JSON.stringify(P.inputs));
  var GROUP_ORDER = ["CPU", "RAM", "Disk", "Latency", "HA", "Targets", "Settings", "Other"];
  var MAX_PINS = 3;

  var state = { inputs: clone(DEFAULTS), coeff: {}, pins: [] };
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
  function run(inputs, coeff) {
    try {
      return { r: TuneCalc.calc(inputs, buildC(coeff)) };
    } catch (e) {
      return { err: e.message };
    }
  }
  function currentRun() { return run(state.inputs, state.coeff); }

  // --- basis badges and tooltips --------------------------------------------------------------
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

  // --- input controls -------------------------------------------------------------------------
  var INPUT_SPECS = [
    { group: "Box being sized", items: [
      { k: "vcpu", label: "vCPU", min: 2, max: 64, step: 1, help: "Virtual CPUs of the box. The guide minimum is 8." },
      { k: "ram_gb", label: "RAM (GB)", min: 8, max: 256, step: 1, help: "Memory of the box. The guide minimum is 32 GB." },
      { k: "disk_floor_gb", label: "Disk (GB)", min: 100, max: 4000, step: 10, help: "Disk of the box. pgsql takes the rest; the guide minimum is 500 GB." }
    ] },
    { group: "Workload", items: [
      { k: "users", label: "Concurrent signed-in users", min: 0, max: 100, step: 1, help: "Active UI sessions at the peak. The bench held 15 users on 6 vCPU." },
      { k: "alerts_per_day", label: "Alerts per day", min: 0, max: 60000, step: 10, help: "Ingested alerts. Playbook runs default to 4 per alert." },
      { k: "incidents_per_day", label: "Incidents per day", min: 0, max: 5000, step: 1, help: "Each incident keeps two alert-sizes of storage (model)." },
      { k: "playbooks_per_day", label: "Playbook runs per day", optional: true, min: 0, max: 300000, step: 10, help: "Off means 4 runs per alert." },
      { k: "steps_per_playbook", label: "Steps per playbook", min: 1, max: 60, step: 1, help: "Average persisted steps per run. A near node costs about 0.23 s per step (docs)." },
      { k: "ai_per_day", label: "AI investigations per day", min: 0, max: 5000, step: 1, help: "Each costs about 60 vCPU-seconds (model, pending a measured run)." }
    ] },
    { group: "Connectors", items: [
      { k: "connectors", label: "Polling connectors", min: 0, max: 50, step: 1, help: "Connectors that poll for records." },
      { k: "polls_per_hour", label: "Polls per connector per hour", min: 0, max: 240, step: 1, help: "Each poll that returns records costs about 0.5 vCPU-seconds (model)." }
    ] },
    { group: "Retention", items: [
      { k: "alert_days", label: "Alert retention (days)", min: 1, max: 730, step: 1, help: "Disk grows until this window is full." },
      { k: "log_days", label: "Playbook log retention (days)", min: 1, max: 365, step: 1, help: "Executed playbook logs, about 5 KB per run (docs)." },
      { k: "audit_days", label: "Audit log retention (days)", min: 1, max: 730, step: 1, help: "Audit rows kept (docs: sizing guide)." },
      { k: "mb_per_alert", label: "MB stored per alert", min: 0, max: 5, step: 0.01, help: "Measured default 0.1 MB: about 25 KB per FortiSIEM alert as API records, times 4 for indexes and copies. Raise it when alerts carry attachments." }
    ] },
    { group: "Deployment", items: [
      { k: "elasticsearch", type: "bool", label: "Elasticsearch on", help: "Global search and the FortiAI knowledge base. Adds an Elasticsearch partition." },
      { k: "ha", type: "select", label: "Deployment", options: [["single", "Single node"], ["ha2", "HA pair (2 nodes)"], ["ha3", "HA three nodes"]], help: "A far node runs each persisted step as round trips over the link." },
      { k: "rtt_ms", label: "Round-trip time between nodes (ms)", min: 0, max: 300, step: 1, help: "Applies only to an HA deployment. Run time grows linearly with RTT (measured sweep)." },
      { k: "sla_run_p95_s", label: "Run p95 target (s)", min: 5, max: 600, step: 5, help: "The playbook p95 your team expects. Sets the run-latency limit." }
    ] }
  ];

  function clampTo(spec, v) { return Math.min(spec.max, Math.max(spec.min, v)); }

  function buildInputs() {
    var host = $("#input-groups");
    host.innerHTML = "";
    INPUT_SPECS.forEach(function (g) {
      var wrap = el("div", { class: "group" }, "<h3>" + esc(g.group) + "</h3>");
      g.items.forEach(function (spec) { wrap.appendChild(makeInput(spec)); });
      host.appendChild(wrap);
    });
  }

  function makeInput(spec) {
    var row = el("div", { class: "field" });
    if (spec.type === "bool") {
      var cb = el("input", { type: "checkbox", id: "in-" + spec.k });
      row.appendChild(el("div", { class: "check" }, ""));
      row.firstChild.appendChild(cb);
      row.firstChild.appendChild(el("label", { for: "in-" + spec.k, class: "lbl" }, esc(spec.label)));
      cb.addEventListener("change", function () { setInput(spec.k, cb.checked); });
      controls[spec.k] = { input: cb, spec: spec };
    } else if (spec.type === "select") {
      row.appendChild(el("label", { class: "lbl", for: "in-" + spec.k }, esc(spec.label)));
      var sel = el("select", { id: "in-" + spec.k });
      spec.options.forEach(function (o) { sel.appendChild(el("option", { value: o[0] }, esc(o[1]))); });
      sel.addEventListener("change", function () { setInput(spec.k, sel.value); });
      row.appendChild(sel);
      controls[spec.k] = { input: sel, spec: spec };
    } else {
      row.appendChild(el("label", { class: "lbl", for: "in-" + spec.k }, esc(spec.label)));
      var ctl = el("div", { class: "ctl" });
      var range = el("input", { type: "range", min: spec.min, max: spec.max, step: spec.step, "aria-label": spec.label });
      var num = el("input", { type: "number", id: "in-" + spec.k, min: spec.min, max: spec.max, step: spec.step });
      ctl.appendChild(range);
      ctl.appendChild(num);
      if (spec.optional) {
        var off = el("label", { class: "check muted" }, "");
        var on = el("input", { type: "checkbox" });
        off.appendChild(on);
        off.appendChild(document.createTextNode(" set"));
        ctl.appendChild(off);
        on.addEventListener("change", function () {
          setInput(spec.k, on.checked ? Math.round(state.inputs.alerts_per_day * 4) : null);
        });
        controls[spec.k] = { range: range, number: num, spec: spec, toggle: on };
      } else {
        controls[spec.k] = { range: range, number: num, spec: spec };
      }
      range.addEventListener("input", function () { setInput(spec.k, Number(range.value)); });
      num.addEventListener("input", function () {
        if (num.value === "" && spec.optional) return setInput(spec.k, null);
        var v = Number(num.value);
        if (num.value !== "" && isFinite(v)) setInput(spec.k, v);
      });
      row.appendChild(ctl);
    }
    if (spec.help) row.appendChild(el("p", { class: "help" }, esc(spec.help)));
    return row;
  }

  function setInput(k, v) {
    state.inputs[k] = v;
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
      var num = el("input", { type: "number", step: "any", "aria-label": c.name + " value" });
      var reset = el("button", { type: "button", class: "small", title: "Reset to the default" }, "reset");
      ctl.appendChild(range);
      ctl.appendChild(num);
      ctl.appendChild(reset);
      row.appendChild(ctl);
      range.addEventListener("input", function () { setCoeff(c.key, Number(range.value)); });
      num.addEventListener("input", function () {
        var v = Number(num.value);
        if (num.value !== "" && isFinite(v)) setCoeff(c.key, v);
      });
      reset.addEventListener("click", function () { delete state.coeff[c.key]; changed(); });
      controls["c:" + c.key] = { range: range, number: num, spec: spec, row: row, coeff: true };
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
        else ctl.input.value = String(val);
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
    var edited = Object.keys(state.coeff).length;
    $("#assump-count").textContent = edited ? edited + " edited of " + COEF.filter(function (c) { return c.editable; }).length : "all at defaults";
  }

  // --- presets --------------------------------------------------------------------------------
  function presetTitle(key) {
    var t = key.replace(/-/g, " ");
    t = t.charAt(0).toUpperCase() + t.slice(1);
    return t.replace(/\bha\b/, "HA");
  }

  function renderPresets() {
    var host = $("#preset-cards");
    host.innerHTML = "";
    P.presets.forEach(function (p) {
      var out = run(p.inputs, state.coeff);
      var same = JSON.stringify(p.inputs) === JSON.stringify(state.inputs);
      var card = el("div", { class: "card" + (same ? " active" : "") });
      var body = '<h3>' + esc(presetTitle(p.key)) + "</h3>" + '<p class="desc">' + esc(p.description) + "</p>";
      if (out.err) {
        body += '<p class="notice err">' + esc(out.err) + "</p>";
      } else {
        var r = out.r;
        var parts = Object.keys(r.partitions).map(function (k) {
          return "<dt>" + esc(k) + "</dt><dd>" + esc(r.partitions[k].value) + "</dd>";
        }).join("");
        body += "<dl>" +
          "<dt>vCPU / RAM</dt><dd>" + p.inputs.vcpu + " / " + p.inputs.ram_gb + " GB</dd>" +
          "<dt>Disk</dt><dd>" + esc(r.disk.value) + "</dd>" + parts +
          "<dt>Users</dt><dd>" + p.inputs.users + "</dd>" +
          "<dt>Alerts/day</dt><dd>" + p.inputs.alerts_per_day + "</dd>" +
          "<dt>Binding</dt><dd>" + esc(r.binding) + "</dd>" +
          "<dt>Warnings</dt><dd>" + r.warnings.length + "</dd></dl>";
      }
      card.innerHTML = body;
      var btn = el("button", { type: "button", class: "small" }, same ? "Loaded" : "Load this preset");
      btn.addEventListener("click", function () { loadPreset(p); });
      card.appendChild(btn);
      host.appendChild(card);
    });
  }

  function loadPreset(p) {
    state.inputs = mergeInputs(p.inputs);
    notice("Loaded " + presetTitle(p.key) + ".");
    changed();
  }

  // --- results --------------------------------------------------------------------------------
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

  function renderResults() {
    var host = $("#results");
    var out = currentRun();
    if (out.err) {
      host.innerHTML = '<p class="notice err">' + esc(out.err) + "</p>";
      return;
    }
    var r = out.r;
    var i = state.inputs;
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

  // --- size it for me -----------------------------------------------------------------------
  function sizeMe() {
    var host = $("#sizeme-result");
    var rec = TuneCalc.recommend(state.inputs, buildC(state.coeff));
    if (!rec) {
      host.innerHTML = '<p class="notice err">No box in the search range (up to 64 vCPU and 128 GB) keeps every limit within target for this workload.</p>';
      return;
    }
    var need = run(Object.assign({}, state.inputs, { disk_floor_gb: 0 }), state.coeff).r.numbers.diskTotal;
    var disk = Math.max(need, BY["data.GUIDE_MIN_DISK_GB"].default);
    host.innerHTML = '<div class="result-box"><strong>Smallest box that fits: ' + rec.vcpu + " vCPU, " + rec.ram_gb +
      " GB RAM, " + disk + " GB disk</strong><p class=\"muted\">Binding constraint on that box: " + esc(rec.result.binding) +
      ". Disk: " + need + " GB needed by the workload, at least the guide minimum.</p>" +
      '<button type="button" class="small" id="btn-use-box">Use this box</button></div>';
    $("#btn-use-box").addEventListener("click", function () {
      state.inputs.vcpu = rec.vcpu;
      state.inputs.ram_gb = rec.ram_gb;
      state.inputs.disk_floor_gb = disk;
      changed();
    });
  }

  // --- compare --------------------------------------------------------------------------------
  function renderCompare() {
    var cols = [{ name: "Current", inputs: state.inputs, coeff: state.coeff, current: true }].concat(
      state.pins.map(function (p, idx) { return { name: p.name, inputs: p.inputs, coeff: p.coeff, idx: idx }; })
    );
    $("#pin-count").textContent = state.pins.length + " of " + MAX_PINS + " pinned";
    $("#btn-pin").disabled = state.pins.length >= MAX_PINS;
    var runs = cols.map(function (c) { return run(c.inputs, c.coeff); });
    var head = "<tr><th>Scenario</th>" + cols.map(function (c, n) {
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

  function pct(x) { return (x * 100).toFixed(0) + "%"; }
  function statusCell(text, ratio) { return '<span class="txt-' + statusOf(ratio) + '">' + esc(text) + "</span>"; }

  // --- pins and scenario state ----------------------------------------------------------------
  function pinCurrent() {
    if (state.pins.length >= MAX_PINS) {
      notice("Three scenarios are pinned; remove one first.", true);
      return;
    }
    state.pins.push({ name: "Scenario " + (state.pins.length + 2), inputs: clone(state.inputs), coeff: clone(state.coeff) });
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

  function scenarioNow() {
    return { inputs: clone(state.inputs), coeff: clone(state.coeff) };
  }

  var lastHash = "";
  function encodeState() {
    var payload = { v: 1, s: scenarioNow(), p: state.pins.map(function (p) { return { name: p.name, inputs: p.inputs, coeff: p.coeff }; }) };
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
      state.pins = (Array.isArray(obj.p) ? obj.p : []).slice(0, MAX_PINS).map(function (p, n) {
        return { name: typeof p.name === "string" ? p.name : "Scenario " + (n + 2), inputs: mergeInputs(p.inputs), coeff: filterCoeff(p.coeff) };
      });
    } catch (e) {
      notice("The link in the address bar could not be read; the defaults are loaded.", true);
    }
  }

  function changed() {
    syncControls();
    renderResults();
    renderPresets();
    renderCompare();
    saveHash();
  }

  // --- export, import, copy -------------------------------------------------------------------
  function exportJson() {
    var doc = {
      format: "pyfsr-tune-scenario",
      version: 1,
      inputs: state.inputs,
      coefficients: state.coeff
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

  // --- boot -------------------------------------------------------------------------------------
  function init() {
    loadHash();
    buildInputs();
    buildAssumptions();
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
      notice("Inputs and assumptions reset to the defaults.");
      changed();
    });
    $("#btn-reset-assump").addEventListener("click", function () {
      state.coeff = {};
      notice("Assumptions reset to the defaults.");
      changed();
    });
    $("#btn-sizeme").addEventListener("click", sizeMe);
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
