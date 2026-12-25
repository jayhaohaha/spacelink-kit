#!/usr/bin/env python3
"""Headless background AI runner for Spacelink Voice `AI BG` mode.

Allows talking directly to an AI agent (Antigravity `agy`, OpenAI `codex`, or `claude`)
silently in the background without stealing mouse/keyboard focus or opening any window.
Works even when the user is on the desktop, watching video, or with the screen locked.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable

SESSION_STATE_FILE = Path.home() / ".config" / "spacelink-voice" / "bg_session.json"

RESET_PHRASES = {
    "新对话",
    "新建对话",
    "开启新对话",
    "清空对话",
    "重置对话",
    "new chat",
    "reset chat",
    "new conversation",
}


def _find_cli(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found

    home = Path.home()
    candidates: list[Path] = []
    # macOS Desktop App bundled CLIs
    if sys.platform == "darwin":
        if name == "codex":
            candidates.extend(
                [
                    Path("/Applications/Codex.app/Contents/Resources/codex"),
                    home / "Applications/Codex.app/Contents/Resources/codex",
                ]
            )
        elif name == "agy":
            candidates.extend(
                [
                    Path("/Applications/Antigravity.app/Contents/Resources/app/bin/agy"),
                    home / "Applications/Antigravity.app/Contents/Resources/app/bin/agy",
                ]
            )

    extra_dirs: list[Path] = [
        home / ".local/bin",
        home / ".npm-global/bin",
        home / ".volta/bin",
        home / ".bun/bin",
        home / ".cargo/bin",
        home / ".asdf/shims",
        home / ".local/share/pnpm",
        home / "Library/pnpm",
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
        Path("/usr/bin"),
    ]
    # Node version managers (nvm, fnm) — pick newest installed version first
    for pattern in (".nvm/versions/node/*/bin", ".fnm/node-versions/*/installation/bin"):
        extra_dirs.extend(sorted(home.glob(pattern), reverse=True))

    for d in extra_dirs:
        candidates.append(d / name)
        if sys.platform == "win32":
            for ext in (".exe", ".cmd", ".bat"):
                candidates.append(d / (name + ext))

    for p in candidates:
        try:
            if p.is_file() and (sys.platform == "win32" or os.access(p, os.X_OK)):
                return str(p)
        except OSError:
            continue

    # Login-shell fallback (crucial under macOS launchd / systemd where ~/.zshrc PATH isn't loaded)
    if sys.platform != "win32":
        shells = ["/bin/zsh", "/bin/bash"] if sys.platform == "darwin" else ["/bin/bash", "/bin/zsh"]
        for sh in shells:
            if not os.path.exists(sh):
                continue
            try:
                out = subprocess.check_output(
                    [sh, "-lc", f"command -v {name}"],
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=2.5,
                ).strip()
                if out:
                    first = out.splitlines()[-1].strip()
                    if os.path.isfile(first) and os.access(first, os.X_OK):
                        return first
            except Exception:
                continue
    return None


def _clean_env(bin_path: str | None = None) -> dict[str, str]:
    env = dict(os.environ)
    home = Path.home()
    extra = [
        str(home / ".local/bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
    ]
    if bin_path:
        extra.insert(0, str(Path(bin_path).resolve().parent))
        extra.insert(0, str(Path(bin_path).parent))
    for pattern in (".nvm/versions/node/*/bin", ".fnm/node-versions/*/installation/bin"):
        for d in sorted(home.glob(pattern), reverse=True)[:1]:
            extra.append(str(d))
    cur = env.get("PATH", "")
    cur_parts = cur.split(os.pathsep) if cur else []
    merged: list[str] = []
    for p in extra + cur_parts:
        if p and p not in merged:
            merged.append(p)
    env["PATH"] = os.pathsep.join(merged)
    return env


class BackgroundAIRunner:
    def __init__(
        self,
        preferred: str = "auto",
        work_dir: Path | None = None,
        ephemeral: bool = True,
    ) -> None:
        self.preferred = (preferred or os.environ.get("SPACELINK_BG_AI", "auto")).strip().lower()
        self.work_dir = work_dir or Path.home()
        self.ephemeral = ephemeral
        self._run_lock = threading.Lock()
        self._sessions: dict[str, str] = {} if ephemeral else self._load_sessions()
        if ephemeral:
            try:
                SESSION_STATE_FILE.unlink(missing_ok=True)
            except Exception:
                pass
        self.engine, self.bin_path = self._resolve_engine()
        print(
            f"[BG-AI] Engine={self.engine or 'NONE'} ({self.bin_path or 'not found'}, "
            f"cwd={self.work_dir}, ephemeral={self.ephemeral})",
            flush=True,
        )

    def _resolve_engine(self) -> tuple[str, str | None]:
        if self.preferred in ("agy", "codex", "claude"):
            p = _find_cli(self.preferred)
            if p:
                return self.preferred, p
        order = ("codex", "agy", "claude") if sys.platform in ("darwin", "win32") else ("agy", "codex", "claude")
        for eng in order:
            p = _find_cli(eng)
            if p:
                return eng, p
        return "", None

    def _load_sessions(self) -> dict[str, str]:
        try:
            if SESSION_STATE_FILE.exists():
                data = json.loads(SESSION_STATE_FILE.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return {str(k): str(v) for k, v in data.items() if v}
        except Exception:
            pass
        return {}

    def _save_sessions(self) -> None:
        try:
            SESSION_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            SESSION_STATE_FILE.write_text(json.dumps(self._sessions, indent=2), encoding="utf-8")
        except Exception:
            pass

    def reset_session(self) -> None:
        if self.engine in self._sessions:
            self._sessions.pop(self.engine, None)
            self._save_sessions()

    def submit(
        self,
        prompt: str,
        send_line: Callable[[str], None],
        page_store: Any,
        source_tag: str = "BG",
    ) -> None:
        clean_prompt = prompt.strip()
        if not clean_prompt:
            send_line("SLV:ERR:Empty prompt")
            return

        # Allow resetting the background AI conversation cleanly by voice
        norm = clean_prompt.rstrip("。.!！?？ ").lower()
        if norm in RESET_PHRASES:
            self.reset_session()
            send_line("SLV:OK:New chat")
            page_store.push_ai_status("IDLE")
            page_store.update_reply("已开启新的后台 AI 对话，请直接说出你的问题或指令。")
            return

        if not self.bin_path or not self.engine:
            self.engine, self.bin_path = self._resolve_engine()
        if not self.bin_path or not self.engine:
            send_line("SLV:ERR:No BG AI CLI")
            page_store.push_ai_status("IDLE")
            return

        send_line(f"SLV:OK:BG-{self.engine}")
        threading.Thread(
            target=self._run_worker,
            args=(clean_prompt, page_store, source_tag),
            daemon=True,
        ).start()

    def _run_worker(self, prompt: str, page_store: Any, source_tag: str) -> None:
        with self._run_lock:
            eng = self.engine
            print(f"[{source_tag}][BG-AI:{eng}] Submitting ({len(prompt)}ch): {prompt!r}", flush=True)
            page_store.push_ai_status("THINK", f"BG {eng.upper()} thinking...")
            try:
                if eng == "agy":
                    reply = self._run_agy(prompt, page_store)
                elif eng == "codex":
                    reply = self._run_codex(prompt, page_store)
                else:
                    reply = self._run_claude(prompt, page_store)
            except subprocess.TimeoutExpired:
                print(f"[{source_tag}][BG-AI:{eng}] Timed out", flush=True)
                page_store.push_ai_status("IDLE")
                page_store.update_reply(f"后台 {eng.upper()} 执行超时（超过 180 秒），你可以简化指令再试一次。")
                return
            except Exception as exc:
                print(f"[{source_tag}][BG-AI:{eng}] Error: {exc}", flush=True)
                page_store.push_ai_status("IDLE")
                page_store.update_reply(f"后台 {eng.upper()} 调用失败：{exc}")
                return

            page_store.push_ai_status("IDLE")
            if reply and reply.strip():
                print(f"[{source_tag}][BG-AI:{eng}] Reply ready ({len(reply)}ch)", flush=True)
                page_store.update_reply(reply.strip())
            else:
                page_store.update_reply(f"后台 {eng.upper()} 已执行完成，但未返回文本内容。")

    def _run_agy(self, prompt: str, page_store: Any) -> str:
        assert self.bin_path is not None
        conv_id = "" if self.ephemeral else self._sessions.get("agy", "")
        for attempt in range(2):
            cmd = [
                self.bin_path,
                "-p",
                prompt,
                "--mode",
                "accept-edits",
                "--output-format",
                "stream-json",
                "--print-timeout",
                "180s",
            ]
            if conv_id and attempt == 0:
                cmd.extend(["--conversation", conv_id])

            proc = subprocess.Popen(
                cmd,
                cwd=str(self.work_dir),
                env=_clean_env(self.bin_path),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            assert proc.stdout is not None
            final_text = ""
            got_conv_id = ""
            last_delta = ""
            status = ""

            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                ev_type = ev.get("event", "")
                cid = ev.get("conversation_id")
                if isinstance(cid, str) and cid:
                    got_conv_id = cid
                if ev_type == "step_update":
                    su = ev.get("step_update") or {}
                    st = str(su.get("step_type", ""))
                    if st == "agent_response":
                        td = su.get("text_delta")
                        if isinstance(td, str) and td.strip():
                            last_delta = td
                    elif st in ("tool_call", "command", "run_command", "edit_file", "write_file"):
                        page_store.push_ai_status("WORK", f"BG AGY: {st}...")
                    elif st:
                        page_store.push_ai_status("THINK", "BG AGY thinking...")
                elif ev_type == "result":
                    res = ev.get("result") or {}
                    if isinstance(res.get("conversation_id"), str) and res["conversation_id"]:
                        got_conv_id = res["conversation_id"]
                    status = str(res.get("status", ""))
                    resp = res.get("response")
                    if isinstance(resp, str) and resp.strip():
                        final_text = resp

            rc = proc.wait(timeout=185)
            stderr_txt = proc.stderr.read().strip() if proc.stderr else ""
            if got_conv_id:
                if self.ephemeral:
                    # Delete the one-shot background conversation right after reading its reply
                    try:
                        subprocess.Popen(
                            [self.bin_path, "conversations", "clean", "-y", got_conv_id],
                            env=_clean_env(self.bin_path),
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                    except Exception:
                        pass
                else:
                    self._sessions["agy"] = got_conv_id
                    self._save_sessions()

            if rc == 0 and (final_text or last_delta):
                return final_text or last_delta

            # If resuming a stale conversation failed, retry fresh once
            if conv_id and attempt == 0:
                print(f"[BG-AI:agy] Resume failed (rc={rc}), retrying fresh session...", flush=True)
                self._sessions.pop("agy", None)
                self._save_sessions()
                conv_id = ""
                continue

            if status and status != "SUCCESS":
                return f"后台 AGY 返回状态 {status}: {stderr_txt[:200]}"
            if stderr_txt:
                return f"后台 AGY 退出({rc}): {stderr_txt[:240]}"
            return final_text or last_delta
        return ""

    def _run_codex(self, prompt: str, page_store: Any) -> str:
        assert self.bin_path is not None
        sess_id = "" if self.ephemeral else self._sessions.get("codex", "")
        for attempt in range(2):
            with tempfile.NamedTemporaryFile(prefix="slv_codex_", suffix=".txt", delete=False) as tf:
                out_path = Path(tf.name)
            try:
                if sess_id and attempt == 0:
                    cmd = [
                        self.bin_path,
                        "exec",
                        "resume",
                        sess_id,
                        "--skip-git-repo-check",
                        "--json",
                        "-o",
                        str(out_path),
                        prompt,
                    ]
                else:
                    cmd = [
                        self.bin_path,
                        "exec",
                        "--skip-git-repo-check",
                        "-s",
                        "workspace-write",
                        "--json",
                        "-o",
                        str(out_path),
                    ]
                    if self.ephemeral:
                        cmd.append("--ephemeral")
                    cmd.append(prompt)

                proc = subprocess.Popen(
                    cmd,
                    cwd=str(self.work_dir),
                    env=_clean_env(self.bin_path),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                assert proc.stdout is not None
                got_tid = ""
                last_msg = ""

                for raw_line in proc.stdout:
                    line = raw_line.strip()
                    if not line or not line.startswith("{"):
                        continue
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    et = str(ev.get("type", ""))
                    if et == "thread.started" and isinstance(ev.get("thread_id"), str):
                        got_tid = ev["thread_id"]
                    elif et in ("item.started", "item.updated"):
                        item = ev.get("item") or {}
                        itype = str(item.get("type", ""))
                        if itype in ("command_execution", "mcp_tool_call", "file_change"):
                            page_store.push_ai_status("WORK", f"BG Codex: {itype[:20]}")
                    elif et == "item.completed":
                        item = ev.get("item") or {}
                        if item.get("type") == "agent_message":
                            txt = item.get("text")
                            if isinstance(txt, str) and txt.strip():
                                last_msg = txt

                rc = proc.wait(timeout=185)
                stderr_txt = proc.stderr.read().strip() if proc.stderr else ""
                file_msg = ""
                if out_path.exists():
                    file_msg = out_path.read_text(encoding="utf-8", errors="replace").strip()

                if got_tid and not self.ephemeral:
                    self._sessions["codex"] = got_tid
                    self._save_sessions()

                if rc == 0 and (file_msg or last_msg):
                    return file_msg or last_msg

                if sess_id and attempt == 0:
                    print(f"[BG-AI:codex] Resume failed (rc={rc}), retrying fresh session...", flush=True)
                    self._sessions.pop("codex", None)
                    self._save_sessions()
                    sess_id = ""
                    continue

                if file_msg or last_msg:
                    return file_msg or last_msg
                return f"后台 Codex 退出({rc}): {stderr_txt[:240]}"
            finally:
                try:
                    out_path.unlink(missing_ok=True)
                except Exception:
                    pass
        return ""

    def _run_claude(self, prompt: str, page_store: Any) -> str:
        assert self.bin_path is not None
        sess_id = "" if self.ephemeral else self._sessions.get("claude", "")
        for attempt in range(2):
            cmd = [self.bin_path, "-p", prompt, "--output-format", "json"]
            if self.ephemeral:
                cmd.append("--no-session-persistence")
            elif sess_id and attempt == 0:
                cmd.extend(["--resume", sess_id])
            page_store.push_ai_status("WORK", "BG Claude running...")
            res = subprocess.run(
                cmd,
                cwd=str(self.work_dir),
                env=_clean_env(self.bin_path),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=185,
                check=False,
            )
            if res.returncode == 0 and res.stdout.strip():
                try:
                    obj = json.loads(res.stdout)
                    sid = obj.get("session_id")
                    if isinstance(sid, str) and sid and not self.ephemeral:
                        self._sessions["claude"] = sid
                        self._save_sessions()
                    txt = obj.get("result")
                    if isinstance(txt, str) and txt.strip():
                        return txt
                except json.JSONDecodeError:
                    return res.stdout.strip()
            if sess_id and attempt == 0:
                self._sessions.pop("claude", None)
                self._save_sessions()
                sess_id = ""
                continue
            return res.stdout.strip() or f"后台 Claude 退出({res.returncode}): {res.stderr.strip()[:240]}"
        return ""
