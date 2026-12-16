/*
 * Port of tune_model.advanced() and of the settings table of tune_size.size().
 * Pure: no DOM. Every figure keeps the value, basis and reason strings of the Python model, so the
 * parity test (tests/unit/test_appliance_tune_html.py) can compare the two field by field.
 *
 * calc(inputs, coeffs) -> result. coeffs = {data: {...}, size: {...}, t: {"data.NAME": "f"|"i"}}.
 * "data" holds tune_size_data constants, "size" holds the tune_size constants the settings use.
 * "t" keeps int/float so that Python's str() of a float (2.0) is reproduced in the reason strings.
 */
(function (root, factory) {
  var api = factory();
  if (typeof module === "object" && module.exports) {
    module.exports = api;
  } else {
    root.TuneCalc = api;
  }
})(typeof self !== "undefined" ? self : this, function () {
  "use strict";

  // Python-style formatting helpers.
  function fmt(x, d) {
    if (x === Infinity) return "inf";
    if (x === -Infinity) return "-inf";
    if (x !== x) return "nan";
    return x.toFixed(d);
  }
  function pct(x, d) {
    return fmt(x * 100, d) + "%";
  }
  function signedPct(x, d) {
    var s = fmt(x * 100, d);
    return (x >= 0 && s.charAt(0) !== "-" ? "+" : "") + s + "%";
  }
  // Python's :g for the values used here.
  function gfmt(x) {
    return String(Number(x.toPrecision(6)));
  }
  // Python's str() of a number that was an int or a float in tune_size_data.
  function pv(C, ns, name) {
    var v = C[ns][name];
    var t = C.t[ns + "." + name];
    return t === "f" && Number.isInteger(v) ? v.toFixed(1) : String(v);
  }

  function ramStep(gb) {
    var steps = [8, 12, 16, 24, 32, 48, 64, 96, 128];
    for (var i = 0; i < steps.length; i++) {
      if (gb <= steps[i]) return steps[i];
    }
    return Math.ceil(gb / 32) * 32;
  }
  function evenUp(x, floor) {
    var n = Math.max(floor, Math.ceil(x));
    return n + (n % 2);
  }
  // Mirrors tune_size_data.ui_supported_users: the measured analyst planning limit for a box.
  function uiSupportedUsers(vcpu, D) {
    return vcpu >= 8 ? D.UI_SUPPORTED_USERS_STANDARD : D.UI_SUPPORTED_USERS_6VCPU;
  }

  // Mirrors tune_model.standard_floor: on a standard box never below the stock install; above it only
  // with a measured basis.
  function settingNumbers(v) {
    var out = [];
    var parts = String(v).split(",");
    for (var i = 0; i < parts.length; i++) {
      var m = /^\s*(\d+(?:\.\d+)?)\s*(GB|MB|M|G)?\s*$/i.exec(parts[i]);
      if (!m) return null;
      var n = parseFloat(m[1]);
      var u = (m[2] || "").toUpperCase();
      out.push(u === "G" || u === "GB" ? n * 1024 : n);
    }
    return out;
  }
  function atLeast(value, floor) {
    var a = settingNumbers(value), b = settingNumbers(floor);
    if (!a || !b || a.length !== b.length) return String(value) === String(floor);
    for (var i = 0; i < a.length; i++) if (a[i] < b[i]) return false;
    return true;
  }
  function standardFloor(settings, ramGb, D) {
    var out = {};
    Object.keys(settings).forEach(function (k) {
      var it = settings[k];
      var stock = D.STANDARD_STOCK_SETTINGS[k];
      if (k === "pg.shared_buffers") stock = Math.trunc(ramGb * D.PG_SHARED_BUFFERS_MB_PER_GB) + "MB";
      if (stock === undefined) out[k] = it;
      else if (it.basis === "measured" && atLeast(it.value, stock) && String(it.value) !== stock) out[k] = it;
      else out[k] = { value: stock, basis: "stock", reason: "stock standard-install value (read on the 8 vCPU bench box); never lowered" };
    });
    return out;
  }

  function median(xs) {
    xs = xs.slice().sort(function (x, y) { return x - y; });
    var n = xs.length;
    return n % 2 ? xs[(n - 1) / 2] : (xs[n / 2 - 1] + xs[n / 2]) / 2;
  }

  // Mirrors tune_size_data.ui_standard_page_s: [p50 s, p95 s, source].
  function uiStandardPageS(D, users) {
    var pts = D.UI_STANDARD_PAGE_LEVELS.map(function (lvl) {
      var rows = [];
      Object.keys(D.UI_STANDARD_LEVELS).forEach(function (v) {
        var r = D.UI_STANDARD_LEVELS[v][lvl];
        if (r) rows.push(r);
      });
      return [lvl, median(rows.map(function (r) { return r[0]; })), median(rows.map(function (r) { return r[1]; })), rows.length];
    });
    var first = pts[0], last = pts[pts.length - 1];
    if (users <= first[0]) return [first[1], first[2], first[0] + " analysts (median of " + first[3] + " sizes)"];
    for (var i = 1; i < pts.length; i++) {
      if (users <= pts[i][0]) {
        var p = pts[i - 1], q = pts[i], f = (users - p[0]) / (q[0] - p[0]);
        return [p[1] + f * (q[1] - p[1]), p[2] + f * (q[2] - p[2]), "between " + p[0] + " and " + q[0] + " analysts"];
      }
    }
    return [last[1], last[2], last[0] + " analysts (median of " + last[3] + " sizes)"];
  }

  function item(value, basis, reason) {
    return { value: value, basis: basis, reason: reason };
  }
  // tune_size.Item order: value, reason, basis.
  function sitem(value, reason, basis) {
    return { value: value, basis: basis, reason: reason };
  }

  // tune_size.size(): the settings table. Returns {vcpu, ram_gb, settings, warnings}.
  function sizeSettings(w, C) {
    var S = C.size;
    var warnings = [];
    var runsPerHour = w.alertsPerHour * w.playbooksPerAlert;
    var runsPerDay = runsPerHour * 24;
    var busy = (runsPerHour / 3600) * w.playbookSeconds;

    var celeryMax = Math.max(4, Math.ceil(busy * S.CELERY_HEADROOM));
    var celeryMin = Math.max(2, Math.ceil(celeryMax / 3));
    var integrations = Math.max(4, celeryMax);
    var sealab = Math.min(14, Math.max(4, Math.ceil(celeryMax / 2)));
    var phpMax = Math.max(12, w.users + 4);

    var vcpuRaw = S.VCPU_BASE + busy * S.VCPU_PER_BUSY_WORKER + w.users * S.VCPU_PER_USER;
    // A standard install is never below the 8.0.1 guide minimum; the computed need is in the reason text.
    var vcpu = Math.max(S.GUIDE_MIN_VCPU, evenUp(vcpuRaw, 4));

    var used =
      S.USED_MB_AT_SMALL +
      (celeryMax - 10) * S.CELERY_WORKER_MB +
      (integrations - 10) * S.INTEGRATIONS_PROC_MB +
      w.users * S.USER_MB +
      (w.elasticsearch ? S.ES_MB : 0);
    var ramGb = Math.max(S.GUIDE_MIN_RAM_GB, Math.max(12, ramStep((used * S.MEMORY_HEADROOM) / 1024)));

    if (runsPerDay > 150000) {
      warnings.push("Above 150,000 playbook runs/day the guide sizes an HA cluster; one node is outside what was measured.");
    }
    var measuredRange = w.alertsPerHour <= 100 && w.users <= 10 && w.playbooksPerAlert <= 4;
    if (!measuredRange) {
      warnings.push("Workload is outside the measured range (100 alerts/hour, 4 playbooks each, 10 users).");
    }
    if (w.users > 10) {
      warnings.push("Above 10 users the bench saw p95 page times over 30 s at 6 vCPU; confirm with tune bench.");
    }
    if (!w.elasticsearch) {
      warnings.push("Elasticsearch off: global search and the FortiAI org-context knowledge base do not work.");
    }

    var sharedBuffers, xmx, gc;
    if (ramGb <= 16) {
      sharedBuffers = "1024MB";
      xmx = "1024M";
      gc = "SerialGC";
    } else if (ramGb <= 32) {
      sharedBuffers = "2GB";
      xmx = "2048M";
      gc = "ParallelGC";
    } else {
      sharedBuffers = "4GB";
      xmx = "4096M";
      gc = "ParallelGC";
    }
    var conns = celeryMax + integrations + sealab + phpMax + 20;
    var maxConnections = Math.min(300, Math.max(200, Math.ceil(conns / 100) * 100));
    var workflowWorkers = vcpu <= 6 ? 2 : vcpu <= 8 ? 4 : 8;
    var bPool = celeryMax <= 10 ? "measured" : "extrapolated";
    var smallVcpu = vcpu <= 6 ? "measured" : "extrapolated";
    var smallRam = ramGb <= 16 ? "measured" : "fortinet";

    var settings = {
      "celery.autoscale": sitem(
        celeryMax + "," + celeryMin,
        fmt(busy, 1) + " busy playbook workers on average x" + gfmt(S.CELERY_HEADROOM) + " head-room",
        bPool
      ),
      "uwsgi.integrations.processes": sitem(
        String(integrations),
        "one connector process per celery worker (4 queued every call)",
        bPool
      ),
      "uwsgi.sealab.processes": sitem(String(sealab), "half the celery pool, 4 to 14", bPool),
      "fsr_workflow.workers": sitem(String(workflowWorkers), vcpu + " vCPU", smallVcpu),
      "fsr_ai_celery.autoscale": sitem(
        vcpu <= 8 ? "2,1" : "3,2",
        "one AI investigation at a time on small boxes",
        "measured"
      ),
      "php.max_children": sitem(
        String(phpMax),
        w.users + " users + 4 for API and playbook calls; 12 hit the cap at 10 users",
        w.users <= 10 ? "measured" : "extrapolated"
      ),
      "php.start_servers": sitem(phpMax <= 16 ? "2" : "4", "idle children are reaped", "measured"),
      "php.min_spare_servers": sitem(phpMax <= 16 ? "1" : "2", "with the pool size", "measured"),
      "php.max_spare_servers": sitem(phpMax <= 16 ? "3" : "6", "with the pool size", "measured"),
      "tomcat.xmx": sitem(xmx, ramGb + " GB RAM", smallRam),
      "tomcat.gc": sitem(gc, ramGb + " GB RAM", smallRam),
      "tomcat.ssl_max_threads": sitem(
        String(Math.min(150, Math.max(50, w.users * 4))),
        "4 per user, 50 to 150",
        "extrapolated"
      ),
      "pg.shared_buffers": sitem(sharedBuffers, ramGb + " GB RAM", smallRam),
      "pg.max_connections": sitem(String(maxConnections), conns + " pooled clients + 20", "measured"),
    };
    return { vcpu: vcpu, ramGb: ramGb, settings: settings, warnings: warnings };
  }

  // Advanced.runs_per_day: the explicit runs per day, else runs per alert (default 4) x alerts.
  function runsPerDay(a) {
    if (a.playbooks_per_day !== null && a.playbooks_per_day !== undefined) return a.playbooks_per_day;
    var per = a.playbooks_per_alert !== null && a.playbooks_per_alert !== undefined ? a.playbooks_per_alert : 4;
    return a.alerts_per_day * per;
  }

  // tune_model._largest_load: the CPU load that dominates, in words.
  function largestLoad(parts) {
    var total = 0, name = null;
    Object.keys(parts).forEach(function (k) {
      total += parts[k];
      if (name === null || parts[k] > parts[name]) name = k;
    });
    return "mostly " + name + " (" + pct(parts[name] / (total || 1), 0) + " of the CPU)";
  }

  function farShare(ha, C) {
    return { single: 0, ha2: 0.5, ha3: C.data.FAR_NODE_SHARE_THREE_NODES }[ha];
  }

  function validate(a) {
    var mins = Math.min(a.alerts_per_day, a.users, a.steps_per_playbook, a.connectors, a.vcpu, a.ram_gb);
    if (mins < 0) throw new Error("workload values must not be negative");
    if (["single", "ha2", "ha3"].indexOf(a.ha) < 0) throw new Error("ha must be single, ha2 or ha3");
  }

  // tune_model.advanced(a). a: the Advanced fields; C: coefficients.
  function calc(a, C) {
    validate(a);
    var D = C.data;
    var warnings = [];
    var runs = runsPerDay(a);

    // Workflow load (Little's law) and CPU. Per-run CPU is measured (base per run plus per persisted step).
    var runsS = runs / 86400;
    var nearRunS = a.steps_per_playbook * D.NEAR_SECONDS_PER_STEP;
    var busy = runsS * nearRunS;
    var standard = a.vcpu >= D.STANDARD_MIN_VCPU;
    var perRun = standard
      ? D.STANDARD_RUN_CPU_SCALE *
        (D.VCPU_SECONDS_PER_RUN_STANDARD - D.VCPU_SECONDS_PER_ALERT + a.steps_per_playbook * D.VCPU_SECONDS_PER_STEP_STANDARD)
      : a.steps_per_playbook * D.VCPU_SECONDS_PER_STEP;
    var runCpu = runsS * perRun;
    var runBasis = standard
      ? "per-step cost x " + pv(C, "data", "STANDARD_RUN_CPU_SCALE") +
        " (the per-run margin: 8.45 vCPU-s for the 12-step playbook once the box's fixed active work is counted apart), bench, standard install"
      : pv(C, "data", "VCPU_SECONDS_PER_STEP") + " vCPU-s per step, bench, small profile";
    var aiCpu = (a.ai_per_day / 86400) * D.VCPU_SECONDS_PER_AI_INVESTIGATION;
    var pollCpu = ((a.connectors * a.polls_per_hour) / 3600) * D.VCPU_SECONDS_PER_POLL;
    var alertCpu = standard ? (a.alerts_per_day / 86400) * D.VCPU_SECONDS_PER_ALERT_STANDARD : 0;
    var parts = {
      // Standard: idle plus the fixed work of a box serving anything, counted once.
      "background": standard
        ? D.VCPU_BASE_STANDARD + (a.users > 0 || a.alerts_per_day > 0 || runs > 0 ? D.VCPU_ACTIVE_STANDARD : 0)
        : D.VCPU_BASE,
      "playbooks": runCpu,
      // Each load measured on its own and summed (standard install: VCPU_PER_ANALYST_STANDARD).
      "analysts": !standard ? a.users * D.VCPU_PER_USER
        : Math.min(a.users, uiSupportedUsers(a.vcpu, D)) * D.VCPU_PER_ANALYST_STANDARD,
      "alert ingestion": alertCpu,
      "connector polling": pollCpu,
      "AI": aiCpu
    };
    var demand = 0;
    Object.keys(parts).forEach(function (k) { demand += parts[k]; });
    var cpuUtil = demand / a.vcpu;
    var cpu = item(
      fmt(demand, 1) + " of " + a.vcpu + " vCPU (" + pct(cpuUtil, 0) + "), " + largestLoad(parts),
      "measured",
      "base " + (standard ? fmt(parts["background"], 2) + " (idle + the active box's fixed work)" : pv(C, "data", "VCPU_BASE")) + " + runs " + fmt(runCpu, 2) + " (" +
        runBasis + ") " +
        (standard ? "+ alerts " + fmt(alertCpu, 2) + " (" + pv(C, "data", "VCPU_SECONDS_PER_ALERT_STANDARD") +
            " vCPU-s each, bench) + analysts " + fmt(parts["analysts"], 2) + " (" +
            pv(C, "data", "VCPU_PER_ANALYST_STANDARD") + " x up to " + uiSupportedUsers(a.vcpu, D) + " analysts, bench, 8 vCPU) "
          : "+ alerts 0 + " + a.users + " users x " + pv(C, "data", "VCPU_PER_USER") + " (bench) ") +
        "+ AI " + fmt(aiCpu, 2) + " (model) + polls " + fmt(pollCpu, 2) + " (bench runs); average over the day, " +
        "no peak-hour factor (none was measured)"
    );

    // RAM: measured base plus users and the celery and integrations pools.
    var celeryMax = Math.max(4, Math.ceil(busy * D.CELERY_HEADROOM));
    var integrations = Math.max(10, celeryMax);
    var usedMb =
      D.USED_MB_AT_SMALL +
      (celeryMax - 10) * D.CELERY_WORKER_MB +
      (integrations - 10) * D.INTEGRATIONS_PROC_MB +
      a.users * D.USER_MB +
      (a.elasticsearch ? C.size.ES_MB : 0);
    var ramNeed = (usedMb * D.MEMORY_HEADROOM) / 1024;
    var ramFit = Math.max(12, ramStep(ramNeed));
    var ramUtil = usedMb / (a.ram_gb * 1024);
    var ram = item(
      fmt(usedMb / 1024, 1) + " GB used of " + a.ram_gb + " GB (" + pct(ramUtil, 0) + "); needs " + ramFit + " GB",
      "measured",
      pv(C, "data", "USED_MB_AT_SMALL") + " MB at the small profile (bench) + pools and users; x" +
        pv(C, "data", "MEMORY_HEADROOM") + " head-room"
    );

    // Disk: retention of alerts, incidents (two alert-sizes each), run logs and audit rows. The
    // guide's partition table sets the floor: the fixed partitions and the Elasticsearch row are
    // the table's, and pgsql is the table's pgsql row grown to the workload if needed. The text
    // says 500 GB / 1 TB; the table wins.
    var alertsGb = (a.alerts_per_day * a.alert_days * a.mb_per_alert) / 1024;
    var incidentsGb = (a.incidents_per_day * a.alert_days * a.mb_per_alert * 2) / 1024;
    var logsGb = (runs * a.log_days * D.RUN_LOG_KB) / 1024 / 1024;
    var auditGb = (D.AUDIT_GB_PER_WEEK_AT_5040_ALERTS_DAY * a.alerts_per_day) / 5040 * a.audit_days / 7;
    // Guide partition layout sets the floor: fixed partitions and Elasticsearch are the guide's, pgsql
    // takes the rest of the disk (the guide: the database needs the most volume).
    var dbNeedGb = Math.ceil((alertsGb + incidentsGb + logsGb + auditGb) * D.DISK_HEADROOM);
    var fixedGb = 0;
    Object.keys(D.GUIDE_FIXED_PARTITIONS_GB).forEach(function (k) {
      fixedGb += D.GUIDE_FIXED_PARTITIONS_GB[k];
    });
    var esNeedGb = Math.ceil(dbNeedGb * D.ES_TO_PGSQL_RATIO);
    var esGb = a.elasticsearch ? Math.max(D.GUIDE_ES_PARTITION_GB, esNeedGb) : 0;
    var pgGb = Math.ceil(Math.max(dbNeedGb, a.disk_floor_gb - fixedGb - esGb));
    var diskTotal = Math.ceil(fixedGb + esGb + pgGb);
    var diskWhy;
    if (diskTotal <= a.disk_floor_gb && dbNeedGb <= a.disk_floor_gb - fixedGb - esGb) {
      if (a.disk_floor_gb === D.GUIDE_TABLE_TOTAL_GB) {
        diskWhy = "guide partition table total " + a.disk_floor_gb + " GB; pgsql takes the rest";
      } else {
        diskWhy = "guide floor " + a.disk_floor_gb + " GB; pgsql takes the rest";
      }
    } else {
      diskWhy = "workload needs more than the " + a.disk_floor_gb + " GB floor; partitions grown";
    }
    var disk = item(
      diskTotal + " GB",
      "docs",
      "fixed partitions " + gfmt(fixedGb) + " + ES " + esGb + " + pgsql " + pgGb + " (" + diskWhy + ")"
    );
    var partitions = {
      "fixed (guide table)": item(
        gfmt(fixedGb) + " GB",
        "docs",
        "/, /boot, /tmp, /opt, /var, rabbitmq, /var/log, audit, coredump, /home"
      ),
      "/var/lib/pgsql": item(
        pgGb + " GB",
        "model",
        "alerts " + fmt(alertsGb, 0) + " + incidents " + fmt(incidentsGb, 0) + " + logs " + fmt(logsGb, 1) +
          " + audit " + fmt(auditGb, 0) + " GB x" + pv(C, "data", "DISK_HEADROOM") +
          "; guide table lists 1000 GB"
      ),
      "/var/lib/elasticsearch": a.elasticsearch
        ? item(
            esGb + " GB",
            "docs",
            "guide table 150 GB, or the index size (" + esNeedGb + " GB, ratio " +
              gfmt(D.ES_TO_PGSQL_RATIO) + " to pgsql)"
          )
        : item("0 (off)", "docs", "global search off"),
    };

    // Growth per month while the retention fills, and the steady state.
    var growthGbMonth =
      (a.alerts_per_day * 30 * a.mb_per_alert) / 1024 +
      (a.incidents_per_day * 30 * a.mb_per_alert * 2) / 1024 +
      (runs * 30 * D.RUN_LOG_KB) / 1024 / 1024;
    var steadyDbGb = alertsGb + incidentsGb + logsGb + auditGb;
    var growth = item(
      fmt(growthGbMonth, 1) + " GB/month (" + fmt(steadyDbGb, 0) + " GB at steady state)",
      "model",
      "alerts, incidents, run logs and audit rows per day x 30; steady state = retention window"
    );
    // Lab disk mode: measured use plus growth over retention, floored at the Lab size's disk. No guide
    // partitions and no headroom. Same rule as tune_model.advanced (disk_mode "lab").
    if (a.disk_mode === "lab") {
      var labGb = Math.max(Math.ceil(labDiskGb(a, C)), D.LAB_DISK_GB);
      fixedGb = 0;
      esGb = 0;
      pgGb = labGb;
      diskTotal = labGb;
      disk = item(
        labGb + " GB",
        "model",
        "lab: measured use " + D.LAB_CURRENT_USE_GB + " GB + growth over retention, floor " + D.LAB_DISK_GB + " GB"
      );
      partitions = {
        "lab disk (measured use + growth)": item(
          labGb + " GB",
          "model",
          "measured use " + D.LAB_CURRENT_USE_GB + " GB; growth = alerts, incidents and logs over retention"
        )
      };
    }
    var monthsToFill = growthGbMonth ? pgGb / growthGbMonth : Infinity;

    var p50UiMs, p50Ui, p95Ui, uiBasis;
    if (a.vcpu >= D.STANDARD_MIN_VCPU) {
      // Standard install: measured at 8 to 32 vCPU with 15 to 45 s think time (UI_STANDARD_LEVELS).
      var pg = uiStandardPageS(D, a.users);
      p50UiMs = pg[0] * 1000;
      var lvls = D.UI_STANDARD_PAGE_LEVELS;
      uiBasis = a.users <= lvls[lvls.length - 1] ? "measured" : "model";
      var why = "measured standard install, 8 to 32 vCPU, " + pg[2] + "; flat across vCPU";
      p50Ui = item(fmt(pg[0], 1) + " s", uiBasis, why);
      p95Ui = item(fmt(pg[1], 1) + " s", uiBasis, why);
    } else {
      // Small profile: joint fit over 4, 6, 8 and 12 vCPU at 10, 15 and 20 users (bench:vcpu-scaling-*).
      p50UiMs = (D.UI_P50_BASE_MS + D.UI_P50_PER_USER_MS * a.users) * Math.pow(D.UI_VCPU_REF / a.vcpu, D.UI_VCPU_EXPONENT);
      uiBasis = a.vcpu >= 4 && a.vcpu <= 12 && a.users >= 10 && a.users <= 20 ? "measured" : "model";
      p50Ui = item(
        fmt(p50UiMs / 1000, 1) + " s",
        uiBasis,
        "fit: (" + D.UI_P50_BASE_MS + " + " + D.UI_P50_PER_USER_MS + " x users) x (6 / vCPU)^" +
          D.UI_VCPU_EXPONENT + "; RMSE " + fmt(D.UI_P50_RMSE_MS / 1000, 2) +
          " s; measured at 4 to 12 vCPU, 10 to 20 users"
      );
      p95Ui = item(
        fmt((p50UiMs * D.UI_P95_OVER_P50) / 1000, 1) + " s",
        uiBasis,
        "p50 x " + D.UI_P95_OVER_P50 + " (median p95/p50 of the vCPU-scaling level means, range 1.6 to 4.8)"
      );
    }
    var farExtraS = (a.steps_per_playbook * D.ROUND_TRIPS_PER_STEP * a.rtt_ms) / 1000;
    var share = farShare(a.ha, C);
    var p50Run, p95RunS;
    if (share && a.rtt_ms) {
      var farRunS = nearRunS + farExtraS;
      p50Run = item(
        fmt(nearRunS, 1) + " s near; " + fmt(farRunS, 1) + " s far",
        "docs",
        "near " + D.NEAR_SECONDS_PER_STEP + " s/step (bench); far + steps x " + D.ROUND_TRIPS_PER_STEP +
          " round trips x RTT (linear, measured)"
      );
      p95RunS = farRunS;
    } else {
      p50Run = item(fmt(nearRunS, 1) + " s", "measured", D.NEAR_SECONDS_PER_STEP + " s per step (bench, near node)");
      p95RunS = nearRunS;
    }
    var p95Run = item(
      fmt(p95RunS, 1) + " s",
      "docs",
      "far node value when a far share exists; else near"
    );

    // Headroom and the binding constraint.
    // The user limit is flat within each measured range (4-12 vCPU small profile, 8-16 standard install).
    var uiLimit = uiSupportedUsers(a.vcpu, D);
    var uiUtil = uiLimit ? a.users / uiLimit : Infinity;
    var utils = {};
    utils["CPU"] = cpuUtil / D.CPU_TARGET_UTILISATION;
    utils["RAM"] = ramUtil / D.RAM_TARGET_UTILISATION;
    utils["UI users (5% error rule)"] = uiUtil;
    utils["run latency (p95 vs SLA)"] = p95RunS / a.sla_run_p95_s;
    var bindingKey = null;
    Object.keys(utils).forEach(function (k) {
      if (bindingKey === null || utils[k] > utils[bindingKey]) bindingKey = k;
    });
    var binding = bindingKey + " (" + pct(utils[bindingKey], 0) + " of its target limit)";

    var headroom = {
      CPU: item(
        signedPct(1 - cpuUtil / D.CPU_TARGET_UTILISATION, 0) + " to the " + pct(D.CPU_TARGET_UTILISATION, 0) +
          " target",
        "model",
        "CPU limit"
      ),
      RAM: item(fmt(a.ram_gb - usedMb / 1024, 1) + " GB free", "measured", "RAM at the bench figure"),
      "UI users": item(
        fmt(uiLimit, 0) + " users supported (" + a.users + " now)",
        a.vcpu >= 4 && a.vcpu <= 32 ? "measured" : "model",
        standard
          ? D.UI_SUPPORTED_USERS_STANDARD + " planning limit, standard install (flat across 8 to 32 vCPU: " +
              "php-fpm and PostgreSQL bind first)"
          : "15 planning limit, small profile (flat across 4 to 12 vCPU)"
      ),
      "DB partition fill": item(
        fmt(monthsToFill, 0) + " months to fill at this growth",
        "model",
        "pgsql partition over monthly growth"
      ),
    };

    if (demand / a.vcpu > 1) {
      warnings.push("CPU demand exceeds the vCPU count: the box is saturated.");
    }
    if (a.users > 15 && a.vcpu <= 6) {
      warnings.push("Above 15 users at 6 vCPU the bench failed the 5% error rule.");
    }
    if (a.users > D.UI_SUPPORTED_USERS_STANDARD && standard) {
      warnings.push(
        "Above " + D.UI_SUPPORTED_USERS_STANDARD + " analysts more vCPU does not help on the standard tunables " +
          "(8 to 32 vCPU measured the same, and 48 or 64 php-fpm workers did worse): add nodes, not cores."
      );
    }
    if (a.rtt_ms && share === 0) {
      warnings.push("RTT is set but the box is single-node: it has no far node, so RTT does not apply.");
    }
    if (!a.elasticsearch) {
      warnings.push("Elasticsearch off: global search and the FortiAI knowledge base are off.");
    }
    if (ramFit > a.ram_gb) {
      warnings.push("RAM " + a.ram_gb + " GB is below the " + ramFit + " GB this workload needs.");
    }
    if (a.vcpu < D.GUIDE_MIN_VCPU || a.ram_gb < D.GUIDE_MIN_RAM_GB || a.disk_floor_gb < D.GUIDE_MIN_DISK_GB) {
      warnings.push(
        "Below the FortiSOAR 8.0.1 guide minimum (" + D.GUIDE_MIN_VCPU + " vCPU, " + D.GUIDE_MIN_RAM_GB +
          " GB RAM, " + D.GUIDE_MIN_DISK_GB +
          " GB disk, the partition table total; the guide text says 500 GB / 1 TB): the guide lists masked " +
          "Elasticsearch data, restricted audit logs and failing services. Lab and small-profile use only."
      );
    }

    // Settings: tune_size.size() on the same workload.
    var alertsPerHour = a.alerts_per_day / 24;
    var playbooksPerAlert = a.alerts_per_day ? runs / a.alerts_per_day : 4;
    var base = sizeSettings(
      {
        alertsPerHour: alertsPerHour,
        playbooksPerAlert: playbooksPerAlert,
        users: a.users,
        playbookSeconds: nearRunS,
        elasticsearch: a.elasticsearch,
      },
      C
    );
    // The advanced model already states these; the size() base repeats them with its own inputs.
    var dup = function (w) {
      if (standard && (w.indexOf("Workload is outside") === 0 || w.indexOf("Above 10 users") === 0)) return true;
      return w.indexOf("Elasticsearch off") === 0 || w.indexOf("RAM ") === 0 || w.indexOf("Fortinet") >= 0;
    };
    if (standard) {
      var perHour = a.alerts_per_day / 24;
      if (perHour > D.MEASURED_ALERTS_PER_HOUR_STANDARD) {
        warnings.push(num0(perHour) + " alerts an hour is above the " + num0(D.MEASURED_ALERTS_PER_HOUR_STANDARD) +
          " an hour measured; the CPU figure is extrapolated.");
      }
      var runsHour = perHour * a.playbooks_per_alert;
      if (a.users > D.COMBINED_MEASURED_ANALYSTS && runsHour >= D.COMBINED_MEASURED_ALERTS_PER_HOUR) {
        warnings.push(a.users + " analysts with " + num0(runsHour) + " playbook runs an hour is beyond the measured combination (" +
          D.COMBINED_MEASURED_ANALYSTS + " analysts with " + num0(D.COMBINED_MEASURED_ALERTS_PER_HOUR) +
          " runs an hour on 8 vCPU reached 5% errors); confirm with tune bench.");
      }
    }
    warnings = warnings.concat(base.warnings.filter(function (w) { return !dup(w); }));

    var numbers = {
      demand: demand,
      cpuUtil: cpuUtil,
      usedMb: usedMb,
      ramFit: ramFit,
      ramUtil: ramUtil,
      diskTotal: diskTotal,
      dbGb: pgGb,
      p50UiMs: p50UiMs,
      nearRunS: nearRunS,
      p95RunS: p95RunS,
      monthsToFill: monthsToFill,
      growthGbMonth: growthGbMonth,
      uiLimit: uiLimit,
    };
    return {
      cpu: cpu,
      ram: ram,
      disk: disk,
      growth: growth,
      partitions: partitions,
      p50Ui: p50Ui,
      p95Ui: p95Ui,
      p50Run: p50Run,
      p95Run: p95Run,
      headroom: headroom,
      binding: binding,
      bindingKey: bindingKey,
      utils: utils,
      settings: a.vcpu >= D.STANDARD_MIN_VCPU ? standardFloor(base.settings, a.ram_gb, D) : base.settings,
      warnings: warnings,
      numbers: numbers,
    };
  }
  function num0(x) { return Math.round(x).toLocaleString("en-US"); }

  // Smallest box (vCPU first, then RAM) that keeps every limit within target and fits the RAM need.
  // Disk is not a model input: the disk needed is returned for the box disk to be set to.
  function fits(r, v, g) {
    var keys = ["CPU", "RAM", "run latency (p95 vs SLA)"];
    // More cores do not add analysts on the standard install: the analyst limit decides the box only below it.
    if (v < r.stdMin) keys.push("UI users (5% error rule)");
    for (var i = 0; i < keys.length; i++) if (r.utils[keys[i]] > 1) return false;
    return r.numbers.ramFit <= g;
  }
  function recommend(a, C) {
    var L = C.data.BOX_LADDER;
    for (var i = 0; i < L.length; i++) {
      var r = calc(Object.assign({}, a, { vcpu: L[i][0], ram_gb: L[i][1] }), C);
      r.stdMin = C.data.STANDARD_MIN_VCPU;
      r.a = a;
      r.D = C.data;
      if (fits(r, L[i][0], L[i][1])) return { vcpu: L[i][0], ram_gb: L[i][1], disk_gb: r.numbers.diskTotal, result: r };
    }
    return null;
  }
  // Mirrors tune_model.why_above: what a box at floor cannot hold, each with its number.
  function whyAbove(a, C, floor) {
    var D = C.data;
    var r = calc(Object.assign({}, a, { vcpu: floor.vcpu, ram_gb: floor.ram_gb }), C);
    var n = r.numbers, u = r.utils, out = [];
    if (u["CPU"] > 1) {
      out.push("CPU: the workload needs " + n.demand.toFixed(1) + " vCPU on average; " + floor.vcpu + " vCPU at the " +
        Math.round(D.CPU_TARGET_UTILISATION * 100) + "% target gives " + (floor.vcpu * D.CPU_TARGET_UTILISATION).toFixed(1));
    }
    if (u["RAM"] > 1 || n.ramFit > floor.ram_gb) out.push("RAM: needs " + n.ramFit + " GB; the box has " + floor.ram_gb + " GB");
    if (u["run latency (p95 vs SLA)"] > 1) {
      out.push("playbook p95 " + n.p95RunS.toFixed(0) + " s is over the " + a.sla_run_p95_s.toFixed(0) + " s target");
    }
    if (floor.vcpu < D.STANDARD_MIN_VCPU && u["UI users (5% error rule)"] > 1) {
      out.push("analysts: " + a.users + " is over the " + uiSupportedUsers(floor.vcpu, D) + " measured on this box");
    }
    return out;
  }

  // Lab disk: the measured use of a lab box plus growth over retention (alerts and playbook logs), with no
  // guide partitions and no headroom. Floored by the caller at the Lab size's disk.
  function labDiskGb(a, C) {
    var runs = runsPerDay(a);
    var mb = a.alerts_per_day * C.data.MB_PER_ALERT * a.alert_days +
      (a.incidents_per_day || 0) * 2 * C.data.MB_PER_ALERT * a.alert_days +
      runs * C.data.RUN_LOG_KB * a.log_days / 1024;
    return C.data.LAB_CURRENT_USE_GB + mb / 1024;
  }

  // Reasons one box cannot serve this workload, from the measured envelope E = {analysts, alerts_per_hour}.
  // Empty when the workload is inside what the bench measured on one box.
  function envelopeReasons(a, E) {
    var out = [];
    if (a.users > E.analysts) {
      out.push(a.users + " analysts is more than the " + E.analysts + " measured on one box");
    }
    var perHour = a.alerts_per_day / 24;
    if (perHour > E.alerts_per_hour) {
      out.push(Math.round(perHour) + " alerts an hour is above the " + E.alerts_per_hour +
        " an hour measured on one box (3 steps)");
    }
    return out;
  }

  // The box the answer recommends: the smallest that keeps every limit within target (recommend), never
  // below floor = {vcpu, ram_gb, disk_gb, disk_model}. When no box fits, the fallback box (the largest
  // size) is returned with beyond = true. Production passes the guide minimum with disk_model
  // true: disk is at least what the guide model needs. Lab or demo passes disk_model false: disk is
  // max(lab disk from measured use and growth, the Lab size's disk). need_gb is the guide model's figure.
  function chooseBox(a, C, floor, fallback) {
    var rec = recommend(a, C);
    var need = calc(Object.assign({}, a, { disk_floor_gb: 0 }), C).numbers.diskTotal;
    var why = whyAbove(a, C, floor);
    if (!rec) {
      return { vcpu: fallback.vcpu, ram_gb: fallback.ram_gb, disk_gb: fallback.disk_gb, need_gb: need,
        floored: false, beyond: true, why: why };
    }
    var vcpu = Math.max(rec.vcpu, floor.vcpu);
    var ram = Math.max(rec.ram_gb, floor.ram_gb);
    var disk = floor.disk_model
      ? Math.max(need, floor.disk_gb)
      : Math.max(Math.ceil(labDiskGb(a, C)), floor.disk_gb);
    return {
      vcpu: vcpu,
      ram_gb: ram,
      disk_gb: disk,
      need_gb: need,
      floored: vcpu !== rec.vcpu || ram !== rec.ram_gb,
      beyond: false,
      why: vcpu !== floor.vcpu || ram !== floor.ram_gb ? why : []
    };
  }

  return {
    calc: calc,
    uiSupportedUsers: uiSupportedUsers,
    recommend: recommend,
    chooseBox: chooseBox,
    envelopeReasons: envelopeReasons,
    sizeSettings: sizeSettings,
    pyStr: pv
  };
});
