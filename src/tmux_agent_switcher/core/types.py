"""Core data types and structures for Tmux Agent Switcher."""

from dataclasses import dataclass


@dataclass
class PaneContext:
    """Metadata of a single Tmux pane."""
    pane_id: str
    pid: str
    current_command: str
    title: str
    bell_flag: str = "0"
    pane_active: str = "0"
    window_active: str = "0"
    session_attached: str = "1"
    cwd: str = ""
    tty: str = ""
    width: str = ""
    height: str = ""
    claude_sid: str = ""
    agy_tag: str = ""
    cmd_code_sid: str = ""
    oc_tag: str = ""
    omp_tag: str = ""
    pane_needs_input: str = ""
    pane_alert_held: str = ""  # "1": a reply not seen, whose alert waits because work in the background may bring more
    tmux_id: str = ""  # %id: unlike pane_id it stays the same when windows are renumbered
    server: str = ""  # tmux's own pid: a restarted tmux gives the same %ids to other panes
    alternate_on: str = ""  # "1": a program fills the screen (mactop, vim); what stands above it is the shell's, from before
    since: float = 0.0  # when you and its agent last talked, where that is not simply when it last spoke


@dataclass
class PreviewResult:
    """Formatted preview content for fzf right pane."""
    source_label: str
    content: str
