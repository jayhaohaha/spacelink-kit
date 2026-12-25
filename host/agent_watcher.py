#!/usr/bin/env python3
"""Multi-Agent live session watcher for Spacelink Voice Daemon.

Watches local session transcripts in real time across:
1. Google Antigravity (~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl)
2. OpenAI Codex CLI & App (~/.codex/sessions/**/rollout-*.jsonl)
3. Anthropic Claude Code (~/.claude/projects/*/*.jsonl)

Extracts both:
- Latest completed assistant reply (to render on Spacelink screen + TTS)
- Live Thinking / Working / Tool activity status (to animate AI status on card)
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass
class AgentSnapshot:
    kind: str  # "antigravity" | "codex" | "claude"
    path: Path
    mtime: float
    reply_id: str | None
    reply_text: str | None
    ai_state: str  # "THINK" | "WORK" | "IDLE"
    ai_detail: str


def _discover_sessions() -> list[tuple[float, str, Path]]:
    home = Path.home()
    found: list[tuple[float, str, Path]] = []

    # 1. Antigravity
    for root in (
        home / ".gemini" / "antigravity" / "brain",
        home / ".gemini" / "antigravity-cli" / "brain",
    ):
        if root.is_dir():
            for p in root.glob("*/.system_generated/logs/transcript.jsonl"):
                try:
                    found.append((p.stat().st_mtime, "antigravity", p))
                except OSError:
                    pass

    # 2. OpenAI Codex (~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl or ~/.codex/sessions/*.jsonl)
    codex_root = home / ".codex" / "sessions"
    if codex_root.is_dir():
        for p in codex_root.rglob("*.jsonl"):
            try:
                found.append((p.stat().st_mtime, "codex", p))
            except OSError:
                pass

    # 3. Claude Code (~/.claude/projects/*/*.jsonl)
    claude_root = home / ".claude" / "projects"
    if claude_root.is_dir():
        for p in claude_root.glob("*/*.jsonl"):
            try:
                found.append((p.stat().st_mtime, "claude", p))
            except OSError:
                pass

    found.sort(key=lambda item: item[0], reverse=True)
    return found[:5]


def _read_tail_lines(path: Path, max_bytes: int = 262144) -> list[str]:
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
                raw = f.read()
                nl = raw.find(b"\n")
                if nl >= 0:
                    raw = raw[nl + 1 :]
            else:
                raw = f.read()
        return raw.decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []


def _parse_antigravity(path: Path, mtime: float) -> AgentSnapshot:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return AgentSnapshot("antigravity", path, mtime, None, None, "IDLE", "")

    reply_id: str | None = None
    reply_text: str | None = None
    ai_state = "IDLE"
    ai_detail = ""
    fresh = (time.time() - mtime) <= 180.0

    # Find live AI activity from latest valid line
    if fresh:
        for ln in reversed(lines):
            ln = ln.strip()
            if not ln:
                continue
            try:
                obj = json.loads(ln)
            except json.JSONDecodeError:
                continue
            t = obj.get("type", "")
            status = obj.get("status", "")
            if t == "USER_INPUT":
                ai_state, ai_detail = "THINK", "AI Thinking..."
            elif t == "GENERIC":
                ai_state, ai_detail = "THINK", "AI Analyzing..."
            elif t == "PLANNER_RESPONSE":
                tcs = obj.get("tool_calls") or []
                if tcs:
                    names = [str(c.get("name", "")) for c in tcs if isinstance(c, dict)]
                    foc_used = False
                    for c in tcs:
                        if isinstance(c, dict) and c.get("name") == "update_focus":
                            foc = str((c.get("args") or {}).get("focus", "")).strip('" ')
                            if foc and all(32 <= ord(ch) < 127 for ch in foc):
                                ai_state, ai_detail = "WORK", foc[:48]
                                foc_used = True
                                break
                    if not foc_used:
                        if any(n == "run_command" for n in names):
                            ai_state, ai_detail = "WORK", "Running command..."
                        elif any(n in ("edit_file", "write_file") for n in names):
                            ai_state, ai_detail = "WORK", "Editing code..."
                        elif any(n == "read_file" for n in names):
                            ai_state, ai_detail = "WORK", "Reading files..."
                        elif any(n == "search_web" for n in names):
                            ai_state, ai_detail = "WORK", "Searching web..."
                        elif any(n in ("invoke_subagent", "send_message") for n in names):
                            ai_state, ai_detail = "WORK", "Running agent..."
                        else:
                            ai_state, ai_detail = "WORK", "AI Working..."
                elif status == "DONE":
                    ai_state, ai_detail = "IDLE", ""
                else:
                    ai_state, ai_detail = "THINK", "AI Thinking..."
            break

    # Find latest DONE assistant reply
    for line_no in range(len(lines) - 1, -1, -1):
        ln = lines[line_no].strip()
        if not ln:
            continue
        try:
            obj = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if obj.get("type") != "PLANNER_RESPONSE" or obj.get("status") != "DONE":
            continue
        content = obj.get("content", "")
        if not isinstance(content, str) or not content.strip():
            continue
        step_idx = int(obj.get("step_index", line_no))
        if "content" in (obj.get("truncated_fields") or []):
            full_path = path.with_name("transcript_full.jsonl")
            if full_path.exists():
                try:
                    full_lines = full_path.read_text(encoding="utf-8", errors="replace").splitlines()
                    if line_no < len(full_lines):
                        full_obj = json.loads(full_lines[line_no])
                        fc = full_obj.get("content", "")
                        if isinstance(fc, str) and fc.strip():
                            content = fc
                except Exception:
                    pass
        reply_id = f"agy:{step_idx}:{len(content)}"
        reply_text = content
        break

    return AgentSnapshot("antigravity", path, mtime, reply_id, reply_text, ai_state, ai_detail)


def _extract_codex_text(content_field) -> str:
    if isinstance(content_field, str):
        return content_field.strip()
    if isinstance(content_field, list):
        parts: list[str] = []
        for item in content_field:
            if isinstance(item, dict):
                txt = item.get("text") or item.get("output_text") or ""
                if isinstance(txt, str) and txt.strip():
                    parts.append(txt.strip())
        return "\n".join(parts).strip()
    return ""


def _parse_codex(path: Path, mtime: float) -> AgentSnapshot:
    lines = _read_tail_lines(path)
    reply_id: str | None = None
    reply_text: str | None = None
    ai_state = "IDLE"
    ai_detail = ""
    fresh = (time.time() - mtime) <= 180.0

    # Determine live AI status from most recent meaningful Codex event
    if fresh:
        for ln in reversed(lines):
            ln = ln.strip()
            if not ln:
                continue
            try:
                obj = json.loads(ln)
            except json.JSONDecodeError:
                continue
            otype = obj.get("type", "")
            payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
            ptype = payload.get("type", "")

            if otype == "event_msg":
                if ptype == "user_message":
                    ai_state, ai_detail = "THINK", "Codex Thinking..."
                    break
                if ptype in ("agent_reasoning", "agent_reasoning_delta"):
                    ai_state, ai_detail = "THINK", "Codex Reasoning..."
                    break
                if ptype in ("exec_command_begin", "mcp_tool_call_begin"):
                    ai_state, ai_detail = "WORK", "Codex Running cmd..."
                    break
                if ptype == "patch_apply_begin":
                    ai_state, ai_detail = "WORK", "Codex Editing code..."
                    break
                if ptype in ("exec_command_end", "patch_apply_end", "mcp_tool_call_end"):
                    ai_state, ai_detail = "THINK", "Codex Analyzing..."
                    break
                if ptype in ("agent_message", "task_complete", "turn_aborted"):
                    ai_state, ai_detail = "IDLE", ""
                    break
            elif otype == "response_item":
                if ptype == "message" and payload.get("role") == "user":
                    ai_state, ai_detail = "THINK", "Codex Thinking..."
                    break
                if ptype in ("function_call", "custom_tool_call", "local_shell_call"):
                    tname = str(payload.get("name", "tool"))[:20]
                    ai_state, ai_detail = "WORK", f"Codex: {tname}..."
                    break
                if ptype in ("function_call_output", "custom_tool_call_output"):
                    ai_state, ai_detail = "THINK", "Codex Analyzing..."
                    break
                if ptype == "message" and payload.get("role") == "assistant":
                    if _extract_codex_text(payload.get("content")):
                        ai_state, ai_detail = "IDLE", ""
                        break

    # Find latest assistant reply in Codex rollout JSONL
    for idx in range(len(lines) - 1, -1, -1):
        ln = lines[idx].strip()
        if not ln:
            continue
        try:
            obj = json.loads(ln)
        except json.JSONDecodeError:
            continue
        otype = obj.get("type", "")
        payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
        ptype = payload.get("type", "")
        ts = str(obj.get("timestamp", idx))

        text = ""
        if otype == "event_msg" and ptype == "agent_message":
            text = str(payload.get("message", "")).strip()
        elif otype == "event_msg" and ptype == "task_complete":
            text = str(payload.get("last_agent_message", "")).strip()
        elif otype == "response_item" and ptype == "message" and payload.get("role") == "assistant":
            text = _extract_codex_text(payload.get("content"))

        if text:
            reply_id = f"codex:{ts}:{len(text)}"
            reply_text = text
            break

    return AgentSnapshot("codex", path, mtime, reply_id, reply_text, ai_state, ai_detail)


def _parse_claude(path: Path, mtime: float) -> AgentSnapshot:
    lines = _read_tail_lines(path)
    reply_id: str | None = None
    reply_text: str | None = None
    ai_state = "IDLE"
    ai_detail = ""
    fresh = (time.time() - mtime) <= 180.0

    for idx in range(len(lines) - 1, -1, -1):
        ln = lines[idx].strip()
        if not ln:
            continue
        try:
            obj = json.loads(ln)
        except json.JSONDecodeError:
            continue
        otype = obj.get("type", "")
        msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
        content = msg.get("content")
        if fresh and ai_state == "IDLE" and reply_text is None:
            if otype == "user":
                ai_state, ai_detail = "THINK", "Claude Thinking..."
            elif otype == "assistant" and isinstance(content, list):
                if any(isinstance(b, dict) and b.get("type") == "tool_use" for b in content):
                    ai_state, ai_detail = "WORK", "Claude Working..."
        if otype == "assistant" and reply_text is None:
            txt = ""
            if isinstance(content, str):
                txt = content.strip()
            elif isinstance(content, list):
                txts = [str(b.get("text", "")).strip() for b in content if isinstance(b, dict) and b.get("type") == "text"]
                txt = "\n".join(t for t in txts if t).strip()
            if txt:
                uid = str(obj.get("uuid", idx))
                reply_id = f"claude:{uid}:{len(txt)}"
                reply_text = txt
                break

    return AgentSnapshot("claude", path, mtime, reply_id, reply_text, ai_state, ai_detail)


class MultiAgentWatcher:
    """Watches Antigravity, OpenAI Codex, and Claude Code sessions simultaneously."""

    def __init__(self) -> None:
        self._seen_replies: dict[str, str] = {}
        self._mtimes: dict[str, float] = {}
        self._last_ai_state: tuple[str, str] = ("IDLE", "")
        self._last_ai_push: float = 0.0

        # Seed existing replies on startup so we don't replay old messages on boot
        sessions = _discover_sessions()
        for mtime, kind, path in sessions:
            snap = self._parse(kind, path, mtime)
            if snap.reply_id:
                self._seen_replies[str(path)] = snap.reply_id
            self._mtimes[str(path)] = mtime
        kinds = sorted({k for _, k, _ in sessions})
        print(
            f"[WATCH] Monitoring AI sessions ({len(sessions)} active: {', '.join(kinds) if kinds else 'waiting for Antigravity/Codex/Claude'})",
            flush=True,
        )

    def _parse(self, kind: str, path: Path, mtime: float) -> AgentSnapshot:
        if kind == "antigravity":
            return _parse_antigravity(path, mtime)
        if kind == "codex":
            return _parse_codex(path, mtime)
        return _parse_claude(path, mtime)

    def poll(self) -> tuple[list[tuple[str, str]], tuple[str, str] | None]:
        """Return (new_replies=[(agent_kind, markdown_text)], ai_status_update_or_None)."""
        sessions = _discover_sessions()
        new_replies: list[tuple[str, str]] = []
        top_ai_state: tuple[str, str] = ("IDLE", "")

        for idx, (mtime, kind, path) in enumerate(sessions):
            key = str(path)
            changed = self._mtimes.get(key) != mtime
            if not changed and idx > 0:
                continue
            snap = self._parse(kind, path, mtime)
            self._mtimes[key] = mtime
            if idx == 0:
                top_ai_state = (snap.ai_state, snap.ai_detail)
            if snap.reply_id and snap.reply_text and self._seen_replies.get(key) != snap.reply_id:
                self._seen_replies[key] = snap.reply_id
                new_replies.append((kind, snap.reply_text))
                if idx == 0:
                    top_ai_state = ("IDLE", "")

        now = time.monotonic()
        status_push: tuple[str, str] | None = None
        if new_replies:
            self._last_ai_state = ("IDLE", "")
            self._last_ai_push = now
            status_push = ("IDLE", "")
        elif top_ai_state != self._last_ai_state or (top_ai_state[0] != "IDLE" and (now - self._last_ai_push) >= 8.0):
            self._last_ai_state = top_ai_state
            self._last_ai_push = now
            status_push = top_ai_state

        return new_replies, status_push
