#!/usr/bin/env python3
"""Daily insights pipeline: Withings + gist training data -> Claude -> gist insights.json.

Env:
  WITHINGS_CLIENT_ID, WITHINGS_CLIENT_SECRET, WITHINGS_REFRESH_TOKEN (optional)
  NEW_REFRESH_TOKEN_FILE   file where the rotated Withings refresh token is written
  GIST_ID, GIST_TOKEN      gist with weights.json (read) and insights.json (written)
  ANTHROPIC_API_KEY

Usage: python scripts/daily_insights.py [--dry-run]
"""
import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

MODEL = "claude-opus-5-5"
TOKEN_URL = "https://wbsapi.withings.net/v2/oauth2"
MEASURE_URL = "https://wbsapi.withings.net/measure"
BODY_DAYS = 120
ACTIVITY_URL = "https://wbsapi.withings.net/v2/measure"
ACTIVITY_DAYS = 84
ENERGY_WEEKS = 4
DEFICIT_MIN, DEFICIT_MAX = 200, 500
PERM_STATUSES = {100, 101, 102, 200, 201, 214, 215, 216, 401, 403}
PERM_ERROR = "Withings: falta a permissão de atividade — corre outra vez o withings_login.sh"
WORKOUT_CATEGORIES = {
    1: "Caminhada", 2: "Corrida", 3: "Caminhada na natureza", 4: "Patinagem", 6: "Bicicleta",
    7: "Natação", 12: "Ténis", 16: "Musculação", 17: "Calistenia", 18: "Elíptica", 19: "Pilates",
    20: "Basquetebol", 21: "Futebol", 28: "Yoga", 29: "Dança", 30: "Boxe", 33: "Artes marciais",
    36: "Outro", 187: "Remo", 188: "Zumba", 195: "Escalada", 306: "Caminhada (interior)",
    307: "Corrida (interior)", 308: "Bicicleta (interior)",
}

DEFAULT_NUTRITION = {
    "kcal": [1900, 2000],
    "protein_g": [140, 150],
    "carbs_g": [180, 200],
    "fat_g": [60, 70],
    "why": "Défice ligeiro com muita proteína, para perder gordura e ganhar músculo.",
}
LIMITS = {"kcal": (1500, 3000), "protein_g": (100, 220), "carbs_g": (80, 350), "fat_g": (40, 120)}

SYSTEM_PROMPT = (
    "És um treinador de fitness. Escreve em português de Portugal, com frases simples e curtas. "
    "Não faças afirmações médicas. Nunca inventes números: usa só os dados fornecidos. "
    "Se faltarem dados, diz isso com honestidade. Responde APENAS com JSON válido, sem texto à volta, "
    'neste formato: {"summary_md": "...", "nutrition": {"kcal":[min,max], "protein_g":[min,max], '
    '"carbs_g":[min,max], "fat_g":[min,max], "why":"..."}, "food_feedback": {"improve":"...", "good":"...", "extra":["..."], '
    '"positives":["..."], "to_improve":["..."]}}. '
    'O summary_md tem 3 secções em negrito: **O que correu bem**, **A melhorar**, **Sugestão para esta semana**; '
    "cada uma com 1 ou 2 linhas curtas (no máximo 15 palavras cada) que começam por '- '. Sê muito breve: "
    "o texto todo deve ser curto. O campo why tem 1 frase curta a explicar porque estas metas (ou porque ficam iguais). "
    "Nunca menciones códigos ou chaves internas (como wD-0 ou wB-2); usa sempre os nomes dos exercícios "
    "exatamente como te são dados. "
    "O food_feedback usa o campo refeicoes (o que o Francis comeu): improve = 1 frase curta sobre UMA coisa a melhorar "
    "na comida, good = 1 frase curta sobre UMA coisa boa; fala de alimentos específicos (ex.: fibra, vegetais, açúcar, "
    "processados, peixe) do ponto de vista da saúde, só com base nas refeições dadas. Se não houver refeições, deixa ambos vazios (\"\"). "
    "Analisa a alimentação dos últimos 14 dias (campo refeicoes, com total diário de kcal, proteína, hidratos e gordura) "
    "face às metas atuais: positives = até 4 frases curtas com pontos positivos (ex.: dias que cumpriram a proteína, "
    "consistência, boas escolhas); to_improve = até 4 frases curtas com pontos a melhorar (ex.: dias fora da meta de kcal, "
    "proteína baixa, gordura alta, falta de vegetais/fibra). Cita números só se vierem nos dados; senão listas vazias. "
    "extra é uma lista de 0 a 3 frases curtas com outros pontos realmente úteis sobre a comida (só se forem relevantes; senão []). "
    "No food_feedback respeita perfil.alimentacao: nunca sugiras alimentos de que ele não gosta e não repitas "
    "as dicas fixas em improve nem em to_improve. "
    "Usa as calorias gastas (campos energia e treinos) para definir as metas de nutrição de modo a que o défice "
    "diário fique entre 200 e 500 kcal (recomposição corporal); se esses dados não existirem, mantém a abordagem atual."
)


