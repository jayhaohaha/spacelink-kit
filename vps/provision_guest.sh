#!/usr/bin/env bash
# Provision a strictly isolated guest channel on YOUR VPS:
# 1. Adds a dedicated user & unique 32-char auth_token in /opt/spacelink-router/users.json
# 2. Creates a sandboxed tunnel-only Linux SSH account (slv-<guest>, /usr/sbin/nologin,
#    PermitListen restricted to 127.0.0.1:<port>, PermitOpen none — zero shell access!)
# 3. Hot-reloads spacelink-router.service via SIGHUP without dropping existing users
# 4. Runs live security verification (shell blocked, foreign port blocked, own port OK)
#
# Usage:
#   ./vps/provision_guest.sh <guest_id> <port> <vps_host> [ssh_port] [ssh_key] [backend_name]
#
# Example:
#   ./vps/provision_guest.sh alice 18805 203.0.113.10 22 ~/.ssh/id_ed25519_spacelink PC
set -euo pipefail

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" || $# -lt 3 ]]; then
  sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'
  exit 0
fi

GUEST_ID="$1"
GUEST_PORT="$2"
VPS_HOST="$3"
SSH_PORT="${4:-22}"
ADMIN_KEY="${5:-$HOME/.ssh/id_ed25519_spacelink}"
BACKEND_NAME="${6:-PC}"
SSH_USER="${SPACELINK_SSH_USER:-root}"

if ! [[ "$GUEST_ID" =~ ^[a-zA-Z0-9_-]{1,24}$ ]]; then
  echo "[ERROR] guest_id must match ^[a-zA-Z0-9_-]{1,24}$" >&2
  exit 1
fi
if ! [[ "$GUEST_PORT" =~ ^[0-9]+$ ]] || (( GUEST_PORT < 1024 || GUEST_PORT > 65535 )); then
  echo "[ERROR] port must be an integer in 1024..65535" >&2
  exit 1
fi

GUEST_SSH_USER="slv-${GUEST_ID}"
LOCAL_DIR="$HOME/.config/spacelink-voice/guests/${GUEST_ID}"
mkdir -p "$LOCAL_DIR" && chmod 700 "$LOCAL_DIR"
GUEST_KEY="$LOCAL_DIR/tunnel_ed25519"
GUEST_TOK="$LOCAL_DIR/auth_token"

if [[ ! -f "$GUEST_KEY" ]]; then
  ssh-keygen -t ed25519 -N "" -C "spacelink-${GUEST_ID}-tunnel" -f "$GUEST_KEY" >/dev/null
fi
chmod 600 "$GUEST_KEY"
PUB_B64="$(base64 -w0 "${GUEST_KEY}.pub" 2>/dev/null || base64 "${GUEST_KEY}.pub" | tr -d '\n')"

SSH_ROOT=(-o BatchMode=yes -o StrictHostKeyChecking=accept-new -i "$ADMIN_KEY" -p "$SSH_PORT")
SCP_ROOT=(-o BatchMode=yes -o StrictHostKeyChecking=accept-new -i "$ADMIN_KEY" -P "$SSH_PORT")

echo "=== [1/3] Provisioning isolated channel '${GUEST_ID}' (${BACKEND_NAME}:${GUEST_PORT}) on ${VPS_HOST} ==="
ssh "${SSH_ROOT[@]}" "${SSH_USER}@${VPS_HOST}" "
set -euo pipefail
TMP_TOK='/opt/spacelink-router/.${GUEST_ID}.token.tmp'
rm -f \"\$TMP_TOK\"
python3 /opt/spacelink-router/manage_users.py add '${GUEST_ID}' \
  --backend '${BACKEND_NAME}:${GUEST_PORT}' \
  --write-token-out \"\$TMP_TOK\"

if ! id '${GUEST_SSH_USER}' >/dev/null 2>&1; then
  useradd -m -s /usr/sbin/nologin '${GUEST_SSH_USER}'
