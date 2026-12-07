#!/usr/bin/env bash
# =============================================================================
# Council Document Search - server setup
#
#   * HTTPS on councildocumentsearch.ie with Caddy (automatic Let's Encrypt)
#   * Password protection for the search page (browser login box)
#   * Remote MCP server for Claude at https://councildocumentsearch.ie/mcp
#   * Firewall: only SSH, 80 and 443 open; port 5000 no longer public
#   * Everything starts automatically after a reboot (systemd)
#
# Run as root on the server:   bash install.sh
# Safe to run again: existing secrets and passwords are kept.
# =============================================================================
set -euo pipefail

DOMAIN="${DOMAIN:-councildocumentsearch.ie}"
BASE_DIR="${BASE_DIR:-/opt/council-search}"
MCP_DIR="$BASE_DIR/mcp"
MCP_PORT=8765
TOKEN_FILE="$BASE_DIR/mcp_token"
WEB_USER="council"
WEB_PASS_FILE="/root/council-search-web-password"
ACCESS_FILE="/root/council-search-ACCESS-DETAILS.txt"
RAW_BASE="${RAW_BASE:-https://raw.githubusercontent.com/samtranum/council-tracker/claude/gallant-thompson-90dna9/server-setup}"

say()  { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33mWARNING: %s\033[0m\n' "$*"; }
die()  { printf '\033[1;31mERROR: %s\033[0m\n' "$*"; exit 1; }

[ "$(id -u)" -eq 0 ] || die "Please run as root (e.g. 'sudo bash install.sh')."
command -v apt-get >/dev/null || die "This script expects Ubuntu or Debian."
if [ ! -d "$BASE_DIR" ]; then
  # Use the folder of whatever is running on port 5000 (e.g. /opt/dcc-search), or a known name.
  P5000="$(ss -Htlnp 'sport = :5000' 2>/dev/null | grep -oP 'pid=\K[0-9]+' | head -1 || true)"
  if [ -n "$P5000" ] && ls "$(readlink -f /proc/$P5000/cwd)"/index*.json >/dev/null 2>&1; then
    BASE_DIR="$(readlink -f /proc/$P5000/cwd)"
  elif [ -d /opt/dcc-search ]; then
    BASE_DIR=/opt/dcc-search
  else
    die "Couldn't find the search app's folder - is this the right server?"
  fi
fi
echo "Using the search app in $BASE_DIR"
MCP_DIR="$BASE_DIR/mcp"
TOKEN_FILE="$BASE_DIR/mcp_token"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# -----------------------------------------------------------------------------
say "1/9  Installing packages (Caddy, Python tools, firewall)"
# -----------------------------------------------------------------------------
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq curl ca-certificates gnupg debian-keyring debian-archive-keyring \
    apt-transport-https python3 python3-venv ufw openssl iproute2 >/dev/null
if ! command -v caddy >/dev/null; then
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
    | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
    > /etc/apt/sources.list.d/caddy-stable.list
  chmod o+r /usr/share/keyrings/caddy-stable-archive-keyring.gpg /etc/apt/sources.list.d/caddy-stable.list
  apt-get update -qq
  apt-get install -y -qq caddy >/dev/null
fi
echo "Caddy $(caddy version | awk '{print $1}') installed."

# -----------------------------------------------------------------------------
# Make an existing Flask app (search.py on 5000, ask.py on 5001) a systemd
# service so it survives reboots. Reuses exactly the command it runs with now.
# -----------------------------------------------------------------------------
pid_on_port() { ss -Htlnp "sport = :$1" 2>/dev/null | grep -oP 'pid=\K[0-9]+' | head -1 || true; }

systemd_cmd_from_pid() {
  python3 - "$1" <<'PY'
import os, shutil, sys
pid = sys.argv[1]
args = [a.decode() for a in open(f"/proc/{pid}/cmdline", "rb").read().split(b"\0") if a]
env = {}
for item in open(f"/proc/{pid}/environ", "rb").read().decode(errors="replace").split("\0"):
    if "=" in item:
        k, v = item.split("=", 1); env[k] = v
a0 = args[0]
if not a0.startswith("/"):
    venv = env.get("VIRTUAL_ENV")
    cand = os.path.join(venv, "bin", os.path.basename(a0)) if venv else ""
    if cand and os.path.exists(cand):
        a0 = cand
    else:
        a0 = shutil.which(a0, path=env.get("PATH", os.defpath)) or os.path.realpath(f"/proc/{pid}/exe")
args[0] = a0
def q(s):
    s = s.replace("%", "%%").replace("$", "$$")
    if not s or any(c in s for c in ' "\'\\;'):
        s = '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return s
print(" ".join(q(a) for a in args))
PY
}

ensure_app_service() {   # $1=port  $2=unit name  $3=description  $4=required(yes/no)
  local port="$1" unit="$2" desc="$3" required="$4" pid cg existing cmd cwd user
  pid="$(pid_on_port "$port")"
  if [ -z "$pid" ]; then
    if systemctl list-unit-files "$unit.service" >/dev/null 2>&1 && [ -f "/etc/systemd/system/$unit.service" ]; then
      systemctl enable --now "$unit.service"; return 0
    fi
    if [ "$required" = yes ]; then
      if [ -f "$BASE_DIR/search.py" ] && python3 -c "import flask" 2>/dev/null; then
        cmd="/usr/bin/python3 $BASE_DIR/search.py"; cwd="$BASE_DIR"; user="root"
      else
        die "Nothing is running on port $port and I can't work out how to start search.py. Start it the way you normally do, then run this script again."
      fi
    else
      return 0
    fi
  else
    cg="$(cat /proc/$pid/cgroup 2>/dev/null || true)"
    existing="$(grep -oE '[^/]+\.service' <<<"$cg" | tail -1 || true)"
    if [ -n "$existing" ] && ! grep -q 'session-' <<<"$cg" && [[ "$existing" != user@* ]] && [ "$existing" != "caddy.service" ]; then
      echo "Port $port is already run by systemd ($existing) - making sure it starts at boot."
      systemctl enable "$existing" >/dev/null 2>&1 || true
      return 0
    fi
    cmd="$(systemd_cmd_from_pid "$pid")"
    cwd="$(readlink -f /proc/$pid/cwd)"
    user="$(stat -c %U /proc/$pid)"
    echo "Found: '$cmd' (in $cwd, as $user) on port $port."
  fi
  cat > "/etc/systemd/system/$unit.service" <<EOF
[Unit]
Description=$desc
After=network-online.target
Wants=network-online.target

[Service]
User=$user
WorkingDirectory=$cwd
ExecStart=$cmd
Restart=always
RestartSec=3
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable "$unit.service" >/dev/null
  if [ -n "${pid:-}" ]; then
    kill "$pid" 2>/dev/null || true
    for _ in $(seq 1 20); do [ -z "$(pid_on_port "$port")" ] && break; sleep 0.5; done
    [ -z "$(pid_on_port "$port")" ] || kill -9 "$(pid_on_port "$port")" 2>/dev/null || true
  fi
  systemctl restart "$unit.service"
  for _ in $(seq 1 20); do [ -n "$(pid_on_port "$port")" ] && break; sleep 0.5; done
  [ -n "$(pid_on_port "$port")" ] || die "$unit did not start. See: journalctl -u $unit -n 50"
  echo "$desc now runs as the '$unit' service."
}

# -----------------------------------------------------------------------------
say "2/9  Making the search page (port 5000) start automatically"
# -----------------------------------------------------------------------------
ensure_app_service 5000 council-search "Council Document Search (Flask, port 5000)" yes

RESEARCH_PATH=""
ASK_PID="$(pid_on_port 5001)"
if [ -n "$ASK_PID" ] || [ -f /etc/systemd/system/council-ask.service ]; then
  say "     Also found the AI research tool (port 5001) - making it start automatically"
  ensure_app_service 5001 council-ask "Council AI research tool (Flask, port 5001)" no
  ASK_PID="$(pid_on_port 5001)"
  if [ -n "$ASK_PID" ]; then
    ASK_CWD="$(readlink -f /proc/$ASK_PID/cwd)"
    ASK_FILE="$(tr '\0' '\n' < /proc/$ASK_PID/cmdline | grep -m1 '\.py$' || true)"
    [ -n "$ASK_FILE" ] && [[ "$ASK_FILE" != /* ]] && ASK_FILE="$ASK_CWD/$ASK_FILE"
    if [ -n "$ASK_FILE" ] && [ -f "$ASK_FILE" ]; then
      RESEARCH_PATH="$(grep -oP '^SECRET_PATH\s*=\s*["'\'']\K/[^"'\'']+' "$ASK_FILE" | head -1 || true)"
    fi
    [ -n "$RESEARCH_PATH" ] || warn "Couldn't find SECRET_PATH in ask.py, so the research tool won't be added to the website."
  fi
fi

# -----------------------------------------------------------------------------
say "3/9  Creating secrets (kept if they already exist)"
# -----------------------------------------------------------------------------
id council-mcp >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin council-mcp
if [ ! -s "$TOKEN_FILE" ]; then
  openssl rand -hex 32 > "$TOKEN_FILE"
  echo "New Claude connector secret created."
fi
if [ ! -s "$WEB_PASS_FILE" ]; then
  openssl rand -base64 30 | tr -dc 'A-Za-z0-9' | cut -c1-20 > "$WEB_PASS_FILE"
  chmod 600 "$WEB_PASS_FILE"
  echo "New search-page password created."
fi
TOKEN="$(tr -d '[:space:]' < "$TOKEN_FILE")"
WEB_PASS="$(tr -d '[:space:]' < "$WEB_PASS_FILE")"

# -----------------------------------------------------------------------------
say "4/9  Installing the MCP server for Claude"
# -----------------------------------------------------------------------------
mkdir -p "$MCP_DIR"
for f in mcp_server.py council_crawler.py requirements.txt; do
  if [ -f "$SCRIPT_DIR/$f" ]; then cp "$SCRIPT_DIR/$f" "$MCP_DIR/$f"
  else curl -fsSL "$RAW_BASE/$f" -o "$MCP_DIR/$f" || die "Could not download $f"; fi
done
if python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then
  [ -x "$MCP_DIR/venv/bin/python" ] || python3 -m venv "$MCP_DIR/venv"
else
  echo "System Python is older than 3.10 - fetching a newer Python with uv."
  command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh >/dev/null
  [ -x "$MCP_DIR/venv/bin/python" ] || UV_PYTHON_INSTALL_DIR=/opt/uv-python uv venv --python 3.12 --seed "$MCP_DIR/venv"
fi
"$MCP_DIR/venv/bin/python" -m pip install -q --upgrade pip
"$MCP_DIR/venv/bin/python" -m pip install -q -r "$MCP_DIR/requirements.txt"

# Run as an unprivileged user if it can read the documents; otherwise as their owner.
MCP_USER=council-mcp
SAMPLE_INDEX="$(ls "$BASE_DIR"/index*.json 2>/dev/null | head -1 || true)"
SAMPLE_TXT="$(find "$BASE_DIR" -maxdepth 3 -path '*meeting_*' -name '*.txt' -print -quit 2>/dev/null || true)"
[ -n "$SAMPLE_INDEX" ] || warn "No index*.json found in $BASE_DIR - the MCP server will find no documents."
if { [ -n "$SAMPLE_INDEX" ] && ! runuser -u council-mcp -- test -r "$SAMPLE_INDEX"; } || \
   { [ -n "$SAMPLE_TXT" ] && ! runuser -u council-mcp -- test -r "$SAMPLE_TXT"; }; then
  MCP_USER="$(stat -c %U "${SAMPLE_INDEX:-$BASE_DIR}")"
  echo "Document files aren't readable by other users; the MCP server will run as '$MCP_USER'."
fi
chown root:"$(id -gn "$MCP_USER")" "$TOKEN_FILE"
chmod 640 "$TOKEN_FILE"

cat > /etc/systemd/system/council-mcp.service <<EOF
[Unit]
Description=Council Document Search - MCP server for Claude
After=network-online.target
Wants=network-online.target

[Service]
User=$MCP_USER
WorkingDirectory=$MCP_DIR
Environment=COUNCIL_BASE_DIR=$BASE_DIR
Environment=MCP_DOMAIN=$DOMAIN
Environment=MCP_LISTEN_PORT=$MCP_PORT
Environment=PYTHONUNBUFFERED=1
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=$MCP_DIR/venv/bin/python $MCP_DIR/mcp_server.py
Restart=always
RestartSec=3
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable council-mcp.service >/dev/null
systemctl restart council-mcp.service
for _ in $(seq 1 30); do curl -fs "http://127.0.0.1:$MCP_PORT/health" >/dev/null && break; sleep 1; done
curl -fs "http://127.0.0.1:$MCP_PORT/health" >/dev/null || die "MCP server did not start. See: journalctl -u council-mcp -n 50"
echo "MCP server running (127.0.0.1:$MCP_PORT)."

# -----------------------------------------------------------------------------
say "5/9  Configuring Caddy (HTTPS + password for the search page)"
# -----------------------------------------------------------------------------
HASH="$(caddy hash-password --plaintext "$WEB_PASS")"
[ -f /etc/caddy/Caddyfile ] && ! grep -q 'council-search-setup' /etc/caddy/Caddyfile && \
  cp /etc/caddy/Caddyfile "/etc/caddy/Caddyfile.backup-$(date +%Y%m%d%H%M%S)"
RESEARCH_BLOCK=""
if [ -n "$RESEARCH_PATH" ]; then
  RESEARCH_BLOCK="		@research path ${RESEARCH_PATH} ${RESEARCH_PATH}/*
		handle @research {
			reverse_proxy 127.0.0.1:5001
		}"
fi
cat > /etc/caddy/Caddyfile <<EOF
# council-search-setup - written by install.sh
${DOMAIN} {
	encode gzip
	header {
		Strict-Transport-Security "max-age=31536000"
		X-Content-Type-Options "nosniff"
		Referrer-Policy "no-referrer"
		-Server
	}

	# Claude connector: protected by the secret token (checked by the MCP server)
	@mcp path /mcp /mcp/*
	handle @mcp {
		reverse_proxy 127.0.0.1:${MCP_PORT}
	}

	# Everything else (the search page): browser username + password
	handle {
		basic_auth {
			${WEB_USER} ${HASH}
		}
${RESEARCH_BLOCK}
		handle {
			reverse_proxy 127.0.0.1:5000
		}
	}
}
EOF
# Add a www. redirect only if www actually points to this server.
SERVER_IPS="$(hostname -I 2>/dev/null || true)"
WWW_IP="$(getent ahostsv4 "www.$DOMAIN" 2>/dev/null | awk 'NR==1{print $1}' || true)"
if [ -n "$WWW_IP" ] && grep -qw -- "$WWW_IP" <<<"$SERVER_IPS"; then
  printf '\nwww.%s {\n\tredir https://%s{uri} permanent\n}\n' "$DOMAIN" "$DOMAIN" >> /etc/caddy/Caddyfile
fi
DOMAIN_IP="$(getent ahostsv4 "$DOMAIN" 2>/dev/null | awk 'NR==1{print $1}' || true)"
if [ -n "$DOMAIN_IP" ] && ! grep -qw -- "$DOMAIN_IP" <<<"$SERVER_IPS"; then
  warn "$DOMAIN points to $DOMAIN_IP, which isn't one of this server's addresses ($SERVER_IPS). HTTPS certificates need it to point here."
fi
caddy fmt --overwrite /etc/caddy/Caddyfile >/dev/null 2>&1 || true
caddy validate --adapter caddyfile --config /etc/caddy/Caddyfile >/dev/null 2>&1 \
  || { caddy validate --adapter caddyfile --config /etc/caddy/Caddyfile; die "Caddy configuration is invalid."; }
systemctl enable caddy >/dev/null
systemctl restart caddy

# -----------------------------------------------------------------------------
say "6/9  Firewall: allow SSH, 80, 443; block everything else (incl. 5000)"
# -----------------------------------------------------------------------------
SSH_PORTS="$( (sshd -T 2>/dev/null || true) | awk '$1=="port"{print $2}' | sort -u)"
[ -n "$SSH_PORTS" ] || SSH_PORTS=22
for p in $SSH_PORTS; do ufw allow "$p/tcp" comment 'SSH' >/dev/null; done
ufw allow 80/tcp comment 'HTTP (Caddy)' >/dev/null
ufw allow 443/tcp comment 'HTTPS (Caddy)' >/dev/null
ufw allow 443/udp comment 'HTTP/3 (Caddy)' >/dev/null
for p in 5000 5001 "$MCP_PORT"; do
  for spec in "$p" "$p/tcp"; do ufw --force delete allow "$spec" >/dev/null 2>&1 || true; done
done
ufw default deny incoming >/dev/null
ufw default allow outgoing >/dev/null
ufw --force enable >/dev/null
systemctl enable ufw >/dev/null 2>&1 || true
echo "Firewall on. Open ports: SSH ($(echo $SSH_PORTS)), 80, 443."
if docker ps --format '{{.Ports}}' 2>/dev/null | grep -qE ':(5000|5001)->'; then
  warn "Docker publishes port 5000/5001 directly - Docker bypasses ufw. Ask for help with this."
fi

# -----------------------------------------------------------------------------
say "7/9  Waiting for the HTTPS certificate (can take up to 2 minutes)"
# -----------------------------------------------------------------------------
HTTPS_OK=no
for _ in $(seq 1 40); do
  code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "https://$DOMAIN/" || true)"
  if [ "$code" = "401" ] || [ "$code" = "200" ]; then HTTPS_OK=yes; break; fi
  sleep 3
done

# -----------------------------------------------------------------------------
say "8/9  Testing the Claude connector over HTTPS"
# -----------------------------------------------------------------------------
MCP_OK=no
DOCS="?"
if [ "$HTTPS_OK" = yes ]; then
  resp="$(curl -s --max-time 60 "https://$DOMAIN/mcp" -H "Authorization: Bearer $TOKEN" \
    -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
    -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"list_recent_meetings","arguments":{"limit":1}}}' || true)"
  DOCS="$(python3 -c 'import json,sys; r=json.loads(json.loads(sys.stdin.read())["result"]["content"][0]["text"]); print(r["total_documents"])' <<<"$resp" 2>/dev/null || echo "?")"
  [ "$DOCS" != "?" ] && MCP_OK=yes
  noauth="$(curl -s -o /dev/null -w '%{http_code}' "https://$DOMAIN/mcp" -X POST -d '{}' || true)"
  [ "$noauth" = "401" ] || warn "Connector answered $noauth without the secret (expected 401)."
fi

# -----------------------------------------------------------------------------
say "9/9  Automatic nightly crawl of council documents"
# -----------------------------------------------------------------------------
echo "Existing scheduled crawls on this server (cron / timers):"
{ crontab -l 2>/dev/null; cat /etc/crontab /etc/cron.d/* 2>/dev/null; } | grep -iE 'crawl|council' | grep -v '^#' || echo "  none found in cron"
systemctl list-timers --all --no-pager 2>/dev/null | grep -iE 'crawl|council' || echo "  none found in systemd timers"

CRAWL_USER="$(stat -c %U "$BASE_DIR/index.json" 2>/dev/null || echo root)"
cat > /etc/systemd/system/council-crawl.service <<EOF
[Unit]
Description=Council Document Search - fetch new council documents
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=$CRAWL_USER
WorkingDirectory=$MCP_DIR
Environment=COUNCIL_BASE_DIR=$BASE_DIR
Environment=PYTHONUNBUFFERED=1
ExecStart=$MCP_DIR/venv/bin/python $MCP_DIR/council_crawler.py
TimeoutStartSec=infinity
Nice=10
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths=$BASE_DIR
PrivateTmp=yes
EOF
cat > /etc/systemd/system/council-crawl.timer <<EOF
[Unit]
Description=Fetch new council documents every night

[Timer]
OnCalendar=*-*-* 03:17
RandomizedDelaySec=20m
Persistent=true

[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl enable --now council-crawl.timer >/dev/null

CRAWL_DCC=no; CRAWL_FINGAL=no
echo "Checking the council websites can be read from this server..."
if COUNCIL_BASE_DIR="$BASE_DIR" "$MCP_DIR/venv/bin/python" "$MCP_DIR/council_crawler.py" --check --council dcc; then CRAWL_DCC=yes; fi
if COUNCIL_BASE_DIR="$BASE_DIR" "$MCP_DIR/venv/bin/python" "$MCP_DIR/council_crawler.py" --check --council fingal; then CRAWL_FINGAL=yes; fi
if [ "$CRAWL_DCC" = yes ]; then
  if systemctl is-active --quiet council-crawl.service; then
    echo "A crawl is already running."
  else
    systemctl start --no-block council-crawl.service
    echo "Catch-up crawl started in the background (first run can take an hour or two)."
  fi
fi

cat > "$ACCESS_FILE" <<EOF
Council Document Search - access details  (created $(date))
==========================================================

SEARCH PAGE (for people, in a browser)
  Address:   https://$DOMAIN
  Username:  $WEB_USER
  Password:  $WEB_PASS

CLAUDE CUSTOM CONNECTOR
  Option A (simplest) - paste this whole address, choose "No sign-in":
    https://$DOMAIN/mcp/$TOKEN

  Option B - address plus API key:
    Address:  https://$DOMAIN/mcp
    Sign-in method: API key, sent as "Authorization: Bearer"
    Key:      $TOKEN

Keep this private: anyone with the secret can search the documents.
To see this again later:  cat $ACCESS_FILE
EOF
chmod 600 "$ACCESS_FILE"

echo
echo "================================================================"
if [ "$HTTPS_OK" = yes ] && [ "$MCP_OK" = yes ]; then
  printf '\033[1;32m  ALL DONE - everything works. %s documents available to Claude.\033[0m\n' "$DOCS"
elif [ "$HTTPS_OK" = yes ]; then
  warn "HTTPS works, but the connector test failed. See: journalctl -u council-mcp -n 50"
else
  warn "No HTTPS certificate yet. Most likely the Hetzner Cloud Firewall is blocking ports 80/443 -"
  warn "open them in the Hetzner console (see instructions), then wait a minute and run:  bash install.sh"
  warn "Caddy's log:  journalctl -u caddy -n 30"
fi
if [ "$CRAWL_DCC" = yes ]; then
  echo "  Dublin City crawl: started, then every night at about 03:20."
  echo "  Watch progress:  journalctl -u council-crawl -f     (press Ctrl+C to stop watching)"
else
  warn "This server could not read the Dublin City meetings website, so no crawl was started."
fi
if [ "$CRAWL_FINGAL" = yes ]; then
  echo "  Fingal's website CAN be read from this server - nightly Fingal crawls can be switched on."
else
  echo "  Fingal's website could not be read from this server (Fingal stays as it is)."
fi
echo "================================================================"
cat "$ACCESS_FILE"