# ── Withings ─────────────────────────────────────────────────────────

def withings_refresh(client_id, client_secret, refresh_token):
    import requests
    r = requests.post(TOKEN_URL, data={
        "action": "requesttoken", "client_id": client_id, "client_secret": client_secret,
        "refresh_token": refresh_token, "grant_type": "refresh_token"}, timeout=20)
    r.raise_for_status()
    d = r.json()
    if d.get("status") != 0:
        raise RuntimeError("Withings auth falhou (status %s: %s)" % (d.get("status"), str(d.get("error", ""))[:120]))
    b = d["body"]
    return b["access_token"], b["refresh_token"]


def withings_getmeas(access_token, start_epoch, end_epoch):
    import requests
    r = requests.post(MEASURE_URL, data={
        "action": "getmeas", "meastypes": "1,6,8,76", "category": 1,
        "startdate": start_epoch, "enddate": end_epoch},
        headers={"Authorization": "Bearer " + access_token}, timeout=20)
    r.raise_for_status()
    d = r.json()
    if d.get("status") != 0:
        raise RuntimeError("Withings getmeas falhou (status %s)" % d.get("status"))
    return d.get("body", {}).get("measuregrps", [])


def parse_measures(groups):
    """Measure groups -> list of daily records (last weigh-in of each day), sorted ascending."""
    names = {1: "weight_kg", 6: "fat_pct", 76: "muscle_kg", 8: "fat_mass_kg"}
    by_day = {}
    for g in sorted(groups, key=lambda x: x.get("date", 0)):
        day = datetime.fromtimestamp(g.get("date", 0), tz=timezone.utc).strftime("%Y-%m-%d")
        rec = by_day.setdefault(day, {"date": day})
        for m in g.get("measures", []):
            name = names.get(m.get("type"))
            if name and "value" in m and "unit" in m:
                rec[name] = round(m["value"] * (10 ** m["unit"]), 2)
    return [by_day[k] for k in sorted(by_day)]


def _withings_post(url, access_token, data, what):
    import requests
    r = requests.post(url, data=data, headers={"Authorization": "Bearer " + access_token}, timeout=20)
    r.raise_for_status()
    d = r.json()
    if d.get("status") != 0:
        err = PermissionError if (d.get("status") in PERM_STATUSES
                                  or "scope" in str(d.get("error", "")).lower()) else RuntimeError
        raise err("Withings %s falhou (status %s)" % (what, d.get("status")))
    return d.get("body") or {}


def withings_getactivity(access_token, start_ymd, end_ymd):
    body = _withings_post(ACTIVITY_URL, access_token, {
        "action": "getactivity", "startdateymd": start_ymd, "enddateymd": end_ymd,
        "data_fields": "steps,calories,totalcalories,hr_average,active,intense,moderate,soft"},
        "getactivity")
    return body.get("activities", [])


