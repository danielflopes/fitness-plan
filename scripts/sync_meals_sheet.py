#!/usr/bin/env python3
"""Sincroniza refeições+macros de uma Google Sheet para data/meals-log.json e para o gist (meals.json).

Lê dois separadores: o antigo (histórico, o primeiro) e o “Registo” (uma linha por refeição).
Só stdlib. Uso:
  python scripts/sync_meals_sheet.py [--csv-file antigo.csv] [--log-csv-file registo.csv] [--dry-run] [--no-gist]
                                     [--log data/meals-log.json]
Env: SHEET_ID (default abaixo), SHEET_GID (separador antigo, opcional), SHEET_LOG_GID (separador Registo),
GIST_ID + GIST_TOKEN (para escrever no gist).
Se o Registo falhar, não escreve nada e sai com código != 0. Se só o separador antigo falhar, avisa e
continua com o Registo + o que já está no gist + data/meals-log.json.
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
DEFAULT_LOG_GID = "384253019"  # separador “Registo”
MACROS = ("kcal", "protein_g", "carbs_g", "fat_g")
LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "meals-log.json")

# campo -> prefixos de tokens aceites (já normalizados); "dia" só como token exato
FIELDS = {
    "date": ("data", "date", "dia"),
    "time": ("hora", "time"),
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


def parse_time(s):
    """"HH:MM" a partir de 8:30, 08:30:00 ou 08h30; None se não der para ler."""
    m = re.match(r"^(\d{1,2})\s*[:hH]\s*(\d{2})(?::\d{2})?$", str(s or "").strip())
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        return None
    return "%02d:%02d" % (int(m.group(1)), int(m.group(2)))


def warn(msg):
    print("AVISO: %s" % msg, file=sys.stderr)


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


def parse_rows(rows, today=None, meal_log=False):
    """Devolve {date_iso: {"meals": [...], "total": {...}|None, "note": str}}.

    meal_log=True é o separador Registo: pode estar vazio e avisa sobre linhas incompletas."""
    h = find_header(rows)
    if meal_log and (not h or "kcal" not in h[1] or not h[2]):
        raise SheetError("Não reconheci o cabeçalho do separador Registo "
                         "(Data,Hora,Refeição,Kcal,Proteína,Hidratos,Gordura,Nota).")
    if not h:
        raise SheetError(
            "Não encontrei colunas reconhecidas na sheet. Preciso de uma linha de cabeçalho com colunas tipo: "
            "Data, Refeição (ou Descrição/Alimento), Kcal (ou Calorias), Proteína, Hidratos (ou Carboidratos), Gordura.")
    hi, cols, desc_cols = h
    days, cur, cur_total = {}, None, {}
    for num, row in enumerate(rows[hi + 1:], hi + 2):
        row = list(row) + [""] * 20
        if "date" in cols:
            dtxt = row[cols["date"]]
            if str(dtxt).strip():
                d = parse_date(dtxt, today)
                cur = d.isoformat() if d else None  # data ilegível: ignora até à próxima
        if cur is None:
            if meal_log and any(str(c).strip() for c in row):
                warn("Registo, linha %d: sem data legível, ignorada." % num)
            continue
        cells = [norm(c) for c in row if str(c).strip()]
        if any(c in ("resumo semanal", "sem registo") for c in cells):
            continue
        desc = " – ".join(str(row[j]).strip() for j in desc_cols if str(row[j]).strip())
        vals = {k: parse_num(row[cols[k]]) if k in cols else None for k in MACROS}
        has_vals = any(v is not None for v in vals.values())
        if not desc and not has_vals:
            continue
        if meal_log and desc and vals["kcal"] is None:
            warn("Registo, %s: há uma refeição sem kcal (linha %d)." % (cur, num))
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
        meal = {"desc": desc or "(sem descrição)", **{k: r1(v or 0) for k, v in vals.items()}, "note": note}
        t = parse_time(row[cols["time"]]) if "time" in cols else None
        if t:
            meal["time"] = t
        day["meals"].append(meal)
    out = {}
    for iso, d in days.items():
        if d["meals"]:
            total = sum_meals(d["meals"])
        elif d["total"]:
            total = d["total"]
        else:
            continue
        out[iso] = {"date": iso, "meals": d["meals"], "total": total, "note": d["note"]}
    if not out and not meal_log:
        raise SheetError("Encontrei o cabeçalho mas nenhuma linha com data e valores. Confirma o formato das datas (dd/mm/aaaa) e os números.")
    return out


def sum_meals(meals):
    return {k: r1(sum(m[k] for m in meals)) for k in MACROS}


def merge_tabs(old_days, log_days):
    """Junta por data o separador antigo e o Registo, sem contar duas vezes a mesma refeição."""
    out = dict(old_days)
    for iso, new in log_days.items():
        old = out.get(iso)
        if not old or (new["meals"] and not old["meals"]):
            out[iso] = new
            continue
        if not new["meals"]:
            if not old["meals"]:
                out[iso] = new
            continue
        # cada refeição do Registo anula no máximo uma igual (mesmos macros) do antigo
        pending = [tuple(m[k] for k in MACROS) for m in new["meals"]]
        meals = []
        for m in old["meals"]:
            key = tuple(m[k] for k in MACROS)
            if key in pending:
                pending.remove(key)
            else:
                meals.append(m)
        meals += new["meals"]
        note = " · ".join(n for n in (old["note"], new["note"]) if n)
        out[iso] = {"date": iso, "meals": meals, "total": sum_meals(meals), "note": note}
    return out


def is_placeholder(meal):
    """Linha “Sem registo…” a zeros (há dias assim no meals-log): não é uma refeição."""
    return norm(meal.get("desc")).startswith("sem regist") and not meal.get("kcal")


def is_logged(day):
    """Sem refeições e com total 0/vazio = dia não registado."""
    real = [m for m in day.get("meals") or [] if not is_placeholder(m)]
    return bool(real or (day.get("total") or {}).get("kcal"))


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
    # a sheet ganha nos dias que tem (um dia a zero na sheet não apaga um registado no log)
    merged.update({k: d for k, d in sheet_days.items() if is_logged(d)})
    return build_log({k: d for k, d in merged.items() if is_logged(d)})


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


def read_gist_days(gist_id, token):
    """Dias que já estão no meals.json do gist."""
    headers = {"Authorization": "token " + token, "User-Agent": "fitness-plan-sync"}
    url = "https://api.github.com/gists/" + gist_id
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as r:
        f = json.load(r)["files"].get("meals.json")
    if not f:
        return {}
    text = f["content"]
    if f.get("truncated"):
        with urllib.request.urlopen(urllib.request.Request(f["raw_url"], headers=headers), timeout=30) as r:
            text = r.read().decode("utf-8")
    return {d["date"]: d for w in json.loads(text)["weeks"] for d in w["days"]}


def read_tab(path, gid):
    if path:
        with open(path, encoding="utf-8-sig") as f:
            text = f.read()
    else:
        text = fetch_csv(os.environ.get("SHEET_ID") or DEFAULT_SHEET_ID, gid)
    return list(csv.reader(io.StringIO(text)))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv-file", help="CSV do separador antigo (em vez de descarregar)")
    ap.add_argument("--log-csv-file", help="CSV do separador Registo (em vez de descarregar)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-gist", action="store_true")
    ap.add_argument("--log", default=LOG_PATH)
    a = ap.parse_args(argv)
    try:
        log_days = {}
        # com --csv-file e sem --log-csv-file (testes) não se vai à rede buscar o Registo
        if a.log_csv_file or not a.csv_file:
            rows = read_tab(a.log_csv_file, os.environ.get("SHEET_LOG_GID") or DEFAULT_LOG_GID)
            log_days = parse_rows(rows, meal_log=True)
        try:
            old_days = parse_rows(read_tab(a.csv_file, os.environ.get("SHEET_GID")))
        except SheetError as e:
            warn("separador antigo ignorado: %s" % e)
            old_days = {}
            gid, tok = os.environ.get("GIST_ID"), os.environ.get("GIST_TOKEN")
            if gid and tok and not a.dry_run:  # sem o separador antigo, o histórico vem do gist
                try:
                    old_days = read_gist_days(gid, tok)
                except Exception as e2:
                    raise SheetError("separador antigo e gist indisponíveis: %s" % type(e2).__name__)
        sheet_days = merge_tabs(old_days, log_days)
        try:
            with open(a.log, encoding="utf-8") as f:
                log = json.load(f)
        except (OSError, ValueError):
            log = None
        result = merge_with_log(sheet_days, log)
        if not result["weeks"]:
            raise SheetError("Não há nenhum dia registado (sheet e data/meals-log.json).")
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
