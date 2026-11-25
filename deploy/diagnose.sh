#!/usr/bin/env bash
#
# Work out which layer is returning the 404. Run on the server over SSH:
#
#     bash deploy/diagnose.sh yourdomain.com
#
# Read-only — starts nothing, changes nothing.

set -uo pipefail

DOMAIN="${1:-}"
PORT="${PORT:-4000}"
WEB="${2:-$HOME/public_html}"

ok()   { printf '  \033[32mOK\033[0m    %s\n' "$1"; }
bad()  { printf '  \033[31mFAIL\033[0m  %s\n' "$1"; }
info() { printf '        %s\n' "$1"; }
hdr()  { printf '\n\033[1m%s\033[0m\n' "$1"; }

[[ -n "$DOMAIN" ]] || { echo "usage: bash deploy/diagnose.sh <domain> [docroot]"; exit 1; }

hdr "1. Is the Python API running and listening on 127.0.0.1:$PORT?"
if curl -fsS --max-time 5 "http://127.0.0.1:$PORT/health" >/dev/null 2>&1; then
  ok "backend answers /health on 127.0.0.1:$PORT"
  info "$(curl -fsS --max-time 5 "http://127.0.0.1:$PORT/health")"
else
  bad "nothing healthy on 127.0.0.1:$PORT"
  info "The API is down. Nothing below can work until it is up."
  info "Check:  systemctl --user status <your-unit>   (or: ps aux | grep uvicorn)"
  info "Logs:   tail -50 server-python/logs/app.log"
  info ""
  info "Try starting it in the foreground to see the real error:"
  info "  cd server-python && python -m uvicorn app.main:app --host 127.0.0.1 --port $PORT"
  info ""
  info "If it dies at import with 'ValueError: Colors must be aRGB hex values',"
  info "you are running the old report_excel.py — pull the fix."
fi

hdr "2. Does the docroot actually hold a built frontend?"
if [[ -f "$WEB/index.html" ]]; then
  ok "$WEB/index.html exists"
  ENTRY=$(grep -oE 'assets/index-[A-Za-z0-9_-]+\.js' "$WEB/index.html" | head -1)
  if [[ -n "$ENTRY" && -f "$WEB/$ENTRY" ]]; then
    ok "entry bundle present: $ENTRY"
  else
    bad "index.html references '$ENTRY' which is missing — redeploy the zip"
  fi
else
  bad "no index.html in $WEB — wrong docroot, or the deploy never ran"
fi

hdr "3. Is the .htaccess in place?"
if [[ -f "$WEB/.htaccess" ]]; then
  ok ".htaccess exists"
  if grep -q 'RewriteRule \^api/' "$WEB/.htaccess"; then
    ok "it contains an /api proxy rule"
  else
    bad "it has NO /api proxy rule — this is almost certainly your 404"
    info "Fix: cp deploy/htaccess-docroot.conf $WEB/.htaccess"
  fi
else
  bad "NO .htaccess in $WEB — this is almost certainly your 404"
  info "Apache has no rule for /api, so it looks for a file at ./api/auth/login,"
  info "finds nothing, and returns 404."
  info "Fix: cp deploy/htaccess-docroot.conf $WEB/.htaccess"
fi

hdr "4. Is mod_proxy available? (the [P] rewrite flag needs it)"
MODS=$(apachectl -M 2>/dev/null || httpd -M 2>/dev/null || echo "")
if [[ -z "$MODS" ]]; then
  info "can't list modules without root — check in cPanel, or just test step 6"
else
  for m in proxy_module proxy_http_module rewrite_module headers_module; do
    grep -q "$m" <<<"$MODS" && ok "$m loaded" || bad "$m NOT loaded"
  done
fi

hdr "5. Does the app answer through the PUBLIC domain?"
CODE=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "https://$DOMAIN/") || true
[[ "$CODE" == 200 ]] && ok "GET https://$DOMAIN/ -> 200" || bad "GET https://$DOMAIN/ -> $CODE"

hdr "6. THE KEY TEST — does /api reach the backend?"
CODE=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "https://$DOMAIN/api/auth/config") || true
case "$CODE" in
  200) ok "GET https://$DOMAIN/api/auth/config -> 200. The proxy works."
       info "If login still fails, the problem is credentials or the database, not routing." ;;
  404) bad "-> 404. Apache is NOT proxying /api. This is your bug."
       info "Install deploy/htaccess-docroot.conf as $WEB/.htaccess and retest." ;;
  503) bad "-> 503. Apache IS proxying, but nothing is listening on 127.0.0.1:$PORT."
       info "Routing is fine — start the API (see step 1)." ;;
  502) bad "-> 502. Proxied, but the backend errored. Check server-python/logs/app.log." ;;
  400) bad "-> 400. Likely 'Invalid host header'."
       info "Add $DOMAIN to TRUSTED_HOSTS in server-python/.env and restart." ;;
  000) bad "-> no response. DNS, TLS, or the host is unreachable." ;;
  *)   bad "-> $CODE (unexpected)" ;;
esac

hdr "7. Is the response HTML instead of JSON?"
CT=$(curl -s -o /dev/null -w '%{content_type}' --max-time 10 "https://$DOMAIN/api/auth/config" || echo "")
if [[ "$CT" == *json* ]]; then
  ok "content-type: $CT"
elif [[ "$CT" == *html* ]]; then
  bad "content-type: $CT — the SPA fallback is swallowing /api"
  info "The /api rule must come BEFORE the fallback. Use the supplied file as-is."
else
  info "content-type: ${CT:-none}"
fi

printf '\n'
