#!/usr/bin/env bash
# Interactive self-serve setup wizard for your OWN VPS + multi-device Spacelink router.
# Works for single users (multiple personal PCs) or shared VPS with strict per-user isolation.
# Never stores any VPS address, SSH key, or auth token inside this git repository.
#
# Usage:
#   ./setup_vps_and_iphone.sh                                # Interactive wizard
#   ./setup_vps_and_iphone.sh <vps_host> [ssh_port] [user_id] [backends_csv]
#
# Example:
#   ./setup_vps_and_iphone.sh 203.0.113.10 22 alice MAC:18801,LNX:18802
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
  sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'
  exit 0
fi

VPS_HOST="${1:-${SPACELINK_VPS_HOST:-}}"
SSH_PORT="${2:-${SPACELINK_SSH_PORT:-}}"
USER_ID="${3:-${SPACELINK_USER_ID:-}}"
BACKENDS_CSV="${4:-${SPACELINK_BACKENDS:-}}"
SSH_USER="${SPACELINK_SSH_USER:-root}"
ROUTER_PORT="${SPACELINK_ROUTER_PORT:-18765}"
KEY_PATH="${SPACELINK_SSH_KEY:-$HOME/.ssh/id_ed25519_spacelink}"

echo "============================================================"
echo "  Spacelink Self-Serve VPS & Multi-Device Setup Wizard"
echo "============================================================"

if [[ -z "$VPS_HOST" ]]; then
  read -r -p "Your VPS IP or domain (e.g. 203.0.113.10): " VPS_HOST
fi
if [[ -z "$VPS_HOST" ]]; then
  echo "[ERROR] VPS host is required." >&2
  exit 1
fi

if [[ -z "$SSH_PORT" ]]; then
  read -r -p "VPS SSH port [22]: " SSH_PORT
  SSH_PORT="${SSH_PORT:-22}"
fi

if [[ -z "$USER_ID" ]]; then
  DEFAULT_UID="${USER:-me}"
  read -r -p "Your Spacelink username [$DEFAULT_UID]: " USER_ID
  USER_ID="${USER_ID:-$DEFAULT_UID}"
fi

if [[ -z "$BACKENDS_CSV" ]]; then
  echo "Enter YOUR devices as NAME:PORT separated by commas (use :opt for optional PCs)."
  echo "  Examples: MAC:18801,LNX:18802   or   LNX:18801,WIN:18802:opt"
  read -r -p "Your devices [MAC:18801,LNX:18802]: " BACKENDS_CSV
  BACKENDS_CSV="${BACKENDS_CSV:-MAC:18801,LNX:18802}"
fi

# Split comma-separated backends into array
IFS=',' read -r -a BACKEND_LIST <<< "$BACKENDS_CSV"
BACKEND_ARGS=()
for raw_spec in "${BACKEND_LIST[@]}"; do
  spec="$(echo "$raw_spec" | xargs)"
  [[ -n "$spec" ]] && BACKEND_ARGS+=(--backend "$spec")
done
if [[ "${#BACKEND_ARGS[@]}" -eq 0 ]]; then
  echo "[ERROR] At least one device (NAME:PORT) is required." >&2
  exit 1
fi

echo ""
echo "=== [1/4] Preparing SSH key ($KEY_PATH) ==="
mkdir -p "$(dirname "$KEY_PATH")"
chmod 700 "$(dirname "$KEY_PATH")"
if [[ ! -f "$KEY_PATH" ]]; then
  ssh-keygen -t ed25519 -N "" -C "${USER_ID}-spacelink" -f "$KEY_PATH"
fi

SSH_OPTS=(-o StrictHostKeyChecking=accept-new -i "$KEY_PATH" -p "$SSH_PORT")
SCP_OPTS=(-o StrictHostKeyChecking=accept-new -i "$KEY_PATH" -P "$SSH_PORT")

if ! ssh -o BatchMode=yes "${SSH_OPTS[@]}" "${SSH_USER}@${VPS_HOST}" "true" 2>/dev/null; then
  echo "Key not yet authorized on ${SSH_USER}@${VPS_HOST}:${SSH_PORT}; running ssh-copy-id..."
  if ! ssh-copy-id -i "$KEY_PATH" -p "$SSH_PORT" "${SSH_USER}@${VPS_HOST}"; then
    echo ""
    echo "[TIP] If your VPS uses key-only SSH (password login disabled), append this public key"
    echo "      to ~/.ssh/authorized_keys on your VPS, then re-run this script:"
    echo ""
    cat "${KEY_PATH}.pub"
    echo ""
    exit 1
  fi
fi

echo ""
echo "=== [2/4] Deploying Multi-User Router to ${VPS_HOST}:/opt/spacelink-router ==="
ssh "${SSH_OPTS[@]}" "${SSH_USER}@${VPS_HOST}" "
set -euo pipefail
mkdir -p /opt/spacelink-router
chmod 700 /opt/spacelink-router
printf 'AllowTcpForwarding yes\n' > /etc/ssh/sshd_config.d/99-spacelink.conf
sshd -t && (systemctl reload ssh || systemctl reload sshd || service ssh reload)
ufw allow ${ROUTER_PORT}/tcp 2>/dev/null || true
"
scp "${SCP_OPTS[@]}" \
  "$ROOT/vps/spacelink_router.py" \
  "$ROOT/vps/manage_users.py" \
  "${SSH_USER}@${VPS_HOST}:/opt/spacelink-router/"

