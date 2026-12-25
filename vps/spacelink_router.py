#!/usr/bin/env python3
"""Spacelink Multi-User & Multi-Computer VPS Router (asyncio, stdlib-only).

Listens on 0.0.0.0:18765, verifies each card's PKT_AUTH (0x0A) first frame,
and strictly isolates each user to ONLY their own configured backend computers
connected via loopback SSH reverse tunnels (e.g. alice -> MAC:18801,
bob -> LNX:18802 / WIN:18803).

Configuration:
- Multi-user mode (recommended): set SLV_USERS_FILE (default:
  /opt/spacelink-router/users.json). Each user has a unique auth token and an
  exclusive list of backends. Users cannot see, probe, or switch to another
  user's computers.
- Legacy single-user mode: if SLV_USERS_FILE does not exist, falls back to
  SLV_TOKEN_FILE (/opt/spacelink-router/auth_token) with DEFAULT_BACKENDS.

Card presses Long-DOWN -> sends PKT_TARGET_NEXT (0x0D) -> router switches live
to the next backend belonging to THAT authenticated user only, replays PKT_AUTH
to it, and notifies the card via `SLV:TGT:<NAME>:<TARGET_COUNT>\n`.

Send SIGHUP to reload users.json without restarting the router process.
"""
from __future__ import annotations

import asyncio
import array
from dataclasses import dataclass
try:
    import fcntl
    import termios
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]
    termios = None  # type: ignore[assignment]
import hmac
import json
import os
import signal
import socket
import struct
import time
from collections import deque
from pathlib import Path

MAGIC = b"SLV1"
PKT_START = 0x01
PKT_PAGE_REQ = 0x06
PKT_TTS_STOP = 0x08
PKT_AUTH = 0x0A
PKT_TARGET_NEXT = 0x0D

# Cap VPS->card kernel Send-Q for droppable SLV:AC audio chunks so slow/lossy cross-ocean
# links never build up bufferbloat that freezes page flips & control messages.
TTS_MAX_CARD_SENDQ = int(os.environ.get("SLV_TTS_MAX_SENDQ", "10240"))
CARD_NOTSENT_LOWAT = int(os.environ.get("SLV_CARD_NOTSENT_LOWAT", "6144"))

MIN_TOKEN_LEN = 16
MAX_TOKEN_LEN = 47  # Firmware s_auth_token buffer holds up to 47 ASCII chars

DEFAULT_BACKENDS = [
    ("MAC", "127.0.0.1", 18801, True),
    ("LNX", "127.0.0.1", 18802, True),
    ("WIN", "127.0.0.1", 18803, False),
]

LISTEN_HOST = os.environ.get("SLV_ROUTER_HOST", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("SLV_ROUTER_PORT", "18765"))
USERS_FILE = Path(os.environ.get("SLV_USERS_FILE", "/opt/spacelink-router/users.json"))
TOKEN_FILE = Path(os.environ.get("SLV_TOKEN_FILE", "/opt/spacelink-router/auth_token"))
STATE_FILE = Path(os.environ.get("SLV_STATE_FILE", "/opt/spacelink-router/state.json"))

MAX_UNAUTH_CONNS = int(os.environ.get("SLV_MAX_UNAUTH_CONNS", "16"))
AUTH_FAIL_LIMIT = int(os.environ.get("SLV_AUTH_FAIL_LIMIT", "5"))
AUTH_FAIL_WINDOW_S = float(os.environ.get("SLV_AUTH_FAIL_WINDOW", "60"))
AUTH_BAN_SECONDS = float(os.environ.get("SLV_AUTH_BAN_SECONDS", "1800"))


