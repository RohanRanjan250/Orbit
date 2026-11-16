#!/usr/bin/env bash
# Run on the VPS. Adds the ownorbit nginx site next to the existing ones, without touching them.
# Needs the Cloudflare Origin Certificate at /etc/ssl/ownorbit/origin.pem and origin.key.
set -euo pipefail
cd "$(dirname "$0")"
[ -s /etc/ssl/ownorbit/origin.pem ] && [ -s /etc/ssl/ownorbit/origin.key ] || {
  echo "missing /etc/ssl/ownorbit/origin.pem or origin.key"; exit 1; }
chmod 600 /etc/ssl/ownorbit/origin.key

snip=/etc/nginx/snippets/ownorbit-cloudflare-only.conf
tmp=$(mktemp)
{ for u in https://www.cloudflare.com/ips-v4 https://www.cloudflare.com/ips-v6; do
    curl -fsS "$u" | sed -E '/^\s*$/d; s/^(.*)$/allow \1;/'; echo; done; echo "deny all;"; } > "$tmp"
grep -c '^allow ' "$tmp" | grep -qv '^0$' || { echo "could not fetch Cloudflare ranges"; exit 1; }
install -m 644 "$tmp" "$snip"; rm -f "$tmp"

install -m 644 nginx-ownorbit.conf /etc/nginx/sites-available/ownorbit
ln -sfn /etc/nginx/sites-available/ownorbit /etc/nginx/sites-enabled/ownorbit
if ! nginx -t; then
  rm -f /etc/nginx/sites-enabled/ownorbit
  echo "nginx -t failed; site disabled again, nothing reloaded"; exit 1
fi
systemctl reload nginx
echo "ownorbit site enabled"
