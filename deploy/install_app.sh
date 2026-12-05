set -euo pipefail
id newsman >/dev/null 2>&1 || useradd --system --home-dir /srv/newsman --shell /usr/sbin/nologin newsman
mkdir -p /srv/newsman/logs
rsync -a --delete --exclude venv/ --exclude logs/ /home/sumadmin/newsman-deploy/app/ /srv/newsman/
chown -R newsman:newsman /srv/newsman
chmod 600 /srv/newsman/newsletter.toml
chmod 640 /srv/newsman/storage/*.db
[ -x /srv/newsman/venv/bin/python ] || sudo -u newsman python3 -m venv /srv/newsman/venv
sudo -u newsman /srv/newsman/venv/bin/pip install -q --disable-pip-version-check -r /srv/newsman/requirements.txt gunicorn
install -m 644 /home/sumadmin/newsman-deploy/newsman.service /etc/systemd/system/newsman.service
systemctl daemon-reload
systemctl enable --now newsman.service
systemctl restart newsman.service
sleep 3
systemctl is-active newsman.service
echo "no auth:   $(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8095/)"
echo "bad auth:  $(curl -s -o /dev/null -w '%{http_code}' -u guest:wrong http://127.0.0.1:8095/)"
echo "good auth: $(curl -s -o /dev/null -w '%{http_code}' -u guest:mellon http://127.0.0.1:8095/)"
curl -s -u guest:mellon http://127.0.0.1:8095/api/overview | python3 -c 'import json,sys; d=json.load(sys.stdin); print("version",d.get("version"),"| emails",d["totals"]["emails"],"| ask_enabled",d.get("ask_enabled"))'
echo "ask: $(curl -s -o /dev/null -w '%{http_code}' -u guest:mellon -X POST -H 'Content-Type: application/json' -d '{"question":"x"}' http://127.0.0.1:8095/api/query)"
