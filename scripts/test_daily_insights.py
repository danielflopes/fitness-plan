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


def test_strava_summary():
    acts = [
        {"id": 1, "name": "Secret Name", "start_date_local": "2026-12-12T07:00:00Z", "sport_type": "Run",
         "moving_time": 1800, "distance": 5000, "calories": 400, "average_heartrate": 150.4,
         "map": {"summary_polyline": "xyz"}, "location_city": "Lisboa"},
        {"id": 2, "start_date_local": "2026-12-09T07:00:00Z", "sport_type": "Ride", "moving_time": 3600, "distance": 20000},
        {"id": 3, "start_date_local": "2026-12-02T07:00:00Z", "sport_type": "Run", "moving_time": 600, "calories": 100},
        {"id": 4, "start_date_local": "2020-01-01T07:00:00Z", "sport_type": "Run", "moving_time": 600},
        {"bad": 1}, "x",
    ]
    s = di.summarize_strava(acts, today=date(2026, 12, 13))
    assert len(s["weeks"]) == 8 and s["weeks"][-1]["week_start"] == "2026-12-07"
    assert s["weeks"][-1] == {"week_start": "2026-12-07", "count": 2, "minutes": 90, "kcal": 400, "distance_km": 25.0}
    assert s["weeks"][-2]["count"] == 1 and s["weeks"][-2]["kcal"] == 100
    run = [x for x in s["by_sport"] if x["sport_type"] == "Run"][0]
    assert run["count"] == 3 and run["kcal"] == 500
    assert s["recent"][0] == {"date": "2026-12-12", "sport_type": "Run", "minutes": 30, "kcal": 400,
                              "distance_km": 5.0, "avg_hr": 150}
    dump = json.dumps(s)
    assert "Secret" not in dump and "polyline" not in dump and "Lisboa" not in dump
    assert di.summarize_strava(None)["recent"] == []


def test_strava_fetch_errors_and_token(tmp_path, monkeypatch):
    errs = []
    assert di.fetch_strava({}, errs) is None and errs == []
    def boom(*a): raise RuntimeError("token=abc123 failed")
    monkeypatch.setattr(di, "strava_refresh", boom)
    env = {"STRAVA_CLIENT_ID": "1", "STRAVA_CLIENT_SECRET": "s", "STRAVA_REFRESH_TOKEN": "r"}
    assert di.fetch_strava(env, errs) is None
    assert errs and "abc123" not in errs[0]
    f = tmp_path / "srt"
    monkeypatch.setattr(di, "strava_refresh", lambda *a: ("acc", "newrt"))
    monkeypatch.setattr(di, "strava_list_activities", lambda *a: [
        {"id": 9, "start_date_local": "2026-12-12T07:00:00Z", "sport_type": "Run", "moving_time": 600}])
    monkeypatch.setattr(di, "strava_get", lambda *a, **k: {"calories": 123})
    out = di.fetch_strava(dict(env, STRAVA_NEW_REFRESH_TOKEN_FILE=str(f)), [], now=di.datetime(2026, 12, 13, tzinfo=di.timezone.utc))
    assert f.read_text() == "newrt" and out["recent"][0]["kcal"] == 123


def test_build_no_config():
    out = di.build_insights({})
    assert out["nutrition"] == di.DEFAULT_NUTRITION and out["errors"]


if __name__ == "__main__":
    for k, f in list(globals().items()):
        if k.startswith("test_"):
            f()
    print("ok")