class AuthAbuseGuard:
    """In-memory anti-scan / anti-bruteforce guard for unauthenticated probes.

    Tracks failed handshakes per source IP and silently drops banned IPs before
    reading any payload, keeping the router stealthy against port scanners,
    HTTP/TLS crawlers, and brute-force tools while preventing log flooding.
    """

    def __init__(
        self,
        fail_limit: int = AUTH_FAIL_LIMIT,
        window_s: float = AUTH_FAIL_WINDOW_S,
        ban_s: float = AUTH_BAN_SECONDS,
        max_unauth_conns: int = MAX_UNAUTH_CONNS,
    ) -> None:
        self.fail_limit = max(1, fail_limit)
        self.window_s = max(1.0, window_s)
        self.ban_s = max(1.0, ban_s)
        self.max_unauth_conns = max(1, max_unauth_conns)
        self._failures: dict[str, deque[float]] = {}
        self._banned_until: dict[str, float] = {}
        self._in_flight_unauth: int = 0

    def _prune(self, now: float) -> None:
        expired = [ip for ip, until in self._banned_until.items() if now >= until]
        for ip in expired:
            self._banned_until.pop(ip, None)
        if len(self._failures) > 4096:
            cutoff = now - self.window_s
            stale = [ip for ip, dq in self._failures.items() if not dq or dq[-1] < cutoff]
            for ip in stale:
                self._failures.pop(ip, None)

    def is_banned(self, ip: str, now: float | None = None) -> bool:
        t = time.monotonic() if now is None else now
        until = self._banned_until.get(ip)
        if until is None:
            return False
        if t >= until:
            self._banned_until.pop(ip, None)
            return False
        return True

    def try_enter_unauth(self) -> bool:
        if self._in_flight_unauth >= self.max_unauth_conns:
            return False
        self._in_flight_unauth += 1
        return True

    def leave_unauth(self) -> None:
        if self._in_flight_unauth > 0:
            self._in_flight_unauth -= 1

    def record_failure(self, ip: str, now: float | None = None) -> bool:
        """Record a failed handshake. Returns True if this IP just crossed into ban state."""
        t = time.monotonic() if now is None else now
        self._prune(t)
        dq = self._failures.setdefault(ip, deque())
        cutoff = t - self.window_s
        while dq and dq[0] < cutoff:
            dq.popleft()
        dq.append(t)
        if len(dq) >= self.fail_limit:
            self._banned_until[ip] = t + self.ban_s
            self._failures.pop(ip, None)
            return True
        return False

    def record_success(self, ip: str) -> None:
        self._failures.pop(ip, None)


def _enable_tcp_keepalive(sock: socket.socket, idle: int = 15, interval: int = 5, count: int = 3) -> None:
    """Detect half-open/dead card TCP sockets quickly when Wi-Fi drops without FIN."""
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        if hasattr(socket, "TCP_KEEPIDLE"):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, idle)
        elif hasattr(socket, "TCP_KEEPALIVE"):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPALIVE, idle)
        if hasattr(socket, "TCP_KEEPINTVL"):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, interval)
        if hasattr(socket, "TCP_KEEPCNT"):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, count)
        if hasattr(socket, "TCP_NOTSENT_LOWAT") and CARD_NOTSENT_LOWAT > 0:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NOTSENT_LOWAT, CARD_NOTSENT_LOWAT)
    except OSError:
        pass


def get_tcp_sendq_bytes(sock: socket.socket | None) -> int:
    """Return current unsent/unacked bytes in the Linux TCP Send-Q (TIOCOUTQ), or 0 if unavailable."""
    if sock is None or fcntl is None or termios is None or not hasattr(termios, "TIOCOUTQ"):
        return 0
    try:
        buf = array.array("i", [0])
        fcntl.ioctl(sock.fileno(), termios.TIOCOUTQ, buf, True)
        return max(0, int(buf[0]))
    except OSError:
        return 0


@dataclass(frozen=True)
class BackendConfig:
    name: str
    host: str
    port: int
    primary: bool = True


@dataclass(frozen=True)
class UserConfig:
    user_id: str
    token: bytes
    backends: tuple[BackendConfig, ...]

    @property
    def primary_targets(self) -> list[str]:
        primaries = [b.name for b in self.backends if b.primary]
        return primaries if primaries else [self.backends[0].name]

    def get_backend(self, name: str) -> BackendConfig | None:
        for b in self.backends:
            if b.name == name:
                return b
        return None


