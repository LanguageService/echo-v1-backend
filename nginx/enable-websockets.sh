#!/usr/bin/env bash
# Enable WebSocket proxying on the running backend host (nginx in front of daphne).
#
# Safe to re-run. Backs up the site config, patches only the location that proxies to
# 127.0.0.1:8000 (keeping the certbot-managed SSL lines), validates with `nginx -t`,
# and restores the backup if validation fails.
#
# Usage (on the EC2 host):  sudo bash enable-websockets.sh [/etc/nginx/sites-available/app]
set -euo pipefail

SITE="${1:-/etc/nginx/sites-available/app}"
MAP_FILE=/etc/nginx/conf.d/websocket-upgrade.conf
STAMP=$(date +%Y%m%d%H%M%S)

[ -f "$SITE" ] || { echo "Site config not found: $SITE" >&2; exit 1; }

cp "$SITE" "$SITE.bak.$STAMP"
echo "Backup: $SITE.bak.$STAMP"

if [ ! -f "$MAP_FILE" ]; then
  cat > "$MAP_FILE" <<'EOF'
map $http_upgrade $connection_upgrade {
    default upgrade;
    ''      close;
}
EOF
  echo "Wrote $MAP_FILE"
fi

if grep -q 'proxy_set_header Upgrade' "$SITE"; then
  echo "Upgrade headers already present in $SITE; nothing to patch."
else
  # Insert after every proxy_pass to the app (covers both :80 and certbot's :443 blocks).
  sed -i -E 's#^([[:space:]]*)proxy_pass http://127\.0\.0\.1:8000;#&\
\1proxy_http_version 1.1;\
\1proxy_set_header Upgrade $http_upgrade;\
\1proxy_set_header Connection $connection_upgrade;\
\1proxy_read_timeout 3600s;\
\1proxy_send_timeout 3600s;#' "$SITE"
  echo "Patched $SITE"
fi

if nginx -t; then
  systemctl reload nginx
  echo "nginx reloaded. WebSockets enabled."
else
  echo "nginx -t failed; restoring backup." >&2
  cp "$SITE.bak.$STAMP" "$SITE"
  nginx -t && systemctl reload nginx
  exit 1
fi
