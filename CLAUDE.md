# CLAUDE.md

Read and follow [AGENTS.md](AGENTS.md) before performing any hardware, host, or VPS setup action in this repository.

## Quick Rules
- Always start with `python3 spacelink.py doctor --json`.
- Never erase or overwrite `nvs@0x9000` or `cardid@0x356000` (use `python3 spacelink.py flash`, which backs them up first).
- Never commit or print `auth_token`, `users.json`, SSH private keys, Wi-Fi passwords, or personal VPS IPs.
- Run `python3 spacelink.py test` after any Python or router modification.
