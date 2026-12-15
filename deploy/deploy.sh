#!/usr/bin/env bash
set -euo pipefail

REPO_URL="${REPO_URL:-https://github.com/Chen017/personal-mcp.git}"
BRANCH="${BRANCH:-main}"
INSTALL_DIR="${INSTALL_DIR:-/opt/personal-mcp}"
RUN_USER="${DEPLOY_USER:-${SUDO_USER:-$(id -un)}}"

if [ "$(id -u)" -eq 0 ]; then
    SUDO=""
elif command -v sudo >/dev/null 2>&1; then
    SUDO="sudo"
else
    echo "[ERROR] Please run as root or install sudo first." >&2
    exit 1
fi

RUN_HOME="$(getent passwd "$RUN_USER" | cut -d: -f6 || true)"
if [ -z "$RUN_HOME" ]; then
    RUN_HOME="$(eval echo "~$RUN_USER")"
fi

run_as_user() {
    if [ "$(id -un)" = "$RUN_USER" ]; then
        "$@"
    else
        $SUDO -u "$RUN_USER" -H "$@"
    fi
}

echo "==> [1/6] Checking system prerequisites (git, curl, openssl)..."
MISSING_PKGS=()
for cmd in git curl openssl; do
    if ! command -v "$cmd" >/dev/null 2>&1; then
        MISSING_PKGS+=("$cmd")
    fi
done
if [ "${#MISSING_PKGS[@]}" -gt 0 ]; then
    if command -v apt-get >/dev/null 2>&1; then
        $SUDO apt-get update -qq
        $SUDO apt-get install -y -qq "${MISSING_PKGS[@]}" ca-certificates
    else
        echo "[ERROR] Missing required tools: ${MISSING_PKGS[*]}" >&2
        exit 1
    fi
fi

echo "==> [2/6] Syncing repository into ${INSTALL_DIR} (user: ${RUN_USER})..."
$SUDO mkdir -p "$INSTALL_DIR"
$SUDO chown -R "$RUN_USER:$RUN_USER" "$INSTALL_DIR"

if [ "${SKIP_GIT_SYNC:-0}" = "1" ] && [ -d "${INSTALL_DIR}/.git" ]; then
    echo "    SKIP_GIT_SYNC=1 set; using existing checkout at ${INSTALL_DIR}."
elif [ -d "${INSTALL_DIR}/.git" ]; then
    run_as_user git -C "$INSTALL_DIR" fetch origin "$BRANCH"
    run_as_user git -C "$INSTALL_DIR" checkout "$BRANCH"
    run_as_user git -C "$INSTALL_DIR" pull --ff-only origin "$BRANCH"
else
    if [ -n "$(ls -A "$INSTALL_DIR" 2>/dev/null || true)" ]; then
        echo "[ERROR] ${INSTALL_DIR} is not empty and not a git repo." >&2
        exit 1
    fi
    run_as_user git clone --branch "$BRANCH" "$REPO_URL" "$INSTALL_DIR"
fi

echo "==> [3/6] Installing uv & Python dependencies..."
UV_BIN="$(command -v uv || true)"
if [ -z "$UV_BIN" ] && [ -x "${RUN_HOME}/.local/bin/uv" ]; then
    UV_BIN="${RUN_HOME}/.local/bin/uv"
fi
if [ -z "$UV_BIN" ]; then
    run_as_user bash -c 'curl -LsSf https://astral.sh/uv/install.sh | sh'
    UV_BIN="${RUN_HOME}/.local/bin/uv"
fi
if [ ! -x "$UV_BIN" ]; then
    echo "[ERROR] uv installation failed; expected at ${UV_BIN}" >&2
    exit 1
fi

run_as_user bash -c "cd $(printf '%q' "$INSTALL_DIR") && $(printf '%q' "$UV_BIN") sync --frozen || $(printf '%q' "$UV_BIN") sync"

