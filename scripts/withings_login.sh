#!/bin/zsh
# Gets a Withings refresh token for YOUR account and copies it to the clipboard.
# Asks for the Client ID / Secret of your Withings developer app (never printed or saved). Run on the Mac.
set -e
REDIR="https://danielflopes.github.io/fitness-plan/withings-callback.html"
ask() { osascript -e "text returned of (display dialog \"$1\" default answer \"\" $2 with title \"Withings\")"; }
CID=$(ask "Cola o Client ID da tua app Withings:" "")
CSEC=$(ask "Cola o Client Secret:" "with hidden answer")
CID=$(printf %s "$CID" | tr -d '[:space:]'); CSEC=$(printf %s "$CSEC" | tr -d '[:space:]')
if [ -z "$CID" ] || [ -z "$CSEC" ]; then echo "Faltou o Client ID ou o Secret."; exit 1; fi
STATE=$(openssl rand -hex 8)
ENC_REDIR=$(python3 -c 'import urllib.parse,sys;print(urllib.parse.quote(sys.argv[1],safe=""))' "$REDIR")
ENC_SCOPE=$(python3 -c 'import urllib.parse;print(urllib.parse.quote("user.metrics,user.activity",safe=""))')
open "https://account.withings.com/oauth2_user/authorize2?response_type=code&client_id=$CID&scope=$ENC_SCOPE&redirect_uri=$ENC_REDIR&state=$STATE"
IN=$(ask "1) Entra com a TUA conta Withings e aceita.\n2) Na página seguinte carrega em Copiar código e cola aqui. Tens 30 segundos." "")
CODE=$(python3 -c 'import urllib.parse,sys;s=sys.argv[1].strip();print(urllib.parse.parse_qs(urllib.parse.urlparse(s).query).get("code",[""])[0] if "code=" in s else s)' "$IN")
if [ -z "$CODE" ]; then echo "Não recebi o código. Tenta outra vez."; exit 1; fi
RESP=$(curl -s https://wbsapi.withings.net/v2/oauth2 --data-urlencode action=requesttoken --data-urlencode grant_type=authorization_code \
  --data-urlencode "client_id=$CID" --data-urlencode "client_secret=$CSEC" --data-urlencode "code=$CODE" --data-urlencode "redirect_uri=$REDIR")
RT=$(python3 -c 'import json,sys;d=json.loads(sys.argv[1]);print(d.get("body",{}).get("refresh_token","") if d.get("status")==0 else "")' "$RESP")
if [ -z "$RT" ]; then
  ERR=$(python3 -c 'import json,sys;d=json.loads(sys.argv[1]);print(d.get("status"),str(d.get("error",""))[:120])' "$RESP")
  echo "A Withings recusou: $ERR"
  echo "Se diz 'client id/secret', o ID ou o Secret estão errados. Senão, corre outra vez e sê rápido (o código dura 30 s)."
  exit 1
fi
printf %s "$RT" | pbcopy
echo "✅ Refresh token copiado. Cola-o no GitHub como WITHINGS_REFRESH_TOKEN."
open "https://github.com/danielflopes/fitness-plan/settings/secrets/actions/WITHINGS_REFRESH_TOKEN"