def crc16_ccitt(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def build_auth_frame(token: bytes) -> bytes:
    body = bytes((PKT_AUTH, len(token) & 0xFF, (len(token) >> 8) & 0xFF)) + token
    return MAGIC + body + struct.pack("<H", crc16_ccitt(body))


def _validate_token(raw_token: str, source_label: str) -> bytes:
    cleaned = raw_token.strip()
    try:
        tok_bytes = cleaned.encode("ascii")
    except UnicodeEncodeError as exc:
        raise ValueError(f"Token in {source_label} must be ASCII") from exc
    if len(tok_bytes) < MIN_TOKEN_LEN or len(tok_bytes) > MAX_TOKEN_LEN:
        raise ValueError(
            f"Token in {source_label} must be {MIN_TOKEN_LEN}..{MAX_TOKEN_LEN} ASCII chars "
            f"(got {len(tok_bytes)})"
        )
    return tok_bytes


def load_users_from_file(users_file: Path) -> list[UserConfig]:
    """Load and strictly validate multi-user routing configuration."""
    raw = json.loads(users_file.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        entries = raw.get("users")
    elif isinstance(raw, list):
        entries = raw
    else:
        entries = None
    if not isinstance(entries, list) or not entries:
        raise ValueError(f"{users_file} must contain a non-empty 'users' list")

    users: list[UserConfig] = []
    seen_ids: set[str] = set()
    seen_tokens: set[bytes] = set()
    port_owners: dict[tuple[str, int], str] = {}

    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError(f"User entry #{idx} must be an object")
        user_id = str(entry.get("id", "")).strip()
        if not user_id:
            raise ValueError(f"User entry #{idx} is missing non-empty 'id'")
        if user_id in seen_ids:
            raise ValueError(f"Duplicate user id: {user_id!r}")
        seen_ids.add(user_id)

        if "token_file" in entry and entry["token_file"]:
            tf = Path(str(entry["token_file"]))
            if not tf.is_absolute():
                tf = users_file.parent / tf
            tok_bytes = _validate_token(tf.read_text(encoding="utf-8"), f"{user_id}:{tf}")
        elif "token" in entry:
            tok_bytes = _validate_token(str(entry["token"]), f"user {user_id!r}")
        else:
            raise ValueError(f"User {user_id!r} must define 'token' or 'token_file'")

        if tok_bytes in seen_tokens:
            raise ValueError(
                f"Duplicate auth token detected for user {user_id!r}; each user must have a unique token"
            )
        seen_tokens.add(tok_bytes)

        raw_backends = entry.get("backends")
        if not isinstance(raw_backends, list) or not raw_backends:
            raise ValueError(f"User {user_id!r} must define a non-empty 'backends' list")

        backends: list[BackendConfig] = []
        seen_names: set[str] = set()
        for bidx, b in enumerate(raw_backends):
            if not isinstance(b, dict):
                raise ValueError(f"User {user_id!r} backend #{bidx} must be an object")
            bname = str(b.get("name", "")).strip()
            if not bname or ":" in bname or "\n" in bname or "\r" in bname:
                raise ValueError(f"User {user_id!r} has invalid backend name: {bname!r}")
            if bname in seen_names:
                raise ValueError(f"User {user_id!r} has duplicate backend name: {bname!r}")
            seen_names.add(bname)

            bhost = str(b.get("host", "127.0.0.1")).strip() or "127.0.0.1"
            try:
                bport = int(b["port"])
            except Exception as exc:
                raise ValueError(f"User {user_id!r} backend {bname!r} has invalid port") from exc
            if not (1 <= bport <= 65535):
                raise ValueError(f"User {user_id!r} backend {bname!r} port out of range: {bport}")

            endpoint = (bhost, bport)
            prev_owner = port_owners.get(endpoint)
            if prev_owner is not None and prev_owner != user_id:
                raise ValueError(
                    f"Backend endpoint {bhost}:{bport} is assigned to both {prev_owner!r} and {user_id!r}; "
                    f"each user's backends must use distinct ports for strict isolation"
                )
            port_owners[endpoint] = user_id

            primary = bool(b.get("primary", True))
            backends.append(BackendConfig(name=bname, host=bhost, port=bport, primary=primary))

        users.append(UserConfig(user_id=user_id, token=tok_bytes, backends=tuple(backends)))

    return users


def load_users_config(
    users_file: Path | None = None,
    token_file: Path | None = None,
) -> tuple[list[UserConfig], str]:
    """Load multi-user config if present, else fall back to legacy single auth_token."""
    uf = users_file if users_file is not None else USERS_FILE
    tf = token_file if token_file is not None else TOKEN_FILE

    if uf.exists():
        return load_users_from_file(uf), f"multi-user ({uf})"

    if tf.exists():
        tok = _validate_token(tf.read_text(encoding="utf-8"), str(tf))
        backends = tuple(BackendConfig(n, h, p, prim) for n, h, p, prim in DEFAULT_BACKENDS)
        return [UserConfig(user_id="default", token=tok, backends=backends)], f"legacy single-user ({tf})"

    raise RuntimeError(
        f"No router credentials found. Create multi-user config {uf} (recommended) "
        f"or legacy token file {tf}."
    )


def _read_state_dict(state_file: Path) -> dict[str, str]:
    try:
        if state_file.exists():
            data = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                if isinstance(data.get("targets"), dict):
                    return {str(k): str(v) for k, v in data["targets"].items()}
                if "target" in data:
                    return {"default": str(data["target"])}
    except Exception:
        pass
    return {}


def load_preferred_target(user_id: str, default_target: str, state_file: Path | None = None) -> str:
    sf = state_file if state_file is not None else STATE_FILE
    targets = _read_state_dict(sf)
    return targets.get(user_id, default_target)


def save_preferred_target(user_id: str, name: str, state_file: Path | None = None) -> None:
    sf = state_file if state_file is not None else STATE_FILE
    try:
        sf.parent.mkdir(parents=True, exist_ok=True)
        targets = _read_state_dict(sf)
        targets[user_id] = name
        tmp = sf.with_suffix(sf.suffix + ".tmp")
        tmp.write_text(json.dumps({"targets": targets}, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, sf)
    except Exception:
        pass


def match_user_by_token(token: bytes, users: list[UserConfig]) -> UserConfig | None:
    """Constant-time scan across all users to avoid leaking valid token prefixes or indices."""
    matched: UserConfig | None = None
    for user in users:
        if hmac.compare_digest(token, user.token):
            matched = user
    return matched


async def read_first_auth_frame(
    reader: asyncio.StreamReader,
    users: list[UserConfig],
    timeout: float = 4.0,
) -> tuple[UserConfig, bytes] | None:
    """Read and strictly validate the initial variable-length SLV1 PKT_AUTH frame."""
    try:
        header = await asyncio.wait_for(reader.readexactly(7), timeout=timeout)
    except Exception:
        return None

    if header[:4] != MAGIC:
        return None
    ptype = header[4]
    plen = header[5] | (header[6] << 8)
    if ptype != PKT_AUTH or plen < MIN_TOKEN_LEN or plen > MAX_TOKEN_LEN:
        return None

    try:
        rest = await asyncio.wait_for(reader.readexactly(plen + 2), timeout=timeout)
    except Exception:
        return None

    payload = rest[:plen]
    rx_crc = rest[plen] | (rest[plen + 1] << 8)
    body = header[4:7] + payload
    if rx_crc != crc16_ccitt(body):
        return None

    user = match_user_by_token(payload, users)
    if user is None:
        return None
    return user, header + rest


async def _probe_single_backend(
    backend: BackendConfig, auth_frame: bytes
) -> BackendConfig | None:
    """Verify not just an open SSH tunnel port, but a live voice_daemon answering SLV:PING."""
    w: asyncio.StreamWriter | None = None
    try:
        r, w = await asyncio.wait_for(
            asyncio.open_connection(backend.host, backend.port), timeout=0.6
        )
        w.write(auth_frame)
        await w.drain()
        data = await asyncio.wait_for(r.read(256), timeout=1.5)
        if b"SLV:PING" in data:
            return backend
        return None
    except Exception:
        return None
    finally:
        if w is not None:
            try:
                w.close()
                await w.wait_closed()
            except Exception:
                pass


class CardRouterSession:
    def __init__(
        self,
        card_r: asyncio.StreamReader,
        card_w: asyncio.StreamWriter,
        user: UserConfig,
        auth_frame: bytes,
        peer: str,
        state_file: Path | None = None,
        backend_idle_timeout: float = 15.0,
    ) -> None:
        self.card_r = card_r
        self.card_w = card_w
        self.user = user
        self.auth_frame = auth_frame
        self.peer = peer
        self.state_file = state_file if state_file is not None else STATE_FILE
        self.backend_idle_timeout = backend_idle_timeout
        self.be_r: asyncio.StreamReader | None = None
        self.be_w: asyncio.StreamWriter | None = None
        self.be_task: asyncio.Task | None = None
        self.standby_task: asyncio.Task | None = None
        self.switch_lock = asyncio.Lock()

        default_target = self.user.primary_targets[0]
        preferred = load_preferred_target(self.user.user_id, default_target, self.state_file)
        if self.user.get_backend(preferred) is None:
            preferred = default_target
        self.cur_target: str = preferred
        self.target_online: bool = False
        self.closed = False
        self.page_prio_until: float = 0.0
        self.tts_shed_until: float = 0.0
        # Per-session edge cache of already-transferred reply pages (page_idx -> SLV:P0..SLV:PE:0 bytes)
        # so flipping back to viewed pages serves directly from VPS at half the RTT!
        self.reply_page_cache: dict[int, bytes] = {}
        self._cap_page_idx: int | None = None
        self._cap_page_lines: list[bytes] = []

    def _log(self, msg: str) -> None:
        print(f"[ROUTER][user={self.user.user_id}] {msg}", flush=True)

    async def send_card_line(self, line: str) -> None:
        if self.closed:
            return
        try:
            self.card_w.write((line + "\n").encode("utf-8"))
            await self.card_w.drain()
        except Exception:
            pass

    async def _stop_standby(self) -> None:
        if self.standby_task:
            self.standby_task.cancel()
            try:
                await self.standby_task
            except BaseException:
                pass
            self.standby_task = None

    async def _close_backend(self) -> None:
        await self._stop_standby()
        if self.be_task:
            self.be_task.cancel()
            try:
                await self.be_task
            except BaseException:
                pass
            self.be_task = None
        if self.be_w:
            try:
                self.be_w.close()
                await self.be_w.wait_closed()
            except Exception:
                pass
            self.be_w = None
        self.be_r = None
        self.target_online = False
        self.reply_page_cache.clear()
        self._cap_page_idx = None
        self._cap_page_lines.clear()

    def _filter_backend_lines(self, lines: list[bytes], card_sendq: int, now: float) -> bytes:
        """Forward all control/page/OTA lines immediately while shedding excess SLV:AC audio
        when a page flip is in flight, TTS was just stopped, or card Send-Q exceeds cap.
        Also edge-caches reply pages so revisits serve directly from VPS at half the RTT."""
        out: list[bytes] = []
        est_q = card_sendq
        for ln in lines:
            if ln.startswith(b"SLV:P0:"):
                self.page_prio_until = max(self.page_prio_until, now + 0.45)
                try:
                    pg = int(ln[7:].split(b":", 1)[0])
                    self._cap_page_idx = pg
                    self._cap_page_lines = [ln]
                except Exception:
                    self._cap_page_idx = None
                    self._cap_page_lines.clear()
                out.append(ln)
                est_q += len(ln)
                continue
            if ln.startswith(b"SLV:PC:"):
                self.page_prio_until = max(self.page_prio_until, now + 0.45)
                if self._cap_page_idx is not None and len(self._cap_page_lines) < 256:
                    self._cap_page_lines.append(ln)
                out.append(ln)
                est_q += len(ln)
                continue
            if ln.startswith(b"SLV:PE:"):
                self.page_prio_until = max(self.page_prio_until, now + 0.45)
                try:
                    kind = int(ln[7:].strip())
                except Exception:
                    kind = -1
                if kind == 1:
                    # Brand-new AI reply arrived -> invalidate previous reply's cached pages
                    self.reply_page_cache.clear()
                if self._cap_page_idx is not None and kind in (0, 1):
                    cached = b"".join(self._cap_page_lines) + b"SLV:PE:0\n"
                    if len(self.reply_page_cache) < 16:
                        self.reply_page_cache[self._cap_page_idx] = cached
                self._cap_page_idx = None
                self._cap_page_lines.clear()
                out.append(ln)
                est_q += len(ln)
                continue
            if ln.startswith(b"SLV:A0"):
                # Fresh TTS session started by backend after any prior stop
                self.tts_shed_until = 0.0
                out.append(ln)
                est_q += len(ln)
                continue
            if ln.startswith(b"SLV:AC:"):
                if now < self.tts_shed_until or now < self.page_prio_until:
                    continue
                if TTS_MAX_CARD_SENDQ > 0 and est_q > TTS_MAX_CARD_SENDQ:
                    continue
            out.append(ln)
            est_q += len(ln)
        return b"".join(out)

    async def _backend_to_card_loop(self, name: str, br: asyncio.StreamReader) -> None:
        was_cancelled = False
        line_buf = bytearray()
        card_sock = self.card_w.get_extra_info("socket")
        try:
            while not self.closed:
                try:
                    data = await asyncio.wait_for(br.read(4096), timeout=self.backend_idle_timeout)
                except asyncio.TimeoutError:
                    self._log(
                        f"Backend {name} silent/sleeping >{self.backend_idle_timeout:.0f}s for {self.peer}"
                    )
                    break
                if not data:
                    self._log(f"Backend {name} closed connection for {self.peer}")
                    break
                line_buf.extend(data)
                if b"\n" not in line_buf:
                    if len(line_buf) > 8192:
                        self.card_w.write(bytes(line_buf))
                        line_buf.clear()
                        await self.card_w.drain()
                    continue
                cut = line_buf.rfind(b"\n") + 1
                complete = bytes(line_buf[:cut])
                del line_buf[:cut]
                lines = complete.splitlines(keepends=True)
                payload = self._filter_backend_lines(
                    lines,
                    card_sendq=get_tcp_sendq_bytes(card_sock),
                    now=time.monotonic(),
                )
                if payload:
                    self.card_w.write(payload)
                    await self.card_w.drain()
        except asyncio.CancelledError:
            was_cancelled = True
            raise
        except Exception as exc:
            self._log(f"Backend {name} -> card error: {exc}")
        finally:
            if not was_cancelled and not self.closed and self.cur_target == name:
                # Never auto-switch to another computer! Show sleeping/offline state & wait for THIS PC to wake.
                asyncio.create_task(self._mark_target_sleeping(name))

    async def _mark_target_sleeping(self, name: str) -> None:
        async with self.switch_lock:
            if self.closed or self.cur_target != name:
                return
            await self._close_backend()
            await self._enter_sleeping_state_locked(name)

    async def _enter_sleeping_state_locked(self, name: str) -> None:
        self.target_online = False
        self._log(f"{self.peer} target {name} is SLEEPING/OFFLINE (staying on {name}, no auto-switch)")
        # Keep top-left clearly showing VPS:<NAME>-OFF and show red sleeping hint on screen
        await self.send_card_line(f"SLV:TGT:{name}-OFF:1")
        if len(self.user.backends) > 1:
            await self.send_card_line(f"SLV:ERR:{name} sleeping (Hold DN)")
        else:
            await self.send_card_line(f"SLV:ERR:{name} sleeping")
        self.standby_task = asyncio.create_task(self._standby_watch_loop(name))

    async def _standby_watch_loop(self, name: str) -> None:
        """Keep card VPS link alive while target PC sleeps, and auto-reconnect ONLY when THIS same PC wakes."""
        backend = self.user.get_backend(name)
        if backend is None:
            return
        tick = 0
        try:
            while not self.closed and self.cur_target == name and not self.target_online:
                await self.send_card_line("SLV:PING")
                await asyncio.sleep(2.5)
                tick += 1
                if tick % 2 == 0:
                    alive = await _probe_single_backend(backend, self.auth_frame)
                    if alive is not None and not self.closed and self.cur_target == name:
                        self._log(f"{name} woke up! Reconnecting {self.peer} -> {name}")
                        asyncio.create_task(self.connect_backend(prefer_next=False))
                        return
        except asyncio.CancelledError:
            return

    async def _build_cycle_names(self) -> list[str]:
        """Build rotation list STRICTLY from this user's own backends."""
        cycle_names = list(self.user.primary_targets)
        for backend in self.user.backends:
            if backend.name not in cycle_names:
                tw: asyncio.StreamWriter | None = None
                try:
                    _, tw = await asyncio.wait_for(
                        asyncio.open_connection(backend.host, backend.port), timeout=0.15
                    )
                    cycle_names.append(backend.name)
                except Exception:
                    pass
                finally:
                    if tw is not None:
                        try:
                            tw.close()
                            await tw.wait_closed()
                        except Exception:
                            pass
        if self.cur_target not in cycle_names and self.user.get_backend(self.cur_target) is not None:
            cycle_names.append(self.cur_target)
        return cycle_names

    async def connect_backend(self, prefer_next: bool = False) -> bool:
        async with self.switch_lock:
            return await self._connect_backend_locked(prefer_next=prefer_next)

    async def _connect_backend_locked(self, prefer_next: bool = False) -> bool:
        cycle_names = await self._build_cycle_names()
        if not cycle_names:
            await self.send_card_line("SLV:TGT:NONE:0")
            return False

        if self.cur_target not in cycle_names:
            self.cur_target = cycle_names[0]

        if prefer_next:
            idx = (cycle_names.index(self.cur_target) + 1) % len(cycle_names)
            target_name = cycle_names[idx]
            # If this user only has 1 PC and it's already online, keep the live socket and confirm on-screen.
            if target_name == self.cur_target and self.target_online and self.be_w is not None:
                self._log(f"{self.peer} Long-DOWN ignored: only 1 backend ({target_name}) configured")
                await self.send_card_line(f"SLV:TGT:{target_name}:1")
                return True
        else:
            target_name = self.cur_target

        await self._close_backend()

        self.cur_target = target_name
        save_preferred_target(self.user.user_id, target_name, self.state_file)

        backend = self.user.get_backend(target_name)
        if backend is None:
            await self._enter_sleeping_state_locked(target_name)
            return False

        bw: asyncio.StreamWriter | None = None
        try:
            br, bw = await asyncio.wait_for(
                asyncio.open_connection(backend.host, backend.port), timeout=1.5
            )
            sock = bw.get_extra_info("socket")
            if sock is not None:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            bw.write(self.auth_frame)
            await bw.drain()
            first_data = await asyncio.wait_for(br.read(512), timeout=1.8)
            if not first_data or b"SLV:PING" not in first_data:
                raise RuntimeError("no SLV:PING after auth (backend offline or token mismatch)")
        except Exception as exc:
            self._log(f"Target {backend.name} ({backend.host}:{backend.port}) sleeping/unavailable: {exc}")
            if bw is not None:
                try:
                    bw.close()
                    await bw.wait_closed()
                except Exception:
                    pass
            await self._enter_sleeping_state_locked(target_name)
            return False

        self.be_r = br
        self.be_w = bw
        self.target_online = True
        self._log(
            f"{self.peer} -> {backend.name} ({backend.host}:{backend.port}) "
            f"[targets={','.join(cycle_names)}]"
        )
        await self.send_card_line(f"SLV:TGT:{backend.name}:{len(cycle_names)}")
        try:
            self.card_w.write(first_data)
            await self.card_w.drain()
        except Exception:
            pass
        self.be_task = asyncio.create_task(self._backend_to_card_loop(backend.name, br))
        return True

    async def run(self) -> None:
        if self.user.user_id and self.user.user_id != "default":
            await self.send_card_line(f"SLV:USER:{self.user.user_id}")
        await self.connect_backend(prefer_next=False)
        rx_buf = bytearray()
        try:
            while not self.closed:
                data = await self.card_r.read(4096)
                if not data:
                    break
                rx_buf.extend(data)
                # Parse SLV1 frames so we can intercept PKT_TARGET_NEXT (0x0D) cleanly
                # and forward all other frames verbatim to the active backend!
                while True:
                    idx = rx_buf.find(MAGIC)
                    if idx < 0:
                        if len(rx_buf) > 3:
                            del rx_buf[:-3]
                        break
                    if idx > 0:
                        del rx_buf[:idx]
                    if len(rx_buf) < 9:
                        break
                    ptype = rx_buf[4]
                    plen = rx_buf[5] | (rx_buf[6] << 8)
                    if plen > 2048:
                        del rx_buf[:1]
                        continue
                    total = 9 + plen
                    if len(rx_buf) < total:
                        break
                    frame = bytes(rx_buf[:total])
                    del rx_buf[:total]
                    body = frame[4 : 7 + plen]
                    rx_crc = frame[7 + plen] | (frame[8 + plen] << 8)
                    if rx_crc != crc16_ccitt(body):
                        continue

                    if ptype == PKT_TARGET_NEXT:
                        self._log(f"{self.peer} requested manual target switch")
                        await self.connect_backend(prefer_next=True)
                        continue

                    if ptype == PKT_PAGE_REQ:
                        # Immediately pause downstream SLV:AC audio on the VPS while the page request
                        # travels to the PC and the page bitmap returns (eliminates VPS Send-Q lag).
                        self.page_prio_until = max(self.page_prio_until, time.monotonic() + 1.2)
                        # Edge cache hit: serve previously seen reply pages directly from VPS (half the RTT!)
                        if plen >= 2 and frame[8] == 0:
                            req_pg = frame[7]
                            cached_page = self.reply_page_cache.get(req_pg)
                            if cached_page is not None:
                                try:
                                    self.card_w.write(cached_page)
                                    await self.card_w.drain()
                                except Exception:
                                    pass
                                continue
                    elif ptype in (PKT_TTS_STOP, PKT_START):
                        # Drop stale in-flight SLV:AC already queued inside the SSH tunnel
                        self.tts_shed_until = max(self.tts_shed_until, time.monotonic() + 1.2)

                    if self.be_w is not None and self.target_online:
                        try:
                            self.be_w.write(frame)
                            await self.be_w.drain()
                        except Exception:
                            asyncio.create_task(self._mark_target_sleeping(self.cur_target))
                    elif ptype in (0x03, 0x07):  # PKT_END or PKT_CONFIRM while target PC is sleeping
                        hint = (
                            f"{self.cur_target} sleeping (Hold DN)"
                            if len(self.user.backends) > 1
                            else f"{self.cur_target} sleeping"
                        )
                        await self.send_card_line(f"SLV:ERR:{hint}")
        except Exception as exc:
            self._log(f"Card {self.peer} error: {exc}")
        finally:
            self.closed = True
            await self._close_backend()
            try:
                self.card_w.close()
                await self.card_w.wait_closed()
            except Exception:
                pass
            self._log(f"Card disconnected: {self.peer}")


def _format_users_summary(users: list[UserConfig]) -> str:
    parts = []
    for u in users:
        bstr = ",".join(f"{b.name}:{b.port}" for b in u.backends)
        parts.append(f"{u.user_id}[{bstr}]")
    return "; ".join(parts)


async def start_router_server(
    host: str = LISTEN_HOST,
    port: int = LISTEN_PORT,
    users_file: Path | None = None,
    token_file: Path | None = None,
    state_file: Path | None = None,
    backend_idle_timeout: float = 15.0,
    abuse_guard: AuthAbuseGuard | None = None,
) -> tuple[asyncio.base_events.Server, set[CardRouterSession], dict[str, list[UserConfig]]]:
    users, mode_desc = load_users_config(users_file=users_file, token_file=token_file)
    config_holder: dict[str, list[UserConfig]] = {"users": users}
    active_sessions: set[CardRouterSession] = set()
    guard = abuse_guard if abuse_guard is not None else AuthAbuseGuard()

    print(
        f"[ROUTER] Spacelink Router listening on {host}:{port} | mode={mode_desc} | "
        f"users={_format_users_summary(users)}",
        flush=True,
    )

    async def _silent_drop(writer: asyncio.StreamWriter) -> None:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass

    async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer_info = writer.get_extra_info("peername")
        peer_ip = str(peer_info[0]) if peer_info else "?"
        peer = f"{peer_ip}:{peer_info[1]}" if peer_info else "?"

        # Stealth drop banned IPs immediately without reading bytes or flooding logs
        if guard.is_banned(peer_ip):
            await _silent_drop(writer)
            return

        if not guard.try_enter_unauth():
            await _silent_drop(writer)
            return

        sock = writer.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            _enable_tcp_keepalive(sock)

        try:
            auth_res = await read_first_auth_frame(reader, config_holder["users"])
        finally:
            guard.leave_unauth()

        if auth_res is None:
            just_banned = guard.record_failure(peer_ip)
            # Standard log line also consumed by fail2ban filter
            print(f"[ROUTER][AUTH] Rejected unauthenticated client: {peer}", flush=True)
            if just_banned:
                print(
                    f"[ROUTER][SECURITY] Auto-banned {peer_ip} for {int(guard.ban_s)}s "
                    f"after {guard.fail_limit} invalid probes",
                    flush=True,
                )
            await _silent_drop(writer)
            return

        guard.record_success(peer_ip)
        user, auth_frame = auth_res
        print(f"[ROUTER][AUTH] Card verified for user={user.user_id}: {peer}", flush=True)

        # Immediately evict any stale/half-open previous session for this same user
        # (common when the card switches Wi-Fi without sending TCP FIN).
        for old_sess in list(active_sessions):
            if old_sess.user.user_id == user.user_id:
                old_sess._log(f"Replacing stale session {old_sess.peer} with new connection {peer}")
                old_sess.closed = True
                await old_sess._close_backend()
                try:
                    old_sess.card_w.close()
                except Exception:
                    pass
                active_sessions.discard(old_sess)

        sess = CardRouterSession(
            reader,
            writer,
            user,
            auth_frame,
            peer,
            state_file=state_file,
            backend_idle_timeout=backend_idle_timeout,
        )
        active_sessions.add(sess)
        try:
            await sess.run()
        finally:
            active_sessions.discard(sess)

    server = await asyncio.start_server(handle_client, host, port)
    return server, active_sessions, config_holder


def apply_reloaded_users(
    new_users: list[UserConfig],
    config_holder: dict[str, list[UserConfig]],
    active_sessions: set[CardRouterSession],
) -> None:
    """Apply newly loaded users config to new and existing sessions."""
    config_holder["users"] = new_users
    by_id = {u.user_id: u for u in new_users}
    for sess in list(active_sessions):
        updated = by_id.get(sess.user.user_id)
        if updated is None or not hmac.compare_digest(updated.token, sess.user.token):
            sess._log("Token revoked or user removed on reload; closing session")
            sess.closed = True
            try:
                sess.card_w.close()
            except Exception:
                pass
        else:
            sess.user = updated


async def main() -> None:
    server, active_sessions, config_holder = await start_router_server()
    stop_ev = asyncio.Event()
    loop = asyncio.get_running_loop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_ev.set)
        except NotImplementedError:
            pass

    def reload_handler() -> None:
        try:
            new_users, mode_desc = load_users_config()
            apply_reloaded_users(new_users, config_holder, active_sessions)
            print(
                f"[ROUTER][RELOAD] Reloaded {mode_desc}: {_format_users_summary(new_users)}",
                flush=True,
            )
        except Exception as exc:
            print(f"[ROUTER][RELOAD][ERR] Keeping previous config: {exc}", flush=True)

    if hasattr(signal, "SIGHUP"):
        try:
            loop.add_signal_handler(signal.SIGHUP, reload_handler)
        except NotImplementedError:
            pass

    try:
        await stop_ev.wait()
    finally:
        server.close()
        for sess in list(active_sessions):
            sess.closed = True
            try:
                sess.card_w.close()
            except Exception:
                pass
            if sess.be_w is not None:
                try:
                    sess.be_w.close()
                except Exception:
                    pass
        try:
            await asyncio.wait_for(server.wait_closed(), timeout=1.5)
        except Exception:
            pass


if __name__ == "__main__":
    asyncio.run(main())
