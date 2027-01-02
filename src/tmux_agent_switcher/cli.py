"""Command-line interface and subcommand entrypoints for tmux-agent-switcher."""

import argparse
import glob
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from typing import Dict, List, Optional, Any

from .core.config import (
    C_RESET, C_DIM, C_GREEN_BOLD, C_RED_BOLD, C_CYAN_BOLD, C_WHITE, TERMINAL_CONTROLS, age_text, pad_str
)
from .core.types import PaneContext, PreviewResult
from .core.tmux import ProcessTree, list_all_panes, get_pane_context
from .adapters.registry import ADAPTERS, resolve_adapter
from .adapters.fallback import FallbackTuiAdapter
from .adapters.codex import codex_db, CODEX_ROOTS
from .adapters.claude import CLAUDE_PROJECTS
from .notifications.gateway import handle_notify, handle_clear
from .notifications.context import resolve_notification_context
from .web import serve_web, tmux_text, web_menu


def index_shared_state() -> Dict[str, Any]:
    """Pre-scan private databases and session indexes once per listing."""
    state: Dict[str, Any] = {
        "now": time.time(),
        "host": os.uname().nodename.split(".")[0],
        "home": os.path.expanduser("~"),
        "agy_titles": {}, "codex_threads": {}, "codex_cwd": {},
        "oc_sessions": [], "claude_idx": {}, "cc_status": {}
    }

    # AGY summaries
    agy_db = os.path.expanduser("~/.gemini/antigravity-cli/conversation_summaries.db")
    if os.path.exists(agy_db):
        try:
            with sqlite3.connect(f"file:{agy_db}?mode=ro", uri=True) as conn:
                for cid, title, idle, asked in conn.execute("SELECT conversation_id, title, not_fully_idle, "
                                                            "strftime('%s', last_user_input_time) FROM conversation_summaries"):
                    state["agy_titles"][cid] = (title, idle, float(asked or 0))
        except Exception:
            pass

    # Codex threads by exact name and by directory; oldest first so the newest thread wins a reused name
    codex_s = codex_db("state")
    if codex_s:
        try:
            conn = sqlite3.connect(f"file:{codex_s}?mode=ro", uri=True)
            try:
                rows = conn.execute(
                    "SELECT id, name, updated_at_ms, cwd FROM threads WHERE " + CODEX_ROOTS + " ORDER BY updated_at_ms"
                ).fetchall()
            finally:
                conn.close()
            for tid, name, u_ms, cwd in rows:
                if name:
                    state["codex_threads"][name.strip()] = (tid, (u_ms or 0) / 1000.0)
                state["codex_cwd"][cwd] = max(state["codex_cwd"].get(cwd, 0.0), (u_ms or 0) / 1000.0)
        except Exception:
            pass

    # OpenCode sessions (session_v2 schema): (id, title, last prompt-or-reply ms, turn in flight)
    oc_path = os.path.expanduser("~/.local/share/opencode/opencode.db")
    if os.path.exists(oc_path):
        try:
            conn = sqlite3.connect(f"file:{oc_path}?mode=ro", uri=True)
            try:
                state["oc_sessions"] = conn.execute(
                    "SELECT id, COALESCE(title, ''), "
                    "COALESCE(NULLIF(MAX(COALESCE(time_busy, 0), COALESCE(time_idle, 0)), 0), time_updated), "
                    "COALESCE(time_busy, 0) > COALESCE(time_idle, 0) "
                    "FROM session_v2 WHERE parent_id IS NULL"
                ).fetchall()
            finally:
                conn.close()
        except Exception:
            pass

    # Claude indices
    claude_paths = glob.glob(os.path.expanduser(f"{CLAUDE_PROJECTS}/*.jsonl"))
    state["claude_idx"] = {os.path.basename(p)[:-6]: p for p in claude_paths}
    state["cc_sessions"] = {}
    for f in glob.glob(os.path.expanduser("~/.claude*/sessions/*.json")):
        try:
            with open(f, "r", encoding="utf-8") as fh:
                d = json.load(fh)
            pid_s = str(d.get("pid", ""))
            state["cc_status"][pid_s] = d.get("status")
            state["cc_sessions"][pid_s] = d
        except Exception:
            pass

    return state