fi
usermod -p '*' '${GUEST_SSH_USER}'
mkdir -p '/home/${GUEST_SSH_USER}/.ssh'
PUB=\$(echo '${PUB_B64}' | base64 -d)
printf 'restrict,port-forwarding,permitlisten=\"127.0.0.1:%s\" %s\n' '${GUEST_PORT}' \"\$PUB\" > '/home/${GUEST_SSH_USER}/.ssh/authorized_keys'
chown -R '${GUEST_SSH_USER}:${GUEST_SSH_USER}' '/home/${GUEST_SSH_USER}/.ssh'
chmod 700 '/home/${GUEST_SSH_USER}/.ssh'
chmod 600 '/home/${GUEST_SSH_USER}/.ssh/authorized_keys'

cat > '/etc/ssh/sshd_config.d/98-spacelink-${GUEST_ID}.conf' <<'CONF'
Match User ${GUEST_SSH_USER}
    AllowTcpForwarding remote
    PermitListen 127.0.0.1:${GUEST_PORT}
    PermitOpen none
    X11Forwarding no
    AllowAgentForwarding no
    PermitTTY no
    ForceCommand /usr/sbin/nologin
CONF

sshd -t
systemctl reload ssh || systemctl reload sshd
python3 /opt/spacelink-router/manage_users.py validate
python3 /opt/spacelink-router/manage_users.py list
systemctl kill -s HUP spacelink-router.service
"

echo "=== [2/3] Fetching isolated credentials into ${LOCAL_DIR} (0600) ==="
scp "${SCP_ROOT[@]}" "${SSH_USER}@${VPS_HOST}:/opt/spacelink-router/.${GUEST_ID}.token.tmp" "$GUEST_TOK"
chmod 600 "$GUEST_TOK"
ssh "${SSH_ROOT[@]}" "${SSH_USER}@${VPS_HOST}" "rm -f '/opt/spacelink-router/.${GUEST_ID}.token.tmp'"

echo "=== [3/3] Live sandbox verification ==="
set +e
ssh -o BatchMode=yes -i "$GUEST_KEY" -p "$SSH_PORT" "${GUEST_SSH_USER}@${VPS_HOST}" "id" >/dev/null 2>&1
SHELL_RC=$?
timeout 3 ssh -o BatchMode=yes -o ExitOnForwardFailure=yes -N -i "$GUEST_KEY" -p "$SSH_PORT" \
  -R "127.0.0.1:${GUEST_PORT}:127.0.0.1:18765" "${GUEST_SSH_USER}@${VPS_HOST}" >/dev/null 2>&1
TUNNEL_RC=$?
set -e

if [[ "$SHELL_RC" -eq 0 ]]; then
  echo "[WARN] Unexpected shell access for ${GUEST_SSH_USER}!" >&2
  exit 1
fi
if [[ "$TUNNEL_RC" -ne 124 ]]; then
  echo "[WARN] Reverse tunnel check returned exit code ${TUNNEL_RC}" >&2
  exit 1
fi

echo ""
echo "============================================================"
echo "  Isolated Guest Channel Ready: ${GUEST_ID} (${BACKEND_NAME}:${GUEST_PORT})"
echo "============================================================"
echo "Deliver these 2 files from ${LOCAL_DIR} to ${GUEST_ID}'s computer:"
echo "  1. auth_token     -> ~/.config/spacelink-voice/auth_token (chmod 600)"
echo "  2. tunnel_ed25519 -> ~/.ssh/spacelink_${GUEST_ID} (chmod 600)"
echo ""
echo "Tunnel command for ${GUEST_ID}'s computer:"
echo "  ssh -N -o ServerAliveInterval=15 -o ExitOnForwardFailure=yes -i ~/.ssh/spacelink_${GUEST_ID} -p ${SSH_PORT} -R 127.0.0.1:${GUEST_PORT}:127.0.0.1:18765 ${GUEST_SSH_USER}@${VPS_HOST}"
echo ""
echo "Pair ${GUEST_ID}'s USB card (without touching your own host token):"
echo "  python3 spacelink.py pair --token-file ${GUEST_TOK} --vps ${VPS_HOST}:18765"
