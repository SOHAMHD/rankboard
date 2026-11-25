# Server 61 — commands to bring the SEO Dashboard live

**Server:** 178.63.149.211 · **Domain:** infyappseodashboard.website · Needs root

The 8 Sept migration copied `/home/` but nothing from `/etc/`. Three configs are
missing: the firewall rule for the database, the service that runs the API, and
the Apache rule that routes `/api` to it. Hence: login page loads, Sign In 404s.

Run the steps in order. Each has a check — don't continue if it fails.

---

### 0. Confirm you're on the right server

```bash
ip -4 addr show | grep inet
```

Must show `178.63.149.211`. Stop if it doesn't.

---

### 1. Open the firewall for PostgreSQL

```bash
grep '^TCP_OUT' /etc/csf/csf.conf          # note the current value first
sed -i 's/^TCP_OUT = "\(.*\)"/TCP_OUT = "\1,5432,6543"/' /etc/csf/csf.conf
grep '^TCP_OUT' /etc/csf/csf.conf          # must now end in ,5432,6543
csf -r
```

If the second `grep` is unchanged, the line format differs — edit the file by
hand and add `,5432,6543` inside the `TCP_OUT` quotes.

**Check** — both must say `succeeded`:

```bash
nc -zv aws-1-ap-northeast-2.pooler.supabase.com 5432
nc -zv aws-1-ap-northeast-2.pooler.supabase.com 6543
```

---

### 2. Confirm the app starts

```bash
cd /home/infyappseodashbo/rankboard/server-python
sudo -u infyappseodashbo .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 4000
```

**Check** from a second terminal — must return `{"ok":true}`:

```bash
curl -sS http://127.0.0.1:4000/health; echo
```

Then Ctrl-C.

---

### 3. Run it as a service

```bash
cat > /etc/systemd/system/seo-dashboard.service <<'EOF'
[Unit]
Description=SEO Dashboard API
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=infyappseodashbo
Group=infyappseodashbo
WorkingDirectory=/home/infyappseodashbo/rankboard/server-python
ExecStart=/home/infyappseodashbo/rankboard/server-python/.venv/bin/python \
    -m uvicorn app.main:app --host 127.0.0.1 --port 4000 --workers 2 --proxy-headers
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now seo-dashboard
```

**Check** — `active (running)` and `{"ok":true}`:

```bash
systemctl status seo-dashboard --no-pager
curl -sS http://127.0.0.1:4000/health; echo
```

---

### 4. Route `/api` to the API

First, two prerequisites — both must pass, or the proxy silently won't work:

```bash
httpd -M | grep -E 'proxy_module|proxy_http_module'   # must list both
getenforce                                            # see note below
```

If `getenforce` says `Enforcing`, SELinux blocks Apache from opening local
network connections and the proxy will return 503. Allow it:

```bash
setsebool -P httpd_can_network_connect 1
```

Then:

```bash
U=infyappseodashbo
D=infyappseodashboard.website

for T in std ssl; do
  mkdir -p /etc/apache2/conf.d/userdata/$T/2_4/$U/$D
  cat > /etc/apache2/conf.d/userdata/$T/2_4/$U/$D/proxy.conf <<'EOF'
ProxyPreserveHost On
ProxyPass /.well-known/ !
ProxyPass /api/ http://127.0.0.1:4000/api/
ProxyPassReverse /api/ http://127.0.0.1:4000/api/
RequestHeader set X-Forwarded-Proto "https"
EOF
done

/scripts/ensure_vhost_includes --user=$U
apachectl configtest
```

Only if it says `Syntax OK`:

```bash
systemctl restart httpd
```

**Check** — must return JSON, not HTML:

```bash
curl -sS -H 'Host: infyappseodashboard.website' http://127.0.0.1/api/auth/config
```

---

### 5. Done — verify

Purge the Cloudflare cache, then log in at
https://infyappseodashboard.website

---

> **Do not decommission the old server 5.9.213.55** until the login above works.
> It is the only working install and our rollback. Both servers share the same
> hosted Supabase database, so no data is on either machine.