def pane_rows(only: Optional[str] = None) -> List[Dict[str, Any]]:
    """What the list shows of each pane, or of the one with this %id, most urgent first. It only reads: clearing a stale alert is up
    to the caller."""
    panes = [p for p in list_all_panes() if only in (None, p.tmux_id)]
    tree = ProcessTree(p.pid for p in panes)
    state = index_shared_state()
    state.update({"tree": tree.tree, "cmd_of": tree.cmd_of, "my_pid": tree.my_pid})
    now = state["now"]
    rows: List[Dict[str, Any]] = []

    for pane in panes:
        desc_cmd = tree.get_descendants(pane.pid)
        heads = tree.get_agent_heads(pane.pid)
        adapter = resolve_adapter(pane, desc_cmd, heads)
        try:
            harness, h_col, rank, mtime, title, running = adapter.get_status(pane, desc_cmd, heads, state)
        except Exception as e:
            # A broken adapter must not empty the whole switcher: list the pane plainly and say why
            failed, adapter = adapter.name, FallbackTuiAdapter()
            harness, h_col, rank, mtime, title, running = adapter.get_status(pane, desc_cmd, heads, state)
            title = f"⚠ {failed} {type(e).__name__} · {title}"

        is_current = (pane.window_active == "1" and pane.pane_active == "1" and pane.session_attached != "0")
        is_monitor = (adapter.name == "system-monitor")
        status, stale_alert = "💤 idle", False

        if running == "🐚 shell":  # its CLI says so itself, however long that takes
            status, rank = running, 1
        elif running and now - mtime < 1800:
            status, rank = "⚡ run", 1

        # Nobody has to answer Claude about a risky rm: that question refuses itself after 2 minutes, and Claude goes on (38 of 38 times)
        if rank == 0 and web_menu(tmux_text("capture-pane", "-p", "-t", pane.tmux_id)).get("hurries"):
            status, rank, running = "⚡ run", 1, True

        if is_monitor:
            rank, age_str = 3, "LIVE"
        else:
            # Background work (🐚 shell) leaves the main thread waiting on you: only a running turn (True)
            # outranks an alert, and only it proves the alert stale
            if running is not True and (rank == 0 or pane.pane_needs_input == "1" or (pane.bell_flag == "1" and pane.pane_active == "1")):
                status, rank = "🔔 input", 0

            stale_alert = running is True and pane.pane_needs_input == "1"

            age_str = age_text(now - mtime) if mtime else " - "

        rows.append({"pane": pane, "harness": harness, "color": h_col, "status": status, "age": age_str, "title": title,
                     "current": is_current, "stale_alert": stale_alert, "order": (rank, -mtime), "since": pane.since or mtime, "agent": heads, "tree": tree})

    return sorted(rows, key=lambda r: r["order"])


def cmd_list(args: argparse.Namespace) -> None:
    """Generate ANSI-styled, priority-sorted pane list for fzf."""
    rows = pane_rows()
    id_w = max([8] + [len(r["pane"].pane_id) for r in rows])
    for r in rows:
        pane_id = r["pane"].pane_id
        if r["stale_alert"]:
            handle_clear(pane_id)
        s_col = {
            "🔔 input": C_RED_BOLD, "⚡ run": C_GREEN_BOLD, "🐚 shell": C_CYAN_BOLD
        }.get(r["status"], C_DIM)
        mark = f"{C_GREEN_BOLD}▶{C_RESET}" if r["current"] else " "
        print(  # a hidden first field is the exact target fzf hands to every action: session names can hold spaces
            f"{pane_id}\t{pane_id:<{id_w}} {mark} {r['color']}{pad_str(r['harness'], 13)}{C_RESET} "
            f"{s_col}{pad_str(r['status'], 10)}{C_RESET} {C_DIM}{r['age']:>4}{C_RESET}  "
            f"{C_WHITE}{r['title'][:60]}{C_RESET}"
        )


