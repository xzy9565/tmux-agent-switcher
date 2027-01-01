"""Base interface and parsing utilities for AI Agent adapters."""

import datetime
import functools
import json
import os
import re
from typing import Callable, Dict, Iterable, List, Optional, Tuple, Any
from ..core.types import PaneContext, PreviewResult
from ..core.config import C_DIM, SHELLS, fence_after, strict_fences


def pane_pids(pane: PaneContext, shared_state: Dict[str, Any]) -> List[str]:
    """The pane's own pid and all its descendants, from the process tree list builds once."""
    tree, my_pid = shared_state.get("tree", {}), shared_state.get("my_pid", "")
    pids, stack = [str(pane.pid)], [str(pane.pid)]
    while stack:
        for cp, _ in tree.get(stack.pop(), []):
            if cp != my_pid and cp not in pids:
                pids.append(cp)
                stack.append(cp)
    return pids


def live_tag(pane: PaneContext, tag: str) -> bool:
    """Session tags are never cleared, so one only counts while something other than a shell runs in the pane."""
    return bool(tag) and pane.current_command not in SHELLS


# "Full" history reads at most the last 32 MB of a file: whole-file reads of 300 MB transcripts took ~2 GB of RAM.
# shortcut: that window holds tool output, too; move an adapter to read_turns once its logs outgrow it.
FULL_HISTORY_MAX_BYTES = 32 << 20


def read_tail_lines(filepath: str, max_bytes: int = 800000, full: bool = False) -> List[str]:
    """
    Read a file's last lines without loading multi-hundred-MB logs whole.
    full=True widens the window to FULL_HISTORY_MAX_BYTES (the whole file for all but the largest sessions).
    """
    if not filepath or not os.path.exists(filepath):
        return []
    try:
        size = os.path.getsize(filepath)
        start = max(0, size - (FULL_HISTORY_MAX_BYTES if full else max_bytes))
        with open(filepath, "rb") as f:
            f.seek(start)
            # Decode per line: one CJK character or emoji would make a single whole-window string 4 bytes per char
            raw = [l.decode("utf-8", errors="ignore") for l in f.read().strip().split(b"\n")]
            return raw[1:] if start and len(raw) > 1 else raw
    except Exception:
        return []


def until_changed(read: Callable[..., Any]) -> Callable[..., Any]:
    """Keeps what read finds in a file until the file changes: the phone view asks every 3 seconds."""
    kept: Dict[str, Tuple[Any, Any]] = {}

    @functools.wraps(read)
    def again(path: str, *args: Any) -> Any:
        try:
            now = os.stat(path)
        except OSError:
            return read(path, *args)
        file = now.st_ino, now.st_size, now.st_mtime_ns, args
        if path not in kept or kept[path][0] != file:
            kept[path] = file, read(path, *args)
        return kept[path][1]
    return again


@until_changed
def get_real_dialogue_time(filepath: str, max_bytes: int = 250000) -> float:
    """
    Extract the real timestamp of the most recent human prompt or agent reply.
    Avoids using raw mtime when loggers/watchdogs touch the file passively.
    """
    if not filepath or not os.path.exists(filepath):
        return 0.0
    try:
        size = os.path.getsize(filepath)
        with open(filepath, "rb") as f:
            f.seek(max(0, size - max_bytes))
            lines = f.read().decode("utf-8", errors="ignore").splitlines()
        for l in reversed(lines):
            try:
                d = json.loads(l)
                t = d.get("type", "")
                r = d.get("message", {}).get("role", "") if isinstance(d.get("message"), dict) else d.get("role", "")
                if t in ("user", "assistant", "USER_INPUT", "PLANNER_RESPONSE") or r in ("user", "assistant", "human", "model"):
                    ts = d.get("timestamp") or d.get("created_at")
                    if ts:
                        if isinstance(ts, (int, float)):
                            return ts / 1000.0 if ts > 1e11 else float(ts)
                        return datetime.datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
            except Exception:
                pass
        return os.path.getmtime(filepath)
    except Exception:
        return 0.0


