#!/usr/bin/env python3
"""Sincroniza refeições+macros de uma Google Sheet para data/meals-log.json e para o gist (meals.json).

Só stdlib. Uso:
  python scripts/sync_meals_sheet.py [--csv-file f.csv] [--dry-run] [--no-gist] [--log data/meals-log.json]
Env: SHEET_ID (default abaixo), SHEET_GID (opcional), GIST_ID + GIST_TOKEN (para escrever no gist).
Se algo falhar, não escreve nada e sai com código != 0.
"""
import argparse
import csv
import io
import json
import os
import re
import sys
import unicodedata
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta

DEFAULT_SHEET_ID = "1xmueLvLzmt_i0h7RrmzaOakEdqWqWDBIn0RLzWYaEhs"
LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "meals-log.json")

# campo -> prefixos de tokens aceites (já normalizados); "dia" só como token exato
FIELDS = {
    "date": ("data", "date", "dia"),
    "meal": ("refeicao", "meal", "descricao", "alimento", "food", "comida", "prato"),
    "kcal": ("kcal", "caloria", "calorie", "energia", "energy", "cal"),
    "protein_g": ("proteina", "protein", "prot"),
    "carbs_g": ("hidrato", "carboidrato", "carbo", "carb"),
    "fat_g": ("gordura", "lipido", "fat"),
    "note": ("nota", "note", "obs", "comentario"),
}
EXACT_ONLY = {"dia", "cal", "prot", "fat", "carb", "food", "meal"}


class SheetError(Exception):
    pass


def norm(s):
    s = unicodedata.normalize("NFKD", str(s or ""))
    s = "".join(c for c in s if not unicodedata.combining(c))
    return s.lower().strip()


def field_for(header):
    tokens = [t for t in re.split(r"[^a-z0-9]+", norm(header)) if t]
    for field, prefixes in FIELDS.items():
        for t in tokens:
            for p in prefixes:
                if t == p or (p not in EXACT_ONLY and t.startswith(p)):
                    return field
    return None


def parse_num(s):
    s = norm(s).replace("kcal", "").replace("g", "").replace(" ", "").replace("\u00a0", "")
    if not s or s in ("-", "--"):
        return None
    if re.match(r"^-?\d{1,3}(,\d{3})+(\.\d*)?$", s):  # 1,667 -> 1667
        s = s.replace(",", "")
    elif "," in s and "." in s:  # 1.234,5 -> 1234.5
        s = s.replace(".", "").replace(",", ".")
    else:
        s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def parse_date(s, today=None):
    s = str(s or "").strip()
    if not s:
        return None
    today = today or date.today()
    m = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", s)
    try:
        if m:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        m = re.match(r"^(\d{1,2})[-/.](\d{1,2})(?:[-/.](\d{2,4}))?\s*$", s)
        if m:
            d, mo, y = int(m.group(1)), int(m.group(2)), m.group(3)
            if y:
                y = int(y)
                y += 2000 if y < 100 else 0
                return date(y, mo, d)
            res = date(today.year, mo, d)
            if res > today + timedelta(days=30):
                res = date(today.year - 1, mo, d)
            return res
    except ValueError:
        return None
    return None


def find_header(rows):
    """Primeira linha com >=2 campos reconhecidos, incluindo kcal ou macros."""
    for i, row in enumerate(rows):
        cols = {}
        for j, cell in enumerate(row):
            f = field_for(cell) if str(cell).strip() else None
            if f and f not in cols:
                cols[f] = j
        if "date" in cols and len(cols) >= 2 and any(k in cols for k in ("kcal", "protein_g", "carbs_g", "fat_g")):
            desc = [j for j, cell in enumerate(row) if field_for(cell) == "meal"]
            return i, cols, desc
    return None


def r1(x):
    return round(x, 1)