def find_preview(pane: PaneContext, tree: ProcessTree, full: bool, width: int = 0) -> PreviewResult:
    """The dialogue in a pane, or its screen if no agent in it has one."""
    desc_cmd = tree.get_descendants(pane.pid)
    desc_pids = [pane.pid] + tree.get_descendant_pids(pane.pid)  # as in list: the agent can be the pane's own process
    heads = tree.get_agent_heads(pane.pid)

    for adapter in ADAPTERS:  # the first to claim a pane may have found no session
        try:
            result = adapter.get_preview(pane, desc_cmd, desc_pids, full, width) if adapter.detect(pane, desc_cmd, heads) else None
        except Exception:
            continue
        if result and adapter.name != "fallback":
            disp_t = re.sub(r"^[✳*★☆✦✧⠀-⣿\s]+", "", pane.title).strip()
            clean_t = re.sub(
                r"\s*-\s*(?:[⏳🧭⌨️📝🔄📋❓🔐✅📤📂]\s*)?(?:Working.*|Planning|Running shell.*|Reviewing.*|Reconnecting|Queued|Waiting for.*|Ready|Moving to cloud|Loading conversation)\s*$",
                "",
                disp_t
            ).strip()
            result.source_label = f"{adapter.display_name} · {clean_t or disp_t or pane.pane_id}"
        if result:
            return result
    return FallbackTuiAdapter().get_preview(pane, desc_cmd, desc_pids, full, width)


def cmd_preview(args: argparse.Namespace) -> None:
    """Render preview dialogue bubbles or fallback terminal buffer for target pane."""
    if not args.pane_id:
        return
    pane = get_pane_context(args.pane_id)
    if not pane:  # stderr: fzf shows it in the preview, Ctrl-Y (stdout only) does not copy it
        print(f"{args.pane_id}: no such pane (closed since the list was drawn?)", file=sys.stderr)
        return

    full = "full history" in os.environ.get("FZF_PREVIEW_LABEL", "")
    result = find_preview(pane, ProcessTree([pane.pid]), full, int(os.environ.get("FZF_PREVIEW_COLUMNS") or 0))
    print(f"\033[1;36m━━━ {args.pane_id} · {result.source_label} ━━━\033[0m\n\n{result.content}")


def cmd_copy(args: argparse.Namespace) -> None:
    """Extract plain text preview and load into OSC 52 + system clipboard."""
    if not args.pane_id:
        return
    env = os.environ.copy()
    env["FZF_PREVIEW_COLUMNS"] = ""
    env["AGENT_SWITCHER_COPY"] = "1"  # agent dialogue comes back as its source text, not the rendered bubbles

    try:
        proc = subprocess.run(
            [sys.executable, sys.argv[0], "preview", args.pane_id],
            capture_output=True, text=True, env=env, check=False
        )
        raw = proc.stdout
    except Exception:
        raw = ""

    lines = raw.split("\n")
    content = TERMINAL_CONTROLS.sub("", "\n".join(lines[2:]) if len(lines) > 2 else raw)

    if not content.strip():
        try:
            content = TERMINAL_CONTROLS.sub("", subprocess.check_output(
                ["tmux", "capture-pane", "-pJ", "-S", "-100", "-t", args.pane_id], stderr=subprocess.DEVNULL
            ).decode("utf-8", errors="ignore"))
        except Exception:
            content = ""

    def copied(cmd: List[str]) -> bool:
        try:
            return subprocess.run(cmd, input=content.encode("utf-8"), stderr=subprocess.DEVNULL, check=False).returncode == 0
        except Exception:  # tool not installed
            return False

    if not content.strip():
        msg = f"📋 Nothing to copy from {args.pane_id}"
    else:
        buffered = copied(["tmux", "load-buffer", "-w", "-"])  # -w: also the terminal's clipboard over OSC 52
        system = any(copied(tool) for tool in (["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"]))
        msg = (f"📋 Copied {args.pane_id} to system clipboard" if system
               else f"📋 Copied {args.pane_id} to tmux buffer · no pbcopy, wl-copy or xclip" if buffered
               else f"⚠ Copy failed: tmux load-buffer and every clipboard tool failed for {args.pane_id}")
    try:
        subprocess.run(["tmux", "display-message", msg], check=False)
    except Exception:
        pass


