#!/usr/bin/env bash
# Raise nginx's upload limit on the running backend host (default is 1 MB, which rejects
# phone photos, audio and documents with "413 Request Entity Too Large").
#
# Safe to re-run. Sets the limit for every site (http level) and replaces any smaller
# client_max_body_size in the site config (keeping certbot's SSL lines). Validates with
# `nginx -t` and restores the backups if validation fails.
#
# Usage (on the EC2 host):  sudo bash raise-upload-limit.sh [50M] [/etc/nginx/sites-available/app]
set -euo pipefail

LIMIT="${1:-50M}"
SITE="${2:-/etc/nginx/sites-available/app}"
CONF=/etc/nginx/conf.d/upload-size.conf
STAMP=$(date +%Y%m%d%H%M%S)

[ -f "$SITE" ] || { echo "Site config not found: $SITE" >&2; exit 1; }

cp "$SITE" "$SITE.bak.$STAMP"
echo "Backup: $SITE.bak.$STAMP"
[ -f "$CONF" ] && cp "$CONF" "$CONF.bak.$STAMP"

echo "client_max_body_size $LIMIT;" > "$CONF"
echo "Wrote $CONF"

# A value inside a server/location block overrides the http-level one: make those match too.
if grep -qE '^[[:space:]]*client_max_body_size' "$SITE"; then
  sed -i -E "s#^([[:space:]]*)client_max_body_size[^;]*;#\1client_max_body_size $LIMIT;#" "$SITE"
  echo "Updated client_max_body_size in $SITE"
fi

if nginx -t; then
  systemctl reload nginx
  echo "nginx reloaded. Upload limit is now $LIMIT."
else
  echo "nginx -t failed; restoring backups." >&2
  cp "$SITE.bak.$STAMP" "$SITE"
  if [ -f "$CONF.bak.$STAMP" ]; then cp "$CONF.bak.$STAMP" "$CONF"; else rm -f "$CONF"; fi
  nginx -t && systemctl reload nginx
  exit 1
fi