def withings_getworkouts(access_token, start_ymd, end_ymd):
    body = _withings_post(ACTIVITY_URL, access_token, {
        "action": "getworkouts", "startdateymd": start_ymd, "enddateymd": end_ymd,
        "data_fields": "calories,intensity,hr_average,hr_max,hr_zone_0,hr_zone_1,hr_zone_2,hr_zone_3,"
                       "steps,distance,effduration"}, "getworkouts")
    return body.get("series", [])


def parse_activity(items):
    """Daily activity records -> {date: {steps, active_kcal, total_kcal, hr_avg}} (numbers only)."""
    out = {}
    for a in items or []:
        if not isinstance(a, dict):
            continue
        d = _date(a.get("date"))
        if not d:
            continue
        rec = {"steps": to_num(a.get("steps")), "active_kcal": to_num(a.get("calories")),
               "total_kcal": to_num(a.get("totalcalories")), "hr_avg": to_num(a.get("hr_average"))}
        out[d.isoformat()] = rec
    return out


def parse_workouts(series):
    """Withings workout series -> list of numbers-only rows, newest first."""
    rows = []
    for w in series or []:
        if not isinstance(w, dict):
            continue
        start, end = to_num(w.get("startdate")), to_num(w.get("enddate"))
        data = w.get("data") if isinstance(w.get("data"), dict) else {}
        d = _date(w.get("date")) if w.get("date") else None
        if start:
            d = datetime.fromtimestamp(start, tz=timezone.utc).date()
        if not d:
            continue
        dur = to_num(data.get("effduration"))
        if start and end and end > start:
            minutes = (end - start) / 60.0
        elif dur:
            minutes = dur / 60.0
        else:
            minutes = 0.0
        cat = w.get("category")
        try:
            cat = int(cat)
        except (TypeError, ValueError):
            cat = None
        label = WORKOUT_CATEGORIES.get(cat) or ("Treino #%s" % cat if cat is not None else "Treino")
        row = {"date": d.isoformat(), "type": label, "minutes": round(minutes),
               "kcal": round(to_num(data.get("calories")) or 0)}
        for k, src in (("hr_avg", "hr_average"), ("hr_max", "hr_max"), ("intensity", "intensity")):
            v = to_num(data.get(src))
            if v:
                row[k] = round(v)
        rows.append(row)
    rows.sort(key=lambda r: r["date"], reverse=True)
    return rows


def _avg(vals):
    vals = [v for v in vals if v]
    return round(sum(vals) / len(vals)) if vals else None


def build_balance(last7_total, nutrition):
    """Expected balance: kcal burned/day (last 7 days) vs intake target midpoint."""
    kcal = (nutrition or {}).get("kcal")
    if not last7_total or not (isinstance(kcal, (list, tuple)) and len(kcal) == 2):
        return None
    mid = (kcal[0] + kcal[1]) / 2.0
    deficit = round(last7_total - mid)
    status = "defice_grande" if deficit > DEFICIT_MAX else "defice_pequeno" if deficit < DEFICIT_MIN else "ok"
    return {"burned_kcal_day": round(last7_total), "intake_mid_kcal": round(mid),
            "deficit_kcal_day": deficit, "target_deficit": [DEFICIT_MIN, DEFICIT_MAX], "status": status}


