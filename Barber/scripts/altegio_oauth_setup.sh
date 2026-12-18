#!/usr/bin/env bash
# Switch the bot to Altegio OAuth (the User Token stops working on 30 Dec 2026).
#
#   bash scripts/altegio_oauth_setup.sh
#
# Asks for the application's Client ID and Client Secret (Altegio → Developer Hub → the bot's
# application → API Access), checks them against https://api.alteg.io/oauth/token, optionally checks
# that the token sees location 297851 (needs the partner token), then writes
# ALTEGIO_CLIENT_ID / ALTEGIO_CLIENT_SECRET to the Vercel project's production environment.
# Nothing secret is printed. After it says ✅, redeploy the bot (the bot then uses OAuth by itself).
set -u
cd "$(dirname "$0")/.." || exit 1
LOCATION=297851

read -r -p "Altegio Client ID: " CID
read -r -s -p "Altegio Client Secret (не відображається): " SECRET; echo
if [ -z "$CID" ] || [ -z "$SECRET" ]; then echo "❌ Потрібні обидва: Client ID і Client Secret"; exit 1; fi

RESP=$(curl -s https://api.alteg.io/oauth/token --user "$CID:$SECRET" --data grant_type=client_credentials)
TOKEN=$(printf "%s" "$RESP" | python3 -c 'import json,sys
try:
    print(json.load(sys.stdin).get("access_token") or "")
except Exception:
    print("")')
if [ -z "$TOKEN" ]; then
  printf "%s" "$RESP" | python3 -c 'import json,sys
try:
    d = json.load(sys.stdin); print("❌ Altegio не видав токен:", d.get("error_description") or d.get("error") or d)
except Exception:
    print("❌ Altegio не видав токен (незрозуміла відповідь)")'
  unset SECRET RESP; exit 1
fi
echo "✅ Altegio видав токен застосунку"

read -r -s -p "Partner token для перевірки доступу до філії (Enter — пропустити): " PT; echo
if [ -n "$PT" ]; then
  CHECK=$(curl -s "https://api.alteg.io/api/v1/companies?my=1" -H "Accept: application/vnd.api.v2+json" \
    -H "Authorization: Bearer $PT, User $TOKEN")
  printf "%s" "$CHECK" | LOC=$LOCATION python3 -c 'import json,os,sys
try:
    d = json.load(sys.stdin)
except Exception:
    d = {}
items = d.get("data") if isinstance(d, dict) else None
ids = [str((x.get("id") if isinstance(x, dict) else x)) for x in (items or [])]
loc = os.environ["LOC"]
if loc in ids:
    print("✅ Застосунок бачить філію", loc)
else:
    msg = (d.get("meta") or {}).get("message") if isinstance(d, dict) else None
    print("⚠️ Застосунок не бачить філію %s%s. Підключіть його до філії в Altegio, інакше записи не працюватимуть." % (loc, (" (" + msg + ")") if msg else ""))'
fi
unset PT TOKEN RESP CHECK

ok=1
for pair in "ALTEGIO_CLIENT_ID:$CID" "ALTEGIO_CLIENT_SECRET:$SECRET"; do
  name=${pair%%:*}; value=${pair#*:}
  vercel env rm "$name" production --yes >/dev/null 2>&1
  printf "%s" "$value" | vercel env add "$name" production >/dev/null 2>&1 || ok=0
done
unset SECRET CID
if [ $ok = 1 ]; then
  echo "✅ ALTEGIO_CLIENT_ID і ALTEGIO_CLIENT_SECRET записано у Vercel. Напишіть у чат: готово — бот перейде на OAuth після викладки."
else
  echo "❌ Не вдалося записати у Vercel (перевірте, що vercel CLI залогінений)"
fi
