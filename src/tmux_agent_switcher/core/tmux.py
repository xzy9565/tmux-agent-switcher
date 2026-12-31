"""Tmux interface and process tree discovery utilities."""

import collections
import ctypes
import os
import re
import struct
import subprocess
import sys
from typing import Dict, Iterable, List, Tuple, Optional
from .types import PaneContext

# Agents are recognised by the program a process runs, never by text in its arguments
AGENT_PROGRAMS = {"claude", "codex", "cursor-agent", "command-code", "grok", "agy", "opencode", "omp"}
INTERPRETERS = {"node", "nodejs", "bun", "deno"}


def program_name(cmd: str) -> str:
    """Program a command line runs, seen through script interpreters: `node /x/bin/codex` -> codex."""
    argv = cmd.split()
    name = os.path.basename(argv[0]) if argv else ""
    if name in INTERPRETERS:
        name = os.path.basename(next((a for a in argv[1:] if not a.startswith("-") and a != "run"), ""))
    return re.sub(r"\.(exe|js|mjs|cjs|ts)$", "", name)


KINFO_PROC = "=40xi199x17s300xi84x"  # of <sys/sysctl.h>, just its pid, name and parent


def ask_kernel(*mib: int) -> bytes:
    """What sysctl says on macOS under this name; b"" elsewhere, and about a process that is gone or another user's."""
    if sys.platform != "darwin":
        return b""
    libc, name, size = ctypes.CDLL(None), (ctypes.c_int * len(mib))(*mib), ctypes.c_size_t()
    if libc.sysctl(name, len(mib), None, ctypes.byref(size), None, 0):
        return b""
    size.value += 1 << 16  # for what starts meanwhile
    answer = ctypes.create_string_buffer(size.value)
    return b"" if libc.sysctl(name, len(mib), answer, ctypes.byref(size), None, 0) else answer.raw[:size.value]


def command_line(pid: int) -> str:
    said = ask_kernel(1, 49, pid)  # KERN_PROCARGS2: how many arguments, the program's path, zeros, the arguments, the environment
    count = int.from_bytes(said[:4], sys.byteorder)
    return b" ".join(said[4:].partition(b"\0")[2].lstrip(b"\0").split(b"\0", count)[:count]).decode("utf-8", "replace")


class ProcessTree:
    """Snapshot of the processes under the given ones, the panes' own."""

    def __init__(self, roots: Iterable[str]):
        self.my_pid = str(os.getpid())
        self.tree: Dict[str, List[Tuple[str, str]]] = collections.defaultdict(list)
        self.cmd_of: Dict[str, str] = {}
        try:  # 8 ms, where ps reads the arguments of every process there is for 120
            table = {pid: (name, parent) for pid, name, parent in struct.iter_unpack(KINFO_PROC, ask_kernel(1, 14, 0))}  # KERN_PROC_ALL
        except struct.error:
            table = {}
        if table.get(os.getpid(), (b"", 0))[1] == os.getppid():  # and laid out as we know it
            children = collections.defaultdict(list)
            for pid, (_, parent) in sorted(table.items()):
                children[parent].append(pid)
            stack = [int(pid) for pid in roots if pid.isdigit() and int(pid) in table]
            while stack:
                pid = stack.pop()
                name, parent = table[pid]
                cmd = self.cmd_of[str(pid)] = command_line(pid) or name.partition(b"\0")[0].decode("utf-8", "replace")
                self.tree[str(parent)].append((str(pid), cmd))
                stack += children[pid]
            return
        try:
            res = subprocess.run(["ps", "-eo", "pid,ppid,command"], capture_output=True, encoding="utf-8", errors="replace", check=False)
            for line in res.stdout.strip().splitlines()[1:]:
                parts = line.strip().split(None, 2)
                if len(parts) == 3:
                    self.tree[parts[1]].append((parts[0], parts[2]))
                    self.cmd_of[parts[0]] = parts[2]
        except Exception:
            pass

    def get_descendants(self, pid: str) -> str:
        """Collect command lines of all descendant processes under pid."""
        cmds, stack = [], [str(pid)]
        while stack:
            curr = stack.pop()
            for child_pid, child_cmd in self.tree.get(curr, []):
                if child_pid != self.my_pid:
                    cmds.append(child_cmd)
                    stack.append(child_pid)
        return " ".join(cmds)

    def get_descendant_pids(self, pid: str) -> List[str]:
        """Collect all descendant PIDs under pid."""
        pids, stack = [], [str(pid)]
        while stack:
            curr = stack.pop()
            for child_pid, _ in self.tree.get(curr, []):
                if child_pid != self.my_pid:
                    pids.append(child_pid)
                    stack.append(child_pid)
        return pids

    def get_agent_heads(self, pid: str) -> str:
        """Agent programs at the shallowest level holding one (pid included), e.g. "claude": the agent you launched, not its children."""
        level = [str(pid)]
        while level:
            names = [n for n in (program_name(self.cmd_of.get(p, "")) for p in level) if n in AGENT_PROGRAMS]
            if names:
                return " ".join(names)
            level = [c for p in level for c, _ in self.tree.get(p, []) if c != self.my_pid]
        return ""