def build_energy(activity, workouts, nutrition, today=None):
    """Numbers-only energy summary. Today is excluded from averages (the day is still incomplete)."""
    today = today or datetime.now(timezone.utc).date()
    monday = today - timedelta(days=today.weekday())
    weeks = []
    for i in range(ENERGY_WEEKS - 1, -1, -1):
        ws = monday - timedelta(weeks=i)
        days = [activity.get((ws + timedelta(days=j)).isoformat()) for j in range(7)
                if ws + timedelta(days=j) < today]
        days = [d for d in days if d]
        wk = [w for w in workouts if ws.isoformat() <= w["date"] < (ws + timedelta(days=7)).isoformat()]
        weeks.append({"week_start": ws.isoformat(),
                      "avg_total_kcal_day": _avg([d.get("total_kcal") for d in days]),
                      "avg_active_kcal_day": _avg([d.get("active_kcal") for d in days]),
                      "avg_steps": _avg([d.get("steps") for d in days]),
                      "workouts": len(wk), "workout_minutes": sum(w["minutes"] for w in wk),
                      "workout_kcal": sum(w["kcal"] for w in wk)})
    last7 = [activity.get((today - timedelta(days=j)).isoformat()) for j in range(1, 8)]
    last7 = [d for d in last7 if d]
    total7 = _avg([d.get("total_kcal") for d in last7])
    return {"weeks": weeks, "last7_avg_total_kcal_day": total7,
            "last7_avg_active_kcal_day": _avg([d.get("active_kcal") for d in last7]),
            "balance": build_balance(total7, nutrition)}


def fetch_withings(env, errors, now=None):
    """Refreshes the token ONCE, writes the rotated token right away, then fetches body + activity.
    Returns {"body": [...], "activity": {...}, "workouts": [...]}; never raises."""
    out = {"body": [], "activity": {}, "workouts": []}
    cid, sec, rt = (env.get("WITHINGS_CLIENT_ID"), env.get("WITHINGS_CLIENT_SECRET"),
                    env.get("WITHINGS_REFRESH_TOKEN"))
    if not (cid and sec and rt):
        errors.append("Withings não configurado (faltam credenciais).")
        return out
    now = now or datetime.now(timezone.utc)
    try:
        access, new_rt = withings_refresh(cid, sec, rt)
        path = env.get("NEW_REFRESH_TOKEN_FILE")
        if path and new_rt:
            with open(path, "w") as f:
                f.write(new_rt)
    except Exception as e:  # never include secrets in the message
        errors.append("Withings: %s" % type(e).__name__ + (": %s" % _safe(e)))
        return out
    try:
        groups = withings_getmeas(access, int((now - timedelta(days=BODY_DAYS)).timestamp()),
                                  int(now.timestamp()))
        out["body"] = parse_measures(groups)
    except Exception as e:
        errors.append("Withings: %s" % type(e).__name__ + (": %s" % _safe(e)))
    start = (now - timedelta(days=ACTIVITY_DAYS)).strftime("%Y-%m-%d")
    end = now.strftime("%Y-%m-%d")
    try:
        out["activity"] = parse_activity(withings_getactivity(access, start, end))
        out["workouts"] = parse_workouts(withings_getworkouts(access, start, end))
    except PermissionError:
        errors.append(PERM_ERROR)
    except Exception as e:
        errors.append("Withings atividade: %s" % type(e).__name__ + (": %s" % _safe(e)))
    return out


def fetch_body(env, errors, now=None):
    return fetch_withings(env, errors, now)["body"]


def _safe(e):
    s = str(e)
    return re.sub(r"(token|secret|key)=[^&\s]+", r"\1=***", s)[:200]


# ── Gist ─────────────────────────────────────────────────────────────

def gist_get(gist_id, token):
    import requests
    r = requests.get("https://api.github.com/gists/" + gist_id,
                     headers={"Authorization": "token " + token}, timeout=20)
    r.raise_for_status()
    return r.json()


def gist_file_json(gist, name, token=None):
    f = (gist.get("files") or {}).get(name)
    if not f:
        return None
    content = f.get("content")
    if f.get("truncated") or content is None:
        import requests
        r = requests.get(f["raw_url"], headers={"Authorization": "token " + token} if token else {}, timeout=20)
        r.raise_for_status()
        content = r.text
    try:
        return json.loads(content or "null")
    except ValueError:
        return None


def gist_write_insights(gist_id, token, insights):
    import requests
    r = requests.patch("https://api.github.com/gists/" + gist_id,
                       headers={"Authorization": "token " + token},
                       json={"files": {"insights.json": {"content": json.dumps(insights, ensure_ascii=False, indent=2)}}},
                       timeout=30)
    r.raise_for_status()


