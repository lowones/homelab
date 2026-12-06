// The diary math, kept the same as BatBelt's Calories (CalorieStore.swift, Nutrients.swift, CalorieModels.swift).
// If one changes, change the other. A plain script (no modules) so the page and the jsc test both load it.
var Calc = (function () {
  "use strict";

  var INFO = [
    ["kcal", "Calories", "", null, false, false],
    ["fat", "Total Fat", "g", 78, false, false],
    ["sat", "Saturated", "g", 20, false, true],
    ["poly", "Polyunsaturated", "g", null, false, true],
    ["mono", "Monounsaturated", "g", null, false, true],
    ["trans", "Trans", "g", null, false, true],
    ["chol", "Cholesterol", "mg", 300, false, false],
    ["na", "Sodium", "mg", 2300, false, false],
    ["k", "Potassium", "mg", 4700, false, false],
    ["carb", "Total Carbs", "g", 275, false, false],
    ["fiber", "Dietary Fiber", "g", 28, false, true],
    ["sugar", "Sugars", "g", null, false, true],
    ["prot", "Protein", "g", 50, false, false],
    ["vitA", "Vitamin A", "µg", 900, true, false],
    ["vitC", "Vitamin C", "mg", 90, true, false],
    ["ca", "Calcium", "mg", 1300, true, false],
    ["fe", "Iron", "mg", 18, true, false],
  ].map(function (r) {
    return { key: r[0], label: r[1], unit: r[2], dv: r[3], percentOnly: r[4], indent: r[5] };
  });

  var MEALS = ["Breakfast", "Morning Snack", "Lunch", "Afternoon Snack", "Dinner", "Evening Snack"];

  var DEFAULT_GOALS = {
    goal: 1690, perStep: 0.018, carbPct: 50, fatPct: 30, protPct: 20, netCarbs: true,
    goalWeight: 0, startDay: "", streakDay: "2026-12-05", streakCount: 1301, healthCredit: 100,
  };
  var REFERENCE_POUNDS = 170;

  // Day keys are local yyyy-MM-dd, as on the phone.
  function pad(n) { return (n < 10 ? "0" : "") + n; }
  function dayKey(d) { return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()); }
  function dateOf(key) { var p = key.split("-"); return new Date(+p[0], +p[1] - 1, +p[2]); }
  function addDays(key, n) { var d = dateOf(key); d.setDate(d.getDate() + n); return dayKey(d); }
  function today() { return dayKey(new Date()); }

  /// Records from /v1/export into the shapes the views use.
  function build(records) {
    var s = { byDay: {}, foods: {}, favorites: {}, weighIns: [], activity: {}, goals: Object.assign({}, DEFAULT_GOALS) };
    records.forEach(function (r) {
      if (r.deleted || r.data == null) return;
      var d = r.data;
      if (r.kind === "entry") (s.byDay[d.day] = s.byDay[d.day] || []).push(d);
      else if (r.kind === "food") s.foods[r.id] = d;
      else if (r.kind === "favorite") s.favorites[r.id] = true;
      else if (r.kind === "weighin") s.weighIns.push(d);
      else if (r.kind === "activity") s.activity[r.id] = d;
      else if (r.kind === "setting" && r.id === "goals") Object.assign(s.goals, d);
    });
    s.weighIns.sort(function (a, b) { return a.day < b.day ? -1 : a.day > b.day ? 1 : 0; });
    return s;
  }

  function n(e, k) { var v = e.nutrients && e.nutrients.values ? e.nutrients.values[k] : undefined; return v == null ? 0 : v; }

  function entries(s, day, meal) {
    var list = s.byDay[day] || [];
    if (meal) list = list.filter(function (e) { return e.meal === meal; });
    return list.slice().sort(function (a, b) { return a.time < b.time ? -1 : a.time > b.time ? 1 : 0; });
  }

  /// Sum of nutrients; a key nobody had stays missing.
  function sum(list) {
    var out = {};
    list.forEach(function (e) {
      var v = (e.nutrients && e.nutrients.values) || {};
      for (var k in v) out[k] = (out[k] || 0) + v[k];
    });
    return out;
  }

  /// Net carbs subtract fiber, except on MyFitnessPal's imported totals (its export already has the number it shows).
  function carbsShown(s, e) {
    if (!s.goals.netCarbs || e.kind === "imported") return n(e, "carb");
    return Math.max(0, n(e, "carb") - n(e, "fiber"));
  }

  function carbs(s, day) { return entries(s, day).reduce(function (a, e) { return a + carbsShown(s, e); }, 0); }

  function pounds(s, day) {
    var w = null;
    s.weighIns.forEach(function (x) { if (x.day <= day) w = x; });
    return w ? w.pounds : null;
  }

  function weighIn(s, day) { return s.weighIns.find(function (w) { return w.day === day; }) || null; }

  function activityKcal(s, day) {
    var a = s.activity[day];
    if (!a) return 0;
    if (a.importedKcal != null) return a.importedKcal;
    if (a.healthKcal != null) return a.healthKcal * (s.goals.healthCredit == null ? 100 : s.goals.healthCredit) / 100;
    if (a.steps == null) return 0;
    var lb = pounds(s, day) || REFERENCE_POUNDS;
    return a.steps * s.goals.perStep * lb / REFERENCE_POUNDS;
  }

  function goal(s, day) { return s.goals.goal + activityKcal(s, day); }

  function macroGoals(s, day) {
    var g = goal(s, day);
    return { carbs: g * s.goals.carbPct / 400, fat: g * s.goals.fatPct / 900, protein: g * s.goals.protPct / 400 };
  }

  function logged(s, day) { return (s.byDay[day] || []).length > 0; }

  /// Days in a row with something logged; MyFitnessPal's count carries over at its day; today without an entry yet
  /// does not break it.
  function streak(s, now) {
    var anchor = s.goals.streakDay, base = s.goals.streakCount, day = now || today(), count = 0;
    if (!logged(s, day) && day > anchor) day = addDays(day, -1);
    while (day > anchor) {
      if (!logged(s, day)) return count;
      count += 1;
      day = addDays(day, -1);
    }
    return count + base;
  }

  function carbLabel(s) { return s.goals.netCarbs ? "Net carbs" : "Carbs"; }
  function carbShort(s) { return s.goals.netCarbs ? "NC" : "C"; }

  function fmtQty(q) { return q === Math.round(q) ? String(q) : String(Math.round(q * 100) / 100); }

  function amountText(e) {
    if (e.kind !== "food") return e.kind === "quick" ? "Quick add" : "MyFitnessPal total";
    var q = fmtQty(e.quantity);
    return e.servingLabel === "g" ? q + " g" : q + " × " + e.servingLabel;
  }

  /// "12 g", "430 mg", "15%" (vitamins), "—" when unknown.
  function text(key, v) {
    var i = INFO.find(function (x) { return x.key === key; });
    if (v == null || !i) return "—";
    if (key === "kcal") return String(Math.round(v));
    if (i.percentOnly && i.dv) return Math.round(v / i.dv * 100) + "%";
    var amt = v < 10 && i.unit === "g" ? v.toFixed(1) : String(Math.round(v));
    return amt + " " + i.unit;
  }

  /// The week (Sunday first) holding a day.
  function week(day) {
    var d = dateOf(day), start = addDays(day, -d.getDay()), out = [];
    for (var i = 0; i < 7; i++) out.push(addDays(start, i));
    return out;
  }

  /// Latest weight minus the last weigh-in on or before `day` (or the first after it).
  function change(s, day) {
    var w = s.weighIns;
    if (w.length < 2) return null;
    var last = w[w.length - 1], then = null;
    w.forEach(function (x) { if (x.day <= day) then = x; });
    if (!then) then = w.find(function (x) { return x.day >= day; });
    if (!then || then === last) return null;
    return last.pounds - then.pounds;
  }

  /// 7-day average at each weigh-in.
  function trend(s, list) {
    return list.map(function (w) {
      var lo = addDays(w.day, -6);
      var win = s.weighIns.filter(function (x) { return x.day >= lo && x.day <= w.day; });
      return { day: w.day, lb: win.reduce(function (a, x) { return a + x.pounds; }, 0) / win.length };
    });
  }

  function scale(values, f) {
    var out = {};
    for (var k in values || {}) out[k] = values[k] * f;
    return out;
  }

  /// The ways to measure a food, the label serving first, "g" last (CalorieModels.swift Food.options).
  /// Each: {label, values} for one of it.
  function options(food) {
    var out = [];
    if (food.perServing) out.push({ label: food.servingLabel || "1 serving", values: food.perServing.values || {} });
    if (food.per100g) {
      (food.servings || []).forEach(function (sv) {
        if (!(sv.grams > 0) || out.some(function (o) { return o.label === sv.label; })) return;
        out.push({ label: sv.label, values: scale(food.per100g.values, sv.grams / 100) });
      });
      out.push({ label: "g", values: scale(food.per100g.values, 0.01) });
    }
    return out;
  }

  function subtitle(food) {
    var o = options(food)[0], first = null;
    if (o) first = o.label === "g" ? Math.round((o.values.kcal || 0) * 100) + " cal per 100 g" : Math.round(o.values.kcal || 0) + " cal, " + o.label;
    return [food.brand, first].filter(Boolean).join(" · ");
  }

  /// Foods logged lately, newest first, each once.
  function recents(s, limit) {
    var seen = {}, out = [], all = [];
    Object.keys(s.byDay).forEach(function (d) { all = all.concat(s.byDay[d]); });
    all.sort(function (a, b) { return a.time < b.time ? 1 : a.time > b.time ? -1 : 0; });
    for (var i = 0; i < all.length && out.length < (limit || 40); i++) {
      var id = all[i].foodID;
      if (!id || seen[id] || !s.foods[id]) continue;
      seen[id] = true;
      out.push(s.foods[id]);
    }
    return out;
  }

  /// What the phone expects: an upper-case UUID, and ISO 8601 times without fractions.
  function newId() {
    if (typeof crypto !== "undefined" && crypto.randomUUID) return crypto.randomUUID().toUpperCase();
    return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, function (c) {
      var r = Math.random() * 16 | 0; return (c === "x" ? r : (r & 3 | 8)).toString(16);
    }).toUpperCase();
  }
  function isoNow() { return new Date().toISOString().replace(/\.\d{3}Z$/, "Z"); }

  /// All goal fields, as the phone's GoalSettings needs every one.
  function goalRecord(g) {
    var d = DEFAULT_GOALS, v = function (k) { return g[k] == null ? d[k] : g[k]; };
    return {
      goal: Math.round(v("goal")), perStep: +v("perStep"), carbPct: Math.round(v("carbPct")), fatPct: Math.round(v("fatPct")),
      protPct: Math.round(v("protPct")), netCarbs: !!v("netCarbs"), goalWeight: +v("goalWeight") || 0, startDay: v("startDay") || "",
      streakDay: v("streakDay"), streakCount: Math.round(v("streakCount")), healthCredit: Math.round(v("healthCredit")),
    };
  }

  return {
    scale: scale, options: options, subtitle: subtitle, recents: recents, newId: newId, isoNow: isoNow, goalRecord: goalRecord,
    INFO: INFO, MEALS: MEALS, DEFAULT_GOALS: DEFAULT_GOALS, dayKey: dayKey, dateOf: dateOf, addDays: addDays,
    today: today, build: build, entries: entries, sum: sum, carbsShown: carbsShown, carbs: carbs, pounds: pounds,
    weighIn: weighIn, activityKcal: activityKcal, goal: goal, macroGoals: macroGoals, logged: logged, streak: streak,
    carbLabel: carbLabel, carbShort: carbShort, amountText: amountText, text: text, week: week, change: change,
    trend: trend, n: n,
  };
})();
if (typeof module !== "undefined") module.exports = Calc;
