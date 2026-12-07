#!/usr/bin/env bash
# Is Meraya still healthy? Checks through Cloudflare (what customers see) and on the origin itself.
set -u
: "${VPS:?set VPS=root@<your-vps-ip>}"
ok=1
for url in https://meraya.co.in/ https://www.meraya.co.in/ https://api.meraya.co.in/get_all_products; do
  code=$(curl -s -o /dev/null -m 15 -w "%{http_code} %{time_total}s" "$url")
  echo "edge   $url -> $code"; [[ $code == 200* ]] || ok=0
done
ssh -o BatchMode=yes -p 22 "$VPS" '
  for h in meraya.co.in api.meraya.co.in; do
    p=/; [ $h = api.meraya.co.in ] && p=/get_all_products
    printf "origin %s -> " $h; curl -sk -o /dev/null -m 10 -w "%{http_code}\n" --resolve $h:443:127.0.0.1 https://$h$p
  done
  printf "services: "; for s in nginx mysql meraya; do printf "%s=%s " $s $(systemctl is-active $s); done; echo
  free -m | awk "/Mem:/{print \"mem used/avail MB:\", \$3, \$7} /Swap:/{print \"swap total/used MB:\", \$2, \$3}"; uptime | sed "s/.*load/load/"' | tee /tmp/meraya-origin.txt
grep -q "origin meraya.co.in -> 200" /tmp/meraya-origin.txt && grep -q "origin api.meraya.co.in -> 200" /tmp/meraya-origin.txt \
  && grep -q "nginx=active mysql=active meraya=active" /tmp/meraya-origin.txt || ok=0
[ $ok = 1 ] && echo "MERAYA HEALTHY" || { echo "MERAYA CHECK FAILED"; exit 1; }