def cmd_kill(args: argparse.Namespace) -> None:
    """Ctrl-X: kill a pane once confirmed, naming what runs in it now rather than what the list row showed."""
    pane = get_pane_context(args.pane_id)
    if not pane:
        return
    try:
        answer = input(f"Kill {args.pane_id} ({pane.current_command} · {pane.title})? [y/N] ")
    except (EOFError, KeyboardInterrupt):
        return
    if answer.strip().lower() in ("y", "yes"):
        subprocess.run(["tmux", "kill-pane", "-t", args.pane_id])


def cmd_run(args: argparse.Namespace) -> None:
    """Run interactive fzf switcher inside the popup."""
    self_path = os.path.abspath(sys.argv[0])
    pw = getattr(args, "preview_width", "58%") or "58%"

    fzf_cmd = (
        f"{self_path} list | fzf --ansi --reverse --delimiter '\\t' --with-nth 2.. "
        f"--prompt='🔎 Agent Switcher > ' "
        f"--header='Enter: Jump | Tab: Preview | Ctrl-o: Full History | Shift-↑/↓ / Ctrl-u/d: Scroll | Ctrl-y: Copy (OSC 52) | Ctrl-x: Kill' "
        f"--preview-window 'right,{pw},border-left,wrap,follow' "
        f"--preview '{self_path} preview {{1}}' "
        f"--bind 'tab:toggle-preview' "
        f"--bind 'ctrl-o:transform-preview-label([ -n \"$FZF_PREVIEW_LABEL\" ] || echo \" full history \")+refresh-preview' "
        f"--bind 'focus:change-preview-label()' "
        f"--bind 'ctrl-d:preview-half-page-down,ctrl-u:preview-half-page-up' "
        f"--bind 'shift-up:preview-up,shift-down:preview-down' "
        f"--bind 'ctrl-b:preview-page-up,ctrl-f:preview-page-down' "
        f"--bind 'alt-up:preview-top,alt-down:preview-bottom' "
        f"--bind 'ctrl-y:execute-silent({self_path} copy {{1}})' "
        f"--bind 'alt-y:execute-silent(echo -n {{1}} | tmux load-buffer -w -; tmux display-message \"📋 Copied {{1}}\")' "
        f"--bind 'ctrl-x:execute({self_path} kill {{1}})+reload({self_path} list)' "
        f"| cut -f1 | while IFS= read -r t; do tmux switch-client -t \"$t\"; done"
    )

    try:
        subprocess.run(["sh", "-c", fzf_cmd])
    except Exception:
        pass


def read_stdin_payload(timeout: float = 0.05) -> str:
    """Read available payload from stdin without blocking indefinitely on unclosed pipes."""
    if sys.stdin.isatty():
        return ""
    try:
        import select
        chunks = []
        r, _, _ = select.select([sys.stdin], [], [], timeout)
        while r:
            chunk = os.read(sys.stdin.fileno(), 65536)
            if not chunk:
                break
            chunks.append(chunk)
            r, _, _ = select.select([sys.stdin], [], [], 0.005)
        return b"".join(chunks).decode("utf-8", errors="ignore")
    except Exception:
        return ""


def cmd_notify(args: argparse.Namespace) -> None:
    stdin_data = read_stdin_payload()
    handle_notify(
        agent_name=args.agent or "",
        message=args.message or "",
        target_pane=args.pane_id or "",
        force=args.force,
        stdin_data=stdin_data
    )
    print("{}")


