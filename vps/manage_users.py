#!/usr/bin/env python3
"""Manage per-user isolated routing tables (/opt/spacelink-router/users.json).

Stdlib-only CLI for the VPS router administrator.
- Generates unique 32-char tokens per user so each person's card can ONLY access
  their own computer(s).
- Validates zero token reuse and zero port overlap across users before saving.
- Never prints raw tokens in `list` or `validate`.
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import secrets
import sys
from pathlib import Path

from spacelink_router import (
    MAX_TOKEN_LEN,
    MIN_TOKEN_LEN,
    USERS_FILE,
    load_users_from_file,
)


def token_fingerprint(token: bytes | str) -> str:
    raw = token.encode("ascii") if isinstance(token, str) else token
    return hashlib.sha256(raw).hexdigest()[:8]


def parse_backend_spec(spec: str, default_primary: bool = True) -> dict[str, object]:
    """Parse NAME:PORT, NAME:HOST:PORT, or NAME:PORT:opt."""
    parts = [p.strip() for p in spec.split(":")]
    primary = default_primary
    if parts and parts[-1].lower() in ("opt", "optional"):
        primary = False
        parts = parts[:-1]
    elif parts and parts[-1].lower() == "primary":
        primary = True
        parts = parts[:-1]

    if len(parts) == 2:
        name, port_s = parts
        host = "127.0.0.1"
    elif len(parts) == 3:
        name, host, port_s = parts
    else:
        raise ValueError(
            f"Invalid backend spec {spec!r}. Use NAME:PORT (e.g. LNX:18802 or WIN:18803:opt)"
        )
    port = int(port_s)
    if not name or not (1 <= port <= 65535):
        raise ValueError(f"Invalid backend spec {spec!r}")
    return {"name": name, "host": host, "port": port, "primary": primary}


def load_raw_doc(path: Path) -> dict[str, list[dict]]:
    if not path.exists():
        return {"users": []}
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and isinstance(data.get("users"), list):
        return data
    raise ValueError(f"Unexpected JSON structure in {path}")


def write_validated_doc(path: Path, doc: dict[str, list[dict]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    try:
        if doc["users"]:
            load_users_from_file(tmp)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def write_secret_file(path: Path, token: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(token + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def resolve_input_token(args: argparse.Namespace) -> tuple[str, bool]:
    if getattr(args, "token_file", None):
        tok = Path(args.token_file).read_text(encoding="utf-8").strip()
        generated = False
    elif getattr(args, "prompt_token", False):
        tok = getpass.getpass("Enter user auth token (hidden): ").strip()
        generated = False
    else:
        tok = secrets.token_hex(16)
        generated = True

    raw = tok.encode("ascii")
    if not (MIN_TOKEN_LEN <= len(raw) <= MAX_TOKEN_LEN):
        raise ValueError(f"Token must be {MIN_TOKEN_LEN}..{MAX_TOKEN_LEN} ASCII chars")
    return tok, generated


def print_user_setup_guide(user_id: str, backends: list[dict], token: str | None, out_file: Path | None) -> None:
    print(f"\n--- Setup Guide for user '{user_id}' ---")
    if out_file is not None:
        print(f"1. Deliver token file securely (0600): {out_file}")
        print(f"   On {user_id}'s PC, save it to: ~/.config/spacelink-voice/auth_token (chmod 600)")
    elif token is not None:
        print(f"1. One-time generated token (save on {user_id}'s PC at ~/.config/spacelink-voice/auth_token):")
        print(f"   {token}")
    print(f"2. Pair {user_id}'s card once over USB on {user_id}'s PC:")
    print("   python host/provision_remote.py --vps <YOUR_VPS>:18765")
    print(f"3. Run SSH reverse tunnel(s) on {user_id}'s PC(s):")
    for b in backends:
        print(
            f"   [{b['name']}] ssh -N -R {b['host']}:{b['port']}:127.0.0.1:18765 root@<YOUR_VPS>"
        )
    print("4. Reload VPS router without downtime: pkill -HUP -f spacelink_router.py (or systemctl reload)\n")


def cmd_add(args: argparse.Namespace) -> int:
    doc = load_raw_doc(args.file)
    if any(u.get("id") == args.user_id for u in doc["users"]):
        raise ValueError(f"User {args.user_id!r} already exists")
    backends = [parse_backend_spec(spec) for spec in args.backend]
    if not backends:
        raise ValueError("At least one --backend NAME:PORT is required")

    token, generated = resolve_input_token(args)
    entry: dict[str, object] = {
        "id": args.user_id,
        "token": token,
        "backends": backends,
    }
    doc["users"].append(entry)
    write_validated_doc(args.file, doc)

    out_file: Path | None = args.write_token_out
    if out_file is not None:
        write_secret_file(out_file, token)

    print(
        f"[OK] Added user {args.user_id!r} (fingerprint={token_fingerprint(token)}, "
        f"backends={', '.join(f'{b['name']}:{b['port']}' for b in backends)}) -> {args.file}"
    )
    print_user_setup_guide(
        args.user_id,
        backends,
        token if (generated and out_file is None) else None,
        out_file,
    )
    return 0


def cmd_remove(args: argparse.Namespace) -> int:
    doc = load_raw_doc(args.file)
    before = len(doc["users"])
    doc["users"] = [u for u in doc["users"] if u.get("id") != args.user_id]
    if len(doc["users"]) == before:
        raise ValueError(f"User {args.user_id!r} not found")
    write_validated_doc(args.file, doc)
    print(f"[OK] Removed user {args.user_id!r} from {args.file}")
    return 0


def cmd_add_backend(args: argparse.Namespace) -> int:
    doc = load_raw_doc(args.file)
    user = next((u for u in doc["users"] if u.get("id") == args.user_id), None)
    if user is None:
        raise ValueError(f"User {args.user_id!r} not found")
    backend = parse_backend_spec(args.backend, default_primary=not args.optional)
    user.setdefault("backends", []).append(backend)
    write_validated_doc(args.file, doc)
    print(
        f"[OK] Added backend {backend['name']} ({backend['host']}:{backend['port']}) "
        f"to user {args.user_id!r}"
    )
    return 0


def cmd_remove_backend(args: argparse.Namespace) -> int:
    doc = load_raw_doc(args.file)
    user = next((u for u in doc["users"] if u.get("id") == args.user_id), None)
    if user is None:
        raise ValueError(f"User {args.user_id!r} not found")
    before = len(user.get("backends", []))
    user["backends"] = [b for b in user.get("backends", []) if b.get("name") != args.backend_name]
    if len(user["backends"]) == before:
        raise ValueError(f"Backend {args.backend_name!r} not found for user {args.user_id!r}")
    write_validated_doc(args.file, doc)
    print(f"[OK] Removed backend {args.backend_name!r} from user {args.user_id!r}")
    return 0


def cmd_rotate_token(args: argparse.Namespace) -> int:
    doc = load_raw_doc(args.file)
    user = next((u for u in doc["users"] if u.get("id") == args.user_id), None)
    if user is None:
        raise ValueError(f"User {args.user_id!r} not found")
    token, generated = resolve_input_token(args)
    user.pop("token_file", None)
    user["token"] = token
    write_validated_doc(args.file, doc)

    out_file: Path | None = args.write_token_out
    if out_file is not None:
        write_secret_file(out_file, token)

    print(f"[OK] Rotated token for user {args.user_id!r} (new fingerprint={token_fingerprint(token)})")
    print_user_setup_guide(
        args.user_id,
        user.get("backends", []),
        token if (generated and out_file is None) else None,
        out_file,
    )
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    users = load_users_from_file(args.file)
    for u in users:
        bstr = ", ".join(
            f"{b.name}={b.host}:{b.port}{'' if b.primary else ' (opt)'}" for b in u.backends
        )
        print(f"- {u.user_id:<14} token_fp={token_fingerprint(u.token)}  backends=[{bstr}]")
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    users = load_users_from_file(args.file)
    print(f"[OK] {args.file} is valid ({len(users)} isolated user(s)).")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage Spacelink VPS multi-user isolation config")
    parser.add_argument(
        "--file",
        type=Path,
        default=USERS_FILE,
        help=f"Path to users.json (default: {USERS_FILE})",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_add = sub.add_parser("add", help="Add an isolated user with exclusive backend port(s)")
    p_add.add_argument("user_id", help="Unique user identifier (e.g. jay, alice)")
    p_add.add_argument(
        "--backend",
        action="append",
        required=True,
        help="Backend spec NAME:PORT or NAME:PORT:opt (repeatable)",
    )
    p_add.add_argument("--token-file", type=Path, help="Read user's existing auth_token from file")
    p_add.add_argument("--prompt-token", action="store_true", help="Prompt hidden for user's token")
    p_add.add_argument(
        "--write-token-out",
        type=Path,
        help="Write generated token to a 0600 file instead of printing it to stdout",
    )
    p_add.set_defaults(func=cmd_add)

    p_rm = sub.add_parser("remove", help="Remove a user")
    p_rm.add_argument("user_id")
    p_rm.set_defaults(func=cmd_remove)

    p_ab = sub.add_parser("add-backend", help="Add a backend computer to an existing user")
    p_ab.add_argument("user_id")
    p_ab.add_argument("backend", help="NAME:PORT or NAME:HOST:PORT")
    p_ab.add_argument("--optional", action="store_true", help="Only include in Long-DOWN rotation when online")
    p_ab.set_defaults(func=cmd_add_backend)

    p_rb = sub.add_parser("remove-backend", help="Remove a backend computer from a user")
    p_rb.add_argument("user_id")
    p_rb.add_argument("backend_name")
    p_rb.set_defaults(func=cmd_remove_backend)

    p_rot = sub.add_parser("rotate-token", help="Rotate a user's auth token")
    p_rot.add_argument("user_id")
    p_rot.add_argument("--token-file", type=Path, help="Read replacement token from file")
    p_rot.add_argument("--prompt-token", action="store_true", help="Prompt hidden for replacement token")
    p_rot.add_argument("--write-token-out", type=Path, help="Write new token to 0600 file")
    p_rot.set_defaults(func=cmd_rotate_token)

    p_ls = sub.add_parser("list", help="List isolated users and backends (tokens are never printed)")
    p_ls.set_defaults(func=cmd_list)

    p_val = sub.add_parser("validate", help="Validate users.json for strict isolation")
    p_val.set_defaults(func=cmd_validate)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