echo ""
echo "=== [3/4] Creating isolated account '${USER_ID}' and starting spacelink-router.service ==="
TMP_TOK_REMOTE="/opt/spacelink-router/.${USER_ID}.token.tmp"
LOCAL_TOK_FILE="$HOME/.config/spacelink-voice/auth_token"

ssh "${SSH_OPTS[@]}" "${SSH_USER}@${VPS_HOST}" \
  bash -s -- "$USER_ID" "$ROUTER_PORT" "$TMP_TOK_REMOTE" "${BACKEND_ARGS[@]}" <<'REMOTE_EOF'
set -euo pipefail
USER_ID="$1"
ROUTER_PORT="$2"
TMP_TOK_REMOTE="$3"
shift 3

chmod 755 /opt/spacelink-router/spacelink_router.py /opt/spacelink-router/manage_users.py
ln -sf /opt/spacelink-router/spacelink_router.py /opt/spacelink-router/router.py
rm -f "$TMP_TOK_REMOTE"

if [ -f /opt/spacelink-router/users.json ] && python3 - "$USER_ID" <<'PY'
import json, sys
d = json.load(open("/opt/spacelink-router/users.json", encoding="utf-8"))
sys.exit(0 if any(u.get("id") == sys.argv[1] for u in d.get("users", [])) else 1)
PY
then
  echo "[INFO] User '${USER_ID}' already exists in /opt/spacelink-router/users.json; exporting existing token."
  python3 - "$USER_ID" "$TMP_TOK_REMOTE" <<'PY'
import json, os, sys
d = json.load(open("/opt/spacelink-router/users.json", encoding="utf-8"))
tok = next(u["token"] for u in d["users"] if u["id"] == sys.argv[1])
p = sys.argv[2]
with open(p, "w", encoding="utf-8") as f:
    f.write(tok.strip() + "\n")
os.chmod(p, 0o600)
PY
else
  python3 /opt/spacelink-router/manage_users.py add "$USER_ID" "$@" --write-token-out "$TMP_TOK_REMOTE"
fi

python3 /opt/spacelink-router/manage_users.py validate
python3 /opt/spacelink-router/manage_users.py list

cat > /etc/systemd/system/spacelink-router.service <<UNIT
[Unit]
Description=Spacelink Multi-User & Multi-Computer VPS Router
After=network-online.target

[Service]
Type=simple
Environment=SLV_ROUTER_PORT=${ROUTER_PORT}
ExecStart=/usr/bin/python3 /opt/spacelink-router/router.py
ExecReload=/bin/kill -HUP \$MAINPID
Restart=always
RestartSec=2
TimeoutStopSec=3

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable --now spacelink-router.service
systemctl restart spacelink-router.service
REMOTE_EOF

mkdir -p "$(dirname "$LOCAL_TOK_FILE")"
chmod 700 "$(dirname "$LOCAL_TOK_FILE")"
scp "${SCP_OPTS[@]}" "${SSH_USER}@${VPS_HOST}:${TMP_TOK_REMOTE}" "$LOCAL_TOK_FILE"
chmod 600 "$LOCAL_TOK_FILE"
ssh "${SSH_OPTS[@]}" "${SSH_USER}@${VPS_HOST}" "rm -f $(printf '%q' "$TMP_TOK_REMOTE")"
echo "[OK] Saved personal auth_token to $LOCAL_TOK_FILE (chmod 600)"

echo ""
echo "=== [4/4] Provisioning Spacelink card over USB (if connected) ==="
PY_BIN="python3"
[[ -x "$ROOT/host/.venv/bin/python" ]] && PY_BIN="$ROOT/host/.venv/bin/python"
if "$PY_BIN" "$ROOT/host/provision_remote.py" --vps "${VPS_HOST}:${ROUTER_PORT}"; then
  echo "[OK] Card provisioned with your VPS (${VPS_HOST}:${ROUTER_PORT}) and personal token!"
else
  echo "[INFO] No card detected over USB right now. Plug in your card later and run:"
  echo "       $PY_BIN $ROOT/host/provision_remote.py --vps ${VPS_HOST}:${ROUTER_PORT}"
fi

echo ""
echo "============================================================"
echo "  Setup Complete for user '${USER_ID}' on ${VPS_HOST}:${ROUTER_PORT}"
echo "============================================================"
echo "1. On EACH of your computers, copy $LOCAL_TOK_FILE to ~/.config/spacelink-voice/auth_token (chmod 600)."
echo "2. Start voice_daemon.py on each computer, and open its SSH reverse tunnel:"
for raw_spec in "${BACKEND_LIST[@]}"; do
  spec="$(echo "$raw_spec" | xargs)"
  [[ -z "$spec" ]] && continue
  IFS=':' read -r bname bport _ <<< "$spec"
  echo "   [${bname}] ssh -N -o ServerAliveInterval=15 -p ${SSH_PORT} -R 127.0.0.1:${bport}:127.0.0.1:18765 ${SSH_USER}@${VPS_HOST}"
done
echo "3. To add more of your own PCs later on the VPS:"
echo "   python3 /opt/spacelink-router/manage_users.py add-backend ${USER_ID} <NAME>:<PORT> && systemctl reload spacelink-router"
echo "4. To add another person with strict isolation (different token & ports):"
echo "   python3 /opt/spacelink-router/manage_users.py add <other_user> --backend <NAME>:<PORT> && systemctl reload spacelink-router"