def list_all_panes() -> List[PaneContext]:
    """Fetch all panes across all sessions in a single tmux list-panes call."""
    # Where notify rings the bell, it marks the very pane, too. tmux keeps a bell for the whole window until you go there: it blamed
    # the window's active pane for what another one said, and kept calling for a reply read on the phone
    ours = "#{&&:#{m/ri:^(bell|all)$,#{@agent-switcher-notify}},#{m/ri:^(on)?$,#{@agent-switcher-mark-input}}}"
    fmt = (
        "#{session_name}:#{window_index}.#{pane_index}\t#{pane_pid}\t#{pane_current_command}\t"
        f"#{{pane_title}}\t#{{?{ours},0,#{{window_bell_flag}}}}\t#{{pane_active}}\t#{{window_active}}\t#{{@agy-session-id}}\t"
        "#{@pane-needs-input}\t#{@command-code-session-id}\t#{@claude-session-id}\t#{pane_current_path}\t"
        "#{session_attached}\t#{@opencode-session-id}\t#{@omp-session-id}\t#{pane_tty}\t"
        "#{pane_width}\t#{pane_height}\t#{pane_id}\t#{pid}\t#{@pane-alert-held}\t#{alternate_on}"
    )
    try:
        for _ in range(3):  # a pane that takes tmux over 100 ms, on a Mac at its limits, loses the rest of its line
            raw = subprocess.check_output(["tmux", "list-panes", "-a", "-F", fmt]).decode("utf-8", errors="ignore").splitlines()
            if all(line.count("\t") > 20 for line in raw):
                break
    except Exception:
        return []

    panes = []
    for line in raw:
        if not line.strip():
            continue
        p = (line.split("\t") + [""] * 22)[:22]
        panes.append(PaneContext(
            pane_id=p[0], pid=p[1], current_command=p[2], title=p[3], bell_flag=p[4],
            pane_active=p[5], window_active=p[6], agy_tag=p[7].strip(), pane_needs_input=p[8].strip(),
            cmd_code_sid=p[9].strip(), claude_sid=p[10].strip(), cwd=p[11], session_attached=p[12] or "1",
            oc_tag=p[13].strip(), omp_tag=p[14].strip(), tty=p[15].strip(), width=p[16].strip(), height=p[17].strip(), tmux_id=p[18].strip(),
            server=p[19].strip(), pane_alert_held=p[20].strip(), alternate_on=p[21].strip()
        ))
    return panes


def get_pane_context(pane_id: str) -> Optional[PaneContext]:
    """Retrieve metadata for a specific target pane via tmux display-message."""
    fmt = (
        "#{pane_pid}\t#{pane_current_command}\t#{pane_title}\t#{pane_width}x#{pane_height}\t"
        "#{pane_tty}\t#{@claude-session-id}\t#{@command-code-session-id}\t#{@opencode-session-id}\t"
        "#{@omp-session-id}\t#{@agy-session-id}\t#{@pane-needs-input}\t#{pane_current_path}\t#{alternate_on}"
    )
    try:
        raw = (subprocess.check_output(["tmux", "display-message", "-p", "-t", pane_id, fmt])
               .decode("utf-8", errors="ignore").rstrip("\n").split("\t") + [""] * 13)[:13]
        if not raw[0]:  # tmux 3.8 prints every field empty, and exits 0, for a pane that no longer exists
            return None
        geom = raw[3]
        w, h = geom.split("x") if "x" in geom else ("", "")
        return PaneContext(
            pane_id=pane_id, pid=raw[0], current_command=raw[1] or "shell", title=raw[2] or pane_id,
            width=w, height=h, tty=raw[4], claude_sid=raw[5], cmd_code_sid=raw[6],
            oc_tag=raw[7], omp_tag=raw[8], agy_tag=raw[9], pane_needs_input=raw[10], cwd=raw[11], alternate_on=raw[12]
        )
    except Exception:  # never a stand-in context: its capture error became the preview, and Ctrl-Y copied that
        return None