# ── Training summary ─────────────────────────────────────────────────

def to_num(v):
    try:
        return float(str(v).strip().replace(",", "."))
    except (TypeError, ValueError):
        return None


def _date(s):
    try:
        return datetime.strptime(str(s)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def summarize_training(weights, today=None, names=None):
    """Numbers-only summary. Robust to missing keys."""
    weights = weights if isinstance(weights, dict) else {}
    today = today or datetime.now(timezone.utc).date()
    names = names or {}
    sessions = weights.get("sessions") if isinstance(weights.get("sessions"), list) else []
    monday = today - timedelta(days=today.weekday())
    weeks = {}
    for i in range(8):
        weeks[monday - timedelta(weeks=i)] = 0
    for s in sessions:
        d = _date(s.get("date")) if isinstance(s, dict) else None
        if d:
            wk = d - timedelta(days=d.weekday())
            if wk in weeks:
                weeks[wk] += 1
    sessions_per_week = [{"week_start": k.isoformat(), "sessions": v} for k, v in sorted(weeks.items())]

    # top weight per exercise per session date
    series = {}
    for s in sessions:
        if not isinstance(s, dict):
            continue
        d = _date(s.get("date"))
        exs = s.get("exercises")
        if not d or not isinstance(exs, dict):
            continue
        for key, ex in exs.items():
            sets = ex.get("sets") if isinstance(ex, dict) else None
            ws = [to_num(x.get("w")) for x in (sets or []) if isinstance(x, dict)]
            ws = [w for w in ws if w is not None and w > 0]
            if ws:
                series.setdefault(key, {})[d] = max(ws)
    cutoff = today - timedelta(days=56)
    exercises = []
    for key, pts in series.items():
        if key not in names:  # never send raw internal keys to the AI
            continue
        recent = sorted((d, w) for d, w in pts.items() if d >= cutoff)
        if not recent:
            continue
        exercises.append({
            "exercise": names[key],
            "sessions": len(recent),
            "first_top_kg": recent[0][1],
            "last_top_kg": recent[-1][1],
            "change_kg": round(recent[-1][1] - recent[0][1], 2),
        })
    exercises.sort(key=lambda e: -e["sessions"])
    return {"sessions_per_week_last_8": sessions_per_week,
            "total_sessions_last_8_weeks": sum(weeks.values()),
            "exercise_top_weight_trend": exercises[:15]}


INDEX_HTML = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "index.html")


def _unescape(s):
    import html
    return html.unescape(s).strip()


def parse_index_names(html_text):
    """key -> name from index.html: `{ key: '..', name: '..' }` entries, then ex-n / w-<key> pairs as fallback."""
    names = {}
    for k, n in re.findall(r"""\{\s*key:\s*'([^']+)'\s*,\s*name:\s*'((?:[^'\\]|\\.)*)'\s*\}""", html_text):
        names[k] = n.replace("\\'", "'")
    for n, k in re.findall(r'class="ex-n">([^<]+)</span>.*?id="w-([A-Za-z0-9_-]+)"', html_text, re.S):
        names.setdefault(k, _unescape(n))
    return names


def load_index_names(path=None):
    try:
        with open(path or INDEX_HTML, encoding="utf-8") as f:
            return parse_index_names(f.read())
    except OSError:
        return {}


def exercise_names(weights, index_path=None):
    names = load_index_names(index_path)
    for c in (weights.get("custom") or []) if isinstance(weights, dict) else []:
        if isinstance(c, dict) and c.get("key") and c.get("name"):
            names[c["key"]] = c["name"]
    return names


# ── Nutrition + Claude ───────────────────────────────────────────────

