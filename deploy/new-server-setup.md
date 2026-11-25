# Bringing up the API on a new server

Written 2026-09-28, during the migration to Server 61 (178.63.149.211).

## Why this file exists

A cPanel "website backup and copy" moves `/home/<user>/` — the code and the
frontend. It does **not** move anything under `/etc/`. Three pieces of
configuration live there, and all three are required for the app to work:

| What | Where it lives | Symptom when missing |
|---|---|---|
| Outbound firewall rule for PostgreSQL | `/etc/csf/csf.conf` | App won't start: `psycopg.OperationalError: Connection refused` on port 5432 |
| Apache `/api` → uvicorn proxy | `/etc/apache2/conf.d/userdata/…` | Login returns **404** with the SPA's HTML as the body |
| Service that starts uvicorn | `/etc/systemd/system/…` | Nothing listening on `127.0.0.1:4000` |

None of these had ever been written down. They existed only as changes someone
made by hand on the old VPS, so the migration reproduced the files perfectly and
none of the configuration. That is what this file fixes: from now on, a new
server is a known sequence rather than a rediscovery.

**All three steps need root.** cPanel-level access is not sufficient — CSF,
Apache vhost includes and systemd are all outside a cPanel user's reach.

---

## 0. Confirm you are on the right machine

The single most expensive mistake available here is configuring the wrong
server. Do this first, every time:

```bash
ip -4 addr show | grep inet          # must match the domain's A record
dig +short infyappseodashboard.website   # Cloudflare IPs if proxied — check the CF dashboard instead
```

If the domain is behind Cloudflare, `dig` shows Cloudflare's IPs, not your
origin. Read the A record's value in the Cloudflare dashboard.

---

## 1. Open the firewall for PostgreSQL

CSF ships with a default outbound allow-list that does **not** include the
PostgreSQL ports:

```
TCP_OUT = "20,21,22,25,53,80,110,113,443,587,993,995"
```

The database is Supabase (`aws-1-ap-northeast-2.pooler.supabase.com`), reached
over 5432 (session pooler) or 6543 (transaction pooler). Both are blocked by
default, and CSF *rejects* rather than drops, so the failure reads as
`Connection refused` rather than a timeout.

```bash
grep '^TCP_OUT' /etc/csf/csf.conf
sed -i 's/^TCP_OUT = "\(.*\)"/TCP_OUT = "\1,5432,6543"/' /etc/csf/csf.conf
csf -r
```

Verify — 443 should already work; the other two are what you just fixed:

```bash
nc -zv aws-1-ap-northeast-2.pooler.supabase.com 443
nc -zv aws-1-ap-northeast-2.pooler.supabase.com 5432
nc -zv aws-1-ap-northeast-2.pooler.supabase.com 6543
```

If 5432 is still refused after `csf -r`, check Supabase → *Project Settings →
Database → Network Restrictions* and add this server's public IP.

---

## 2. Confirm the app starts

```bash
cd /home/infyappseodashbo/rankboard/server-python
source .venv/bin/activate
python -m uvicorn app.main:app --host 127.0.0.1 --port 4000
```

`Application startup complete` means step 1 worked. From a second shell:

```bash
curl -sS http://127.0.0.1:4000/health; echo
```

`{"ok":true}` is the only passing result — that endpoint runs `SELECT 1` through
the pool, so it cannot succeed while the database is unreachable.

Two files are gitignored and therefore arrive only via a file-level copy, never
a git deploy. Confirm both exist:

```bash
ls -l .env seo-dashboard-*.json
```

Then stop the foreground process (Ctrl-C) — step 3 replaces it.

---

## 3. Run it as a service

Without this, uvicorn dies when the shell closes. Nothing in the repo or the
backup provides it.

```bash
cat > /etc/systemd/system/seo-dashboard.service <<'EOF'
[Unit]
Description=SEO Dashboard API (FastAPI/uvicorn)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=infyappseodashbo
Group=infyappseodashbo
WorkingDirectory=/home/infyappseodashbo/rankboard/server-python
ExecStart=/home/infyappseodashbo/rankboard/server-python/.venv/bin/python -m uvicorn \
    app.main:app --host 127.0.0.1 --port 4000 --workers 2 --proxy-headers
Restart=always
RestartSec=5

# Keep the Playwright browser outside ~/.cache. A cache directory is what
# disk-reclamation jobs sweep, and 290MB of Chromium is exactly what they go
# for — losing it breaks PDF export with a 500 and nothing else.
Environment=PLAYWRIGHT_BROWSERS_PATH=/home/infyappseodashbo/playwright-browsers

# 127.0.0.1, not 0.0.0.0: the reverse proxy is on this host and connects over
# loopback. Binding every interface would expose the API directly, bypassing
# TLS and the proxy — and --proxy-headers means a direct caller could then set
# their own X-Forwarded-For and defeat the login rate limiter.

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now seo-dashboard
systemctl status seo-dashboard --no-pager
curl -sS http://127.0.0.1:4000/health; echo
```

### PDF export needs Chromium, and Chromium needs three libraries

Easy to miss, because everything else works without it: the app starts, reports
list, Excel downloads. Only the PDF 500s, with
`BrowserType.launch: Executable doesn't exist` in `logs/app.log`.

`pip install` brings the Playwright *package*; the browser is a separate
download. Install it to the stable path the unit above declares, not `~/.cache`:

```bash
sudo -u infyappseodashbo PLAYWRIGHT_BROWSERS_PATH=/home/infyappseodashbo/playwright-browsers \
  /home/infyappseodashbo/rankboard/server-python/.venv/bin/playwright install chromium
```