def drop_tag_lines(text: str) -> str:
    """
    Agents wrap prompts in tag lines (<USER_REQUEST>, <user_query>, <untrusted_objective>): drop a tag alone on its line
    outside a code fence. A tag within a line is text: Vec<String>, git checkout <branch>, <Leader>, <br>.
    """
    lines = text.split("\n")
    out, fence, strict = [], "", strict_fences(lines)
    for line in lines:
        if not fence and re.fullmatch(r"\s*</?[A-Za-z][\w-]*>\s*", line):
            continue
        fence = fence_after(line, fence, strict)
        out.append(line)
    return "\n".join(out)


USER_TAGS = {"user", "human", "usermessage", "user_input", "user_prompt"}
AGENT_TAGS = {"assistant", "agent", "model", "agentmessage", "planner_response"}


def record_text(val: Any) -> str:
    """The text in a message's content, however the agent nests it."""
    if not val:
        return ""
    if isinstance(val, str):
        return val
    if isinstance(val, list):
        res = []
        for item in val:
            if isinstance(item, str):
                res.append(item)
            elif isinstance(item, dict):
                if item.get("type") == "text" and item.get("text"):
                    res.append(item["text"])
                elif "text" in item and isinstance(item["text"], str):
                    res.append(item["text"])
                elif "content" in item:
                    res.append(record_text(item["content"]))
        return "\n".join(res)
    if isinstance(val, dict):
        return val.get("text") or record_text(val.get("content")) or ""
    return str(val)


def said_in(line: str) -> Optional[Tuple[str, str]]:
    """("user", "assistant" or, where the log tells that a turn ends on it, "reply"; the words) of a log record, None if nobody
    speaks in it. One reader for the schemas of Claude, AGY, Codex, Cursor, Grok, Command Code, and OMP."""
    if not line.strip():
        return None
    try:
        d = json.loads(line)
    except Exception:
        return None
    # api-request-blob: Claude's copies of past API requests; task-notification: system-generated user turns
    if (not isinstance(d, dict) or d.get("isMeta") or d.get("isCompactSummary")
            or d.get("type") == "api-request-blob"
            or (isinstance(d.get("origin"), dict) and d["origin"].get("kind") == "task-notification")):
        return None
    # A prompt you send while Claude works reaches it mid-turn, as an attachment instead of a user record
    queued = d.get("attachment")
    if isinstance(queued, dict) and queued.get("type") == "queued_command":
        sender = queued.get("origin")
        if queued.get("commandMode") != "prompt" or (isinstance(sender, dict) and sender.get("kind") != "human"):
            return None
        d = {"type": "user", "content": queued.get("prompt")}

    msg = d.get("message") if isinstance(d.get("message"), dict) else d
    role = (msg.get("role") or d.get("type") or msg.get("type") or "").lower()
    raw_c = msg.get("content") or d.get("content") or msg.get("text") or d.get("text")

    # Claude tool results are stored with role="user" but contain tool_result items
    if isinstance(raw_c, list) and any(isinstance(x, dict) and x.get("type") == "tool_result" for x in raw_c):
        return None

    text = record_text(raw_c)
    if role not in USER_TAGS | AGENT_TAGS or text.lstrip().startswith(("<command-", "<local-command-")):
        return None

    text = re.sub(r"<(ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|system-reminder)>.*?</\1>", "", text, flags=re.DOTALL)
    # Claude's ! shell mode: a turn of its own (the agent replies to the output), its tags wrapping text inline
    text = re.sub(r"</?bash-(?:input|stdout|stderr)>", "", text)
    if role in USER_TAGS:  # the memory-recall hook's pointer block, appended to the prompt: its header and "- … (rel N%)" lines
        text = re.sub(r"(?m)^📒 Possibly-relevant notes \(pointer-push.*(?:\n- .*\(rel \d+%\))*", "", text)
    text = drop_tag_lines(re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text)).strip()
    if d.get("type") == "USER_INPUT":  # AGY logs pictures beside the words. Claude writes [Image #1] into them
        text = " ".join([*(f"[{m.get('mime_type', 'file').split('/')[0].title()}]" for m in d.get("media") or []), text]).strip()
    if not text or role in USER_TAGS:
        return ("user", text) if text else None
    # Claude says why each message stopped. AGY calls a tool in every one but a turn's last
    ends = msg.get("stop_reason") not in (None, "tool_use") or d.get("type") == "PLANNER_RESPONSE" and not d.get("tool_calls")
    return "reply" if ends else "assistant", text


