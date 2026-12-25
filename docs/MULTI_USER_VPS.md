# Multi-User & Multi-Computer Bring-Your-Own-VPS Guide

Spacelink Kit lets you control **multiple computers of your own** from anywhere over **your own VPS**, and optionally share that same VPS with friends/teammates with **strict zero-crosstalk isolation**.

## How Isolation Works (3 Layers)

1. **Per-User Token Routing (`vps/spacelink_router.py` + `/opt/spacelink-router/users.json`)**:
   - Every user has a unique 32-char `auth_token` and an exclusive list of `(host, port)` backends.
   - Startup validation rejects duplicate tokens and shared ports across users.
   - On connection, the router validates `PKT_AUTH` in constant time (`hmac.compare_digest`), binds the session strictly to that user's own backends, and evicts any stale half-open ghost session from that same user (e.g. after switching Wi-Fi).
2. **Host-Side Re-Authentication (Defense in Depth)**:
   - The router replays the card's `PKT_AUTH` frame to the backend computer's `host/voice_daemon.py`, which checks it against its own local `~/.config/spacelink-voice/auth_token`. Even if a tunnel port were misconfigured, another user's host daemon rejects the connection.
3. **Sandboxed Guest SSH Accounts (`vps/provision_guest.sh`)**:
   - Guest computers do **not** receive `root` SSH access.
   - Each guest gets a dedicated Linux user `slv-<guest>` with `/usr/sbin/nologin`, `ForceCommand /usr/sbin/nologin`, `PermitOpen none`, `AllowTcpForwarding remote`, and `PermitListen 127.0.0.1:<assigned_port>` — strictly preventing shell access or port hijacking.

## Quick Commands

### 1. Deploy Router on Your Own VPS
```bash
python3 spacelink.py vps-setup
```
Or non-interactively:
```bash
python3 spacelink.py vps-setup <YOUR_VPS_IP> <SSH_PORT> <YOUR_USER> MAC:18801,LNX:18802
```

### 2. Add More of Your Own Computers Later
On your VPS:
```bash
python3 /opt/spacelink-router/manage_users.py add-backend <YOUR_USER> WIN:18803 --optional
systemctl kill -s HUP spacelink-router.service
```
Copy your **same** personal `~/.config/spacelink-voice/auth_token` (`chmod 600`) to your new computer, start `voice_daemon.py`, and run:
```bash
ssh -N -o ServerAliveInterval=15 -p <SSH_PORT> -R 127.0.0.1:18803:127.0.0.1:18765 root@<YOUR_VPS_IP>
```
Long-pressing `DOWN` on your card immediately cycles through all of **your** computers without reconnecting.

### 3. Add an Isolated Guest Channel (Zero Crosstalk, No Shell Access)
```bash
python3 spacelink.py vps-guest alice 18805 <YOUR_VPS_IP> <SSH_PORT>
```
Credentials are saved separately under `~/.config/spacelink-voice/guests/alice/` (`auth_token` + `tunnel_ed25519`), leaving your own `~/.config/spacelink-voice/auth_token` completely untouched.

### 4. Revoke a User or Rotate a Token
On your VPS:
```bash
python3 /opt/spacelink-router/manage_users.py rotate-token alice
# or: python3 /opt/spacelink-router/manage_users.py remove alice
systemctl kill -s HUP spacelink-router.service
```
Any active connection using the revoked token is disconnected immediately upon `SIGHUP`.

## Anti-Scan & Anti-Bruteforce Hardening (Port 18765)

- **Built-in Stealth Guard (`AuthAbuseGuard` in `vps/spacelink_router.py`)**:
  - Sends **zero banner / zero HTTP response** to unauthenticated probes (stealth against Shodan, Censys, Nmap, and web crawlers).
  - Caps concurrent unauthenticated handshakes (`SLV_MAX_UNAUTH_CONNS=16`).
  - Auto-bans any IP after `SLV_AUTH_FAIL_LIMIT=5` invalid probes within `SLV_AUTH_FAIL_WINDOW=60`s for `SLV_AUTH_BAN_SECONDS=1800`s (silent immediate drop without log flooding).
- **Kernel Firewall Ban with Fail2Ban (`vps/fail2ban/`)**:
  Copy the bundled filter & jail to your VPS so repeat scanners are blocked directly in `iptables`/`nftables`:
  ```bash
  cp vps/fail2ban/filter-spacelink-router.conf /etc/fail2ban/filter.d/spacelink-router.conf
  cp vps/fail2ban/jail-spacelink-router.conf /etc/fail2ban/jail.d/spacelink-router.conf
  systemctl reload fail2ban
  fail2ban-client status spacelink-router
  ```