echo "==> [4/6] Configuring .env..."
ENV_FILE="${INSTALL_DIR}/.env"
if [ ! -f "$ENV_FILE" ]; then
    run_as_user cp "${INSTALL_DIR}/.env.example" "$ENV_FILE"
    INTERNAL_TOKEN="$(openssl rand -hex 32)"
    SECRET_NOTES="$(openssl rand -hex 32)"
    SECRET_GITHUB="$(openssl rand -hex 32)"
    SECRET_DASHBOARD="$(openssl rand -hex 32)"
    SECRET_TRAVEL="$(openssl rand -hex 32)"

    sed -i "s|replace_with_same_64_hex_as_php_config|${INTERNAL_TOKEN}|g" "$ENV_FILE"
    sed -i "s|replace_with_64_hex_chars_1|${SECRET_NOTES}|g" "$ENV_FILE"
    sed -i "s|replace_with_64_hex_chars_2|${SECRET_GITHUB}|g" "$ENV_FILE"
    sed -i "s|replace_with_64_hex_chars_3|${SECRET_DASHBOARD}|g" "$ENV_FILE"
    sed -i "s|replace_with_64_hex_chars_4|${SECRET_TRAVEL}|g" "$ENV_FILE"

    if [ "${NON_INTERACTIVE:-0}" != "1" ] && [ -r /dev/tty ]; then
        printf "Enter your GitHub username (GITHUB_DEFAULT_OWNER, leave blank to fill later): " > /dev/tty
        IFS= read -r INPUT_OWNER < /dev/tty || true
        printf "Enter KEENABLE_API_KEY (optional free API key; leave blank for keyless tier): " > /dev/tty
        IFS= read -r INPUT_KEENABLE < /dev/tty || true
        printf "Enter FIRECRAWL_API_KEY (leave blank to fill later): " > /dev/tty
        IFS= read -r INPUT_FC < /dev/tty || true
        printf "Enter GITHUB_PAT (leave blank to fill later): " > /dev/tty
        IFS= read -r INPUT_GH < /dev/tty || true
        printf "Enter SERPAPI_API_KEY (leave blank to fill later): " > /dev/tty
        IFS= read -r INPUT_SERPAPI < /dev/tty || true
        if [ -n "${INPUT_OWNER:-}" ] || [ -n "${INPUT_KEENABLE:-}" ] || [ -n "${INPUT_FC:-}" ] || [ -n "${INPUT_GH:-}" ] || [ -n "${INPUT_SERPAPI:-}" ]; then
            MCP_ENV_FILE="$ENV_FILE" \
            MCP_INPUT_OWNER="${INPUT_OWNER:-}" \
            MCP_INPUT_KEENABLE="${INPUT_KEENABLE:-}" \
            MCP_INPUT_FC="${INPUT_FC:-}" \
            MCP_INPUT_GH="${INPUT_GH:-}" \
            MCP_INPUT_SERPAPI="${INPUT_SERPAPI:-}" \
            "${INSTALL_DIR}/.venv/bin/python" -c '
import os, pathlib
p = pathlib.Path(os.environ["MCP_ENV_FILE"])
lines = p.read_text(encoding="utf-8").splitlines()
updates = {}
if os.environ.get("MCP_INPUT_OWNER"):
    updates["GITHUB_DEFAULT_OWNER"] = os.environ["MCP_INPUT_OWNER"]
    updates["GITHUB_ALLOWED_WRITE_OWNERS"] = os.environ["MCP_INPUT_OWNER"]
if os.environ.get("MCP_INPUT_KEENABLE"):
    updates["KEENABLE_API_KEY"] = os.environ["MCP_INPUT_KEENABLE"]
if os.environ.get("MCP_INPUT_FC"):
    updates["FIRECRAWL_API_KEY"] = os.environ["MCP_INPUT_FC"]
if os.environ.get("MCP_INPUT_GH"):
    updates["GITHUB_PAT"] = os.environ["MCP_INPUT_GH"]
if os.environ.get("MCP_INPUT_SERPAPI"):
    updates["SERPAPI_API_KEY"] = os.environ["MCP_INPUT_SERPAPI"]
out = []
for ln in lines:
    raw = ln.strip()
    if raw.startswith("#") and "=" in raw:
        cand = raw.lstrip("#").strip().split("=", 1)[0].strip()
        if cand in updates:
            out.append(f"{cand}={updates[cand]}")
            continue
    k = ln.split("=", 1)[0] if "=" in ln and not ln.lstrip().startswith("#") else None
    out.append(f"{k}={updates[k]}" if k in updates else ln)
p.write_text("\n".join(out) + "\n", encoding="utf-8")
'
        fi
    fi
    chmod 600 "$ENV_FILE"
    $SUDO chown "$RUN_USER:$RUN_USER" "$ENV_FILE"
else
    echo "    Existing ${ENV_FILE} detected; preserving all secrets."
    if ! grep -qE "^SECRET_PATH_DASHBOARD=" "$ENV_FILE"; then
        SECRET_DASHBOARD="$(openssl rand -hex 32)"
        printf "\nSECRET_PATH_DASHBOARD=%s\n" "$SECRET_DASHBOARD" >> "$ENV_FILE"
        echo "    Added missing SECRET_PATH_DASHBOARD to ${ENV_FILE}."
    fi
    if ! grep -qE "^SECRET_PATH_TRAVEL=" "$ENV_FILE"; then
        SECRET_TRAVEL="$(openssl rand -hex 32)"
        printf "\nSECRET_PATH_TRAVEL=%s\n" "$SECRET_TRAVEL" >> "$ENV_FILE"
        echo "    Added missing SECRET_PATH_TRAVEL to ${ENV_FILE}."
    fi
    chmod 600 "$ENV_FILE"
