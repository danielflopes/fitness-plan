import os, sys, json
from datetime import date
sys.path.insert(0, os.path.dirname(__file__))
import daily_insights as di


def test_clamp():
    n = di.clamp_nutrition({"kcal": [900, 5000], "protein_g": ["150", 140], "carbs_g": [10, 20], "fat_g": [60, 70]})
    assert n["kcal"] == [1500, 3000] and n["protein_g"] == [140, 150]
    assert n["carbs_g"] == [80, 80] and n["fat_g"] == [60, 70]


def test_parse_ok_and_fenced():
    payload = {"summary_md": "**A**\n- x", "nutrition": {"kcal": [1900, 2000], "protein_g": [140, 150],
               "carbs_g": [180, 200], "fat_g": [60, 70], "why": "ok"}}
    s, n = di.parse_ai_response("```json\n" + json.dumps(payload) + "\n```")
    assert s.startswith("**A**") and n["why"] == "ok"
    s, n = di.parse_ai_response("Aqui: " + json.dumps(payload))
    assert n["kcal"] == [1900, 2000]


def test_parse_bad():
    for bad in ["", "não é json", '{"summary_md": ""}', '{"summary_md":"x","nutrition":{"kcal":[1]}}']:
        try:
            di.parse_ai_response(bad)
        except ValueError:
            continue
        raise AssertionError(bad)


def test_measures():
    g = [{"date": 1700000000, "measures": [{"type": 1, "value": 7512, "unit": -2}, {"type": 6, "value": 205, "unit": -1}]}]
    r = di.parse_measures(g)
    assert r[0]["weight_kg"] == 75.12 and r[0]["fat_pct"] == 20.5


def test_training():
    w = {"sessions": [{"date": "2026-12-08", "exercises": {"a": {"sets": [{"w": "37,5"}, {"w": "30"}]}}},
                      {"date": "2026-12-11", "exercises": {"a": {"sets": [{"w": "40"}]}}}, {"bad": 1}]}
    t = di.summarize_training(w, today=date(2026, 12, 13), names={"a": "Ex A"})
    assert t["total_sessions_last_8_weeks"] == 2
    assert t["exercise_top_weight_trend"][0]["change_kg"] == 2.5
    assert di.summarize_training(None)["total_sessions_last_8_weeks"] == 0


def test_index_names():
    names = di.load_index_names()
    assert names["wD-0"] == "Barbell Bicep Curl"
    assert names["wB-2"] == "Leg Press"
    h = '<span class="ex-n">Foo &amp; Bar</span><input id="w-zz-1">'
    assert di.parse_index_names(h) == {"zz-1": "Foo & Bar"}  # ex-n fallback
    n = di.exercise_names({"custom": [{"key": "c1", "name": "Mine"}, {"key": "wD-0", "name": "Curl X"}]})
    assert n["c1"] == "Mine" and n["wD-0"] == "Curl X"


def test_unnamed_keys_dropped():
    w = {"sessions": [{"date": "2026-12-11", "exercises": {
        "zz-9": {"sets": [{"w": "40"}]}, "wD-0": {"sets": [{"w": "20"}]}}}]}
    t = di.summarize_training(w, today=date(2026, 12, 13), names=di.exercise_names(w))
    assert [e["exercise"] for e in t["exercise_top_weight_trend"]] == ["Barbell Bicep Curl"]
    assert "zz-9" not in json.dumps(t)


def test_parse_workouts():
    series = [
        {"category": 2, "startdate": 1765526400, "enddate": 1765528200, "date": "2025-12-12",
         "data": {"calories": 310.4, "hr_average": 150.2, "hr_max": 178, "intensity": 50, "effduration": 1700}},
        {"category": 999, "startdate": 1765440000, "enddate": 1765441800, "data": {}},
        {"category": 1, "date": "2025-12-10", "data": {"effduration": 600, "calories": 40}},
        {"bad": 1}, "x",
    ]
    r = di.parse_workouts(series)
    assert r[0] == {"date": "2025-12-12", "type": "Corrida", "minutes": 30, "kcal": 310,
                    "hr_avg": 150, "hr_max": 178, "intensity": 50}
    assert r[1]["type"] == "Treino #999" and r[1]["kcal"] == 0 and "hr_avg" not in r[1]
    assert r[2]["type"] == "Caminhada" and r[2]["minutes"] == 10
    assert di.parse_workouts(None) == []


def test_energy_and_balance():
    act = di.parse_activity([
        {"date": "2026-12-12", "steps": 8000, "calories": 500, "totalcalories": 2500},
        {"date": "2026-12-11", "steps": 6000, "calories": 300, "totalcalories": 2300},
        {"date": "2026-12-04", "steps": 4000, "calories": 200, "totalcalories": 2200},
        {"date": "2026-12-13", "steps": 100, "calories": 10, "totalcalories": 1800},  # today: excluded
        {"date": "bad"}, "x"])
    wk = [{"date": "2026-12-10", "type": "Corrida", "minutes": 30, "kcal": 300},
          {"date": "2026-12-02", "type": "Caminhada", "minutes": 20, "kcal": 100}]
    e = di.build_energy(act, wk, {"kcal": [1900, 2000]}, today=date(2026, 12, 13))
    assert len(e["weeks"]) == 4 and e["weeks"][-1]["week_start"] == "2026-12-07"
    cur = e["weeks"][-1]
    assert cur["avg_total_kcal_day"] == 2400 and cur["avg_steps"] == 7000 and cur["workouts"] == 1
    assert cur["workout_minutes"] == 30 and cur["workout_kcal"] == 300
    assert e["weeks"][-2]["workouts"] == 1 and e["weeks"][-2]["avg_total_kcal_day"] == 2200
    assert e["last7_avg_total_kcal_day"] == 2400  # 12-11, 12-12 (12-04 outside 7 days)
    b = e["balance"]
    assert b["intake_mid_kcal"] == 1950 and b["deficit_kcal_day"] == 450 and b["status"] == "ok"


