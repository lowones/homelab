// Checks for web/calc.js with made-up records. Run with any JS shell, e.g. on a Mac:
//   /System/Library/Frameworks/JavaScriptCore.framework/Versions/A/Helpers/jsc tests/test_calc.js
// (from the food/ folder). The numbers match MyFitnessPal's for the same inputs (Dec 2026).
load("web/calc.js");
var fails = 0;
function ok(name, cond, extra) { print((cond ? "ok   " : "FAIL ") + name + (cond ? "" : "  " + extra)); if (!cond) fails++; }
function entry(id, day, meal, kind, v) {
  return { kind: "entry", id: id, data: { id: id, day: day, meal: meal, kind: kind, time: day + "T12:00:00Z", name: meal,
    servingLabel: "", quantity: 1, nutrients: { values: v } } };
}
var recs = [
  entry("a", "2026-12-05", "Breakfast", "imported", { kcal: 400, carb: 108, fiber: 0, fat: 0, prot: 0 }),
  entry("b", "2026-12-05", "Morning Snack", "imported", { kcal: 2907.3, carb: 437.8, fiber: 10.2, fat: 109.9, prot: 59.4 }),
  entry("c", "2026-12-06", "Lunch", "food", { kcal: 200, carb: 30, fiber: 8, fat: 5, prot: 10 }),
  entry("d", "2026-12-04", "Lunch", "quick", { kcal: 100 }),
  { kind: "entry", id: "gone", deleted: true, data: null },
  { kind: "activity", id: "2026-12-04", data: { importedKcal: 243 } },
  { kind: "activity", id: "2026-12-05", data: { importedKcal: 625 } },
  { kind: "activity", id: "2026-12-06", data: { steps: 10000 } },
  { kind: "weighin", id: "w1", data: { id: "w1", day: "2026-12-01", pounds: 187 } },
  { kind: "setting", id: "goals", data: { goal: 1690 } },
];
var s = Calc.build(recs);
ok("goal 12-04 = 1690 + 243", Math.round(Calc.goal(s, "2026-12-04")) === 1933);
ok("goal 12-05 = 2315", Math.round(Calc.goal(s, "2026-12-05")) === 2315);
var g = Calc.macroGoals(s, "2026-12-05");
ok("macros 289/77/116", Math.round(g.carbs) === 289 && Math.round(g.fat) === 77 && Math.round(g.protein) === 116, JSON.stringify(g));
ok("food 12-05 = 3307", Math.round(Calc.sum(Calc.entries(s, "2026-12-05")).kcal) === 3307);
ok("imported carbs kept (546)", Math.round(Calc.carbs(s, "2026-12-05")) === 546);
ok("logged food net carbs = carbs - fiber", Calc.carbs(s, "2026-12-06") === 22);
s.goals.netCarbs = false;
ok("total carbs when net is off", Calc.carbs(s, "2026-12-06") === 30);
s.goals.netCarbs = true;
ok("steps scaled by weight", Math.abs(Calc.activityKcal(s, "2026-12-06") - 10000 * 0.018 * 187 / 170) < 1e-9);
ok("streak: 1301 at its day", Calc.streak(s, "2026-12-05") === 1301);
ok("streak: +1 next logged day", Calc.streak(s, "2026-12-06") === 1302);
ok("streak: today unlogged keeps it", Calc.streak(s, "2026-12-07") === 1302);
ok("streak: a gap breaks it", Calc.streak(s, "2026-12-08") === 0);
ok("deleted records skipped", Object.keys(s.byDay).length === 3);
ok("amount text", Calc.amountText({ kind: "food", quantity: 1.5, servingLabel: "1 cup" }) === "1.5 × 1 cup" &&
   Calc.amountText({ kind: "food", quantity: 120, servingLabel: "g" }) === "120 g" && Calc.amountText({ kind: "imported" }) === "MyFitnessPal total");
ok("text", Calc.text("fat", 3.25) === "3.3 g" && Calc.text("na", 1926.7) === "1927 mg" && Calc.text("ca", 71.3) === "5%" && Calc.text("fe", null) === "—");
ok("week starts Sunday", Calc.week("2026-12-09")[0] === "2026-12-06" && Calc.week("2026-12-06")[6] === "2026-12-12");
ok("addDays across months and leap day", Calc.addDays("2026-12-01", -1) === "2026-11-30" && Calc.addDays("2024-02-28", 1) === "2024-02-29");
// Serving options like the app's Food.options: label serving first, USDA servings, "g" last.
var f = { id: "usda:1", name: "Egg", per100g: { values: { kcal: 143, prot: 12.6 } }, servings: [{ label: "1 large", grams: 50 }, { label: "bad", grams: 0 }] };
var o = Calc.options(f);
ok("options: servings then g", o.map(function (x) { return x.label; }).join("|") === "1 large|g");
ok("options: 1 large = 71.5 cal", Math.abs(o[0].values.kcal - 71.5) < 1e-9 && Math.abs(o[1].values.kcal - 1.43) < 1e-9);
var bar = { id: "custom:b", name: "Bar", perServing: { values: { kcal: 200 } }, servingLabel: "1 bar", servings: [] };
ok("options: label serving", Calc.options(bar)[0].label === "1 bar" && Calc.options(bar).length === 1);
ok("subtitle", Calc.subtitle(f) === "72 cal, 1 large" && Calc.subtitle({ per100g: { values: { kcal: 52 } }, servings: [], brand: "X" }) === "X · 52 cal per 100 g");
ok("ids for the phone", /^[0-9A-F]{8}-[0-9A-F]{4}-4[0-9A-F]{3}-[89AB][0-9A-F]{3}-[0-9A-F]{12}$/.test(Calc.newId()));
ok("time without fraction", /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/.test(Calc.isoNow()), Calc.isoNow());
var gr = Calc.goalRecord({ goal: 1600.4, carbPct: 45 });
ok("goal record has every field", gr.goal === 1600 && gr.carbPct === 45 && gr.fatPct === 30 && gr.streakCount === 1301 && gr.netCarbs === true && gr.startDay === "");
s.byDay["2026-12-06"][0].foodID = "usda:1"; s.foods["usda:1"] = f;
ok("recents", Calc.recents(s, 5).length === 1 && Calc.recents(s, 5)[0].id === "usda:1");

// GoatOverlord: Apple Health's active energy, at the credit percent; MyFitnessPal's import still wins.
var h = Calc.build([{ kind: "activity", id: "2026-12-07", data: { steps: 9000, healthKcal: 400 } },
                    { kind: "activity", id: "2026-12-08", data: { importedKcal: 300, healthKcal: 400 } },
                    { kind: "setting", id: "goals", data: { goal: 2000, healthCredit: 75 } }]);
ok("health energy at its credit", Calc.activityKcal(h, "2026-12-07") === 300 && Calc.goal(h, "2026-12-07") === 2300);
ok("import beats health", Calc.activityKcal(h, "2026-12-08") === 300);
delete h.goals.healthCredit;
ok("credit defaults to 100", Calc.activityKcal(h, "2026-12-07") === 400);

print(fails ? "\n" + fails + " failed" : "\nall ok");
