#!/usr/bin/env bash
# Run on the VPS. Adds the ownorbit nginx site next to the existing ones, without touching them.
# Needs the Cloudflare Origin Certificate at /etc/ssl/ownorbit/origin.pem and origin.key.
set -euo pipefail
cd "$(dirname "$0")"
[ -s /etc/ssl/ownorbit/origin.pem ] && [ -s /etc/ssl/ownorbit/origin.key ] || {
  echo "missing /etc/ssl/ownorbit/origin.pem or origin.key"; exit 1; }
chmod 600 /etc/ssl/ownorbit/origin.key

snip=/etc/nginx/snippets/ownorbit-cloudflare-ranges.conf
tmp=$(mktemp)
for u in https://www.cloudflare.com/ips-v4 https://www.cloudflare.com/ips-v6; do
  curl -fsS "$u" | sed -E '/^[[:space:]]*$/d; s/^(.*)$/\1 1;/'; echo
done | sed '/^$/d' > "$tmp"
[ "$(wc -l < "$tmp")" -gt 10 ] || { echo "could not fetch Cloudflare ranges"; exit 1; }
install -m 644 "$tmp" "$snip"; rm -f "$tmp"
rm -f /etc/nginx/snippets/ownorbit-cloudflare-only.conf   # older allow/deny form

install -m 644 nginx-ownorbit.conf /etc/nginx/sites-available/ownorbit
ln -sfn /etc/nginx/sites-available/ownorbit /etc/nginx/sites-enabled/ownorbit
if ! nginx -t; then
  rm -f /etc/nginx/sites-enabled/ownorbit
  echo "nginx -t failed; site disabled again, nothing reloaded"; exit 1
fi
systemctl reload nginx
echo "ownorbit site enabled"
