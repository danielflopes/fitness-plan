#!/bin/zsh
# Gets a Strava refresh token for YOUR account and copies it to the clipboard.
# Asks for the Client ID / Secret of your Strava API app (never printed or saved). Run on the Mac.
set -e
REDIR="https://danielflopes.github.io/fitness-plan/withings-callback.html"
ask() { osascript -e "text returned of (display dialog \"$1\" default answer \"\" $2 with title \"Strava\")"; }
CID=$(ask "Cola o Client ID da tua app Strava:" "")
CSEC=$(ask "Cola o Client Secret:" "with hidden answer")
CID=$(printf %s "$CID" | tr -d '[:space:]'); CSEC=$(printf %s "$CSEC" | tr -d '[:space:]')
if [ -z "$CID" ] || [ -z "$CSEC" ]; then echo "Faltou o Client ID ou o Secret."; exit 1; fi
ENC_REDIR=$(python3 -c 'import urllib.parse,sys;print(urllib.parse.quote(sys.argv[1],safe=""))' "$REDIR")
open "https://www.strava.com/oauth/authorize?client_id=$CID&response_type=code&redirect_uri=$ENC_REDIR&approval_prompt=force&scope=read,activity:read_all"
IN=$(ask "1) Entra com a TUA conta Strava e aceita (mantém a opção de ver todas as atividades).\n2) Na página seguinte carrega em Copiar código e cola aqui (ou cola o endereço completo)." "")
CODE=$(python3 -c 'import urllib.parse,sys;s=sys.argv[1].strip();print(urllib.parse.parse_qs(urllib.parse.urlparse(s).query).get("code",[""])[0] if "code=" in s else s)' "$IN")
if [ -z "$CODE" ]; then echo "Não recebi o código. Tenta outra vez."; exit 1; fi
RESP=$(curl -s https://www.strava.com/oauth/token -d "client_id=$CID" --data-urlencode "client_secret=$CSEC" \
  --data-urlencode "code=$CODE" -d grant_type=authorization_code)
RT=$(python3 -c 'import json,sys
try: print(json.loads(sys.argv[1]).get("refresh_token",""))
except Exception: print("")' "$RESP")
if [ -z "$RT" ]; then echo "A Strava recusou o código. Corre outra vez e sê rápido."; exit 1; fi
AT=$(python3 -c 'import json,sys
try: print(json.loads(sys.argv[1]).get("access_token",""))
except Exception: print("")' "$RESP")
CHK=$(curl -s -o /dev/null -w "%{http_code}" -H "Authorization: Bearer $AT" "https://www.strava.com/api/v3/athlete/activities?per_page=1")
if [ "$CHK" != "200" ]; then echo "⚠️ O Strava não deu acesso às atividades (erro $CHK). Na página do Strava deixa marcada a caixa das atividades e corre outra vez."; exit 1; fi
echo "✓ Acesso às atividades confirmado."
printf %s "$RT" | pbcopy
echo "✅ Refresh token copiado. Cola-o no segredo STRAVA_REFRESH_TOKEN (não no da Withings)."
echo "Faltam também os segredos STRAVA_CLIENT_ID e STRAVA_CLIENT_SECRET (os mesmos valores que usaste aqui)."
open "https://github.com/danielflopes/fitness-plan/settings/secrets/actions/STRAVA_REFRESH_TOKEN"