def test_balance_status():
    assert di.build_balance(2600, {"kcal": [1900, 2000]})["status"] == "defice_grande"
    assert di.build_balance(2000, {"kcal": [1900, 2000]})["status"] == "defice_pequeno"
    assert di.build_balance(1800, {"kcal": [1900, 2000]})["deficit_kcal_day"] == -150
    assert di.build_balance(None, {"kcal": [1900, 2000]}) is None
    assert di.build_energy({}, [], {"kcal": [1900, 2000]}, today=date(2026, 12, 13))["balance"] is None


def test_fetch_withings(tmp_path, monkeypatch):
    errs = []
    assert di.fetch_withings({}, errs)["body"] == [] and errs
    env = {"WITHINGS_CLIENT_ID": "1", "WITHINGS_CLIENT_SECRET": "s", "WITHINGS_REFRESH_TOKEN": "r"}
    calls = []
    def refresh(*a):
        calls.append(1)
        return "acc", "newrt"
    f = tmp_path / "wrt"
    monkeypatch.setattr(di, "withings_refresh", refresh)
    monkeypatch.setattr(di, "withings_getmeas", lambda *a: [])
    def noperm(*a): raise PermissionError("x")
    monkeypatch.setattr(di, "withings_getactivity", noperm)
    errs = []
    out = di.fetch_withings(dict(env, NEW_REFRESH_TOKEN_FILE=str(f)), errs)
    assert len(calls) == 1 and f.read_text() == "newrt" and errs == [di.PERM_ERROR] and out["activity"] == {}
    monkeypatch.setattr(di, "withings_getactivity", lambda *a: [{"date": "2026-12-12", "totalcalories": 2500}])
    monkeypatch.setattr(di, "withings_getworkouts", lambda *a: [{"category": 6, "startdate": 1765526400,
                                                                  "enddate": 1765528200, "data": {"calories": 200}}])
    out = di.fetch_withings(env, [])
    assert out["activity"]["2026-12-12"]["total_kcal"] == 2500 and out["workouts"][0]["type"] == "Bicicleta"
    def boom(*a): raise RuntimeError("token=abc123 failed")
    monkeypatch.setattr(di, "withings_refresh", boom)
    errs = []
    di.fetch_withings(env, errs)
    assert errs and "abc123" not in errs[0]


def test_build_no_config():
    out = di.build_insights({})
    assert out["nutrition"] == di.DEFAULT_NUTRITION and out["errors"]


def test_parse_food_feedback_extended():
    t = json.dumps({"food_feedback": {"improve": "a", "good": "b", "extra": ["x", "", "y"],
                    "positives": ["p1", "p2", "p3", "p4", "p5"], "to_improve": ["m1"]}})
    ff = di.parse_food_feedback(t)
    assert ff["positives"] == ["p1", "p2", "p3", "p4"] and ff["to_improve"] == ["m1"] and ff["extra"] == ["x", "y"]
    # retrocompatível: sem os campos novos
    ff = di.parse_food_feedback('{"food_feedback": {"improve": "a", "good": ""}}')
    assert ff["improve"] == "a" and ff["positives"] == [] and ff["to_improve"] == []
    assert di.parse_food_feedback('{"food_feedback": {"improve": "", "good": ""}}') is None
    assert di.parse_food_feedback("lixo") is None


def test_recent_meals_includes_totals_and_totals_only_days():
    tot = {"kcal": 1, "protein_g": 2, "carbs_g": 3, "fat_g": 4}
    m = {"weeks": [{"days": [{"date": "2026-12-14", "meals": [], "total": tot},
                             {"date": "2026-12-15", "meals": [{"desc": "x"}], "total": tot},
                             {"date": "2026-12-16", "meals": [], "total": None}]}]}
    r = di.recent_meals(m, today=date(2026, 12, 20))
    assert [x["data"] for x in r] == ["2026-12-14", "2026-12-15"] and r[1]["total"] == tot


def test_recent_meals_skips_unlogged_and_today():
    zero = {"kcal": 0, "protein_g": 0, "carbs_g": 0, "fat_g": 0}
    ok = dict(zero, kcal=500)
    m = {"weeks": [{"days": [{"date": "2026-12-14", "meals": [], "total": zero},
                             {"date": "2026-12-15", "meals": [], "total": {"kcal": None}},
                             {"date": "2026-12-13", "meals": [{"desc": "Sem registos nas fontes", "kcal": 0}], "total": None},
                             {"date": "2026-12-16", "meals": [{"desc": "água"}], "total": zero},
                             {"date": "2026-12-17", "meals": [], "total": ok},
                             {"date": "2026-12-18", "meals": [{"desc": "x"}], "total": ok}]}]}
    assert [x["data"] for x in di.recent_meals(m, today=date(2026, 12, 18))] == ["2026-12-16", "2026-12-17"]


if __name__ == "__main__":
    for k, f in list(globals().items()):
        if k.startswith("test_"):
            f()
    print("ok")