def pair_turns(said: Iterable[Optional[Tuple[str, str]]], full: bool = False) -> List[Dict[str, str]]:
    """Turns, oldest first, from what was said, newest first: each prompt with the last words said before the next one. A turn that
    a timer or a finished task began has no prompt, but its reply stays. Without full at least four turns, from a prompt on."""
    turns: List[Dict[str, str]] = []
    curr = {"user": "", "assistant": ""}
    for role, text in filter(None, said):
        if role != "user":
            if role == "reply" and curr["assistant"]:
                turns.append(curr)
                curr = {"user": "", "assistant": ""}
            curr["assistant"] = curr["assistant"] or text
            continue
        curr["user"] = text
        turns.append(curr)
        curr = {"user": "", "assistant": ""}
        if len(turns) >= 4 and not full:
            break
    if curr["assistant"]:
        turns.append(curr)
    turns.reverse()
    return turns


def extract_duck_turns(lines: List[str], full: bool = False) -> List[Dict[str, str]]:
    """The turns in a log's lines, only the recent ones without full."""
    return pair_turns(map(said_in, reversed(lines)), full)


_READ: Dict[str, Tuple[int, int, List[Tuple[str, str]]]] = {}  # log -> which file it was, how far it was read, what was said there


def read_turns(path: str, is_turn: Callable[[bytes], Any], full: bool = True) -> List[Dict[str, str]]:
    """Every turn of a log that only grows, whatever its size: just the words are kept, never its tool output, and a server
    that asks again reads on from where it stopped."""
    file, at, said = _READ.pop(path, (0, 0, []))
    new, unfinished = [], None
    try:
        with open(path, "rb") as f:
            now = os.fstat(f.fileno())
            if now.st_ino != file or now.st_size < at:  # not the log it was
                file, at, said = now.st_ino, 0, []
            f.seek(at)
            for line in f:
                words = said_in(line.decode("utf-8", errors="ignore")) if is_turn(line) else None
                if not line.endswith(b"\n"):  # still being written, or a log that ends without one: read again next time
                    unfinished = words
                    break
                at += len(line)
                if words:
                    new.append(words)
    except OSError:
        return []
    _READ[path] = file, at, said + new  # a list of its own: another request may be going through the old one
    while len(_READ) > 100:
        _READ.pop(next(iter(_READ)), None)
    return pair_turns(reversed(said + new + [unfinished]), full)


class BaseAgentAdapter:
    """Base class for agent detection, status tracking, and preview rendering."""

    name: str = "base"
    display_name: str = "Base"
    color: str = C_DIM

    def detect(self, pane: PaneContext, full_desc: str, heads: str) -> bool:
        """Return True if this adapter handles the given pane."""
        raise NotImplementedError

    def get_status(
        self,
        pane: PaneContext,
        full_desc: str,
        heads: str,
        shared_state: Dict[str, Any]
    ) -> Tuple[str, str, int, float, str, bool]:
        """
        Extract list view status for this pane.
        Returns:
            (harness_label, harness_color, rank, mtime, title, is_running)
        """
        raise NotImplementedError

    def get_preview(
        self,
        pane: PaneContext,
        full_desc: str,
        desc_pids: List[str],
        full_history: bool,
        preview_width: int
    ) -> Optional[PreviewResult]:
        """
        Extract preview content for this pane.
        Returns PreviewResult or None if unhandled.
        """
        raise NotImplementedError
