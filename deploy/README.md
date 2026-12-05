# Deploying to newsman.website

Target: the VPS behind `newsman.website` (inventory: `capuchin/infra/all.ini`, `[server1]`).

- **App:** `/srv/newsman`, owned by the system user `newsman`. It runs as `newsman.service`: gunicorn on `127.0.0.1:8095`, with
  writes limited to `storage/` and `logs/`.
- **nginx:** `/etc/nginx/sites-available/newsman.website` (from `newsman.website.nginx`). It terminates TLS on 443 with a Let's Encrypt
  cert (certbot webroot `/var/www/letsencrypt`, renewal reloads nginx), proxies to the app, and keeps the
  `/login` honeypot. Port 80 redirects to HTTPS.
- **Auth:** HTTP Basic, enforced by the app from `[web].auth_user` + `auth_password_hash` in the server's
  `/srv/newsman/newsletter.toml` (mode 600). Make a hash with `python webserver.py --hash-password`.
- **Ask (AI):** `[web].ask_enabled = false` on the server. The `[llm]` key is already there, so set it to `true`
  and `sudo systemctl restart newsman` to enable it.
- The server config has no `[imap]` credentials. Ingest and summarize run locally, then you push fresh DBs.

## Redeploy

1. Build the bundle: tracked files except `tests/` and `misc/`, consistent DB snapshots via
   sqlite's backup API, and a `newsletter.toml` with only `[llm]`, `[web]` and `[logging]`.
2. rsync the bundle (as `app/`) plus this folder to `sumadmin@<vps>:newsman-deploy/`.
3. `sudo bash ~/newsman-deploy/install_app.sh` installs/updates the code, venv and service, then
   smoke-tests auth (expect 401/401/200, and 403 for Ask).
4. Run `sudo bash ~/newsman-deploy/install_nginx.sh` only if the vhost changed. It backs up nginx.conf, runs
   `nginx -t` and rolls back on failure.
5. `rm -rf ~/newsman-deploy` (it holds a config copy with the API key).

Note: `install_app.sh` rsyncs with `--delete`. A redeploy replaces the server's DBs with the uploaded
snapshots, which is intended: the server is a read-only mirror.
