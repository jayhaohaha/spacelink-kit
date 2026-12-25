#!/usr/bin/env python3
"""Automated tests for Spacelink multi-user isolation (VPS router, CLI tools, USB sync guard)."""
from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import os
import stat
import struct
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "vps"))
sys.path.insert(0, str(REPO_ROOT / "host"))

import manage_users  # noqa: E402
import provision_remote  # noqa: E402
import spacelink_router as router  # noqa: E402


def make_frame(ptype: int, payload: bytes = b"") -> bytes:
    body = bytes((ptype, len(payload) & 0xFF, (len(payload) >> 8) & 0xFF)) + payload
    return router.MAGIC + body + struct.pack("<H", router.crc16_ccitt(body))


class MockVoiceBackend:
    """Minimal mock of host/voice_daemon.py TCP listener that enforces its own auth_token."""

    def __init__(self, name: str, expected_token: bytes) -> None:
        self.name = name
        self.expected_token = expected_token
        self.server: asyncio.base_events.Server | None = None
        self.port: int = 0
        self.authed_connections: int = 0
        self.rejected_connections: int = 0
        self.received_frames: list[tuple[int, bytes]] = []

    async def start(self) -> int:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self.port

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            header = await asyncio.wait_for(reader.readexactly(7), timeout=2.0)
            if header[:4] != router.MAGIC or header[4] != router.PKT_AUTH:
                self.rejected_connections += 1
                return
            plen = header[5] | (header[6] << 8)
            rest = await asyncio.wait_for(reader.readexactly(plen + 2), timeout=2.0)
            payload = rest[:plen]
            if payload != self.expected_token:
                self.rejected_connections += 1
                return

            self.authed_connections += 1
            writer.write(b"SLV:PING\n")
            await writer.drain()

            buf = bytearray()
            while True:
                data = await reader.read(4096)
                if not data:
                    break
                buf.extend(data)
                while len(buf) >= 9:
                    if buf[:4] != router.MAGIC:
                        del buf[:1]
                        continue
                    ptype = buf[4]
                    fl = buf[5] | (buf[6] << 8)
                    if len(buf) < 9 + fl:
                        break
                    pl = bytes(buf[7 : 7 + fl])
                    del buf[: 9 + fl]
                    self.received_frames.append((ptype, pl))
                    writer.write(f"SLV:OK:{self.name}:{pl.decode('ascii', errors='ignore')}\n".encode("ascii"))
                    await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


class MultiUserRouterAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.alice_token = b"alice_secret_token_20chars"  # 26 bytes
        self.bob_token = b"bob_very_different_secret_token_38_chr"  # 38 bytes

        self.be_alice_mac = MockVoiceBackend("MAC", self.alice_token)
        self.be_bob_lnx = MockVoiceBackend("LNX", self.bob_token)
        self.be_bob_win = MockVoiceBackend("WIN", self.bob_token)

        p_mac = await self.be_alice_mac.start()
        p_lnx = await self.be_bob_lnx.start()
        p_win = await self.be_bob_win.start()

        self.users_file = self.tmp / "users.json"
        self.state_file = self.tmp / "state.json"
        self.users_file.write_text(
            json.dumps(
                {
                    "users": [
                        {
                            "id": "alice",
                            "token": self.alice_token.decode("ascii"),
                            "backends": [
                                {"name": "MAC", "host": "127.0.0.1", "port": p_mac, "primary": True}
                            ],
                        },
                        {
                            "id": "bob",
                            "token": self.bob_token.decode("ascii"),
                            "backends": [
                                {"name": "LNX", "host": "127.0.0.1", "port": p_lnx, "primary": True},
                                {"name": "WIN", "host": "127.0.0.1", "port": p_win, "primary": False},
                            ],
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )

        self.router_server, self.active_sessions, self.config_holder = await router.start_router_server(
            host="127.0.0.1",
            port=0,
            users_file=self.users_file,
            state_file=self.state_file,
        )
        self.router_port = self.router_server.sockets[0].getsockname()[1]

    async def asyncTearDown(self) -> None:
        self.router_server.close()
        for sess in list(self.active_sessions):
            sess.closed = True
            try:
                sess.card_w.close()
            except Exception:
                pass
        await self.router_server.wait_closed()
        await self.be_alice_mac.stop()
        await self.be_bob_lnx.stop()
        await self.be_bob_win.stop()
        self.tmpdir.cleanup()

    async def _read_line(self, reader: asyncio.StreamReader, timeout: float = 2.0) -> str:
        raw = await asyncio.wait_for(reader.readline(), timeout=timeout)
        return raw.decode("utf-8", errors="replace").strip()

    async def test_strict_user_isolation_and_target_switching(self) -> None:
        # 1) Alice connects with her token -> routed ONLY to MAC
        ar, aw = await asyncio.open_connection("127.0.0.1", self.router_port)
        aw.write(router.build_auth_frame(self.alice_token))
        await aw.drain()
        self.assertEqual(await self._read_line(ar), "SLV:USER:alice")
        self.assertEqual(await self._read_line(ar), "SLV:TGT:MAC:1")
        self.assertEqual(await self._read_line(ar), "SLV:PING")

        # Alice sends a data frame -> arrives ONLY at Alice's MAC
        aw.write(make_frame(0x01, b"hello-alice"))
        await aw.drain()
        self.assertEqual(await self._read_line(ar), "SLV:OK:MAC:hello-alice")
        self.assertEqual(self.be_bob_lnx.authed_connections, 0)
        self.assertEqual(self.be_bob_win.authed_connections, 0)

        # Alice presses Long-DOWN (PKT_TARGET_NEXT) -> stays on MAC, NEVER switches to Bob's PCs!
        aw.write(make_frame(router.PKT_TARGET_NEXT, b"\x01"))
        await aw.drain()
        self.assertEqual(await self._read_line(ar), "SLV:TGT:MAC:1")
        aw.write(make_frame(0x01, b"still-alice"))
        await aw.drain()
        self.assertEqual(await self._read_line(ar), "SLV:OK:MAC:still-alice")
        self.assertEqual(self.be_bob_lnx.authed_connections, 0)
        self.assertEqual(self.be_bob_win.authed_connections, 0)

        # 2) Bob connects with his token -> routed ONLY to Bob's LNX (sees 2 backends: LNX + online WIN)
        br, bw = await asyncio.open_connection("127.0.0.1", self.router_port)
        bw.write(router.build_auth_frame(self.bob_token))
        await bw.drain()
        self.assertEqual(await self._read_line(br), "SLV:USER:bob")
        self.assertEqual(await self._read_line(br), "SLV:TGT:LNX:2")
        self.assertEqual(await self._read_line(br), "SLV:PING")

        bw.write(make_frame(0x01, b"hello-bob-lnx"))
        await bw.drain()
        self.assertEqual(await self._read_line(br), "SLV:OK:LNX:hello-bob-lnx")

        # Bob presses Long-DOWN -> switches to Bob's WIN (NOT Alice's MAC)
        bw.write(make_frame(router.PKT_TARGET_NEXT, b"\x01"))
        await bw.drain()
        self.assertEqual(await self._read_line(br), "SLV:TGT:WIN:2")
        self.assertEqual(await self._read_line(br), "SLV:PING")
        bw.write(make_frame(0x01, b"hello-bob-win"))
        await bw.drain()
        self.assertEqual(await self._read_line(br), "SLV:OK:WIN:hello-bob-win")

        # Bob presses Long-DOWN again -> wraps back to Bob's LNX
        bw.write(make_frame(router.PKT_TARGET_NEXT, b"\x01"))
        await bw.drain()
        self.assertEqual(await self._read_line(br), "SLV:TGT:LNX:2")
        self.assertEqual(await self._read_line(br), "SLV:PING")

        # Verify Alice's MAC only ever received Alice's frames
        alice_payloads = [pl for _, pl in self.be_alice_mac.received_frames]
        self.assertEqual(alice_payloads, [b"hello-alice", b"still-alice"])
        self.assertEqual(self.be_alice_mac.rejected_connections, 0)

        # Verify per-user state.json isolation
        state = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertEqual(state["targets"]["alice"], "MAC")
        self.assertEqual(state["targets"]["bob"], "LNX")

        aw.close()
        bw.close()
        await aw.wait_closed()
        await bw.wait_closed()

    async def test_live_reload_adds_personal_computer_without_disconnect(self) -> None:
        """Adding a 2nd PC to Alice and reloading lets Alice switch MAC <-> LNX2 immediately without seeing Bob."""
        be_alice_lnx2 = MockVoiceBackend("LNX2", self.alice_token)
        p_lnx2 = await be_alice_lnx2.start()
        try:
            ar, aw = await asyncio.open_connection("127.0.0.1", self.router_port)
            aw.write(router.build_auth_frame(self.alice_token))
            await aw.drain()
            self.assertEqual(await self._read_line(ar), "SLV:USER:alice")
            self.assertEqual(await self._read_line(ar), "SLV:TGT:MAC:1")
            self.assertEqual(await self._read_line(ar), "SLV:PING")

            # Live-add LNX2 to Alice in users.json and apply reload
            doc = json.loads(self.users_file.read_text(encoding="utf-8"))
            doc["users"][0]["backends"].append(
                {"name": "LNX2", "host": "127.0.0.1", "port": p_lnx2, "primary": True}
            )
            self.users_file.write_text(json.dumps(doc), encoding="utf-8")
            new_users = router.load_users_from_file(self.users_file)
            router.apply_reloaded_users(new_users, self.config_holder, self.active_sessions)

            # Without reconnecting, Alice can now Long-DOWN to her own LNX2 (still never touching Bob!)
            aw.write(make_frame(router.PKT_TARGET_NEXT, b"\x01"))
            await aw.drain()
            self.assertEqual(await self._read_line(ar), "SLV:TGT:LNX2:2")
            self.assertEqual(await self._read_line(ar), "SLV:PING")
            aw.write(make_frame(0x01, b"alice-on-lnx2"))
            await aw.drain()
            self.assertEqual(await self._read_line(ar), "SLV:OK:LNX2:alice-on-lnx2")
            self.assertEqual(self.be_bob_lnx.authed_connections, 0)

            aw.close()
            await aw.wait_closed()
        finally:
            await be_alice_lnx2.stop()

    async def test_wifi_switch_evicts_stale_session_for_same_user_only(self) -> None:
        """When Alice reconnects after a Wi-Fi switch, her stale session is evicted without affecting Bob."""
        ar1, aw1 = await asyncio.open_connection("127.0.0.1", self.router_port)
        aw1.write(router.build_auth_frame(self.alice_token))
        await aw1.drain()
        self.assertEqual(await self._read_line(ar1), "SLV:USER:alice")
        self.assertEqual(await self._read_line(ar1), "SLV:TGT:MAC:1")
        self.assertEqual(await self._read_line(ar1), "SLV:PING")

        br, bw = await asyncio.open_connection("127.0.0.1", self.router_port)
        bw.write(router.build_auth_frame(self.bob_token))
        await bw.drain()
        self.assertEqual(await self._read_line(br), "SLV:USER:bob")
        self.assertEqual(await self._read_line(br), "SLV:TGT:LNX:2")
        self.assertEqual(await self._read_line(br), "SLV:PING")

        # Alice reconnects from a new Wi-Fi without closing aw1 (half-open ghost)
        ar2, aw2 = await asyncio.open_connection("127.0.0.1", self.router_port)
        aw2.write(router.build_auth_frame(self.alice_token))
        await aw2.drain()
        self.assertEqual(await self._read_line(ar2), "SLV:USER:alice")
        self.assertEqual(await self._read_line(ar2), "SLV:TGT:MAC:1")
        self.assertEqual(await self._read_line(ar2), "SLV:PING")

        # Old Alice session ar1 must be closed promptly (EOF)
        eof = await asyncio.wait_for(ar1.read(64), timeout=2.0)
        self.assertEqual(eof, b"")

        # New Alice session AND Bob's session both keep working smoothly
        aw2.write(make_frame(0x01, b"alice-after-wifi-switch"))
        await aw2.drain()
        self.assertEqual(await self._read_line(ar2), "SLV:OK:MAC:alice-after-wifi-switch")

        bw.write(make_frame(0x01, b"bob-unaffected"))
        await bw.drain()
        self.assertEqual(await self._read_line(br), "SLV:OK:LNX:bob-unaffected")

        for w in (aw1, aw2, bw):
            w.close()
            try:
                await w.wait_closed()
            except Exception:
                pass

    async def test_anti_scan_auto_ban_and_stealth_drop(self) -> None:
        """Repeated HTTP crawler / invalid-token probes get zero banner and trigger IP auto-ban."""
        guard = router.AuthAbuseGuard(fail_limit=3, window_s=60.0, ban_s=60.0, max_unauth_conns=8)
        srv, sess_set, _ = await router.start_router_server(
            host="127.0.0.1",
            port=0,
            users_file=self.users_file,
            state_file=self.tmp / "ban_state.json",
            abuse_guard=guard,
        )
        port = srv.sockets[0].getsockname()[1]
        try:
            # 3 scanner/crawler probes -> zero response bytes each time, then IP is banned
            for probe in (
                b"GET / HTTP/1.1\r\nHost: x\r\n\r\n",
                b"POST /api HTTP/1.1\r\n\r\n",
                router.build_auth_frame(b"wrong_token_scanner_12345678"),
            ):
                r, w = await asyncio.open_connection("127.0.0.1", port)
                w.write(probe)
                await w.drain()
                data = await asyncio.wait_for(r.read(64), timeout=2.0)
                self.assertEqual(data, b"")
                w.close()
                await w.wait_closed()

            self.assertTrue(guard.is_banned("127.0.0.1"))

            # While banned, even a valid auth frame from that IP is silently dropped immediately (EOF or RST)
            r2, w2 = await asyncio.open_connection("127.0.0.1", port)
            try:
                w2.write(router.build_auth_frame(self.alice_token))
                await w2.drain()
                data2 = await asyncio.wait_for(r2.read(64), timeout=2.0)
                self.assertEqual(data2, b"")
            except (ConnectionResetError, BrokenPipeError):
                pass
            finally:
                w2.close()
                try:
                    await w2.wait_closed()
                except Exception:
                    pass
        finally:
            srv.close()
            for s in list(sess_set):
                s.closed = True
            await srv.wait_closed()

    async def test_invalid_token_and_bad_crc_rejected(self) -> None:
        # Unknown token
        r, w = await asyncio.open_connection("127.0.0.1", self.router_port)
        w.write(router.build_auth_frame(b"wrong_token_not_in_users_json"))
        await w.drain()
        data = await asyncio.wait_for(r.read(64), timeout=2.0)
        self.assertEqual(data, b"")
        w.close()
        await w.wait_closed()

        # Corrupted CRC on valid token
        bad_frame = bytearray(router.build_auth_frame(self.alice_token))
        bad_frame[-1] ^= 0xFF
        r2, w2 = await asyncio.open_connection("127.0.0.1", self.router_port)
        w2.write(bytes(bad_frame))
        await w2.drain()
        data2 = await asyncio.wait_for(r2.read(64), timeout=2.0)
        self.assertEqual(data2, b"")
        w2.close()
        await w2.wait_closed()

    async def test_backend_token_mismatch_defense_in_depth(self) -> None:
        """Even if a tunnel port points at the wrong host daemon, host auth rejects cross-user access."""
        # Start a backend expecting a DIFFERENT token on a new user's port
        wrong_be = MockVoiceBackend("LNX", b"some_other_hosts_token_12345")
        wrong_port = await wrong_be.start()
        try:
            ufile = self.tmp / "mismatch_users.json"
            ufile.write_text(
                json.dumps(
                    {
                        "users": [
                            {
                                "id": "charlie",
                                "token": "charlie_own_token_32chars_abcdef",
                                "backends": [
                                    {"name": "LNX", "host": "127.0.0.1", "port": wrong_port, "primary": True}
                                ],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            srv, sess_set, _ = await router.start_router_server(
                host="127.0.0.1",
                port=0,
                users_file=ufile,
                state_file=self.tmp / "mismatch_state.json",
            )
            port = srv.sockets[0].getsockname()[1]
            try:
                cr, cw = await asyncio.open_connection("127.0.0.1", port)
                cw.write(router.build_auth_frame(b"charlie_own_token_32chars_abcdef"))
                await cw.drain()
                line0 = await self._read_line(cr, timeout=3.0)
                line1 = await self._read_line(cr, timeout=3.0)
                line2 = await self._read_line(cr, timeout=3.0)
                self.assertEqual(line0, "SLV:USER:charlie")
                self.assertEqual(line1, "SLV:TGT:LNX-OFF:1")
                self.assertEqual(line2, "SLV:ERR:LNX sleeping")
                self.assertEqual(wrong_be.authed_connections, 0)
                self.assertGreaterEqual(wrong_be.rejected_connections, 1)
                cw.close()
                await cw.wait_closed()
            finally:
                srv.close()
                for s in list(sess_set):
                    s.closed = True
                await srv.wait_closed()
        finally:
            await wrong_be.stop()


class ConfigAndToolingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_validation_rejects_duplicate_tokens_and_shared_ports(self) -> None:
        dup_tok = self.tmp / "dup_tok.json"
        dup_tok.write_text(
            json.dumps(
                {
                    "users": [
                        {
                            "id": "a",
                            "token": "same_token_1234567890abcdef",
                            "backends": [{"name": "MAC", "port": 18801}],
                        },
                        {
                            "id": "b",
                            "token": "same_token_1234567890abcdef",
                            "backends": [{"name": "LNX", "port": 18802}],
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "Duplicate auth token"):
            router.load_users_from_file(dup_tok)

        dup_port = self.tmp / "dup_port.json"
        dup_port.write_text(
            json.dumps(
                {
                    "users": [
                        {
                            "id": "a",
                            "token": "token_user_a_1234567890abcd",
                            "backends": [{"name": "MAC", "port": 18801}],
                        },
                        {
                            "id": "b",
                            "token": "token_user_b_1234567890abcd",
                            "backends": [{"name": "LNX", "port": 18801}],
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "assigned to both"):
            router.load_users_from_file(dup_port)

    def test_legacy_single_token_fallback(self) -> None:
        missing_users = self.tmp / "does_not_exist.json"
        tok_file = self.tmp / "auth_token"
        tok_file.write_text("legacy_single_user_token_12345678\n", encoding="utf-8")
        users, mode = router.load_users_config(users_file=missing_users, token_file=tok_file)
        self.assertIn("legacy", mode)
        self.assertEqual(len(users), 1)
        self.assertEqual(users[0].user_id, "default")
        self.assertEqual([b.name for b in users[0].backends], ["MAC", "LNX", "WIN"])

    def test_manage_users_cli_workflow(self) -> None:
        ufile = self.tmp / "users.json"
        tok_a_out = self.tmp / "jay.token"
        tok_b_out = self.tmp / "friend.token"

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = manage_users.main(
                [
                    "--file",
                    str(ufile),
                    "add",
                    "jay",
                    "--backend",
                    "LNX:18802",
                    "--write-token-out",
                    str(tok_a_out),
                ]
            )
        self.assertEqual(rc, 0)
        tok_a = tok_a_out.read_text(encoding="utf-8").strip()
        self.assertEqual(len(tok_a), 32)
        self.assertNotIn(tok_a, buf.getvalue())
        self.assertEqual(stat.S_IMODE(os.stat(ufile).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(tok_a_out).st_mode), 0o600)

        # Adding second user on SAME port must fail
        rc_conflict = manage_users.main(
            [
                "--file",
                str(ufile),
                "add",
                "friend",
                "--backend",
                "MAC:18802",
                "--write-token-out",
                str(tok_b_out),
            ]
        )
        self.assertNotEqual(rc_conflict, 0)

        # Adding second user on distinct port succeeds
        with redirect_stdout(io.StringIO()):
            rc2 = manage_users.main(
                [
                    "--file",
                    str(ufile),
                    "add",
                    "friend",
                    "--backend",
                    "MAC:18801",
                    "--write-token-out",
                    str(tok_b_out),
                ]
            )
        self.assertEqual(rc2, 0)
        tok_b = tok_b_out.read_text(encoding="utf-8").strip()
        self.assertNotEqual(tok_a, tok_b)

        # list must never print raw tokens
        list_buf = io.StringIO()
        with redirect_stdout(list_buf):
            self.assertEqual(manage_users.main(["--file", str(ufile), "list"]), 0)
        list_out = list_buf.getvalue()
        self.assertIn("jay", list_out)
        self.assertIn("friend", list_out)
        self.assertNotIn(tok_a, list_out)
        self.assertNotIn(tok_b, list_out)

        # validate passes
        with redirect_stdout(io.StringIO()):
            self.assertEqual(manage_users.main(["--file", str(ufile), "validate"]), 0)

        # rotate-token changes token
        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                manage_users.main(
                    ["--file", str(ufile), "rotate-token", "jay", "--write-token-out", str(tok_a_out)]
                ),
                0,
            )
        self.assertNotEqual(tok_a_out.read_text(encoding="utf-8").strip(), tok_a)

    def test_provision_remote_init_and_rotate_token(self) -> None:
        tfile = self.tmp / "personal_auth_token"
        tok1, created1 = provision_remote.resolve_token(tfile, init_token=True)
        self.assertTrue(created1)
        self.assertEqual(len(tok1), 32)
        self.assertEqual(stat.S_IMODE(os.stat(tfile).st_mode), 0o600)

        tok2, created2 = provision_remote.resolve_token(tfile, init_token=True)
        self.assertFalse(created2)
        self.assertEqual(tok1, tok2)

        tok3, created3 = provision_remote.resolve_token(tfile, rotate_token=True)
        self.assertTrue(created3)
        self.assertNotEqual(tok1, tok3)

        self.assertEqual(provision_remote.normalize_vps_endpoint("203.0.113.10"), "203.0.113.10:18765")
        self.assertEqual(provision_remote.normalize_vps_endpoint("vps.example.com:19000"), "vps.example.com:19000")
        self.assertEqual(provision_remote.normalize_vps_endpoint("  "), "")

    def test_usb_auto_sync_does_not_overwrite_auth_by_default(self) -> None:
        # Import voice_daemon with lightweight stubs for optional runtime deps (serial, numpy, etc.)
        stubs = {
            "numpy": mock.MagicMock(),
            "serial": mock.MagicMock(),
            "asr_engine": mock.MagicMock(),
            "agent_watcher": mock.MagicMock(),
            "bg_ai": mock.MagicMock(),
            "reply_renderer": mock.MagicMock(),
            "tts_streamer": mock.MagicMock(),
        }
        with mock.patch.dict(sys.modules, stubs):
            spec = importlib.util.spec_from_file_location("vd_test", REPO_ROOT / "host" / "voice_daemon.py")
            assert spec and spec.loader
            vd = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(vd)

            sent_default: list[str] = []
            sent_optin: list[str] = []

            with (
                mock.patch.object(vd, "load_auth_token", return_value="my_secret_token_1234567890abcdef"),
                mock.patch.object(
                    vd,
                    "get_active_wifi_profile",
                    return_value={"type": "psk", "ssid": "TestNet", "password": "pw"},
                ),
                mock.patch.object(vd, "get_local_lan_ip", return_value="192.168.1.50"),
                mock.patch.object(vd.time, "sleep", return_value=None),
            ):
                d_default = vd.DualModeVoiceDaemon(
                    asr_engine=mock.MagicMock(),
                    explicit_port=None,
                    tcp_port=18765,
                    udp_port=18766,
                    force_auto_enter=False,
                    dry_run=True,
                    save_wav=None,
                    sync_auth_usb=False,
                )
                d_default._auto_sync_wifi(sent_default.append, "")
                self.assertIn("SLV:HOST:192.168.1.50", sent_default)
                self.assertTrue(any(x.startswith("SLV:AUTOWIFI:TestNet") for x in sent_default))
                self.assertFalse(any(x.startswith("SLV:AUTH:") for x in sent_default))

                d_optin = vd.DualModeVoiceDaemon(
                    asr_engine=mock.MagicMock(),
                    explicit_port=None,
                    tcp_port=18765,
                    udp_port=18766,
                    force_auto_enter=False,
                    dry_run=True,
                    save_wav=None,
                    sync_auth_usb=True,
                )
                d_optin._auto_sync_wifi(sent_optin.append, "")
                self.assertIn("SLV:AUTH:my_secret_token_1234567890abcdef", sent_optin)

    def test_linux_wm_class_and_ai_window_detection(self) -> None:
        import platform_io

        classes = platform_io._parse_xprop_wm_class(
            'WM_CLASS(STRING) = "chatgpt (/home/user/.config/Codex)", "Chatgpt"\n'
        )
        self.assertEqual(classes, ["chatgpt (/home/user/.config/codex)", "chatgpt"])
        self.assertTrue(platform_io.is_ai_window_info("chatgpt chatgpt"))
        self.assertTrue(platform_io.is_ai_window_info("chatgpt (/home/user/.config/codex) chatgpt"))
        self.assertFalse(platform_io.is_ai_window_info("google-chrome chatgpt - google chrome"))
        self.assertFalse(platform_io.is_ai_window_info("firefox wechat"))
        self.assertTrue(platform_io.is_ai_window_info("antigravity antigravity"))

    def test_page_store_sender_race_and_wifi_batching(self) -> None:
        stubs = {
            "numpy": mock.MagicMock(),
            "serial": mock.MagicMock(),
            "asr_engine": mock.MagicMock(),
            "agent_watcher": mock.MagicMock(),
            "bg_ai": mock.MagicMock(),
            "reply_renderer": mock.MagicMock(),
            "tts_streamer": mock.MagicMock(),
        }
        with mock.patch.dict(sys.modules, stubs):
            spec = importlib.util.spec_from_file_location("vd_page_test", REPO_ROOT / "host" / "voice_daemon.py")
            assert spec and spec.loader
            vd = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(vd)

            ps = vd.PageStore(mock.MagicMock())
            old_out: list[str] = []
            new_out: list[str] = []
            old_fn = old_out.append
            new_fn = new_out.append
            ps.set_sender("Wi-Fi", old_fn)
            ps.set_sender("Wi-Fi", new_fn)
            # Stale old connection exiting MUST NOT clear new_out
            ps.set_sender("Wi-Fi", None, expected=old_fn)
            self.assertIs(ps.wifi_sender, new_fn)

            # Wi-Fi push_page coalesces P0 + PC... + PE into a single write call
            ps.reply_pages = [["AAA", "BBB", "CCC"]]
            self.assertTrue(ps.push_page(is_review=False, page_idx=0, commit_kind=1))
            self.assertEqual(len(new_out), 1)
            self.assertEqual(
                new_out[0],
                "SLV:P0:0:1\nSLV:PC:AAA\nSLV:PC:BBB\nSLV:PC:CCC\nSLV:PE:1",
            )
            # Active connection exiting clears properly
            ps.set_sender("Wi-Fi", None, expected=new_fn)
            self.assertIsNone(ps.wifi_sender)

    def test_auth_abuse_guard_unit_logic(self) -> None:
        g = router.AuthAbuseGuard(fail_limit=3, window_s=60.0, ban_s=30.0, max_unauth_conns=2)
        self.assertTrue(g.try_enter_unauth())
        self.assertTrue(g.try_enter_unauth())
        self.assertFalse(g.try_enter_unauth())
        g.leave_unauth()
        self.assertTrue(g.try_enter_unauth())
        g.leave_unauth()
        g.leave_unauth()

        self.assertFalse(g.record_failure("10.0.0.1", now=100.0))
        self.assertFalse(g.record_failure("10.0.0.1", now=110.0))
        # Success clears failure history
        g.record_success("10.0.0.1")
        self.assertFalse(g.record_failure("10.0.0.1", now=115.0))
        self.assertFalse(g.record_failure("10.0.0.1", now=120.0))
        # 3rd failure triggers ban for 30s
        self.assertTrue(g.record_failure("10.0.0.1", now=125.0))
        self.assertTrue(g.is_banned("10.0.0.1", now=154.0))
        self.assertFalse(g.is_banned("10.0.0.1", now=156.0))
        self.assertFalse(g.is_banned("10.0.0.2", now=130.0))


if __name__ == "__main__":
    unittest.main()
