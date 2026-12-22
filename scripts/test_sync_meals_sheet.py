import csv
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from unittest import mock

import sync_meals_sheet as s

MEALS_CSV = """Data,Refeição,Descrição,Calorias (kcal),Proteína (g),Hidratos (g),Gordura (g)
15/12/2026,Pequeno-almoço,Batido,"582,5",85,42,8
,Almoço,Massa com atum,378,18,52,10
,Total,,960,103,94,18
16/12/2026,Almoço,Frango,500,50,30,"12,5"
,,,,,,
"""

TOTALS_CSV = """Semana 51
Dia,Energia,Proteina,Carboidratos,Lípidos
2026-12-14,1667,153,154,46
17-12,"1.800,5",150,170,60
Total,3467,303,324,106
"""

REG_HEADER = "Data,Hora,Refeição,Kcal,Proteína,Hidratos,Gordura,Nota\n"

today = date(2026, 12, 22)


def rows(t):
    return list(csv.reader(io.StringIO(t)))


class SyncTests(unittest.TestCase):
    def test_meals_format(self):
        d = s.parse_rows(rows(MEALS_CSV), today)
        self.assertEqual(sorted(d), ["2026-12-15", "2026-12-16"])
        day = d["2026-12-15"]
        self.assertEqual(len(day["meals"]), 2)
        self.assertEqual(day["meals"][0]["kcal"], 582.5)
        self.assertEqual(day["meals"][0]["desc"], "Pequeno-almoço – Batido")
        self.assertEqual(day["total"]["kcal"], 960.5)  # soma das refeições, linha Total ignorada
        self.assertEqual(d["2026-12-16"]["meals"][0]["fat_g"], 12.5)

    def test_totals_only(self):
        d = s.parse_rows(rows(TOTALS_CSV), today)
        self.assertEqual(sorted(d), ["2026-12-14", "2026-12-17"])
        self.assertEqual(d["2026-12-14"]["meals"], [])
        self.assertEqual(d["2026-12-14"]["total"], {"kcal": 1667.0, "protein_g": 153.0, "carbs_g": 154.0, "fat_g": 46.0})
        self.assertEqual(d["2026-12-17"]["total"]["kcal"], 1800.5)

    def test_dates(self):
        self.assertEqual(s.parse_date("5/3/2026"), date(2026, 3, 5))
        self.assertEqual(s.parse_date("2026-03-05"), date(2026, 3, 5))
        self.assertEqual(s.parse_date("28/12", today), date(2026, 12, 28))
        self.assertEqual(s.parse_date("20/12", date(2027, 1, 2)), date(2026, 12, 20))
        self.assertIsNone(s.parse_date("abc"))

    def test_unrecognised_columns(self):
        with self.assertRaises(s.SheetError):
            s.parse_rows(rows("a,b,c\n1,2,3\n"), today)

    def test_weeks_and_merge(self):
        d = s.parse_rows(rows(MEALS_CSV), today)
        log = {"version": 1, "weeks": [{"week": "2026-12-07/2026-12-13", "days": [
            {"date": "2026-12-10", "meals": [], "total": {"kcal": 1, "protein_g": 1, "carbs_g": 1, "fat_g": 1}, "note": ""},
            {"date": "2026-12-15", "meals": [], "total": {"kcal": 9, "protein_g": 9, "carbs_g": 9, "fat_g": 9}, "note": ""}]}]}
        out = s.merge_with_log(d, log)
        self.assertEqual([w["week"] for w in out["weeks"]], ["2026-12-07/2026-12-13", "2026-12-14/2026-12-20"])
        wk2 = out["weeks"][1]["days"]
        self.assertEqual([x["date"] for x in wk2], ["2026-12-15", "2026-12-16"])
        self.assertEqual(wk2[0]["total"]["kcal"], 960.5)  # a sheet ganha
        self.assertEqual(out["weeks"][0]["days"][0]["date"], "2026-12-10")

    def test_summary_block_and_us_numbers(self):
        csv_text = (
            "Média Diária (kcal),Total Semanal (kcal),Total Semanal Proteína (g),,,,,,\n"
            '"1,235","7,408",590.8,,,,,,\n'
            "Data,Dia da Semana,Tipo,Refeição / Descrição,Calorias (kcal),Proteína (g),Hidratos (g),Gordura (g),Notas\n"
            "2026-12-20,Domingo,Refeição,Batido,582,85.,42.,8.,\n"
            "2026-12-20,Domingo,Total Diário,,582,85.,42.,8.,\n"
            '2026-12-14,Segunda-feira,Total Diário,Resumo,"1,667",153.,154.,46.,incompleto\n'
            ',,Resumo Semanal,Semana,"7,408",590.8,797.,222.2,\n')
        d = s.parse_rows(rows(csv_text), today)
        self.assertEqual(len(d["2026-12-20"]["meals"]), 1)
        self.assertEqual(d["2026-12-14"]["total"]["kcal"], 1667)
        self.assertEqual(d["2026-12-14"]["note"], "incompleto")

    def test_cli_error_writes_nothing(self):
        with tempfile.TemporaryDirectory() as t:
            f = os.path.join(t, "x.csv")
            open(f, "w").write("foo,bar\n1,2\n")
            self.assertEqual(s.main(["--csv-file", f, "--dry-run", "--log", os.path.join(t, "none.json")]), 2)

    def test_cli_dry_run(self):
        with tempfile.TemporaryDirectory() as t:
            f = os.path.join(t, "x.csv")
            open(f, "w").write(TOTALS_CSV)
            self.assertEqual(s.main(["--csv-file", f, "--dry-run", "--log", os.path.join(t, "none.json")]), 0)

    def run_cli(self, old, reg, log=None):
        """Corre main() em dry-run; devolve (código, JSON ou None, stderr)."""
        with tempfile.TemporaryDirectory() as t:
            args = ["--dry-run", "--log", os.path.join(t, "log.json")]
            for flag, name, text in (("--csv-file", "old.csv", old), ("--log-csv-file", "reg.csv", reg)):
                with open(os.path.join(t, name), "w", encoding="utf-8") as f:
                    f.write(text)
                args += [flag, os.path.join(t, name)]
            if log:
                with open(os.path.join(t, "log.json"), "w") as f:
                    json.dump(log, f)
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = s.main(args)
            return code, json.loads(out.getvalue()) if code == 0 else None, err.getvalue()

    @staticmethod
    def days(result):
        return {d["date"]: d for w in result["weeks"] for d in w["days"]}

    def test_log_tab_empty_is_fine(self):
        for empty in (REG_HEADER, REG_HEADER + ",,,,,,,\n"):
            code, out, _ = self.run_cli(MEALS_CSV, empty)
            self.assertEqual(code, 0)
            self.assertEqual(sorted(self.days(out)), ["2026-12-15", "2026-12-16"])

    def test_log_tab_bad_header_writes_nothing(self):
        for bad in ("foo,bar\n1,2\n", ""):
            code, _, err = self.run_cli(MEALS_CSV, bad)
            self.assertEqual(code, 2)
            self.assertIn("Registo", err)

    def test_log_tab_download_failure_writes_nothing(self):
        def fetch(sheet_id, gid=None):
            if gid == s.DEFAULT_LOG_GID:
                raise s.SheetError("falhou")
            return MEALS_CSV
        err = io.StringIO()
        with mock.patch.object(s, "fetch_csv", fetch), mock.patch.object(s, "write_gist") as w, \
                mock.patch.dict(os.environ, {"GIST_ID": "x", "GIST_TOKEN": "y", "SHEET_LOG_GID": "", "SHEET_GID": ""}), \
                redirect_stderr(err):
            self.assertEqual(s.main([]), 2)
        w.assert_not_called()

    def test_log_gid_env_override(self):
        seen = []
        def fetch(sheet_id, gid=None):
            seen.append(gid)
            return REG_HEADER if gid == "77" else MEALS_CSV
        with mock.patch.object(s, "fetch_csv", fetch), \
                mock.patch.dict(os.environ, {"SHEET_LOG_GID": "77", "SHEET_GID": ""}), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(s.main(["--dry-run"]), 0)
        self.assertEqual(seen[0], "77")

    def test_old_tab_failure_continues(self):
        log = {"weeks": [{"days": [{"date": "2026-12-10", "meals": [], "total": {"kcal": 100}}]}]}
        code, out, err = self.run_cli("foo,bar\n1,2\n", REG_HEADER + "2026-12-20,13:00,Sopa,200,5,30,4,\n", log)
        self.assertEqual(code, 0)
        self.assertIn("separador antigo", err)
        self.assertEqual(sorted(self.days(out)), ["2026-12-10", "2026-12-20"])
        self.assertEqual(self.run_cli("foo,bar\n1,2\n", REG_HEADER)[0], 2)  # nada de nenhum lado

    def test_merge_tabs(self):
        reg = REG_HEADER + (
            "2026-12-15,8:30,Batido repetido,\"582,5\",85,42,8,\n"  # igual ao antigo
            "2026-12-15,20h15,Sopa,200,5,30,4,caseira\n"
            "2026-12-14,,Jantar,600,40,50,20,\n"   # antigo só tem total
            "2026-12-18,,Fruta,80,1,20,0,\n")      # só no Registo
        code, out, _ = self.run_cli(MEALS_CSV + "14/12/2026,Total,,1500,100,100,50\n", reg)
        self.assertEqual(code, 0)
        d = self.days(out)
        self.assertEqual([m["desc"] for m in d["2026-12-15"]["meals"]],
                         ["Almoço – Massa com atum", "Batido repetido", "Sopa"])
        self.assertEqual(d["2026-12-15"]["total"]["kcal"], 1160.5)
        self.assertEqual([m.get("time") for m in d["2026-12-15"]["meals"]], [None, "08:30", "20:15"])
        self.assertNotIn("time", d["2026-12-15"]["meals"][0])
        self.assertEqual(d["2026-12-14"]["total"]["kcal"], 600)
        self.assertEqual(d["2026-12-18"]["total"]["kcal"], 80)
        self.assertEqual(d["2026-12-16"]["total"]["kcal"], 500)

    def test_duplicates_are_removed_one_for_one(self):
        old = "Data,Refeição,Kcal\n2026-12-15,Iogurte,100\n2026-12-15,Iogurte,100\n"
        d = self.days(self.run_cli(old, REG_HEADER + "2026-12-15,,Iogurte,100,0,0,0,\n")[1])
        self.assertEqual(d["2026-12-15"]["total"]["kcal"], 200)

    def test_time_formats(self):
        for text, want in (("8:30", "08:30"), ("08:30:00", "08:30"), ("08h30", "08:30"),
                           ("", None), ("manhã", None), ("25:00", None)):
            self.assertEqual(s.parse_time(text), want, text)

    def test_missing_kcal_warns_without_contents(self):
        reg = REG_HEADER + "2026-12-20,13:00,Segredo,,,,,\n2026-12-20,14:00,Sopa,200,5,30,4,\n"
        code, out, err = self.run_cli(MEALS_CSV, reg)
        self.assertEqual(code, 0)
        self.assertIn("2026-12-20", err)
        self.assertNotIn("Segredo", err)
        self.assertEqual(len(self.days(out)["2026-12-20"]["meals"]), 1)

    def test_unlogged_days_are_dropped(self):
        zero = {"kcal": 0, "protein_g": 0, "carbs_g": 0, "fat_g": 0}
        log = {"weeks": [{"days": [
            {"date": "2026-12-01", "meals": [], "total": zero},
            {"date": "2026-12-02", "meals": [], "total": None},
            {"date": "2026-12-03", "meals": [dict(zero, desc="Sem registos nas fontes disponíveis")], "total": None},
            {"date": "2026-12-14", "meals": [], "total": dict(zero, kcal=1600)}]}]}
        old = MEALS_CSV + "14/12/2026,Total,,0,0,0,0\n13/12/2026,Total,,0,0,0,0\n"
        code, out, _ = self.run_cli(old, REG_HEADER, log)
        self.assertEqual(code, 0)
        d = self.days(out)
        self.assertEqual(sorted(d), ["2026-12-14", "2026-12-15", "2026-12-16"])
        self.assertEqual(d["2026-12-14"]["total"]["kcal"], 1600)  # o zero da sheet não apaga o log
        self.assertEqual([w["week"] for w in out["weeks"]], ["2026-12-14/2026-12-20"])

    def test_old_tab_failure_keeps_gist_history(self):
        with tempfile.TemporaryDirectory() as t:
            bad, reg = os.path.join(t, "bad.csv"), os.path.join(t, "reg.csv")
            open(bad, "w").write("foo,bar\n1,2\n")
            open(reg, "w").write("Data,Hora,Refeição,Kcal,Proteína,Hidratos,Gordura,Nota\n2026-12-22,,Ovos,200,15,2,14,\n")
            hist = {"2026-12-01": {"date": "2026-12-01", "meals": [], "note": "",
                                   "total": {"kcal": 1800, "protein_g": 1, "carbs_g": 1, "fat_g": 1}}}
            written = []
            with mock.patch.dict(os.environ, {"GIST_ID": "g", "GIST_TOKEN": "t"}), \
                    mock.patch.object(s, "read_gist_days", return_value=hist), \
                    mock.patch.object(s, "write_gist", side_effect=lambda g, k, c: written.append(c)):
                rc = s.main(["--csv-file", bad, "--log-csv-file", reg, "--log", os.path.join(t, "none.json")])
            self.assertEqual(rc, 0)
            days = [d["date"] for w in json.loads(written[0])["weeks"] for d in w["days"]]
            self.assertEqual(days, ["2026-12-01", "2026-12-22"])


if __name__ == "__main__":
    unittest.main()
