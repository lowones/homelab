// Food diary web page: read-only views of the BatBelt Calories records (Diary, Progress, Reports) and a CSV download.
// Data comes from GET /v1/export with the token kept in this browser. Math lives in calc.js.
(function () {
  "use strict";
  var C = Calc;
  var main = document.getElementById("main");
  var S = null;                     // built state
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
      return r.json().then(function (j) { S = C.build(j.records); route(); });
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

  // ---------- routing ----------

  function route() {
    var h = location.hash.replace(/^#/, "").split("/");
    view.tab = ["diary", "progress", "reports"].indexOf(h[0]) >= 0 ? h[0] : "diary";
    if (view.tab === "diary" && /^\d{4}-\d{2}-\d{2}$/.test(h[1] || "")) view.day = h[1];
    tabs();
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
    f.innerHTML = '<button class="btn plain" id="csv">Download diary (CSV)</button> <button class="btn plain" id="reload">Reload</button> <button class="btn plain" id="out">Sign out</button>' +
      '<p class="sub">Read-only for now. Changes on the phone show here after it syncs; Reload to fetch them.</p>';
    main.appendChild(f);
    document.getElementById("csv").onclick = csv;
    document.getElementById("reload").onclick = load;
    document.getElementById("out").onclick = function () { store("foodToken", null); S = null; login(); };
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
      int(S.goals.goal) + " + " + (a.importedKcal != null ? "exercise" : "steps") + " " + int(act) + (a.steps != null ? " · " + int(a.steps) + " steps" : "") + "</span></div></div>";

    h += '<div class="card macros">' + [[C.carbLabel(S), C.carbs(S, day), mg.carbs], ["Fat", food.fat, mg.fat], ["Protein", food.prot, mg.protein]].map(function (m) {
      return '<div><div class="sub">' + m[0] + '</div><div class="num"><b>' + int(m[1]) + "</b> / " + int(m[2]) + " g</div>" + bar(m[1], m[2], true) + "</div>";
    }).join("") + "</div>";

    C.MEALS.forEach(function (meal) {
      var list = C.entries(S, day, meal), t = C.sum(list);
      var nc = list.reduce(function (s, e) { return s + C.carbsShown(S, e); }, 0);
      h += '<div class="card meal"><h2><span>' + meal + "</span>" + (list.length ? '<span class="num">' + macroLine(nc, t.fat, t.prot) + " · <b>" + int(t.kcal) + "</b></span>" : "") + "</h2>";
      if (!list.length) h += '<div class="sub">Nothing logged</div>';
      list.forEach(function (e) {
        h += '<div class="row"><div class="l"><div class="name">' + esc(e.name) + '</div><div class="sub">' +
          esc([e.brand, C.amountText(e)].filter(Boolean).join(" · ")) + '</div><div class="sub num">' +
          macroLine(C.carbsShown(S, e), C.n(e, "fat"), C.n(e, "prot")) + '</div></div><div class="r">' + int(C.n(e, "kcal")) + "</div></div>";
      });
      h += "</div>";
    });

    var w = C.weighIn(S, day);
    h += '<div class="card"><h2>Weight</h2>' + (w ? '<div class="num">' + lb(w.pounds) + " lb</div>" : '<div class="sub">No weigh-in this day</div>') + "</div>";
    h += '<div class="card"><details><summary>All nutrients</summary>' + nutrientTable(food) + "</details></div>";
    main.innerHTML = h;

    function to(d) { go("diary", d); }
    document.getElementById("prev").onclick = function () { to(C.addDays(day, -1)); };
    document.getElementById("next").onclick = function () { to(C.addDays(day, 1)); };
    document.getElementById("pick").onchange = function (e) { if (e.target.value) to(e.target.value); };
    var t = document.getElementById("tod"); if (t) t.onclick = function () { to(C.today()); };
    main.querySelectorAll(".week button").forEach(function (b) { b.onclick = function () { to(b.dataset.d); }; });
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

    h += '<div class="card"><h2>Weigh-ins</h2>' + all.slice().reverse().slice(0, 200).map(function (w) {
      return '<div class="row"><span>' + esc(title(w.day)) + '</span><span class="r">' + lb(w.pounds) + " lb</span></div>";
    }).join("") + "</div>";
    main.innerHTML = h;
    main.querySelectorAll("#wr button").forEach(function (b) { b.onclick = function () { view.wRange = +b.dataset.i; route(); }; });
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

  load();
})();
