set -euo pipefail
TS=$(date +%Y%m%d-%H%M%S)
cp -a /etc/nginx/nginx.conf /etc/nginx/nginx.conf.bak-$TS
mkdir -p /var/www/letsencrypt
CERT=/opt/cf/cf_newsman.website.cert; KEY=/opt/cf/cf_newsman.website.key
if [ -f /etc/letsencrypt/live/newsman.website/fullchain.pem ]; then
  CERT=/etc/letsencrypt/live/newsman.website/fullchain.pem; KEY=/etc/letsencrypt/live/newsman.website/privkey.pem
fi
sed -e "s#__CERT__#$CERT#" -e "s#__KEY__#$KEY#" /home/sumadmin/newsman-deploy/newsman.website.nginx > /etc/nginx/sites-available/newsman.website
python3 - <<'PY'
p = '/etc/nginx/nginx.conf'; t = open(p).read()
i = t.find('server_name newsman.website;')
if i != -1:
    start = t.rfind('    server {', 0, i)
    end = t.index('    server {\n        listen 8080;')
    block = t[start:end]
    assert block.count('server_name newsman.website;') == 1 and block.count('{') == block.count('}'), block
    open(p, 'w').write(t[:start] + t[end:])
    print('removed inline newsman.website block from nginx.conf (%d lines)' % block.count('\n'))
PY
ln -sfn /etc/nginx/sites-available/newsman.website /etc/nginx/sites-enabled/newsman.website
if nginx -t 2>&1; then
  systemctl reload nginx && echo "nginx reloaded (cert: $CERT)"
else
  echo "nginx -t FAILED: rolling back"
  cp -a /etc/nginx/nginx.conf.bak-$TS /etc/nginx/nginx.conf
  rm -f /etc/nginx/sites-enabled/newsman.website
  nginx -t && systemctl reload nginx
  exit 1
fi