def cmd_clear(args: argparse.Namespace) -> None:
    try:
        pane_id = args.pane_id or os.environ.get("TMUX_PANE", "")
        handle_clear(pane_id)
    except Exception:
        pass
    sys.exit(0)


def cmd_context(args: argparse.Namespace) -> None:
    raw = read_stdin_payload()
    payload = {}
    if raw:
        try:
            payload = json.loads(raw)
        except Exception:
            pass
    if not isinstance(payload, dict):
        payload = {}
    ctx = resolve_notification_context(
        agent_name=args.agent or "",
        payload=payload,
        target_pane=args.pane_id or "",
        tag_session=getattr(args, "tag_session", False)
    )
    print(json.dumps(ctx))


def cmd_serve(args: argparse.Namespace) -> None:
    os.environ["AGENT_SWITCHER_COPY"] = "1"  # dialogue as its source text, not the rendered bubbles

    def dialogue(row: Dict[str, Any]) -> str:
        text = find_preview(row["pane"], row["tree"], full=bool(row["agent"])).content
        return TERMINAL_CONTROLS.sub("", text) if row["agent"] else text  # a screen keeps its colours: the page draws them
    serve_web(args.port, pane_rows, dialogue)


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="tmux-agent-switcher",
        description="Unified multiplexing & dialogue preview center for AI coding agents in Tmux."
    )
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("list", help="List and rank all active agents across panes")
    p_prev = sub.add_parser("preview", help="Render formatted preview for a pane")
    p_prev.add_argument("pane_id", help="Target tmux pane identifier (e.g. %%43)")

    p_copy = sub.add_parser("copy", help="Copy unwrapped dialogue to clipboard via OSC 52")
    p_copy.add_argument("pane_id", help="Target tmux pane identifier (e.g. %%43)")

    p_kill = sub.add_parser("kill", help="Kill a pane after a y/N prompt naming what runs in it (Ctrl-X)")
    p_kill.add_argument("pane_id", help="Target tmux pane identifier (e.g. %%43)")

    p_run = sub.add_parser("run", help="Run interactive fzf switcher pipeline")
    p_run.add_argument("--preview-width", default="58%", help="Preview panel width (default: 58%%)")

    p_not = sub.add_parser("notify", help="Universal AI agent notification dispatcher")
    p_not.add_argument("agent", nargs="?", default="", help="Agent name (e.g. Claude, Cursor, AGY)")
    p_not.add_argument("message", nargs="?", default="", help="Notification message summary")
    p_not.add_argument("pane_id", nargs="?", default="", help="Target tmux pane identifier (e.g. %%43)")
    p_not.add_argument("-f", "--force", action="store_true", help="Force notification even if focused")

    p_clr = sub.add_parser("clear", help="Clear visual yellow border and input alerts on pane")
    p_clr.add_argument("pane_id", nargs="?", default="", help="Target tmux pane identifier (e.g. %%43)")

    p_ctx = sub.add_parser("context", help="Resolve notification context for an agent")
    p_ctx.add_argument("agent", nargs="?", default="", help="Agent name")
    p_ctx.add_argument("pane_id", nargs="?", default="", help="Target tmux pane identifier")
    p_ctx.add_argument("--tag-session", action="store_true", help="Tag tmux pane with session metadata")

    p_srv = sub.add_parser("serve", help="Serve the phone view on 127.0.0.1: read every agent, answer it")
    p_srv.add_argument("--port", type=int, default=8732, help="Port on 127.0.0.1 (default: 8732)")

    args = parser.parse_args()
    dispatch = {
        "list": cmd_list, "preview": cmd_preview, "copy": cmd_copy, "kill": cmd_kill,
        "run": cmd_run, "notify": cmd_notify,
        "clear": cmd_clear, "context": cmd_context, "serve": cmd_serve
    }
    if args.command in dispatch:
        dispatch[args.command](args)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
