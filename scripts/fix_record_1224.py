"""Corrige o peso de 24/12/2026 (agachamento wB-0 e peso morto wB-1): 42.5 -> 41.5 por lado."""
import json, os, urllib.request
GID, TOK = os.environ["GIST_ID"], os.environ["GIST_TOKEN"]
H = {"Authorization": "Bearer " + TOK, "Accept": "application/vnd.github+json"}
g = json.load(urllib.request.urlopen(urllib.request.Request(f"https://api.github.com/gists/{GID}", headers=H)))
d = json.loads(g["files"]["weights.json"]["content"])
n = 0
for k in ("wB-0", "wB-1"):
    h = d["history"].get(k, {})
    if h.get("2026-12-24") == "42.5":
        h["2026-12-24"] = "41.5"; n += 1
for s in d["sessions"]:
    if s.get("date") != "2026-12-24" or s.get("day") != "B":
        continue
    tot = 0
    for k, ex in s["exercises"].items():
        if k in ("wB-0", "wB-1"):
            for st in ex["sets"]:
                if st["w"] == "42.5":
                    st["w"] = "41.5"; n += 1
                st["vol"] = round((float(st["w"]) * ex["mult"] + ex["barKg"]) * float(st["r"]))
            ex["vol"] = sum(st["vol"] for st in ex["sets"])
        tot += ex["vol"]
    s["vol"] = tot
print("alterações:", n)
if n:
    body = json.dumps({"files": {"weights.json": {"content": json.dumps(d, indent=2, ensure_ascii=False)}}}).encode()
    urllib.request.urlopen(urllib.request.Request(f"https://api.github.com/gists/{GID}", data=body, method="PATCH", headers=H))
    print("gist atualizado")
