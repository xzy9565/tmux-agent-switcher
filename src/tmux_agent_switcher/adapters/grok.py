"""xAI Grok adapter."""

import glob
import json
import os
import re
import sqlite3
import time
import urllib.parse
from typing import Dict, Iterable, List, Optional, Tuple, Any
from ..core.types import PaneContext, PreviewResult
from ..core.config import C_GROK
from ..formatters.bubbles import format_turns
from .base import (BaseAgentAdapter, read_tail_lines, extract_duck_turns, get_real_dialogue_time, pair_turns, pane_pids,
                   said_in)


def _meta(store: str) -> Dict[str, Any]:
    with open(os.path.join(os.path.dirname(store), "meta.json")) as f:
        return json.load(f)


def _on_screen(title: str, window: str) -> bool:
    """Whether grok's window title names this chat: [what it is doing - ]<title> - grok, the title cut short with … when long."""
    shown = re.sub(r" - grok$", "", window)
    if shown.endswith("…"):
        return any(shown[:-1].endswith(title[:n]) for n in range(len(title), 5, -1))
    return bool(title) and shown.endswith(title)


def _session_log(pane: PaneContext, pids: List[str]) -> str:
    """This pane's conversation: that of the session its grok process registered, session.sqlite since 2.0, chat_history.jsonl
    before. Without one, 1.x gets the newest in the pane's directory. 2.x has none until the first prompt: nothing to show."""
    root = os.path.expanduser("~/.grok/sessions")
    try:
        with open(os.path.expanduser("~/.grok/active_sessions.json")) as f:
            mine = [s for s in json.load(f) if str(s.get("pid")) in pids and s.get("session_id") and s.get("cwd")]
        stores = [os.path.expanduser(f"~/.grok/agent-host/sessions/{s['session_id']}/session.sqlite") for s in mine]
        stores = [p for p in stores if os.path.exists(p)]
        if stores:  # a 2.x window can hold several chats: the one on screen, else the latest
            return max(stores, key=lambda p: (_on_screen(_meta(p).get("title") or "", pane.title), _meta(p).get("updatedAtMs") or 0))
        if mine:
            return os.path.join(root, urllib.parse.quote(mine[0]["cwd"], safe=""), mine[0]["session_id"], "chat_history.jsonl")
    except Exception:
        pass
    if pane.current_command.startswith("agent-host"):
        return ""
    try:
        files = glob.glob(os.path.join(root, urllib.parse.quote(pane.cwd, safe=""), "*", "chat_history.jsonl"))
        return max(files, key=os.path.getmtime, default="")
    except OSError:
        return ""


def _fields(data: bytes) -> Iterable[Tuple[int, bytes]]:
    """The fields of a protobuf message that hold a text, an id or another message, by number."""
    at = 0

    def varint() -> int:
        nonlocal at
        n = shift = 0
        while True:
            byte = data[at]
            at += 1
            n |= (byte & 127) << shift
            shift += 7
            if byte < 128:
                return n

    while at < len(data):
        tag = varint()
        if tag & 7 == 2:
            size = varint()
            yield tag >> 3, data[at:at + size]
            at += size
        elif tag & 7:
            at += 8 if tag & 7 == 1 else 4
        else:
            varint()


def _said(store: str) -> Iterable[Optional[Tuple[str, str]]]:
    """What was said in a 2.x session, newest first, as grok shows it: a long chat's first turns too, which its model has lost.
    The store holds blobs that name each other by hash: the root (see meta.json) its turns in field 8, a turn in field 1 a talk,
    which is your message (1) and grok's steps (2). A step speaks in field 1, 2 is a tool, 3 a thought. A message's text is in 1."""
    idle = "" if os.path.exists(store + "-shm") else "&immutable=1"  # closed by grok: read-only, sqlite could not open it
    db = sqlite3.connect(f"file:{store}?mode=ro{idle}", uri=True, timeout=0.2)
    try:
        def blob(key: str) -> bytes:
            row = db.execute("SELECT value FROM cursorDiskKV WHERE key = ?", ("agentKv:blob:" + key,)).fetchone()
            return row[0] if row else b""

        def parts(data: bytes, number: int) -> List[bytes]:
            return [value for field, value in _fields(data) if field == number]

        def message(role: str, text: bytes) -> Optional[Tuple[str, str]]:
            return said_in(json.dumps({"role": role, "content": text.decode("utf-8", errors="ignore")}))

        for turn in reversed(parts(blob(_meta(store)["latestRootBlobIdHex"]), 8)):
            for talk in parts(blob(turn.hex()), 1):
                spoken = (text for step in reversed(parts(talk, 2)) for m in parts(blob(step.hex()), 1) for text in parts(m, 1) if text)
                yield message("assistant", next(spoken, b""))
                for mine in parts(talk, 1):
                    yield message("user", b"".join(parts(blob(mine.hex()), 1)))
    finally:
        db.close()


class GrokAdapter(BaseAgentAdapter):
    name = "grok"
    display_name = "⚡ Grok"
    color = C_GROK

    def detect(self, pane: PaneContext, full_desc: str, heads: str) -> bool:
        # 2.x runs as agent-host-<version>, whether you type grok or agent
        return "grok" in heads or "grok" in pane.current_command or pane.current_command.startswith("agent-host")

    def get_status(
        self,
        pane: PaneContext,
        full_desc: str,
        heads: str,
        shared_state: Dict[str, Any]
    ) -> Tuple[str, str, int, float, str, bool]:
        log = _session_log(pane, pane_pids(pane, shared_state))
        disp_t = re.sub(r"^[✳*★☆✦✧⠀-⣿\s]+", "", pane.title).strip()
        mtime = 0.0
        try:
            if log.endswith(".sqlite"):  # sqlite writes to its -wal file first, so the store's own mtime lags behind
                meta = _meta(log)
                mtime = (meta.get("updatedAtMs") or meta.get("createdAtMs") or 0) / 1000
                disp_t = meta.get("title") or disp_t
            elif log:
                mtime = get_real_dialogue_time(log)
        except (OSError, ValueError):
            pass
        # Its window title says what it is doing: "⚠ Action required - …" when it asks you, a spinner first while it works
        asks = "Action required" in pane.title
        running = not asks and bool(re.match(r"[⠀-⣿]", pane.title))
        if running:
            mtime = max(mtime, time.time())
        return self.display_name, self.color, 0 if asks else 1 if running else 2, mtime, disp_t, running

    def get_preview(
        self,
        pane: PaneContext,
        full_desc: str,
        desc_pids: List[str],
        full_history: bool,
        preview_width: int
    ) -> Optional[PreviewResult]:
        disp_t = re.sub(r"^[✳*★☆✦✧⠀-⣿\s]+", "", pane.title).strip()
        log = _session_log(pane, desc_pids)
        if log and os.path.exists(log):
            try:
                turns = (pair_turns(_said(log), full_history) if log.endswith(".sqlite")
                         else extract_duck_turns(read_tail_lines(log, full=full_history), full=full_history))
            except (OSError, ValueError, KeyError, IndexError, sqlite3.Error):
                turns = []
            if turns:
                content = format_turns(turns, live=True, full_history=full_history, preview_width=preview_width)
                return PreviewResult(
                    source_label=f"{self.display_name} · {disp_t}",
                    content=content
                )
        return None