def parse_rows(rows, today=None):
    """Devolve {date_iso: {"meals": [...], "total": {...}|None, "note": str}}."""
    h = find_header(rows)
    if not h:
        raise SheetError(
            "Não encontrei colunas reconhecidas na sheet. Preciso de uma linha de cabeçalho com colunas tipo: "
            "Data, Refeição (ou Descrição/Alimento), Kcal (ou Calorias), Proteína, Hidratos (ou Carboidratos), Gordura.")
    hi, cols, desc_cols = h
    days, cur, cur_total = {}, None, {}
    for row in rows[hi + 1:]:
        row = list(row) + [""] * 20
        if "date" in cols:
            dtxt = row[cols["date"]]
            if str(dtxt).strip():
                d = parse_date(dtxt, today)
                cur = d.isoformat() if d else None  # data ilegível: ignora até à próxima
        if cur is None:
            continue
        cells = [norm(c) for c in row if str(c).strip()]
        if any(c in ("resumo semanal", "sem registo") for c in cells):
            continue
        desc = " – ".join(str(row[j]).strip() for j in desc_cols if str(row[j]).strip())
        vals = {k: parse_num(row[cols[k]]) if k in cols else None for k in ("kcal", "protein_g", "carbs_g", "fat_g")}
        has_vals = any(v is not None for v in vals.values())
        if not desc and not has_vals:
            continue
        note = str(row[cols["note"]]).strip() if "note" in cols else ""
        day = days.setdefault(cur, {"meals": [], "total": None, "note": ""})
        is_total = (not desc_cols) or norm(desc).startswith("total") or any(
            re.match(r"^(total|totais)( diario| dia| do dia)?$", c) for c in cells)
        if is_total:
            if has_vals:
                day["total"] = {k: r1(v or 0) for k, v in vals.items()}
                day["note"] = note
            continue
        if not has_vals:
            continue
        day["meals"].append({"desc": desc or "(sem descrição)", **{k: r1(v or 0) for k, v in vals.items()}, "note": note})
    out = {}
    for iso, d in days.items():
        if d["meals"]:
            total = {k: r1(sum(m[k] for m in d["meals"])) for k in ("kcal", "protein_g", "carbs_g", "fat_g")}
        elif d["total"]:
            total = d["total"]
        else:
            continue
        out[iso] = {"date": iso, "meals": d["meals"], "total": total, "note": d["note"]}
    if not out:
        raise SheetError("Encontrei o cabeçalho mas nenhuma linha com data e valores. Confirma o formato das datas (dd/mm/aaaa) e os números.")
    return out


def week_key(iso):
    d = date.fromisoformat(iso)
    mon = d - timedelta(days=d.weekday())
    return "%s/%s" % (mon.isoformat(), (mon + timedelta(days=6)).isoformat())


def build_log(days_by_date):
    weeks = {}
    for iso in sorted(days_by_date):
        weeks.setdefault(week_key(iso), []).append(days_by_date[iso])
    return {"version": 1, "weeks": [{"week": k, "days": weeks[k]} for k in sorted(weeks)]}


def merge_with_log(sheet_days, log):
    merged = {}
    for w in (log or {}).get("weeks", []) if isinstance(log, dict) else []:
        for d in w.get("days", []) or []:
            if isinstance(d, dict) and d.get("date"):
                merged[d["date"]] = d
    merged.update(sheet_days)  # a sheet ganha nos dias que tem
    return build_log(merged)


def fetch_csv(sheet_id, gid=None):
    url = "https://docs.google.com/spreadsheets/d/%s/export?format=csv" % sheet_id
    if gid:
        url += "&gid=" + gid
    req = urllib.request.Request(url, headers={"User-Agent": "fitness-plan-sync"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            ctype = r.headers.get("Content-Type", "")
            body = r.read().decode("utf-8-sig", errors="replace")
    except urllib.error.HTTPError as e:
        raise SheetError("A sheet respondeu HTTP %s. Partilha-a como “Qualquer pessoa com o link: Leitor” (ou publica-a)." % e.code)
    except Exception as e:
        raise SheetError("Não consegui descarregar a sheet: %s" % e)
    if "text/html" in ctype or body.lstrip()[:15].lower().startswith(("<!doctype", "<html")):
        raise SheetError("A sheet devolveu uma página de login (HTML). Partilha-a como “Qualquer pessoa com o link: Leitor”.")
    return body


def write_gist(gist_id, token, content):
    req = urllib.request.Request(
        "https://api.github.com/gists/" + gist_id, method="PATCH",
        data=json.dumps({"files": {"meals.json": {"content": content}}}).encode(),
        headers={"Authorization": "token " + token, "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json", "User-Agent": "fitness-plan-sync"})
    with urllib.request.urlopen(req, timeout=30) as r:
        r.read()


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv-file")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-gist", action="store_true")
    ap.add_argument("--log", default=LOG_PATH)
    a = ap.parse_args(argv)
    try:
        if a.csv_file:
            with open(a.csv_file, encoding="utf-8-sig") as f:
                text = f.read()
        else:
            text = fetch_csv(os.environ.get("SHEET_ID") or DEFAULT_SHEET_ID, os.environ.get("SHEET_GID"))
        rows = list(csv.reader(io.StringIO(text)))
        sheet_days = parse_rows(rows)
        try:
            with open(a.log, encoding="utf-8") as f:
                log = json.load(f)
        except (OSError, ValueError):
            log = None
        result = merge_with_log(sheet_days, log)
    except SheetError as e:
        print("ERRO: %s" % e, file=sys.stderr)
        return 2
    content = json.dumps(result, ensure_ascii=False, indent=1) + "\n"
    if a.dry_run:
        print(content)
        return 0
    gid, tok = os.environ.get("GIST_ID"), os.environ.get("GIST_TOKEN")
    if a.no_gist or not (gid and tok):
        print("Sem GIST_ID/GIST_TOKEN (ou --no-gist): nada escrito. Use --dry-run para ver o JSON.", file=sys.stderr)
        return 0 if a.no_gist else 3
    try:
        write_gist(gid, tok, content)
    except Exception as e:
        print("ERRO ao escrever no gist: %s" % e, file=sys.stderr)
        return 4
    print("OK: %d dias da sheet, %d semanas no total." % (len(sheet_days), len(result["weeks"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
