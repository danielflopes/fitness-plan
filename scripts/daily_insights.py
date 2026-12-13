#!/usr/bin/env python3
"""Daily insights pipeline: Withings + gist training data -> Claude -> gist insights.json.

Env:
  WITHINGS_CLIENT_ID, WITHINGS_CLIENT_SECRET, WITHINGS_REFRESH_TOKEN (optional)
  NEW_REFRESH_TOKEN_FILE   file where the rotated Withings refresh token is written
  STRAVA_CLIENT_ID, STRAVA_CLIENT_SECRET, STRAVA_REFRESH_TOKEN (optional)
  STRAVA_NEW_REFRESH_TOKEN_FILE   file where a changed Strava refresh token is written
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
STRAVA_TOKEN_URL = "https://www.strava.com/oauth/token"
STRAVA_API = "https://www.strava.com/api/v3"
STRAVA_WEEKS = 8
STRAVA_DETAIL_WEEKS = 4
STRAVA_MAX_DETAIL_CALLS = 40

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
    '"carbs_g":[min,max], "fat_g":[min,max], "why":"..."}}. '
    'O summary_md tem 3 secções em negrito: **O que correu bem**, **A melhorar**, **Sugestão para esta semana**; '
    "cada uma com 1 ou 2 linhas curtas (no máximo 15 palavras cada) que começam por '- '. Sê muito breve: "
    "o texto todo deve ser curto. O campo why tem 1 frase curta a explicar porque estas metas (ou porque ficam iguais). "
    "Nunca menciones códigos ou chaves internas (como wD-0 ou wB-2); usa sempre os nomes dos exercícios "
    "exatamente como te são dados. "
    "Podes usar o cardio do Strava e as calorias gastas (campo strava) para ajustar as metas de nutrição, "
    "se esses dados existirem."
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


def fetch_body(env, errors, now=None):
    """Returns body list; writes rotated refresh token to NEW_REFRESH_TOKEN_FILE right away."""
    cid, sec, rt = (env.get("WITHINGS_CLIENT_ID"), env.get("WITHINGS_CLIENT_SECRET"),
                    env.get("WITHINGS_REFRESH_TOKEN"))
    if not (cid and sec and rt):
        errors.append("Withings não configurado (faltam credenciais).")
        return []
    now = now or datetime.now(timezone.utc)
    try:
        access, new_rt = withings_refresh(cid, sec, rt)
        path = env.get("NEW_REFRESH_TOKEN_FILE")
        if path and new_rt:
            with open(path, "w") as f:
                f.write(new_rt)
        groups = withings_getmeas(access, int((now - timedelta(days=BODY_DAYS)).timestamp()),
                                  int(now.timestamp()))
        return parse_measures(groups)
    except Exception as e:  # never include secrets in the message
        errors.append("Withings: %s" % type(e).__name__ + (": %s" % _safe(e)))
        return []


def _safe(e):
    s = str(e)
    return re.sub(r"(token|secret|key)=[^&\s]+", r"\1=***", s)[:200]


# ── Strava ───────────────────────────────────────────────────────────

def strava_refresh(client_id, client_secret, refresh_token):
    import requests
    r = requests.post(STRAVA_TOKEN_URL, data={
        "client_id": client_id, "client_secret": client_secret,
        "refresh_token": refresh_token, "grant_type": "refresh_token"}, timeout=20)
    r.raise_for_status()
    d = r.json()
    return d["access_token"], d.get("refresh_token")


def strava_get(access_token, path, params=None):
    import requests
    r = requests.get(STRAVA_API + path, params=params or {},
                     headers={"Authorization": "Bearer " + access_token}, timeout=20)
    r.raise_for_status()
    return r.json()


def strava_list_activities(access_token, after_epoch):
    out, page = [], 1
    while page <= 10:
        batch = strava_get(access_token, "/athlete/activities",
                           {"after": after_epoch, "per_page": 100, "page": page})
        if not isinstance(batch, list) or not batch:
            break
        out.extend(a for a in batch if isinstance(a, dict))
        if len(batch) < 100:
            break
        page += 1
    return out


def _act_date(a):
    return _date(a.get("start_date_local") or a.get("start_date"))


def summarize_strava(activities, today=None):
    """Numbers-only Strava summary (no names, titles, locations or polylines)."""
    today = today or datetime.now(timezone.utc).date()
    monday = today - timedelta(days=today.weekday())
    weeks = {monday - timedelta(weeks=i): {"count": 0, "minutes": 0.0, "kcal": 0.0, "distance_km": 0.0}
             for i in range(STRAVA_WEEKS)}
    sports, rows = {}, []
    for a in activities or []:
        if not isinstance(a, dict):
            continue
        d = _act_date(a)
        if not d:
            continue
        minutes = (to_num(a.get("moving_time")) or 0) / 60.0
        kcal = to_num(a.get("calories")) or 0.0
        km = (to_num(a.get("distance")) or 0) / 1000.0
        sport = str(a.get("sport_type") or a.get("type") or "Other")
        wk = weeks.get(d - timedelta(days=d.weekday()))
        if wk is not None:
            wk["count"] += 1
            wk["minutes"] += minutes
            wk["kcal"] += kcal
            wk["distance_km"] += km
        sp = sports.setdefault(sport, {"sport_type": sport, "count": 0, "minutes": 0.0, "kcal": 0.0})
        sp["count"] += 1
        sp["minutes"] += minutes
        sp["kcal"] += kcal
        row = {"date": d.isoformat(), "sport_type": sport, "minutes": round(minutes),
               "kcal": round(kcal), "distance_km": round(km, 1)}
        hr = to_num(a.get("average_heartrate"))
        if hr:
            row["avg_hr"] = round(hr)
        rows.append(row)
    rows.sort(key=lambda r: r["date"], reverse=True)
    return {
        "weeks": [{"week_start": k.isoformat(), "count": v["count"], "minutes": round(v["minutes"]),
                   "kcal": round(v["kcal"]), "distance_km": round(v["distance_km"], 1)}
                  for k, v in sorted(weeks.items())],
        "by_sport": [{"sport_type": v["sport_type"], "count": v["count"], "minutes": round(v["minutes"]),
                      "kcal": round(v["kcal"])}
                     for v in sorted(sports.values(), key=lambda x: -x["count"])],
        "recent": rows[:10],
    }


def fetch_strava(env, errors, now=None):
    """Returns the Strava summary dict or None. Never raises; errors carry no secrets."""
    cid, sec, rt = (env.get("STRAVA_CLIENT_ID"), env.get("STRAVA_CLIENT_SECRET"),
                    env.get("STRAVA_REFRESH_TOKEN"))
    if not (cid and sec and rt):
        return None
    now = now or datetime.now(timezone.utc)
    try:
        access, new_rt = strava_refresh(cid, sec, rt)
        path = env.get("STRAVA_NEW_REFRESH_TOKEN_FILE")
        if path and new_rt and new_rt != rt:
            with open(path, "w") as f:
                f.write(new_rt)
        today = now.date()
        start = today - timedelta(days=today.weekday()) - timedelta(weeks=STRAVA_WEEKS - 1)
        after = int(datetime(start.year, start.month, start.day, tzinfo=timezone.utc).timestamp())
        acts = strava_list_activities(access, after)
        acts.sort(key=lambda a: str(a.get("start_date_local") or a.get("start_date") or ""), reverse=True)
        cutoff = today - timedelta(weeks=STRAVA_DETAIL_WEEKS)
        calls = 0
        for a in acts:
            d = _act_date(a)
            if calls >= STRAVA_MAX_DETAIL_CALLS or not d or d < cutoff or a.get("id") is None:
                continue
            calls += 1
            try:
                det = strava_get(access, "/activities/%s" % a["id"])
                if isinstance(det, dict) and det.get("calories") is not None:
                    a["calories"] = det["calories"]
            except Exception as e:
                errors.append("Strava detalhe: %s" % type(e).__name__)
                break
        return summarize_strava(acts, today)
    except Exception as e:
        errors.append("Strava: %s" % type(e).__name__ + (": %s" % _safe(e)))
        return None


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


def build_user_prompt(profile, body, training, nutrition, strava=None):
    payload = {
        "perfil": profile, "metas_atuais": nutrition,
        "corpo_ultimos_120_dias": body[-60:], "treino": training,
        "data_hoje": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
    }
    if strava:
        payload["strava_cardio"] = strava
    return json.dumps(payload, ensure_ascii=False)


def call_claude(api_key, system, user):
    import anthropic
    client = anthropic.Anthropic(api_key=api_key)
    msg = client.messages.create(model=MODEL, max_tokens=2000, system=system,
                                 messages=[{"role": "user", "content": user}])
    return "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")


PROFILE = {"sexo": "masculino", "idade": 35, "altura_cm": 168,
           "objetivo": "recomposição corporal (perder gordura e ganhar músculo)"}


def build_insights(env, dry_run=False):
    errors = []
    # 1. Withings first so the rotated token is on disk before anything else can fail
    body = fetch_body(env, errors)
    strava = fetch_strava(env, errors)

    # 2. gist
    weights, previous = {}, None
    gist_id, gtoken = env.get("GIST_ID"), env.get("GIST_TOKEN")
    if gist_id and gtoken:
        try:
            gist = gist_get(gist_id, gtoken)
            weights = gist_file_json(gist, "weights.json", gtoken) or {}
            previous = gist_file_json(gist, "insights.json", gtoken)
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

    # 4. AI
    summary, nutrition = None, current
    try:
        if not env.get("ANTHROPIC_API_KEY"):
            raise RuntimeError("ANTHROPIC_API_KEY em falta")
        text = call_claude(env["ANTHROPIC_API_KEY"], SYSTEM_PROMPT,
                           build_user_prompt(PROFILE, body, training, current, strava))
        summary, nutrition = parse_ai_response(text)
    except ValueError:
        errors.append("Não consegui ler a resposta da IA. Mantive as metas anteriores.")
    except Exception as e:
        errors.append("IA: %s" % type(e).__name__)
    if summary is None:
        summary = (previous or {}).get("summary_md") if isinstance(previous, dict) else None
        summary = summary or "Hoje não foi possível gerar a análise. Tenta outra vez mais tarde."

    return {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "model": MODEL,
        "body": [{"date": r["date"], "weight_kg": r.get("weight_kg"), "fat_pct": r.get("fat_pct"),
                  "muscle_kg": r.get("muscle_kg")} for r in body],
        "strava": strava,
        "summary_md": summary,
        "nutrition": nutrition,
        "previous_nutrition": current,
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
    for err in insights["errors"]:
        print(" -", err)
    return 0


if __name__ == "__main__":
    sys.exit(main())
