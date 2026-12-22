import csv
import io
import json
import os
import tempfile
import unittest
from datetime import date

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
            self.assertEqual(s.main(["--csv-file", f, "--dry-run"]), 2)

    def test_cli_dry_run(self):
        with tempfile.TemporaryDirectory() as t:
            f = os.path.join(t, "x.csv")
            open(f, "w").write(TOTALS_CSV)
            self.assertEqual(s.main(["--csv-file", f, "--dry-run", "--log", os.path.join(t, "none.json")]), 0)


if __name__ == "__main__":
    unittest.main()