fi

run_as_user mkdir -p "${INSTALL_DIR}/data"
run_as_user chmod 700 "${INSTALL_DIR}/data"

echo "==> [5/6] Installing and starting systemd services..."
for svc in mcp-notes-web.service mcp-github.service mcp-travel.service mcp-dashboard.service; do
    SRC="${INSTALL_DIR}/deploy/systemd/${svc}"
    DST="/etc/systemd/system/${svc}"
    TMP_SVC="$(mktemp)"
    sed -e "s|YOUR_DEBIAN_USER|${RUN_USER}|g" -e "s|/opt/personal-mcp|${INSTALL_DIR}|g" "$SRC" > "$TMP_SVC"
    $SUDO install -m 644 "$TMP_SVC" "$DST"
    rm -f "$TMP_SVC"
done

$SUDO systemctl daemon-reload
$SUDO systemctl enable mcp-notes-web mcp-github mcp-travel mcp-dashboard
$SUDO systemctl restart mcp-notes-web mcp-github mcp-travel mcp-dashboard

get_env_val() {
    local key="$1"
    grep -E "^${key}=" "$ENV_FILE" | head -n 1 | cut -d'=' -f2- || true
}

INTERNAL_TOKEN_VAL="$(get_env_val NOTES_INTERNAL_TOKEN)"
SECRET_DASHBOARD_VAL="$(get_env_val SECRET_PATH_DASHBOARD)"
PROBE_TOKEN_VAL="$(get_env_val INTERNAL_PROBE_TOKEN)"
if [ -z "$PROBE_TOKEN_VAL" ] && [ -n "$SECRET_DASHBOARD_VAL" ] && [[ "$SECRET_DASHBOARD_VAL" != replace_with_* ]]; then
    PROBE_TOKEN_VAL="$(printf 'mcp-probe:%s' "$SECRET_DASHBOARD_VAL" | openssl dgst -sha256 | awk '{print $NF}')"
fi
if [ -z "$PROBE_TOKEN_VAL" ]; then
    PROBE_TOKEN_VAL="$INTERNAL_TOKEN_VAL"
fi

echo "==> [6/6] Running stateless Streamable HTTP & Dashboard health checks..."
check_endpoint() {
    local name="$1"
    local port="$2"
    local svc="$3"
    local code="000"
    for _ in $(seq 1 15); do
        code="$(curl -s -o /dev/null -w "%{http_code}" \
            -X POST "http://127.0.0.1:${port}/mcp" \
            -H "Content-Type: application/json" \
            -H "Accept: application/json, text/event-stream" \
            -H "X-MCP-Probe-Token: ${PROBE_TOKEN_VAL}" \
            -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' || true)"
        if [ "$code" = "200" ]; then
            echo "    [OK] ${name} listening on 127.0.0.1:${port}/mcp (HTTP 200)"
            return 0
        fi
        sleep 1
    done
    echo "[ERROR] ${name} health check failed on port ${port} (last HTTP=${code}). Recent logs:" >&2
    $SUDO journalctl -u "$svc" -n 30 --no-pager >&2 || true
    return 1
}

check_endpoint "Personal Notes Web" 8101 "mcp-notes-web"
check_endpoint "GitHub Personal" 8102 "mcp-github"
check_endpoint "Travel SerpApi" 8104 "mcp-travel"

check_dashboard() {
    local code="000"
    for _ in $(seq 1 15); do
        code="$(curl -s -o /dev/null -w "%{http_code}" "http://127.0.0.1:8103/healthz" || true)"
        if [ "$code" = "200" ]; then
            echo "    [OK] Probe & Analytics Dashboard listening on 127.0.0.1:8103/healthz (HTTP 200)"
            return 0
        fi
        sleep 1
    done
    echo "[ERROR] Dashboard health check failed on port 8103 (last HTTP=${code}). Recent logs:" >&2
    $SUDO journalctl -u "mcp-dashboard" -n 30 --no-pager >&2 || true
    return 1
}

check_dashboard