def _clamp_range(val, lo, hi):
    if not (isinstance(val, (list, tuple)) and len(val) == 2):
        raise ValueError("intervalo inválido")
    a, b = (to_num(val[0]), to_num(val[1]))
    if a is None or b is None:
        raise ValueError("intervalo não numérico")
    a, b = sorted((a, b))
    return [int(round(min(max(a, lo), hi))), int(round(min(max(b, lo), hi)))]


def clamp_nutrition(n):
    out = {}
    for k, (lo, hi) in LIMITS.items():
        out[k] = _clamp_range(n.get(k), lo, hi)
    why = n.get("why")
    out["why"] = why.strip()[:500] if isinstance(why, str) else ""
    return out


def parse_ai_response(text):
    """Returns (summary_md, nutrition). Raises ValueError on bad input."""
    if not isinstance(text, str):
        raise ValueError("resposta vazia")
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    try:
        data = json.loads(t)
    except ValueError:
        m = re.search(r"\{.*\}", t, re.S)
        if not m:
            raise ValueError("sem JSON")
        data = json.loads(m.group(0))
    if not isinstance(data, dict) or not isinstance(data.get("summary_md"), str) or not data["summary_md"].strip():
        raise ValueError("summary_md em falta")
    return data["summary_md"].strip(), clamp_nutrition(data.get("nutrition") or {})


def parse_food_feedback(text):
    """Best-effort: returns {"improve","good"} or None. Never raises."""
    try:
        t = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip())
        m = re.search(r"\{.*\}", t, re.S)
        ff = json.loads(m.group(0)).get("food_feedback") if m else None
    except Exception:
        return None
    if not isinstance(ff, dict):
        return None
    out = {k: str(ff.get(k) or "").strip()[:300] for k in ("improve", "good")}
    ex = ff.get("extra")
    out["extra"] = [str(x).strip()[:300] for x in ex if str(x).strip()][:3] if isinstance(ex, list) else []
    for k in ("positives", "to_improve"):
        v = ff.get(k)
        out[k] = [str(x).strip()[:300] for x in v if str(x).strip()][:4] if isinstance(v, list) else []
    return out if any(out[k] for k in out) else None


def recent_meals(meals, days=14, today=None):
    """Compact meals.json (weeks/days) to the last `days` logged days before today."""
    today = (today or datetime.now(timezone.utc).date()).isoformat()
    rows = []
    for w in (meals or {}).get("weeks", []) if isinstance(meals, dict) else []:
        for d in w.get("days", []) or []:
            if not isinstance(d, dict) or (d.get("date") or "") >= today:  # hoje ainda está incompleto
                continue
            # linhas “Sem registo…” a zeros não são refeições
            eaten = [m for m in d.get("meals") or [] if isinstance(m, dict)
                     and not (str(m.get("desc") or "").lower().startswith("sem regist") and not m.get("kcal"))]
            if eaten or (d.get("total") or {}).get("kcal"):
                rows.append({"data": d.get("date"), "total": d.get("total"),
                             "refeicoes": [m.get("desc") for m in eaten]})
    rows.sort(key=lambda r: r["data"] or "")
    return rows[-days:]


def build_user_prompt(profile, body, training, nutrition, energy=None, workouts=None, meals=None):
    payload = {
        "perfil": profile, "metas_atuais": nutrition,
        "corpo_ultimos_120_dias": body[-60:], "treino": training,
        "data_hoje": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
    }
    if meals:
        payload["refeicoes"] = meals
    if energy:
        payload["energia"] = energy
    if workouts:
        payload["treinos"] = workouts[:10]
    return json.dumps(payload, ensure_ascii=False)


def call_claude(api_key, system, user):
    import anthropic
    client = anthropic.Anthropic(api_key=api_key)
    msg = client.messages.create(model=MODEL, max_tokens=8000, system=system,
                                 messages=[{"role": "user", "content": user}])
    return "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")


PROFILE = {"sexo": "masculino", "idade": 36, "altura_cm": 168,
           "objetivo": "recomposição corporal (perder gordura e ganhar músculo): chegar a 19% de gordura, mantendo cerca de 72 kg",
           "alimentacao": "não gosta de sardinha; já tem na app estas dicas fixas: menos bolachas e cereais "
                          "(trocar por fruta, frutos secos ou aveia) e mais salmão e legumes"}


