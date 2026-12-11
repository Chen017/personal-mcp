# 1Panel, OpenResty & Cloudflare Production Deployment Guide

Reference guide for hosting **Personal MCP Suite** (`mcp-notes-web`, `mcp-github`, `mcp-travel`, and `mcp-dashboard`) behind **1Panel OpenResty** and **Cloudflare DNS/CDN** using placeholder domain `mcp.example.com`.

---

## 1. Cloudflare DNS & SSL/TLS Settings

1. **DNS Record**:
   - Type: `A` (or `AAAA`)
   - Name: `mcp` (`mcp.example.com`)
   - Content: `<YOUR_VPS_IP>`
   - Proxy status: **Proxied** (orange cloud)
2. **SSL/TLS**:
   - Encryption mode: **Full (strict)** with a valid origin certificate (Let's Encrypt via 1Panel ACME or Cloudflare Origin CA).
3. **Cache & Streaming**:
   - Do not enable aggressive HTML/API caching rules on `/<SECRET_PATH_NOTES>/mcp`, `/<SECRET_PATH_GITHUB>/mcp`, or `/<SECRET_PATH_TRAVEL>/mcp`. Streamable HTTP responses (`text/event-stream` / JSON-RPC POST) require unbuffered pass-through.

---

## 2. Install & Update on the Server

Run the idempotent deployment script via 1Panel Terminal (`Host -> Terminal`) or SSH:

```bash
curl -fsSL https://raw.githubusercontent.com/<YOUR_GITHUB_ORG>/personal-mcp/main/deploy/deploy.sh | bash
```

To update an existing `/opt/personal-mcp` checkout non-interactively (preserving all existing secrets in `.env` and automatically adding `SECRET_PATH_DASHBOARD` and `SECRET_PATH_TRAVEL` if missing):

```bash
cd /opt/personal-mcp && git pull --ff-only origin main
NON_INTERACTIVE=1 bash /opt/personal-mcp/deploy/deploy.sh
```

Read your generated capability paths from `/opt/personal-mcp/.env` when configuring the reverse proxy:

```bash
grep -E '^SECRET_PATH_(NOTES|GITHUB|TRAVEL|DASHBOARD)=' /opt/personal-mcp/.env
```

---

## 3. 1Panel Website & OpenResty Reverse Proxy Config

1. In **1Panel → Websites**, create a static/reverse-proxy HTTPS site for `mcp.example.com` and issue its TLS certificate.
2. Open the site's **Configuration → Config File** (typically `/opt/1panel/www/conf.d/mcp.example.com.conf`) and ensure the four capability `location` blocks appear **before** the catch-all `location / { return 404; }` block:

```nginx
server {
    listen 443 ssl;
    http2 on;
    server_name mcp.example.com;

    ssl_certificate     /path/to/fullchain.pem;
    ssl_certificate_key /path/to/privkey.pem;

    # Server 1: Personal Notes Web (127.0.0.1:8101)
    location = /<SECRET_PATH_NOTES>/mcp {
        access_log off;
        proxy_pass http://127.0.0.1:8101/mcp;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Connection "";
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 300s;
        proxy_send_timeout 300s;
    }

    # Server 2: GitHub Personal (127.0.0.1:8102)
    location = /<SECRET_PATH_GITHUB>/mcp {
        access_log off;
        proxy_pass http://127.0.0.1:8102/mcp;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Connection "";
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 300s;
        proxy_send_timeout 300s;
    }

    # Server 3: Travel & SerpApi (127.0.0.1:8104)
    location = /<SECRET_PATH_TRAVEL>/mcp {
        access_log off;
        proxy_pass http://127.0.0.1:8104/mcp;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Connection "";
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 300s;
        proxy_send_timeout 300s;
    }

    # Server 4: Probe & Analytics Dashboard (127.0.0.1:8103)
    location = /<SECRET_PATH_DASHBOARD> {
        return 302 /<SECRET_PATH_DASHBOARD>/;
    }
    location ^~ /<SECRET_PATH_DASHBOARD>/ {
        access_log off;
        proxy_pass http://127.0.0.1:8103/;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        add_header Referrer-Policy "no-referrer" always;
        add_header X-Robots-Tag "noindex, nofollow" always;
        proxy_buffering off;
    }

    # Block all other paths to prevent discovery/probing
    location / {
        return 404;
    }
}
```

> [!IMPORTANT]
> If you also host a public SiYuan Share site (e.g., `notes.example.com`) in 1Panel OpenResty, strip/reject external `X-MCP-Internal-Token` headers in that site's config so external callers cannot spoof localhost authentication.

---

## 4. Validate, Reload & Verify

Run inside 1Panel Terminal (adjust container name if needed):

```bash
# Test and reload OpenResty inside 1Panel container
docker ps --filter "name=openresty" --format "{{.Names}}"
docker exec <OPENRESTY_CONTAINER> openresty -t
docker exec <OPENRESTY_CONTAINER> openresty -s reload

# Verify systemd services and local health
sudo systemctl is-active mcp-notes-web mcp-github mcp-travel mcp-dashboard
curl -sf http://127.0.0.1:8103/healthz

# Verify root returns 404 while dashboard returns 200
curl -s -o /dev/null -w "root=%{http_code}\n" "https://mcp.example.com/"
curl -s -o /dev/null -w "dash=%{http_code}\n" "https://mcp.example.com/<SECRET_PATH_DASHBOARD>/"
```

---

## 5. Troubleshooting

- **`502 Bad Gateway` on Dashboard or MCP**: Check `sudo journalctl -u mcp-dashboard -n 50 --no-pager` (or `mcp-notes-web` / `mcp-github`) and verify `127.0.0.1:8101..8104` are listening via `ss -ltnp`.
- **Dashboard shows `本机 MCP` instead of `公网全链路`**: Ensure `proxy_set_header Host $host;` is set in OpenResty and `SECRET_PATH_NOTES` / `SECRET_PATH_GITHUB` / `SECRET_PATH_TRAVEL` in `/opt/personal-mcp/.env` do not start with `replace_with_`.
- **Public probe shows HTTP `403` through Cloudflare**: Check Cloudflare Security / WAF events for `User-Agent: Personal-MCP-Probe/1.0` or add a custom skip rule for your server IP on `mcp.example.com`.
