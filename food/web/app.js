// Food diary web page: the BatBelt Calories records (Diary, Progress, Reports), editing, food search, a CSV download.
// Loads GET /v1/export once, then saves and pulls with POST /v1/sync from its cursor, like the phone (newest change
// wins). The token is kept in this browser. Math lives in calc.js.
(function () {
  "use strict";
  var C = Calc;
  var main = document.getElementById("main");
  var S = null;                     // built state
  var R = {};                       // "kind/id" -> record, as the server has it
  var cursor = 0;
  var view = { tab: "diary", day: C.today(), wRange: 1, rRange: 0 };

  function store(k, v) {
    try { if (v === undefined) return localStorage.getItem(k); if (v === null) localStorage.removeItem(k); else localStorage.setItem(k, v); } catch (e) { return null; }
  }
  function esc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]; }); }
  function int(v) { return Math.round(v || 0).toLocaleString(); }
  function lb(v) { return (Math.round(v * 10) / 10).toFixed(1); }
  function title(day) {
    var t = C.today();
    if (day === t) return "Today";
    if (day === C.addDays(t, -1)) return "Yesterday";
    if (day === C.addDays(t, 1)) return "Tomorrow";
    var d = C.dateOf(day), same = d.getFullYear() === new Date().getFullYear();
    return d.toLocaleDateString(undefined, same ? { weekday: "short", month: "short", day: "numeric" } : { month: "short", day: "numeric", year: "numeric" });
  }
  function bar(v, goal, thin) {
    var f = goal > 0 ? v / goal : 0;
    return '<div class="gbar' + (f > 1 ? " over" : "") + (thin ? " thin" : "") + '"><i style="width:' + Math.min(100, Math.max(0, f * 100)).toFixed(1) + '%"></i></div>';
  }
  function macroLine(c, f, p) { return C.carbShort(S) + " " + int(c) + " · F " + int(f) + " · P " + int(p); }

  // ---------- data ----------

  function load() {
    var tok = store("foodToken");
    if (!tok) return login();
    main.innerHTML = '<p class="sub">Loading…</p>';
    fetch("v1/export", { headers: { Authorization: "Bearer " + tok } }).then(function (r) {
      if (r.status === 401) { store("foodToken", null); return login("That token was not accepted."); }
      if (!r.ok) throw new Error("The server answered " + r.status);
      return r.json().then(function (j) {
        R = {};
        j.records.forEach(function (x) { R[x.kind + "/" + x.id] = x; });
        cursor = j.cursor || 0;
        rebuild();
      });
    }).catch(function (e) { main.innerHTML = '<div class="card err">' + esc(e.message) + ' <button class="btn" id="retry">Try again</button></div>'; document.getElementById("retry").onclick = load; });
  }

  function login(msg) {
    document.getElementById("tabs").innerHTML = "";
    main.innerHTML = '<div class="card login"><h2>Food diary</h2><p>Paste your food token (from the text).</p>' +
      '<form id="lf"><input id="tok" type="password" autocomplete="off" placeholder="Token"><button class="btn" type="submit">Open</button></form>' +
      (msg ? '<p class="err">' + esc(msg) + "</p>" : "") + "</div>";
    document.getElementById("lf").onsubmit = function (e) {
      e.preventDefault();
      var t = document.getElementById("tok").value.trim();
      if (t) { store("foodToken", t); load(); }
    };
  }

  function rebuild() { S = C.build(Object.keys(R).map(function (k) { return R[k]; })); route(); }

  function put(x) { if (x.deleted) delete R[x.kind + "/" + x.id]; else R[x.kind + "/" + x.id] = x; }

  /// Saves changes [{kind, id, data}|{kind, id, deleted: true}] and pulls anything newer. Returns a promise.
  function write(changes) {
    var now = Date.now() / 1000;
    changes = changes.map(function (c) { return { kind: c.kind, id: c.id, updated: now, deleted: !!c.deleted, data: c.deleted ? null : c.data }; });
    return sync(changes).then(function () { closeSheet(); rebuild(); }, function (e) { alert2(e.message); });
  }

  function sync(changes) {
    return fetch("v1/sync", {
      method: "POST", headers: { Authorization: "Bearer " + store("foodToken"), "Content-Type": "application/json" },
      body: JSON.stringify({ cursor: cursor, changes: changes || [] }),
    }).then(function (r) {
      if (r.status === 401) { store("foodToken", null); login("That token was not accepted."); throw new Error("Signed out"); }
      if (!r.ok) throw new Error("Not saved: the server answered " + r.status);
      return r.json();
    }).then(function (j) {
      (changes || []).forEach(put);
      j.changes.forEach(put);                       // includes the server's copy of anything it turned down
      cursor = j.cursor;
      if (j.more) return sync([]);
    });
  }

  function pull() { sync([]).then(rebuild, function (e) { alert2(e.message); }); }

  function alert2(msg) {
    var el = document.getElementById("sheetErr") || main;
    var p = document.createElement("p");
    p.className = "err"; p.textContent = msg;
    el.prepend(p);
  }

  // ---------- routing ----------

  function route() {
    var h = location.hash.replace(/^#/, "").split("/");
    view.tab = ["diary", "progress", "reports"].indexOf(h[0]) >= 0 ? h[0] : "diary";
    if (view.tab === "diary" && /^\d{4}-\d{2}-\d{2}$/.test(h[1] || "")) view.day = h[1];
    tabs();
    var gb = document.getElementById("menu");
    gb.hidden = false; gb.textContent = "Goals"; gb.onclick = goalsSheet;
    if (view.tab === "diary") diary();
    else if (view.tab === "progress") progress();
    else reports();
    footer();
  }
  function go(tab, day) { location.hash = tab + (day ? "/" + day : ""); }
  window.addEventListener("hashchange", function () { if (S) route(); });

  function tabs() {
    var el = document.getElementById("tabs");
    el.innerHTML = ["diary", "progress", "reports"].map(function (t) {
      return '<button data-t="' + t + '" class="' + (view.tab === t ? "on" : "") + '">' + t[0].toUpperCase() + t.slice(1) + "</button>";
    }).join("");
    el.querySelectorAll("button").forEach(function (b) { b.onclick = function () { go(b.dataset.t, b.dataset.t === "diary" ? view.day : null); }; });
  }

  function footer() {
    var f = document.createElement("div");
    f.className = "card";
    f.innerHTML = '<button class="btn plain" id="csv">Download diary (CSV)</button> <button class="btn plain" id="reload">Get phone changes</button> <button class="btn plain" id="out">Sign out</button>' +
      '<p class="sub">Changes here reach the phone when it next opens or syncs. Phone changes show here after it syncs.</p>';
    main.appendChild(f);
    document.getElementById("csv").onclick = csv;
    document.getElementById("reload").onclick = pull;
    document.getElementById("out").onclick = function () { store("foodToken", null); S = null; document.getElementById("menu").hidden = true; login(); };
  }

  // ---------- diary ----------

  function diary() {
    var day = view.day, food = C.sum(C.entries(S, day)), goal = C.goal(S, day), act = C.activityKcal(S, day);
    var left = goal - (food.kcal || 0), a = S.activity[day] || {}, mg = C.macroGoals(S, day);
    var h = '<div class="daynav"><button class="icon" id="prev">‹</button><h2>' + esc(title(day)) + '</h2>' +
      '<input type="date" id="pick" value="' + day + '"><button class="icon" id="next">›</button>' +
      (day !== C.today() ? '<button class="btn" id="tod">Today</button>' : "") + "</div>";

    h += '<div class="card"><div class="week">';
    C.week(day).forEach(function (d) {
      var cls = (d === day ? "on " : "") + (d === C.today() ? "today " : "") + (C.logged(S, d) ? "done" : "");
      h += '<button class="' + cls + '" data-d="' + d + '"><span class="sub">' + C.dateOf(d).toLocaleDateString(undefined, { weekday: "narrow" }) +
        '</span><span class="dot">' + (C.logged(S, d) ? "✓" : C.dateOf(d).getDate()) + "</span></button>";
    });
    h += '<div class="flame' + (C.logged(S, C.today()) ? "" : " off") + '">🔥<br>' + C.streak(S).toLocaleString() + "</div></div>";
    h += '<div class="row"><b>Calories</b><span class="r big">' + int(food.kcal) + ' <span class="sub">/ ' + int(goal) + "</span></span></div>" + bar(food.kcal, goal);
    h += '<div class="row" style="border:0"><b class="' + (left < 0 ? "bad" : "") + '">' + int(Math.abs(left)) + (left < 0 ? " over" : " remaining") + '</b><span class="sub">Base ' +
      int(S.goals.goal) + " + " + (a.importedKcal != null ? "exercise" : a.healthKcal != null ? "Apple Health" : "steps") + " " + int(act) + (a.steps != null ? " · " + int(a.steps) + " steps" : "") + "</span></div></div>";

    h += '<div class="card macros">' + [[C.carbLabel(S), C.carbs(S, day), mg.carbs], ["Fat", food.fat, mg.fat], ["Protein", food.prot, mg.protein]].map(function (m) {
      return '<div><div class="sub">' + m[0] + '</div><div class="num"><b>' + int(m[1]) + "</b> / " + int(m[2]) + " g</div>" + bar(m[1], m[2], true) + "</div>";
    }).join("") + "</div>";

    C.MEALS.forEach(function (meal) {
      var list = C.entries(S, day, meal), t = C.sum(list);
      var nc = list.reduce(function (s, e) { return s + C.carbsShown(S, e); }, 0);
      h += '<div class="card meal"><h2><span>' + meal + "</span>" + (list.length ? '<span class="num">' + macroLine(nc, t.fat, t.prot) + " · <b>" + int(t.kcal) + "</b></span>" : "") + "</h2>";
      list.forEach(function (e) {
        h += '<div class="row tap" data-e="' + esc(e.id) + '"><div class="l"><div class="name">' + esc(e.name) + '</div><div class="sub">' +
          esc([e.brand, C.amountText(e)].filter(Boolean).join(" · ")) + '</div><div class="sub num">' +
          macroLine(C.carbsShown(S, e), C.n(e, "fat"), C.n(e, "prot")) + '</div></div><div class="r">' + int(C.n(e, "kcal")) + "</div></div>";
      });
      var y = C.entries(S, C.addDays(day, -1), meal).length;
      h += '<div class="acts"><button class="btn plain" data-add="' + meal + '">+ Add food</button><button class="btn plain" data-quick="' + meal + '">Quick add</button>' +
        (y ? '<button class="btn plain" data-copy="' + meal + '">Copy from yesterday (' + y + ")</button>" : "") + "</div></div>";
    });

    var w = C.weighIn(S, day);
    h += '<div class="card"><h2>Weight</h2>' + (w ? '<div class="row tap" id="wedit"><span class="num">' + lb(w.pounds) + ' lb</span><span class="sub">Edit</span></div>'
      : '<button class="btn plain" id="wadd">+ Weigh in</button>') + "</div>";
    h += '<div class="card"><details><summary>All nutrients</summary>' + nutrientTable(food) + "</details></div>";
    main.innerHTML = h;

    function to(d) { go("diary", d); }
    document.getElementById("prev").onclick = function () { to(C.addDays(day, -1)); };
    document.getElementById("next").onclick = function () { to(C.addDays(day, 1)); };
    document.getElementById("pick").onchange = function (e) { if (e.target.value) to(e.target.value); };
    var t = document.getElementById("tod"); if (t) t.onclick = function () { to(C.today()); };
    main.querySelectorAll(".week button").forEach(function (b) { b.onclick = function () { to(b.dataset.d); }; });
    var byId = {};
    (S.byDay[day] || []).forEach(function (e) { byId[e.id] = e; });
    main.querySelectorAll("[data-e]").forEach(function (r) { r.onclick = function () { entrySheet(byId[r.dataset.e]); }; });
    main.querySelectorAll("[data-add]").forEach(function (b) { b.onclick = function () { addFoodSheet(day, b.dataset.add); }; });
    main.querySelectorAll("[data-quick]").forEach(function (b) { b.onclick = function () { quickSheet(null, day, b.dataset.quick); }; });
    main.querySelectorAll("[data-copy]").forEach(function (b) { b.onclick = function () { copyYesterday(day, b.dataset.copy); }; });
    var we = document.getElementById("wedit"); if (we) we.onclick = function () { weighSheet(w, day); };
    var wa = document.getElementById("wadd"); if (wa) wa.onclick = function () { weighSheet(null, day); };
  }

  function nutrientTable(n) {
    return "<table>" + C.INFO.map(function (i) {
      var v = n[i.key], pct = !i.percentOnly && i.dv && v != null ? Math.round(v / i.dv * 100) + "%" : "";
      return '<tr><td class="' + (i.indent ? "ind" : "") + '">' + i.label + '</td><td class="r">' + C.text(i.key, v) + '</td><td class="r sub" style="width:48px">' + pct + "</td></tr>";
    }).join("") + "</table>";
  }

  // ---------- progress ----------

  var W_RANGES = [["1 mo", 30], ["3 mo", 90], ["1 yr", 365], ["All", 100000]];

  function progress() {
    var all = S.weighIns, from = C.addDays(C.today(), -W_RANGES[view.wRange][1]);
    var shown = all.filter(function (w) { return w.day >= from; }), gw = S.goals.goalWeight || 0;
    var last = all[all.length - 1];
    var h = '<div class="card"><h2>Weight</h2>';
    if (last) {
      h += '<div class="row"><span>Now</span><span class="r">' + lb(last.pounds) + " lb · " + esc(title(last.day)) + "</span></div>";
      if (gw > 0) {
        var d = last.pounds - gw;
        h += '<div class="row"><span>Goal ' + lb(gw) + ' lb</span><span class="r">' + (Math.abs(d) < 0.05 ? "reached" : lb(Math.abs(d)) + " lb " + (d > 0 ? "to lose" : "to gain")) + "</span></div>";
      }
    }
    h += '<div class="seg" id="wr">' + W_RANGES.map(function (r, i) { return '<button data-i="' + i + '" class="' + (i === view.wRange ? "on" : "") + '">' + r[0] + "</button>"; }).join("") + "</div>";
    h += shown.length >= 2 ? weightChart(shown, gw) + '<p class="sub">Dots are weigh-ins; the line is the 7-day average' + (gw > 0 ? "; dashed is the goal" : "") + ".</p>"
      : '<p class="sub">Not enough weigh-ins in this range.</p>';
    h += "</div>";

    h += '<div class="card"><h2>Change</h2>';
    var rows = [];
    if (S.goals.startDay) rows.push(["Since " + title(S.goals.startDay), C.change(S, S.goals.startDay)]);
    [["1 month", 30], ["3 months", 91], ["1 year", 365]].forEach(function (r) { rows.push([r[0], C.change(S, C.addDays(C.today(), -r[1]))]); });
    if (all.length >= 2) rows.push(["All time (since " + title(all[0].day) + ")", last.pounds - all[0].pounds]);
    rows.forEach(function (r) {
      if (r[1] == null) return;
      h += '<div class="row"><span>' + esc(r[0]) + '</span><span class="r ' + (r[1] <= 0 ? "good" : "bad") + '">' + (r[1] > 0 ? "+" : "") + lb(r[1]) + " lb</span></div>";
    });
    h += "</div>";

    function count(n) { var c = 0; for (var i = 0; i < n; i++) if (C.logged(S, C.addDays(C.today(), -i))) c++; return c; }
    h += '<div class="card"><h2>Logging</h2><div class="row"><span>Streak</span><span class="r">' + C.streak(S).toLocaleString() + ' days</span></div>' +
      '<div class="row"><span>Last 30 days</span><span class="r">' + count(30) + ' of 30</span></div>' +
      '<div class="row"><span>Last year</span><span class="r">' + count(365) + " of 365</span></div></div>";

    var recent = all.slice().reverse().slice(0, 200);
    h += '<div class="card"><h2><span>Weigh-ins</span><button class="btn plain" id="wnew">+ Weigh in</button></h2>' + recent.map(function (w, i) {
      return '<div class="row tap" data-w="' + i + '"><span>' + esc(title(w.day)) + '</span><span class="r">' + lb(w.pounds) + " lb</span></div>";
    }).join("") + "</div>";
    main.innerHTML = h;
    main.querySelectorAll("#wr button").forEach(function (b) { b.onclick = function () { view.wRange = +b.dataset.i; route(); }; });
    document.getElementById("wnew").onclick = function () { weighSheet(C.weighIn(S, C.today()), C.today()); };
    main.querySelectorAll("[data-w]").forEach(function (r) { r.onclick = function () { var w = recent[+r.dataset.w]; weighSheet(w, w.day); }; });
  }

  /// Drawn at the width it is shown, so labels stay readable on a phone.
  function chartWidth() { return Math.round(Math.min(700, Math.max(300, main.clientWidth - 64))); }

  function weightChart(list, gw) {
    var W = chartWidth(), H = 230, L = 40, R = 10, T = 10, B = 24;
    var xs = list.map(function (w) { return C.dateOf(w.day).getTime(); });
    var tr = C.trend(S, list);
    var vals = list.map(function (w) { return w.pounds; }).concat(gw > 0 ? [gw] : []);
    var lo = Math.floor(Math.min.apply(null, vals) - 1), hi = Math.ceil(Math.max.apply(null, vals) + 1);
    var x0 = xs[0], x1 = Math.max(xs[xs.length - 1], x0 + 1);
    function x(t) { return L + (t - x0) / (x1 - x0) * (W - L - R); }
    function y(v) { return T + (hi - v) / (hi - lo) * (H - T - B); }
    var s = '<svg viewBox="0 0 ' + W + " " + H + '" role="img" aria-label="Weight chart">';
    [lo, (lo + hi) / 2, hi].forEach(function (v) {
      s += '<line x1="' + L + '" x2="' + (W - R) + '" y1="' + y(v) + '" y2="' + y(v) + '" stroke="var(--line)"/><text x="' + (L - 6) + '" y="' + (y(v) + 4) + '" text-anchor="end">' + Math.round(v) + "</text>";
    });
    if (gw > 0) s += '<line x1="' + L + '" x2="' + (W - R) + '" y1="' + y(gw) + '" y2="' + y(gw) + '" stroke="var(--good)" stroke-dasharray="5 4"/>';
    list.forEach(function (w, i) { s += '<circle cx="' + x(xs[i]).toFixed(1) + '" cy="' + y(w.pounds).toFixed(1) + '" r="3" fill="var(--muted)" opacity=".7"/>'; });
    s += '<polyline fill="none" stroke="var(--trend)" stroke-width="2" points="' + tr.map(function (p, i) { return x(xs[i]).toFixed(1) + "," + y(p.lb).toFixed(1); }).join(" ") + '"/>';
    s += '<text x="' + L + '" y="' + (H - 6) + '">' + esc(title(list[0].day)) + '</text><text x="' + (W - R) + '" y="' + (H - 6) + '" text-anchor="end">' + esc(title(list[list.length - 1].day)) + "</text>";
    return s + "</svg>";
  }

  // ---------- reports ----------

  var R_RANGES = [["Week", 7], ["Month", 30], ["Year", 365]];

  function reports() {
    var n = R_RANGES[view.rRange][1], days = [];
    for (var i = n - 1; i >= 0; i--) {
      var d = C.addDays(C.today(), -i), list = C.entries(S, d);
      days.push({ day: d, food: C.sum(list), carbs: C.carbs(S, d), goal: C.goal(S, d), logged: list.length > 0 });
    }
    var logged = days.filter(function (d) { return d.logged; });
    var h = '<div class="card"><div class="seg" id="rr">' + R_RANGES.map(function (r, i) { return '<button data-i="' + i + '" class="' + (i === view.rRange ? "on" : "") + '">' + r[0] + "</button>"; }).join("") + "</div>";
    h += reportChart(days) + '<p class="sub">' + (view.rRange === 2 ? "Weekly averages of logged days; the dashed line is the goal." : "Bars are calories eaten; the dashed line is the day's goal.") + "</p></div>";
    if (!logged.length) {
      h += '<div class="card sub">Nothing logged in this range.</div>';
    } else {
      var c = logged.length, avg = {}, tot = C.sum(logged.map(function (d) { return { nutrients: { values: d.food } }; }));
      for (var k in tot) avg[k] = tot[k] / c;
      var g = logged.reduce(function (a, d) { return a + d.goal; }, 0) / c, nc = logged.reduce(function (a, d) { return a + d.carbs; }, 0) / c;
      var rows = [["Calories", avg.kcal, g, ""], [C.carbLabel(S), nc, g * S.goals.carbPct / 400, " g"], ["Fat", avg.fat, g * S.goals.fatPct / 900, " g"], ["Protein", avg.prot, g * S.goals.protPct / 400, " g"]];
      h += '<div class="card"><h2>Daily average, ' + c + " logged days</h2>" + rows.map(function (r) {
        return '<div class="row" style="padding-bottom:0"><span>' + r[0] + '</span><span class="r">' + int(r[1]) + " / " + int(r[2]) + r[3] + "</span></div>" + bar(r[1], r[2], true);
      }).join("") + ["fiber", "sugar", "na", "sat"].map(function (k) {
        var i = C.INFO.find(function (x) { return x.key === k; }), v = avg[k];
        return '<div class="row"><span>' + i.label + '</span><span class="r">' + C.text(k, v) + (i.dv && v != null ? ' <span class="sub">' + Math.round(v / i.dv * 100) + "%</span>" : "") + "</span></div>";
      }).join("") + '<details><summary>All nutrients</summary>' + nutrientTable(avg) + "</details></div>";
      var under = logged.filter(function (d) { return (d.food.kcal || 0) <= d.goal; }).length;
      var hi = logged.reduce(function (a, d) { return (d.food.kcal || 0) > (a.food.kcal || 0) ? d : a; });
      var lo = logged.reduce(function (a, d) { return (d.food.kcal || 0) < (a.food.kcal || 0) ? d : a; });
      h += '<div class="card"><h2>Days</h2>' + [["Logged", c + " of " + n], ["Under goal", under], ["Over goal", c - under],
        ["Highest", '<a href="#diary/' + hi.day + '">' + int(hi.food.kcal) + " · " + esc(title(hi.day)) + "</a>"],
        ["Lowest", '<a href="#diary/' + lo.day + '">' + int(lo.food.kcal) + " · " + esc(title(lo.day)) + "</a>"]].map(function (r) {
        return '<div class="row"><span>' + r[0] + '</span><span class="r">' + r[1] + "</span></div>";
      }).join("") + "</div>";
    }
    main.innerHTML = h;
    main.querySelectorAll("#rr button").forEach(function (b) { b.onclick = function () { view.rRange = +b.dataset.i; route(); }; });
  }

  function reportChart(days) {
    var bars = [];
    if (view.rRange === 2) {
      for (var s0 = 0; s0 < days.length; s0 += 7) {
        var wk = days.slice(s0, s0 + 7).filter(function (d) { return d.logged; });
        if (!wk.length) continue;
        bars.push({ day: wk[0].day, eaten: wk.reduce(function (a, d) { return a + (d.food.kcal || 0); }, 0) / wk.length, goal: wk.reduce(function (a, d) { return a + d.goal; }, 0) / wk.length });
      }
    } else {
      days.forEach(function (d) { if (d.logged) bars.push({ day: d.day, eaten: d.food.kcal || 0, goal: d.goal }); });
    }
    if (!bars.length) return '<p class="sub">No data.</p>';
    var W = chartWidth(), H = 220, L = 44, R = 10, T = 10, B = 24, slots = view.rRange === 2 ? Math.ceil(days.length / 7) : days.length;
    var first = C.dateOf(days[0].day).getTime(), step = (view.rRange === 2 ? 7 : 1) * 86400000;
    var hi = Math.max.apply(null, bars.map(function (b) { return Math.max(b.eaten, b.goal); })) * 1.08;
    var bw = (W - L - R) / slots;
    function x(day) { return L + Math.round((C.dateOf(day).getTime() - first) / step) * bw; }
    function y(v) { return T + (1 - v / hi) * (H - T - B); }
    var s = '<svg viewBox="0 0 ' + W + " " + H + '" role="img" aria-label="Calories chart">';
    [0, hi / 2, hi].forEach(function (v) {
      s += '<line x1="' + L + '" x2="' + (W - R) + '" y1="' + y(v) + '" y2="' + y(v) + '" stroke="var(--line)"/><text x="' + (L - 6) + '" y="' + (y(v) + 4) + '" text-anchor="end">' + int(v) + "</text>";
    });
    bars.forEach(function (b) {
      s += '<rect x="' + (x(b.day) + bw * 0.12).toFixed(1) + '" y="' + y(b.eaten).toFixed(1) + '" width="' + (bw * 0.76).toFixed(1) + '" height="' + (H - B - y(b.eaten)).toFixed(1) +
        '" rx="2" fill="' + (b.eaten > b.goal ? "var(--bad)" : "var(--good)") + '" opacity=".85"><title>' + esc(title(b.day)) + ": " + int(b.eaten) + " / " + int(b.goal) + "</title></rect>";
    });
    s += '<polyline fill="none" stroke="var(--text)" stroke-opacity=".6" stroke-dasharray="4 3" stroke-width="1.5" points="' + bars.map(function (b) { return (x(b.day) + bw / 2).toFixed(1) + "," + y(b.goal).toFixed(1); }).join(" ") + '"/>';
    s += '<text x="' + L + '" y="' + (H - 6) + '">' + esc(title(days[0].day)) + '</text><text x="' + (W - R) + '" y="' + (H - 6) + '" text-anchor="end">' + esc(title(days[days.length - 1].day)) + "</text>";
    return s + "</svg>";
  }

  // ---------- CSV ----------

  function csv() {
    var keys = C.INFO.map(function (i) { return i.key; });
    var head = ["Date", "Meal", "Time", "Food", "Brand", "Amount"].concat(C.INFO.map(function (i) { return i.label + (i.unit ? " (" + i.unit + ")" : ""); }));
    var lines = [head];
    Object.keys(S.byDay).sort().forEach(function (d) {
      C.MEALS.forEach(function (m) {
        C.entries(S, d, m).forEach(function (e) {
          lines.push([d, m, e.time ? new Date(e.time).toTimeString().slice(0, 5) : "", e.name, e.brand || "", C.amountText(e)].concat(keys.map(function (k) {
            var v = e.nutrients && e.nutrients.values ? e.nutrients.values[k] : null;
            return v == null ? "" : Math.round(v * 100) / 100;
          })));
        });
      });
    });
    var text = lines.map(function (r) { return r.map(function (v) { v = String(v); return /[",\n]/.test(v) ? '"' + v.replace(/"/g, '""') + '"' : v; }).join(","); }).join("\n");
    var a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([text], { type: "text/csv" }));
    a.download = "food-diary-" + C.today() + ".csv";
    document.body.appendChild(a); a.click(); a.remove();
  }

  // ---------- editing sheets ----------

  var sheet = null;

  function openSheet(titleText, html) {
    closeSheet();
    sheet = document.createElement("div");
    sheet.className = "veil";
    sheet.innerHTML = '<div class="sheet" role="dialog" aria-label="' + esc(titleText) + '"><div class="shead"><b>' + esc(titleText) +
      '</b><button class="btn plain" id="sclose">Close</button></div><div id="sheetErr"></div><div id="sbody">' + html + "</div></div>";
    document.body.appendChild(sheet);
    document.body.classList.add("locked");
    sheet.onclick = function (e) { if (e.target === sheet) closeSheet(); };
    document.getElementById("sclose").onclick = closeSheet;
    return document.getElementById("sbody");
  }
  function closeSheet() { if (sheet) { sheet.remove(); sheet = null; document.body.classList.remove("locked"); } }
  document.addEventListener("keydown", function (e) { if (e.key === "Escape") closeSheet(); });

  function mealSelect(id, meal) {
    return '<select id="' + id + '">' + C.MEALS.map(function (m) { return "<option" + (m === meal ? " selected" : "") + ">" + m + "</option>"; }).join("") + "</select>";
  }
  function field(label, inner) { return '<label class="field"><span>' + label + "</span>" + inner + "</label>"; }
  function val(id) { return document.getElementById(id).value; }
  function numVal(id) { var v = parseFloat(String(val(id)).replace(",", ".")); return isFinite(v) ? v : null; }

  /// A delete button that asks for a second tap.
  function twoTap(btn, label, action) {
    var armed = false;
    btn.onclick = function () {
      if (armed) return action();
      armed = true; btn.textContent = "Tap again to " + label.toLowerCase();
      setTimeout(function () { armed = false; btn.textContent = label; }, 4000);
    };
  }

  // Goals
  function goalsSheet() {
    var g = C.goalRecord(S.goals);
    var b = openSheet("Goals",
      field("Base calories", '<input id="gGoal" type="number" step="10" min="800" max="6000" value="' + g.goal + '">') +
      field("Calories per step", '<input id="gStep" type="number" step="0.001" min="0.005" max="0.06" value="' + g.perStep + '">') +
      '<p class="sub" id="gToday"></p>' +
      field(C.carbLabel(S) + " %", '<input id="gC" type="number" step="5" min="0" max="100" value="' + g.carbPct + '">') +
      field("Fat %", '<input id="gF" type="number" step="5" min="0" max="100" value="' + g.fatPct + '">') +
      field("Protein %", '<input id="gP" type="number" step="5" min="0" max="100" value="' + g.protPct + '">') +
      '<label class="field"><span>Net carbs (carbs − fiber)</span><input id="gNet" type="checkbox"' + (g.netCarbs ? " checked" : "") + "></label>" +
      '<p class="sub" id="gSum"></p>' +
      field("Goal weight (lb)", '<input id="gW" type="number" step="0.1" placeholder="None" value="' + (g.goalWeight > 0 ? g.goalWeight : "") + '">') +
      field("Start date", '<input id="gStart" type="date" value="' + esc(g.startDay) + '">') +
      '<p class="sub">Leave the start date empty for none. Macros are a percent of the day\'s goal, steps included.</p>' +
      '<div class="acts"><button class="btn primary" id="gSave">Save</button></div>');
    function upd() {
      var base = numVal("gGoal") || 0, t = C.today(), goal = base + C.activityKcal(S, t);
      var c = numVal("gC") || 0, f = numVal("gF") || 0, p = numVal("gP") || 0;
      document.getElementById("gToday").textContent = "Today: " + int(base) + " + steps " + int(C.activityKcal(S, t)) + " = " + int(goal);
      document.getElementById("gSum").innerHTML = (c + f + p !== 100 ? '<span class="err">Adds up to ' + (c + f + p) + "%, not 100%.</span> " : "") +
        "Today: " + int(goal * c / 400) + " / " + int(goal * f / 900) + " / " + int(goal * p / 400) + " g";
    }
    b.querySelectorAll("input").forEach(function (i) { i.oninput = upd; });
    upd();
    document.getElementById("gSave").onclick = function () {
      var base = numVal("gGoal");
      if (!(base >= 800 && base <= 6000)) return alert2("Base calories must be 800 to 6000.");
      var n = Object.assign({}, g, {
        goal: Math.round(base), perStep: numVal("gStep") || g.perStep, carbPct: Math.round(numVal("gC") || 0),
        fatPct: Math.round(numVal("gF") || 0), protPct: Math.round(numVal("gP") || 0), netCarbs: document.getElementById("gNet").checked,
        goalWeight: numVal("gW") || 0, startDay: val("gStart") || "",
      });
      write([{ kind: "setting", id: "goals", data: C.goalRecord(n) }]);
    };
  }

  // Weigh-ins: one per day
  function weighSheet(w, day) {
    var last = S.weighIns[S.weighIns.length - 1];
    var b = openSheet(w ? "Edit weigh-in" : "Weigh in",
      field("Weight (lb)", '<input id="wLb" type="number" step="0.1" inputmode="decimal" placeholder="' + (last ? lb(last.pounds) : "") + '" value="' + (w ? lb(w.pounds) : "") + '">') +
      field("Date", '<input id="wDay" type="date" max="' + C.today() + '" value="' + (w ? w.day : day) + '">') +
      '<p class="sub" id="wNote"></p><div class="acts"><button class="btn primary" id="wSave">Save</button>' +
      (w ? '<button class="btn danger" id="wDel">Delete</button>' : "") + "</div>");
    function note() {
      var o = C.weighIn(S, val("wDay"));
      document.getElementById("wNote").textContent = o && (!w || o.id !== w.id) ? "Replaces " + lb(o.pounds) + " lb on that day." : "";
    }
    document.getElementById("wDay").oninput = note; note();
    setTimeout(function () { document.getElementById("wLb").focus(); }, 50);
    document.getElementById("wSave").onclick = function () {
      var p = numVal("wLb"), d = val("wDay");
      if (!(p > 50 && p < 700) || !d) return alert2("Enter a weight between 50 and 700 lb and a date.");
      var rec = { id: w ? w.id : C.newId(), day: d, pounds: Math.round(p * 10) / 10 };
      var ch = S.weighIns.filter(function (o) { return o.day === d && o.id !== rec.id; }).map(function (o) { return { kind: "weighin", id: o.id, deleted: true }; });
      ch.push({ kind: "weighin", id: rec.id, data: rec });
      write(ch);
    };
    if (w) twoTap(document.getElementById("wDel"), "Delete", function () { write([{ kind: "weighin", id: w.id, deleted: true }]); });
  }

  // Diary entries
  function entrySheet(e) {
    var f = e.kind === "food" && e.foodID ? S.foods[e.foodID] : null;
    if (f) foodSheet(f, e.day, e.meal, e);
    else quickSheet(e, e.day, e.meal);
  }

  function quickSheet(e, day, meal) {
    var v = (e && e.nutrients && e.nutrients.values) || {};
    function num(k) { return v[k] == null ? "" : Math.round(v[k]); }
    var b = openSheet(e ? "Edit entry" : "Quick add",
      (e && e.kind === "imported" ? '<p class="sub">A MyFitnessPal meal total from the import.</p>' : "") +
      (e && e.kind !== "quick" && e.kind !== "imported" ? '<p class="sub">' + esc(e.name) + " (its food is not saved, so only the numbers can change).</p>" : "") +
      field("Calories", '<input id="qK" type="number" inputmode="decimal" value="' + num("kcal") + '">') +
      field("Protein (g)", '<input id="qP" type="number" inputmode="decimal" value="' + num("prot") + '">') +
      field("Carbs (g)", '<input id="qC" type="number" inputmode="decimal" value="' + num("carb") + '">') +
      field("Fat (g)", '<input id="qF" type="number" inputmode="decimal" value="' + num("fat") + '">') +
      field("Meal", mealSelect("qMeal", meal)) + field("Date", '<input id="qDay" type="date" value="' + (e ? e.day : day) + '">') +
      '<div class="acts"><button class="btn primary" id="qSave">' + (e ? "Save" : "Add") + "</button>" +
      (e ? '<button class="btn danger" id="qDel">Delete</button>' : "") + "</div>");
    setTimeout(function () { document.getElementById("qK").focus(); }, 50);
    document.getElementById("qSave").onclick = function () {
      var k = numVal("qK");
      if (k == null) return alert2("Enter calories.");
      var vals = Object.assign({}, v, { kcal: k });
      [["prot", "qP"], ["carb", "qC"], ["fat", "qF"]].forEach(function (p) { var x = numVal(p[1]); if (x == null) delete vals[p[0]]; else vals[p[0]] = x; });
      var rec = e ? Object.assign({}, e, { meal: val("qMeal"), day: val("qDay") || e.day, nutrients: { values: vals } })
        : { id: C.newId(), day: val("qDay") || day, meal: val("qMeal"), time: C.isoNow(), kind: "quick", name: "Quick add",
            servingLabel: "", quantity: 1, nutrients: { values: vals } };
      write([{ kind: "entry", id: rec.id, data: rec }]);
    };
    if (e) twoTap(document.getElementById("qDel"), "Delete", function () { write([{ kind: "entry", id: e.id, deleted: true }]); });
  }

  function foodSheet(food, day, meal, e) {
    var opts = C.options(food);
    if (!opts.length) return alert2("This food has no nutrition values.");
    var start = (e && opts.find(function (o) { return o.label === e.servingLabel; })) || opts[0];
    var q = e ? e.quantity : (start.label === "g" ? 100 : 1);
    var fav = !!S.favorites[food.id];
    var b = openSheet(e ? "Edit entry" : "Add food",
      '<div class="fhead"><div><b>' + esc(food.name) + "</b>" + (food.brand ? '<div class="sub">' + esc(food.brand) + "</div>" : "") +
      (food.barcode ? '<div class="sub">Barcode ' + esc(food.barcode) + "</div>" : "") + '</div><button class="btn plain star" id="fFav">' + (fav ? "★" : "☆") + "</button></div>" +
      field("Serving", '<select id="fOpt">' + opts.map(function (o, i) { return '<option value="' + i + '"' + (o === start ? " selected" : "") + ">" + esc(o.label) + "</option>"; }).join("") + "</select>") +
      field('<span id="fQl">Servings</span>', '<input id="fQ" type="number" step="any" min="0" inputmode="decimal" value="' + q + '">') +
      '<div class="chips" id="fChips"></div>' +
      field("Meal", mealSelect("fMeal", meal)) + field("Date", '<input id="fDay" type="date" value="' + (e ? e.day : day) + '">') +
      '<div class="fsum"><span class="big" id="fK"></span> <span class="sub">calories</span><div class="sub num" id="fM"></div></div>' +
      '<details><summary>Nutrition</summary><div id="fN"></div></details>' +
      '<div class="acts"><button class="btn primary" id="fSave">' + (e ? "Save" : "Log") + "</button>" +
      (e ? '<button class="btn danger" id="fDel">Delete</button>' : "") + "</div>");
    function opt() { return opts[+val("fOpt")]; }
    function qty() { var x = numVal("fQ"); return x > 0 && x < 100000 ? x : null; }
    function chips() {
      var g = opt().label === "g", list = g ? [50, 100, 150, 200, 250] : [0.5, 1, 1.5, 2, 3];
      document.getElementById("fQl").textContent = g ? "Grams" : "Servings";
      document.getElementById("fChips").innerHTML = list.map(function (x) { return '<button class="chip" data-q="' + x + '">' + (g ? x + " g" : x) + "</button>"; }).join("");
      b.querySelectorAll("[data-q]").forEach(function (c) { c.onclick = function () { document.getElementById("fQ").value = c.dataset.q; upd(); }; });
    }
    function amount() { return C.scale(opt().values, qty() || 0); }
    function upd() {
      var a = amount(), fake = { kind: "food", nutrients: { values: a } };
      document.getElementById("fK").textContent = int(a.kcal);
      document.getElementById("fM").textContent = macroLine(C.carbsShown(S, fake), a.fat, a.prot);
      document.getElementById("fN").innerHTML = nutrientTable(a);
    }
    document.getElementById("fOpt").onchange = function () {
      var g = opt().label === "g", cur = qty();
      if (g && (cur == null || cur <= 10)) document.getElementById("fQ").value = 100;
      else if (!g && cur >= 10) document.getElementById("fQ").value = 1;
      chips(); upd();
    };
    document.getElementById("fQ").oninput = upd;
    chips(); upd();
    document.getElementById("fFav").onclick = function () {
      fav = !fav;
      var ch = [{ kind: "favorite", id: food.id, data: {}, deleted: !fav }];
      if (fav && !S.foods[food.id]) ch.push({ kind: "food", id: food.id, data: food });
      sync(ch.map(function (c) { return { kind: c.kind, id: c.id, updated: Date.now() / 1000, deleted: !!c.deleted, data: c.deleted ? null : c.data }; }))
        .then(function () { document.getElementById("fFav").textContent = fav ? "★" : "☆"; S = C.build(Object.keys(R).map(function (k) { return R[k]; })); },
              function (err) { alert2(err.message); });
    };
    document.getElementById("fSave").onclick = function () {
      var q2 = qty(), o = opt();
      if (q2 == null) return alert2("Enter an amount.");
      var base = { day: val("fDay") || day, meal: val("fMeal"), servingLabel: o.label, quantity: q2, nutrients: { values: C.scale(o.values, q2) } };
      var rec = e ? Object.assign({}, e, base) : Object.assign({ id: C.newId(), time: C.isoNow(), kind: "food", foodID: food.id, name: food.name, brand: food.brand || null }, base);
      var ch = [{ kind: "entry", id: rec.id, data: rec }];
      if (JSON.stringify(S.foods[food.id]) !== JSON.stringify(food)) ch.unshift({ kind: "food", id: food.id, data: food });
      write(ch);
    };
    if (e) twoTap(document.getElementById("fDel"), "Delete", function () { write([{ kind: "entry", id: e.id, deleted: true }]); });
  }

  // Add food: search saved foods, the built-in basics and USDA branded; recents before typing.
  function addFoodSheet(day, meal) {
    var b = openSheet("Add food · " + meal,
      '<input id="aQ" type="search" placeholder="Search foods" autocomplete="off">' +
      '<div class="acts"><button class="btn plain" id="aQuick">Quick add calories</button></div><div id="aRes"></div>');
    var seq = 0, found = [];
    function list(titleText, foods, note) {
      if (!foods.length && !note) return "";
      var start = found.length;
      found = found.concat(foods);
      return '<h3 class="sub">' + titleText + "</h3>" + (note ? '<p class="sub">' + esc(note) + "</p>" : "") + foods.map(function (f, i) {
        return '<div class="row tap" data-f="' + (start + i) + '"><div class="l"><div class="name">' + esc(f.name) + '</div><div class="sub">' + esc(C.subtitle(f)) + "</div></div></div>";
      }).join("");
    }
    function bind() { b.querySelectorAll("[data-f]").forEach(function (r) { r.onclick = function () { foodSheet(found[+r.dataset.f], day, meal); }; }); }
    function recent() {
      found = [];
      var favs = Object.keys(S.favorites).map(function (id) { return S.foods[id]; }).filter(Boolean);
      document.getElementById("aRes").innerHTML = list("Favorites", favs) + list("Recent", C.recents(S, 30)) ||
        '<p class="sub">Type to search.</p>';
      bind();
    }
    function search(q) {
      var my = ++seq;
      if (!q.trim()) return recent();
      document.getElementById("aRes").innerHTML = '<p class="sub">Searching…</p>';
      var get = function (branded) {
        return fetch("v1/foods/search?branded=" + branded + "&q=" + encodeURIComponent(q), { headers: { Authorization: "Bearer " + store("foodToken") } })
          .then(function (r) { if (!r.ok) throw new Error("Search failed: " + r.status); return r.json(); });
      };
      var first = null;
      function show(j, branded) {
        if (my !== seq) return;
        found = [];
        var h = list("Saved", j.saved) + list("Basics (USDA)", j.builtin) + (branded ? list("Branded (USDA)", branded.branded, branded.note) : '<p class="sub">Looking up branded foods…</p>');
        document.getElementById("aRes").innerHTML = h || '<p class="sub">Nothing found.</p>';
        bind();
      }
      get(0).then(function (j) { first = j; show(j, null); }, function (e) { if (my === seq) document.getElementById("aRes").innerHTML = '<p class="err">' + esc(e.message) + "</p>"; });
      get(1).then(function (j) { show(first || j, j); }, function () { if (first) show(first, { branded: [], note: "Branded search failed." }); });
    }
    var t = null;
    document.getElementById("aQ").oninput = function (e) { clearTimeout(t); t = setTimeout(function () { search(e.target.value); }, 350); };
    document.getElementById("aQuick").onclick = function () { quickSheet(null, day, meal); };
    recent();
    setTimeout(function () { document.getElementById("aQ").focus(); }, 50);
  }

  function copyYesterday(day, meal) {
    var from = C.entries(S, C.addDays(day, -1), meal);
    write(from.map(function (e) {
      var rec = Object.assign({}, e, { id: C.newId(), day: day, time: C.isoNow() });
      if (rec.kind === "imported") rec.kind = "quick";        // a copy is not part of the import (re-importing would drop it)
      return { kind: "entry", id: rec.id, data: rec };
    }));
  }

  load();
})();