def build_insights(env, dry_run=False):
    errors = []
    # 1. Withings first so the rotated token is on disk before anything else can fail
    wd = fetch_withings(env, errors)
    body = wd["body"]

    # 2. gist
    weights, previous, meals = {}, None, []
    gist_id, gtoken = env.get("GIST_ID"), env.get("GIST_TOKEN")
    if gist_id and gtoken:
        try:
            gist = gist_get(gist_id, gtoken)
            weights = gist_file_json(gist, "weights.json", gtoken) or {}
            previous = gist_file_json(gist, "insights.json", gtoken)
            meals = recent_meals(gist_file_json(gist, "meals.json", gtoken))
        except Exception as e:
            errors.append("Gist: %s" % type(e).__name__)
    else:
        errors.append("Gist não configurado.")
    training = summarize_training(weights, names=exercise_names(weights))

    # 3. targets
    prev_nut = None
    if isinstance(previous, dict) and isinstance(previous.get("nutrition"), dict):
        try:
            prev_nut = clamp_nutrition(previous["nutrition"])
        except ValueError:
            prev_nut = None
    current = prev_nut or dict(DEFAULT_NUTRITION)
    workouts = wd["workouts"]  # todos (84 dias) para o resumo da app; o prompt corta a 10
    energy = build_energy(wd["activity"], wd["workouts"], current) if wd["activity"] else None

    # 4. AI
    summary, nutrition, food_feedback = None, current, None
    try:
        if not env.get("ANTHROPIC_API_KEY"):
            raise RuntimeError("ANTHROPIC_API_KEY em falta")
        text = call_claude(env["ANTHROPIC_API_KEY"], SYSTEM_PROMPT,
                           build_user_prompt(PROFILE, body, training, current, energy, workouts, meals))
        summary, nutrition = parse_ai_response(text)
        food_feedback = parse_food_feedback(text)
    except ValueError:
        errors.append("Não consegui ler a resposta da IA. Mantive as metas anteriores.")
    except Exception as e:
        errors.append("IA: %s" % type(e).__name__)
    if food_feedback is None and isinstance(previous, dict):
        food_feedback = previous.get("food_feedback")
    if summary is None:
        summary = (previous or {}).get("summary_md") if isinstance(previous, dict) else None
        summary = summary or "Hoje não foi possível gerar a análise. Tenta outra vez mais tarde."

    return {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "model": MODEL,
        "body": [{"date": r["date"], "weight_kg": r.get("weight_kg"), "fat_pct": r.get("fat_pct"),
                  "muscle_kg": r.get("muscle_kg")} for r in body],
        "energy": energy,
        "workouts": workouts,
        "summary_md": summary,
        "nutrition": nutrition,
        "previous_nutrition": current,
        "food_feedback": food_feedback,
        "errors": errors,
    }


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="print JSON, do not write the gist")
    args = ap.parse_args(argv)
    insights = build_insights(os.environ)
    if args.dry_run:
        print(json.dumps(insights, ensure_ascii=False, indent=2))
        return 0
    if not (os.environ.get("GIST_ID") and os.environ.get("GIST_TOKEN")):
        print("GIST_ID/GIST_TOKEN em falta", file=sys.stderr)
        return 1
    gist_write_insights(os.environ["GIST_ID"], os.environ["GIST_TOKEN"], insights)
    print("insights.json escrito (%d erros)" % len(insights["errors"]))
    print(" dados: %d pesagens, %d treinos, gasto médio 7d=%s kcal" % (len(insights.get("body") or []), len(insights.get("workouts") or []), (insights.get("energy") or {}).get("last7_avg_total_kcal_day")))
    for err in insights["errors"]:
        print(" -", err)
    return 0


if __name__ == "__main__":
    sys.exit(main())