SECRET_NOTES_VAL="$(get_env_val SECRET_PATH_NOTES)"
SECRET_GITHUB_VAL="$(get_env_val SECRET_PATH_GITHUB)"
SECRET_TRAVEL_VAL="$(get_env_val SECRET_PATH_TRAVEL)"
FC_VAL="$(get_env_val FIRECRAWL_API_KEY)"
FC_MULTI_VAL="$(get_env_val FIRECRAWL_API_KEYS)"
GH_VAL="$(get_env_val GITHUB_PAT)"
OWNER_VAL="$(get_env_val GITHUB_DEFAULT_OWNER)"

echo ""
echo "======================================================================"
echo " Deployment succeeded! Summary & Next Steps:"
echo "======================================================================"
echo "1) Service status:"
echo "   sudo systemctl status mcp-notes-web mcp-github mcp-travel mcp-dashboard"
echo ""
NEEDS_FC=0
if [ -z "$FC_MULTI_VAL" ] && [[ "$FC_VAL" == *"xxxx"* || -z "$FC_VAL" ]]; then
    NEEDS_FC=1
fi
if [ "$NEEDS_FC" = "1" ] || [[ "$GH_VAL" == *"xxxx"* || "$OWNER_VAL" == "your-github-username" ]]; then
    echo "2) IMPORTANT - Fill remaining placeholders in ${ENV_FILE}, then restart:"
    echo "   nano ${ENV_FILE}"
    echo "   sudo systemctl restart mcp-notes-web mcp-github mcp-travel mcp-dashboard"
    echo ""
fi
SHOW_SECRETS=0
if [ "${PRINT_SECRETS:-0}" = "1" ] && [ "${NON_INTERACTIVE:-0}" != "1" ] && [ -z "${CI:-}" ]; then
    SHOW_SECRETS=1
elif [ "${NON_INTERACTIVE:-0}" != "1" ] && [ -z "${CI:-}" ] && [ -t 1 ]; then
    SHOW_SECRETS=1
fi

if [ "$SHOW_SECRETS" = "1" ]; then
    echo "3) Optional SiYuan Share php-site/config.php (add inside return [...]; and restart container):"
    echo "   'mcp_internal_token' => '${INTERNAL_TOKEN_VAL}',"
    echo "   'mcp_internal_user_id' => 1,"
    echo ""
    echo "4) Capability URLs (replace mcp.example.com with your domain):"
    echo "   - Personal Notes Web: https://mcp.example.com/${SECRET_NOTES_VAL}/mcp"
    echo "   - GitHub Personal:    https://mcp.example.com/${SECRET_GITHUB_VAL}/mcp"
    echo "   - Travel SerpApi:     https://mcp.example.com/${SECRET_TRAVEL_VAL}/mcp"
    echo "   - Probe Dashboard:    https://mcp.example.com/${SECRET_DASHBOARD_VAL}/"
    echo ""
    if command -v caddy >/dev/null 2>&1; then
        echo "5) Detected Caddy — ready-to-use Caddyfile snippet:"
        echo "----------------------------------------------------------------------"
        sed -e "s|<SECRET_PATH_NOTES>|${SECRET_NOTES_VAL}|g" \
            -e "s|<SECRET_PATH_GITHUB>|${SECRET_GITHUB_VAL}|g" \
            -e "s|<SECRET_PATH_TRAVEL>|${SECRET_TRAVEL_VAL}|g" \
            -e "s|<SECRET_PATH_DASHBOARD>|${SECRET_DASHBOARD_VAL}|g" \
            "${INSTALL_DIR}/deploy/caddy/Caddyfile.example"
    elif command -v nginx >/dev/null 2>&1; then
        echo "5) Detected Nginx — ready-to-use server block:"
        echo "----------------------------------------------------------------------"
        sed -e "s|<SECRET_PATH_NOTES>|${SECRET_NOTES_VAL}|g" \
            -e "s|<SECRET_PATH_GITHUB>|${SECRET_GITHUB_VAL}|g" \
            -e "s|<SECRET_PATH_TRAVEL>|${SECRET_TRAVEL_VAL}|g" \
            -e "s|<SECRET_PATH_DASHBOARD>|${SECRET_DASHBOARD_VAL}|g" \
            "${INSTALL_DIR}/deploy/nginx/mcp.example.com.conf"
    else
        echo "5) Reverse proxy templates are located under ${INSTALL_DIR}/deploy/{nginx,caddy}/"
    fi
else
    echo "3) Secrets & capability URLs are stored in ${ENV_FILE} (redacted in non-interactive/CI output)."
    echo "4) Reverse proxy templates are located under ${INSTALL_DIR}/deploy/{nginx,caddy}/"
fi
echo "======================================================================"