On AlmaLinux, Playwright serves its Ubuntu build ("your OS is not officially
supported"), which needs three libraries the base image lacks:

```bash
dnf install -y at-spi2-atk at-spi2-core mesa-libgbm
```

**Check it before trusting it** — five seconds, and it names any missing library
outright instead of making you restart and click through the UI each time:

```bash
sudo -u infyappseodashbo /home/infyappseodashbo/rankboard/server-python/.venv/bin/python \
  -c "from playwright.sync_api import sync_playwright; p=sync_playwright().start(); b=p.chromium.launch(); print('chromium launched OK'); b.close(); p.stop()"
```

To list every missing library at once rather than one per launch attempt:

```bash
ldd <browsers-path>/chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell | grep "not found"
```

**Without root**, the libraries can live in the app user's home instead — RPMs
are just archives, and `config.py` loads `.env` into the process environment,
which the Chromium child process inherits:

```bash
mkdir -p ~/chrome-deps && cd ~/chrome-deps
dnf download --resolve --destdir=. at-spi2-atk at-spi2-core mesa-libgbm
for r in *.rpm; do rpm2cpio "$r" | cpio -idm 2>/dev/null; done
echo 'LD_LIBRARY_PATH=/home/infyappseodashbo/chrome-deps/usr/lib64' >> ~/rankboard/server-python/.env
```

That works and survives redeploys, but prefer the `dnf install` above when root
is available: it removes the `LD_LIBRARY_PATH` dependency entirely.

**This breaks again when the pinned Playwright version changes.** Each version
expects a specific browser build (`chromium-1228` for 1.61.0), so bumping the
pin in `requirements.txt` means re-running `playwright install chromium`. It
looks like an unrelated dependency update, and the symptom is a 500 on PDF
export only.

---

## 4. Route `/api` to it

The frontend is built with no `VITE_API_BASE_URL`, so `client/src/api.js` falls
back to `BASE = ""` and calls **same-origin** `/api/...`. Apache must forward it,
or it looks for a file at `./api/auth/login` and returns 404.

`ProxyPass` is **not valid in `.htaccess`** (vhost context only). The
`RewriteRule [P]` workaround is refused by cPanel from a docroot — that is the
403 you get if you try. Use a vhost include:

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
apachectl configtest && systemctl restart httpd
```

`ProxyPreserveHost On` matters: without it Apache rewrites `Host` to
`127.0.0.1:4000`, and every request 400s the moment `TRUSTED_HOSTS` is set.

`ProxyPass /.well-known/ !` must come first, or Let's Encrypt/AutoSSL renewal
breaks.

Verify at the origin, bypassing Cloudflare:

```bash
curl -sS -H 'Host: '"$D" http://127.0.0.1/api/auth/config
```

JSON, not HTML.

---

## 5. Frontend `.htaccess`

`deploy/htaccess-docroot.conf` in this repo, copied to the docroot as
`.htaccess`. It survives redeploys — `deploy-frontend.sh` replaces only
`assets/` and `index.html`.

```bash
cp deploy/htaccess-docroot.conf /home/$U/public_html/.htaccess
chmod 0644 /home/$U/public_html/.htaccess
```

Remove its `RewriteRule ^api/` line once step 4 is live — the vhost wins anyway,
and leaving a rule that 403s is a trap for the next person.

The header block is wrapped in `<IfModule mod_headers.c>`, which **fails
silently** if the module is absent. Check:

```bash
httpd -M | grep headers_module
```

---

## 6. Verify end to end

The marker test is the only one that proves which machine answers the public
URL — everything else can pass on a server nobody is reaching:

```bash
echo "marker-$(hostname)-$(date +%s)" > /home/$U/public_html/_check.txt
curl -s --resolve $D:443:<this-server-ip> https://$D/_check.txt   # bypasses Cloudflare
curl -s https://$D/_check.txt                                     # through Cloudflare
rm /home/$U/public_html/_check.txt
```

Both must return the marker. If the first does and the second doesn't, DNS
points somewhere else.

Then set `TRUSTED_HOSTS` in `.env` (safe once `ProxyPreserveHost On` is in
place), restart the service, and perform a real login.

Before any DNS cutover, test with your own hosts file so a failure is
unambiguous:

```
<this-server-ip>  infyappseodashboard.website
```

---

## Reading the status codes

Each code names a different layer. This is the fastest debugging tool here:

| Code | Layer at fault |
|---|---|
| **404** | Apache never tried to proxy — no rule matches `/api` |
| **403** | Rule matched; Apache refused to proxy (`[P]` from `.htaccess`) |
| **503** | Proxy fine; nothing listening on `127.0.0.1:4000` |
| **502** | Connected; backend errored — read `server-python/logs/app.log` |
| **400** `Invalid host header` | Reached Python; `TRUSTED_HOSTS` excludes the domain |
| **421** Misdirected | Your `curl` used `-H 'Host:'` over HTTPS — use `--resolve` |
| **52x** | Cloudflare cannot reach the origin |
| Any code with an **HTML body** | Never reached Python; Apache served the SPA |

That last row is the one that costs hours. An HTML body means the API was never
in the conversation, whatever the status line says.

---

## Do not skip

- **Never decommission the previous server** until the new one serves a real
  login. It is the only rollback.
- **Change one layer at a time.** If two change together and it works, you don't
  know which mattered; if it breaks, you don't know what to undo.
- **Purge the Cloudflare cache** after the cutover, or you will read stale
  responses and conclude nothing changed.
