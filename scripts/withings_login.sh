#!/bin/zsh
# Gets a Withings refresh token for YOUR account and copies it to the clipboard.
# Reads Client ID/Secret from the Treinos app .env (never printed). Run on the Mac.
set -e
ENV="$HOME/Agents/App Treinos Sync Chico/.env"
val() { grep "^$1=" "$ENV" | head -1 | cut -d= -f2- | tr -d '"' | tr -d "'"; }
CID=$(val WITHINGS_CLIENT_ID); CSEC=$(val WITHINGS_CLIENT_SECRET)
REDIR="https://danielflopes.github.io/withings-oauth-redirect/"
[ -z "$CID" ] || [ -z "$CSEC" ] && { echo "Não encontrei o Client ID/Secret em $ENV"; exit 1; }
STATE=$(openssl rand -hex 8)
ENC_REDIR=$(python3 -c 'import urllib.parse,sys;print(urllib.parse.quote(sys.argv[1],safe=""))' "$REDIR")
open "https://account.withings.com/oauth2_user/authorize2?response_type=code&client_id=$CID&scope=user.metrics&redirect_uri=$ENC_REDIR&state=$STATE"
URL=$(osascript -e 'text returned of (display dialog "1) Entra com a TUA conta Withings e aceita.\n2) Copia o endereço completo da página onde fores parar (barra de cima do browser) e cola aqui. Tens 30 segundos." default answer "" with title "Withings")')
CODE=$(python3 -c 'import urllib.parse,sys;print(urllib.parse.parse_qs(urllib.parse.urlparse(sys.argv[1]).query).get("code",[""])[0])' "$URL")
[ -z "$CODE" ] && { echo "Não encontrei o código no endereço. Tenta outra vez."; exit 1; }
RESP=$(curl -s https://wbsapi.withings.net/v2/oauth2 --data-urlencode action=requesttoken --data-urlencode grant_type=authorization_code \
  --data-urlencode "client_id=$CID" --data-urlencode "client_secret=$CSEC" --data-urlencode "code=$CODE" --data-urlencode "redirect_uri=$REDIR")
RT=$(python3 -c 'import json,sys;d=json.loads(sys.argv[1]);print(d.get("body",{}).get("refresh_token","") if d.get("status")==0 else "")' "$RESP")
if [ -z "$RT" ]; then echo "A Withings recusou (o código expira em 30 s). Corre outra vez e sê rápido."; exit 1; fi
printf %s "$RT" | pbcopy
echo "✅ Refresh token copiado. Cola-o no GitHub como WITHINGS_REFRESH_TOKEN:"
echo "https://github.com/danielflopes/fitness-plan/settings/secrets/actions/WITHINGS_REFRESH_TOKEN"
open "https://github.com/danielflopes/fitness-plan/settings/secrets/actions/WITHINGS_REFRESH_TOKEN"
