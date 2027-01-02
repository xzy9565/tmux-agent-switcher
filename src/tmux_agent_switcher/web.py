"""Phone view: a page that lists the panes with each agent's last words, shows its dialogue, types into its input box and
picks from its menus.

It listens on loopback only; `tailscale serve`, or a Cloudflare Tunnel behind a login, brings it to the phone. The secret in the
path is the only credential this server knows. It guards POST too: any web page could send one here, but none can know the secret.
"""

import gzip
import html
import os
import re
import subprocess
import textwrap
import threading
import time
import zlib
from collections import Counter
from typing import Any, Callable, Dict, List, Tuple
from urllib.parse import parse_qs

from .core.config import SHELLS, TERMINAL_CONTROLS, age_text, fence_after, strict_fences
from .core.tmux import AGENT_PROGRAMS, program_name
from .notifications.gateway import handle_clear

WEB_SECRET_FILE = os.path.expanduser("~/.config/tmux-agent-switcher/web-secret")
WEB_TURNS, WEB_MORE = 20, 30  # messages a pane opens with, and how many scrolling up adds each time
WEB_KEYS = {"Up": "↑", "Down": "↓", "Enter": "⏎", "Escape": "Esc"}
WEB_STATES = {"input": "🔔 Needs you", "run": "⚡ Running", "shell": "🐚 Background work", "idle": "💤 Idle"}
WEB_REPLIES = ("ok", "continue", "nvm")  # do it, pick up what was cut off, drop it. "go" and "yes" only said "ok" again
WEB_LINES = {"claude": 6, "agy": 5}  # a pane lower than that shows nothing of its agent's input box (Claude Code 2.1.354, AGY 1.6.6)
WEB_PICTURE = re.compile(r"(/tmp/phone-[0-9a-f]{8}\.jpg)\s*")  # from the phone. macOS itself empties /tmp of what nobody opened for three days


def web_secret() -> str:
    """The path segment that lets a phone in: made once and readable by this user alone, so a saved link keeps working."""
    try:
        os.makedirs(os.path.dirname(WEB_SECRET_FILE), exist_ok=True)
        with os.fdopen(os.open(WEB_SECRET_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(os.urandom(18).hex())
    except FileExistsError:
        pass
    with open(WEB_SECRET_FILE, encoding="utf-8") as f:
        return f.read().strip()


def tmux_text(*args: str, stdin: str = "") -> str:
    return subprocess.run(["tmux", *args], input=stdin, capture_output=True, encoding="utf-8", errors="replace").stdout


def takes_input(row: Dict[str, Any]) -> bool:
    """Whether the pane offers a message box: an agent runs in it, and it is not back at its shell."""
    return bool(row["agent"]) and row["pane"].current_command not in SHELLS


def reads_keys(row: Dict[str, Any]) -> bool:
    """Whether it is the agent that gets what is typed now. With it suspended, a shell or a REPL would run the text as code.
    shortcut: an editor the agent itself opened in the pane is not told apart from it; look at its children if that ever bites."""
    ps = subprocess.run(["ps", "-t", row["pane"].tty or "none", "-o", "stat=,command="], capture_output=True, encoding="utf-8", errors="replace")
    lines = [line.split(None, 1) for line in ps.stdout.splitlines()]
    return takes_input(row) and any("+" in line[0] and program_name(line[-1]) in AGENT_PROGRAMS for line in lines if line)


def type_text(pane_id: str, text: str) -> bool:
    """Paste text into the agent's input box and submit it. False if the box never showed it, and then Enter isn't pressed.

    Its pictures go first, each in a paste of its own: all but Claude attach them only then. An agent that can't gets the path.
    """
    asked = read_menu(pane_id).get("id", "")
    parts = [path + " " for path in WEB_PICTURE.findall(text)] + [WEB_PICTURE.sub("", text).strip()]
    if not all(paste_text(pane_id, part, asked) for part in parts if part):
        return False
    tmux_text("send-keys", "-t", pane_id, "Enter")
    return True


def paste_text(pane_id: str, text: str, asked: str) -> bool:
    """Paste text, or a picture's path, into the agent's input box. Whether the box shows it, and no menu but the one that was asked.

    A menu without an input box ("Do you trust this folder?") drops the paste, and Enter would take its highlighted
    answer, usually Yes. So would a menu that pops up now, and it may quote the very text ("Run git push?").
    """
    # How agents fold a long text, and how they show a picture: Claude and Codex, OpenCode, AGY
    folded = r"\[Image#?\d+|\d+mediaattached" if WEB_PICTURE.match(text) else r"\[Pasted"
    picture = r"(?:\[Image#?\d+\]|\.jpg)"
    number = r"(?:\d+\.(?:\[.\])?)?" if asked else ""  # an answer of your own to a question stands behind one, and maybe a box to tick
    whole = re.sub(r"[\s│┃]+", "", text)
    size = min(len(whole), 12)
    parts = {whole[i:i + size] for i in range(len(whole) - size + 1)}

    def shown() -> "Counter[str]":  # what of the text is on screen, however it wraps between the box's borders
        lines = [re.sub(r"[\s│┃]+", "", line).lstrip("❯>›") for line in tmux_text("capture-pane", "-p", "-t", pane_id).splitlines()]
        screen = "".join(lines)
        if len(whole) < 12 and "\n" not in text:  # "y" has to be a line of its own, or come after a picture: a menu popping up now holds a y, too
            return Counter(line for line in lines if re.fullmatch(number + re.escape(whole), line)) + Counter(re.findall(picture + re.escape(whole), screen))
        # Any part will do: in a low pane Claude's box goes on below the edge, and the end of the text with it
        found = (screen[i:i + size] for i in range(len(screen)))
        return Counter(part for part in found if part in parts) + Counter(re.findall(folded, screen))

    before, buf = shown(), "web-" + os.urandom(4).hex()
    tmux_text("load-buffer", "-b", buf, "-", stdin=text)
    tmux_text("paste-buffer", "-dpr", "-b", buf, "-t", pane_id)
    for _ in range(30 if asked else 60):  # a busy Mac takes seconds to show it
        time.sleep(0.1)
        if shown() - before:  # something of it shows more often than it did
            menu = read_menu(pane_id)
            return not menu or menu["id"] == asked
    return False


# The key hints under a menu tell it from an input box. A working agent's "esc to interrupt" is not one of them
MENU_HINT = re.compile(r"(?i)\b(?:esc|enter) (?:to )?(?:cancel|skip|exit|go back|select|confirm|submit|continue|write-in)")
MENU_HIDES = re.compile(r"\+\d+ more option|^\s*[↑↓] (?:\d+ more$|\d+\. )", re.M)  # how Claude and AGY say so in a low pane
MENU_COUNTS = re.compile(r"^\s*[↑↓+] ?\d+ more\b")
MENU_RULE = re.compile(r"─{20,}")  # at the very edge: a command to approve may hold such a line, too, but indented, and must show whole
MENU_COUNTDOWN = re.compile(r" ?⚠ Claude Code will automatically block this request in [\d:]+, to avoid holding up an unattended session")  # until a key is pressed
# While an unsent message stands in the input box under it, and for a moment (1) after, Claude holds a question: no key gets to it (since 2.1.339).
# One that more than that box follows has scrolled away
MENU_HELD = re.compile(r"\n +(?:Send\s+or\s+clear\s+your\s+message\s+to\s+answer\s+·\s+ctrl\+s\s+to\s+stash|(You\s+can\s+answer\s+in\s+a\s+moment))\s*"
                       r"\n─{20,}(?!(?s:(?:.*\n─{20}){2}))")
MENU_TYPES = re.compile(r"(?:\[.\] )?(?:Type something|Tell Claude what to change)")  # not an answer: the text sent next goes there


def web_menu(screen: str) -> Dict[str, Any]:
    """The menu an agent waits with, read off its screen: what it asks (and an id for that), its options as [number, name, details,
    whether those go on with a name too long for the pane], the highlighted one (none while it is held), and whether the pane is too
    low to show them all. {} if there is none."""
    held = MENU_HELD.search(screen)
    if held:  # drawn without a highlight, and above an input box: read it as if its last option had one
        screen = re.sub(r"(?s)(.*\n *)  (\d+\. )", r"\1❯ \2", screen[:held.start()], count=1) + "\n esc to cancel"
    lines = [line.rstrip() for line in screen.rstrip().split("\n")]
    hint = next((i for i in range(len(lines) - 1, max(len(lines) - 6, 0), -1) if MENU_HINT.search(lines[i])), 0)
    at = next((i for i in range(hint - 1, max(hint - 30, -1), -1) if re.match(r"\s*[❯>›] +\S", lines[i])), -1)
    if at < 0 or any(MENU_RULE.fullmatch(line) for line in lines[hint:]):  # an input box below: an agent just quotes a menu
        return {}
    top, end = at, at + 1  # the lines without a gap around the highlighted one
    while top and lines[top - 1]:
        top -= 1
    while end < hint and lines[end]:
        end += 1
    column = len(lines[at]) - len(lines[at].lstrip())
    option = re.compile(rf"\s{{{column}}}[❯>›↑↓ ] (?:(\d+)\. +)?(\S.*)")
    last_row = re.compile(r"\s*[❯>›]?\s+(Next|Submit)$")  # under the boxes to tick, without a number
    row = last_row.match(lines[at]) or option.match(lines[at])
    if not row:  # half drawn
        return {}
    numbered = bool(row[1])
    options: List[List[Any]] = []
    first, marked, width = at, [], max(map(len, lines))
    for i in range(top, end):
        m, done = option.match(lines[i]), last_row.match(lines[i])
        if done or m and (m[1] or not numbered):
            number = 99 if done else int(m[1] or len(options) + 1)
            if number == 1 or not options:  # a list in the question right above is not part of the menu
                options, first = [], i
            options.append([number, done[1] if done else re.split(r"\s{2,}[│┌└├╭╰]", m[2])[0], "", False])
            if i == at:
                marked = options[-1][:2]
        elif options and not MENU_COUNTS.match(lines[i]):
            options[-1][3] = options[-1][3] or not options[-1][2] and len(lines[i - 1]) + len(lines[i].split()[0]) >= width - 1
            options[-1][2] = f"{options[-1][2]} {lines[i].strip()}".strip()
    if len(options) < 2 and not numbered:
        return {}
    # The question starts under the last full-width rule. A plan has one more between itself and "Would you like to proceed?"
    rule = next((i for i in range(first - 1, -1, -1) if MENU_RULE.fullmatch(lines[i]) and "╌╌" not in "".join(lines[max(i - 2, 0):i])),
                max(first - 12, 0) - 1)
    ask = "\n".join(re.sub(r"^\s*│ ?|[─╌]{20,}", "", line) for line in lines[rule + 1:first])
    said = " ".join(re.sub(r"[✔✓☒☐]", "", ask).split())
    bare = MENU_COUNTDOWN.sub("", said)
    return {"ask": re.sub(r"\n{3,}", "\n\n", textwrap.dedent(ask).strip()), "options": options, "at": [] if held else marked, "draft": bool(held) and not held[1],
            "id": f"{hash(bare):x}", "hurries": bare != said,  # an id that stays the same while boxes get ticked and time runs out
            "more": len(options) < 2 or options[0][0] > 1 or bool(MENU_HIDES.search("\n".join(lines[top:]))),
            "submit": (re.findall(r"(?i)enter (submit all)", lines[hint]) or [""])[0]}


def read_menu(pane_id: str) -> Dict[str, Any]:
    """The menu that takes the keys typed now. While one is held, they go to the input box."""
    menu = web_menu(tmux_text("capture-pane", "-p", "-S", "-60", "-t", pane_id))
    return menu if menu.get("at") else {}


def open_menus(panes: List[str]) -> Dict[str, Dict[str, Any]]:
    """The menus these panes wait with, read in one tmux call: the screen says best who needs an answer. One that counts down does not."""
    mark, menus = f"=== {os.urandom(4).hex()} ", {}
    while panes:
        calls = [arg for pane in panes for arg in ("display-message", "-p", mark + pane[1:], ";", "capture-pane", "-p", "-S", "-60", "-t", pane, ";")]
        screens = tmux_text(*calls[:-1]).split(mark)[1:]
        for pane, screen in zip(panes, screens):
            menus[pane] = web_menu(screen.partition("\n")[2])
        panes = panes[len(screens):] if screens else []  # tmux stops at a pane that closed meanwhile: go on after it
    return {pane: menu for pane, menu in menus.items() if menu and not menu["hurries"]}


def step(pane_id: str, key: str, menu: Dict[str, Any]) -> Dict[str, Any]:
    """The menu once an arrow key moved its highlight, {} if it stays where it is: it was at the end, or the menu is gone."""
    tmux_text("send-keys", "-t", pane_id, key)
    for _ in range(30):  # some 1.5 s: on a busy Mac a redraw takes that long, and an option missed here would be missing on the phone
        time.sleep(0.04)
        now = read_menu(pane_id)
        if now and now["at"] != menu["at"]:
            if menu["hurries"]:  # the first key stops the countdown, and Claude loses one that comes within 0.1 s of it
                time.sleep(0.3)
            return now
    return {}


def move(pane_id: str, menu: Dict[str, Any], number: int) -> Dict[str, Any]:
    """The menu with its highlight moved to this option, {} if it does not get there."""
    for _ in range(40):
        if not menu or menu["at"][0] == number:
            break
        menu = step(pane_id, "Down" if number > menu["at"][0] else "Up", menu)
    return menu


def pick(pane_id: str, ask: str, number: int, name: str) -> bool:
    """Choose an option of the menu on screen. The key that takes it is pressed only while that very question is asked and the
    highlight is on that very option: the phone may show an older menu, and "Yes" to one command is not "Yes" to the next."""
    menu = read_menu(pane_id)
    if menu.get("id") != ask:
        return False
    if name != menu["submit"]:
        menu = move(pane_id, menu, number)
        if menu.get("id") != ask or menu["at"] != [number, name]:
            return False
    if not MENU_TYPES.match(name):
        tmux_text("send-keys", "-t", pane_id, "Space" if name.startswith("[") else "Enter")  # Enter on a box to tick sends AGY's whole form
    return True


def all_options(pane_id: str) -> List[List[Any]]:
    """Every option of the menu on screen, by moving its highlight from the first to the last and back to where it was: a low pane
    shows them one by one."""
    menu, found = read_menu(pane_id), {}  # type: ignore[var-annotated]
    if menu:
        start, menu = menu["at"][0], move(pane_id, menu, 1)
    reached: List[int] = []
    while menu and menu["at"][0] not in reached:  # to its last option, or once round if it goes on at the first
        reached.append(menu["at"][0])
        found.update({o[0]: o for o in menu["options"]})
        menu = step(pane_id, "Down", menu)
    if found:
        if not menu:  # Claude counts the Down on its last option, too, and would ignore the next Up for it
            tmux_text("send-keys", "-t", pane_id, "Up")
            time.sleep(0.3)
            menu = read_menu(pane_id)
        move(pane_id, menu, start)
    return [found[n] for n in sorted(found)]


def web_inline(text: str) -> str:
    """One line of markdown as HTML. All of it is escaped, and only http(s) addresses become links."""
    held: List[str] = []

    def hold(tag: str) -> str:  # kept away from the rules below: an address may hold _ and *
        held.append(tag)
        return f"\0{len(held) - 1}\0"

    def link(m: "re.Match[str]") -> str:
        return hold(f'<a href="{m["url"]}" target="_blank" rel="noopener">') + (m.groupdict().get("name") or hold(m["url"])) + hold("</a>")
    s = html.escape(re.sub(r"(`+)(.+?)\1(?!`)", lambda m: hold(f"<code>{html.escape(m[2])}</code>"), text))
    s = re.sub(r"&lt;br\s*/?&gt;", "<br>", s, flags=re.I)
    s = re.sub(r"&lt;/?(?:b|i|u|s|em|strong|kbd|mark|sub|sup|small|span|p|div|del|ins|details|summary)&gt;", "", s, flags=re.I)
    s = re.sub(r"\[(?P<name>[^\[\]]+)\]\((?P<url>https?://[^\s()]+(?:\([^\s()]*\)[^\s()]*)*)\)", link, s)
    s = re.sub(r"\[([^\[\]]+)\]\((?:file:|[^\s()]*[/.#])(?:[^\n()]|\([^\n()]*\))*\)", r"\1", s)  # a file on the Mac: a phone can only use its name
    s = re.sub(r"(?P<url>https?://(?:(?!&(?:quot|lt|gt|#x27);)[^\s\0<>|*，。；：、！？（）「」『』【】《》“”])+(?<![.,;:!?)]))", link, s)
    for mark, tag in ((r"\*\*((?:[^*]|\*(?!\*))+?)\*\*", "b"), (r"(?<!\w)__((?:[^_]|_(?!_))+?)__(?!\w)", "b"), (r"~~([^~]+?)~~", "s"),
                      (r"(?<!\*)\*(?=[^*\s])((?:[^*<]|<b>[^<]*</b>|<br>)+?)(?<!\s)\*(?!\*)", "i"),
                      (r"(?<!\w)_(?=[^_\s])((?:[^_<]|<b>[^<]*</b>|<br>)+?)(?<!\s)_(?!\w)", "i")):
        s = re.sub(mark, rf"<{tag}>\1</{tag}>", s)
    return re.sub(r"\0(\d+)\0", lambda m: held[int(m[1])], s)


def web_table(rows: List[str]) -> str:
    cells = [[c.strip() for c in re.split(r"(?<!\\)\|", row[1:-1])] for row in rows]
    body = [r for r in cells if not all(re.fullmatch(r":?-+:?", c) for c in r)]  # without the rule under the header
    return '<div class="table"><table>' + "".join("<tr>" + "".join(
        f"<{t}>{web_inline(c)}</{t}>" for c in r) + "</tr>" for i, r in enumerate(body) for t in ("td" if i or len(body) == len(cells) else "th",)
    ) + "</table></div>"


def web_markdown(text: str) -> str:
    """Markdown as agents write it, laid out for a phone: list items hang, tables and code scroll sideways."""
    lines = text.replace("\0", "").split("\n")
    out: List[str] = []
    fence, strict, code, table, quote, para, levels = "", strict_fences(lines), [], [], [], [], []  # type: ignore[var-annotated]

    def code_block() -> str:
        return f"<pre>{html.escape(textwrap.dedent(chr(10).join(code)).rstrip())}</pre>"
    for line in lines + [""]:
        after, bare = fence_after(line, fence, strict), line.strip()
        in_table = not (fence or after) and len(bare) > 1 and bare[0] == bare[-1] == "|"
        in_quote = not (fence or after) and bare.startswith(">")
        item = None if fence or after else re.match(r"(\s*)(?:[-*+•]|(\d+[.)]))\s+(.+)", line)
        head = None if fence or after else re.match(r"(#{1,6})\s+(.+)", line)
        rule = re.fullmatch(r"-{3,}|_{3,}|\*{3,}", bare)
        if table and not in_table:
            out.append(web_table(table))
            table = []
        if quote and not in_quote:
            out.append(f"<blockquote>{web_markdown(chr(10).join(quote))}</blockquote>")
            quote = []
        if para and (not bare or after or in_table or in_quote or item or head or rule):
            out.append(f"<p>{'<br>'.join(para)}</p>")
            para = []
        if after != fence:
            if fence:
                out.append(code_block())
            info = bare.strip("`~ ")  # a language, or a sentence that shares the line with the fence
            fence, code = after, [info] if after and " " in info else []
            if info and not after:
                para.append(web_inline(info))
        elif fence:
            code.append(line)
        elif in_table:
            table.append(bare)
        elif in_quote:
            quote.append(re.sub(r"^> ?(?:\[!(\w+)\][-+]? ?)?", lambda m: f"**{m[1].capitalize()}** " if m[1] else "", bare))
        elif item:
            indent = len(item[1].expandtabs(4))
            levels = [n for n in levels if n < indent] + [indent]
            box = re.sub(r"^\[([ xX])\] ", lambda m: "☐ " if m[1] == " " else "☑ ", item[3])
            out.append(f'<p class="li" style="margin-left:{1.2 * (len(levels) - 1):.1f}em"><span>{item[2] or "•"}</span>{web_inline(box)}</p>')
        elif head:
            out.append(f"<h{min(len(head[1]), 3) + 1}>{web_inline(head[2].rstrip('# '))}</h{min(len(head[1]), 3) + 1}>")
        elif rule:
            out.append("<hr>")
        elif bare and levels and line[0].isspace():  # goes on under its list item
            out.append(f'<p style="margin-left:{1.2 * (len(levels) - 1) + 1.4:.1f}em">{web_inline(bare)}</p>')
        elif bare:
            para.append(web_inline(bare))
        if head or rule or (bare and not item and not line[0].isspace()):
            levels = []
    return "".join(out) + (code_block() if fence else "")  # never closed


def web_message(text: str) -> str:
    try:
        return web_markdown(text)
    except Exception:  # a thousand nested quotes, say: one odd message must not take the others with it
        return f"<pre>{html.escape(text)}</pre>"


# The 256 colours a terminal knows by number: 16 names, a cube, greys
WEB_COLOURS = "#414868 #f7768e #9ece6a #e0af68 #7aa2f7 #bb9af7 #7dcfff #c0caf5 #737aa2 #ff899d #b9f27c #ffc777 #8db0ff #c7a9ff #a4daff #ffffff".split()
WEB_COLOURS += [f"rgb({r} {g} {b})" for v in [(0, 95, 135, 175, 215, 255)] for r in v for g in v for b in v] + [f"rgb({v} {v} {v})" for v in range(8, 248, 10)]
WEB_LOOKS = {"1": "font-weight:600", "2": "opacity:.6", "3": "font-style:italic", "4": "text-decoration:underline", "7": "", "9": "text-decoration:line-through"}
# In "48;2;30;30;46" and "38;5;208" the first number says what gets the colour, in "31" and "107" all but the last digit
WEB_SGR = re.compile(r"([345])8;(?:2;(\d+;\d+;\d+)|5;(\d+))|([349]|10)([0-79])(?!\d)|(\d+)(?::\d)?")


def web_screen(text: str, columns: str = "") -> str:
    """What a terminal shows, in its colours: a gauge may be nothing but background. With columns it is a whole screen, scaled to
    the phone's width: of one that is wider you see half, and a sideways scroll starts over whenever the screen changes."""
    plain, *coded = re.split(r"\x1b\[([\d;:]*)m", text)
    out, look = html.escape(TERMINAL_CONTROLS.sub("", plain)), {}  # type: ignore[var-annotated]
    for codes, piece in zip(coded[::2], coded[1::2]):
        for far, rgb, number, near, digit, code in WEB_SGR.findall(codes or "0"):
            part = {"3": "color", "9": "color", "5": "text-decoration-color"}.get(far or near, "background")
            if far or near and digit != "9":
                look[part] = f"rgb({rgb.replace(';', ' ')})" if rgb else WEB_COLOURS[int(number or digit) + 8 * (near in ("9", "10"))]
            elif near:
                look.pop(part, None)
            elif int(code) == 0:
                look = {}
            elif code in WEB_LOOKS:
                look[code] = WEB_LOOKS[code]
        style = {**look, "color": look.get("background", "#0e0e15"), "background": look.get("color", "#e2e8f0")} if "7" in look else look
        said = html.escape(TERMINAL_CONTROLS.sub("", piece))
        css = ";".join(value if name in WEB_LOOKS else f"{name}:{value}" for name, value in style.items() if value)
        out += f'<span style="{css}">{said}</span>' if css and said else said
    return f'<pre class="fit" style="--columns:{columns}">{out}</pre>' if columns else f"<pre>{out}</pre>"


def web_said(dialogue: str) -> Tuple[str, List[Tuple[str, str]]]:
    """What comes before the first message (all of it, if there is none), and the messages: (who, text)."""
    before, *turns = re.split(r"^(👤 YOU|🤖 AGENT)\n", dialogue.strip("\n"), flags=re.M)
    return before, [(who, text.strip()) for who, text in zip(turns[::2], turns[1::2])]


def web_last(said: List[Tuple[str, str]]) -> str:
    """An id for the message a dialogue ends on: "ok" to one is not "ok" to the next."""
    return f"{hash(said[-1]):x}" if said else ""


def web_words(dialogue: str) -> Tuple[str, str]:
    """What the list quotes of a pane: ("asks", the question its last message ends on), or how that message begins."""
    said = web_said(dialogue[-100_000:])[1]
    if not said:
        return "", ""
    who, text = said[-1]
    text = re.sub(r"(?s)```.*?(?:```|$)", "", text)
    text = re.sub(r"!?\[([^\[\]]*)\]\((?:[^()]|\([^()]*\))*\)", r"\1", text)
    lines = [re.sub(r"\*\*|__|~~|`", "", re.sub(r"^\s*(?:[#>*+-]+\s|\d+[.)]\s)+", "", line)).strip()
             for line in text.split("\n") if not line.lstrip().startswith(("|", ">"))]  # a quoted question is not one to you
    lines = [line for line in lines if re.search(r"\w", line)] or [text]
    if who == "👤 YOU":
        return "", "You: " + lines[0][:200]
    asked = re.findall(r"[^。！？!?；;]+(?:？|\?(?![\w=/]))", lines[-1][-400:])
    if asked:  # a short one ("对吗？") says little without the words before it
        return "asks", (asked[-1] if len(asked[-1]) > 12 else lines[-1])[-200:].strip()
    return "", lines[0][:200]


def web_age(age: str) -> str:
    return re.sub(r"^\d+s$", "now", age.strip(" -"))


def web_list(rows: List[Dict[str, Any]], words: Callable[[Dict[str, Any]], Tuple[str, str]], menus: Dict[str, Dict[str, Any]]) -> str:
    """Questions and replies you have not seen, then the others by when you last talked. A timer or another agent makes a pane speak,
    too: such ones led the list every hour. Working and idle ones apart, the pane wanted next was in the first three rows 58% of the
    time (1,139 changes of pane replayed), this way 74%."""
    groups: Dict[str, List[Any]] = {"Unread": [], "Recent": [], "Shells and monitors": []}
    for r in rows:
        menu, (rank, spoke), state = menus.get(r["pane"].tmux_id), r["order"][:2], r["status"].split()[-1]
        kind, quote = ("asks", " ".join(menu["ask"].split())) if menu else words(r)
        asks = kind == "asks" and state != "run" and (not rank or time.time() + spoke < 86400)  # spoke: minus the time it last did
        new = menu or not rank or state != "run" and r["pane"].pane_alert_held == "1"  # at work again, it will have more to say
        group = "Unread" if new else "Recent" if rank < 3 else "Shells and monitors"
        groups[group].append((r, "input" if menu else state, "asks" if menu or asks else "", quote))
    groups["Unread"].sort(key=lambda x: x[0]["order"][1])
    groups["Recent"].sort(key=lambda x: -x[0]["since"])
    sessions = [r["pane"].pane_id.rpartition(":")[0] for r in rows]
    home, out = max(sessions, key=sessions.count, default="") + ":", ""  # "8.3" is what you call a pane of the session you live in
    for i, (name, group) in enumerate(groups.items()):
        title, look = f"{name} · {len(group)}", ("new", "", "other")[i]
        out += f'<h2 id="g{i}">{f"<button data-all=1>{title} ›</button>" if i == 2 else title}</h2>' if group else ""
        for r, state, kind, quote in group:
            key = f'{r["pane"].tmux_id[1:]}-{r["pane"].server}'
            out += (f'<a class="{" ".join(filter(None, ("row", state, look)))}" id="r{key}" href="p/{key}"{" data-types" if takes_input(r) else ""}>'
                    f'<b>{html.escape(r["title"])}</b><i>{web_age(age_text(time.time() - r["since"]) if i == 1 and r["since"] else r["age"])}</i><span class="{kind}">{html.escape(quote)}</span>'
                    f'<i>{"🐚" if state == "shell" else html.escape(r["harness"].split()[0])} {html.escape(r["pane"].pane_id.removeprefix(home))}</i></a>')
    return out or '<h2 id="g">No panes. Is tmux running on the Mac?</h2>'


def web_options(menu: Dict[str, Any]) -> str:
    """An agent's menu as buttons, which are off while it is held."""
    out = f'<p class="ask">{html.escape(menu["ask"])}</p>'
    for number, name, details, goes_on in menu["options"]:
        label = re.sub(r"^\[(.)\] ", lambda m: "☐ " if m[1] == " " else "☑ ", f"{name} {details}" if goes_on else name)
        out += (f'<button{"" if menu["at"] else " disabled"} data-pick="{number}" data-name="{html.escape(name)}">{f"<i>{number}</i>" if number < 99 else ""}{html.escape(label)}'
                + (f"<small>{html.escape(details)}</small>" if details and not goes_on else "") + "</button>")
    if menu["draft"]:
        out += '<button data-aside="1" class="plain">Put your unsent message aside to answer</button>'
    elif menu["at"] and menu["more"]:
        out += '<button data-walk="1" class="plain">Show all options</button>'
    if menu["at"] and menu["submit"]:
        out += f'<button data-pick="0" data-name="{menu["submit"]}">{menu["submit"]}</button>'
    return f'<section id="menu" data-ask="{menu["id"]}">{out}</section>'


def web_pane(row: Dict[str, Any], dialogue: str, start: int, waiting: List[str], menu: Dict[str, Any], screen: str) -> str:
    """One pane: what it does, its dialogue from message number start on (the last WEB_TURNS without one), its menu, its screen.
    Every part has an id: the page swaps only the parts that changed."""
    before, said = web_said(dialogue) if row["agent"] else (dialogue, [])
    if not 0 <= start < len(said):
        start = max(0, len(said) - WEB_TURNS)
    state, (kind, quote) = "input" if menu and not menu["hurries"] else row["status"].split()[-1], web_words(dialogue)
    quote = menu["ask"].rpartition("\n")[2] if menu else quote if kind == "asks" else ""
    asks = f' data-asks="{html.escape(quote)}"' if quote else ""
    facts = [WEB_STATES[state] if row["agent"] or state != "idle" else "", web_age(row["age"]), row["harness"], row["pane"].pane_id.rpartition(":")[2]]
    out = (f'<header id="head" class="{state}" data-from="{start}" data-total="{len(said)}" data-last="{web_last(said)}"'
           f'{" data-types" if takes_input(row) else ""}'
           f'{" data-bell" if "1" in (row["pane"].pane_needs_input, row["pane"].pane_alert_held) else ""}{asks}><a class="back" href="../" aria-label="All agents">‹</a>'
           f'<h1>{html.escape(row["title"])}<small>{html.escape(" · ".join(filter(None, facts)))}</small></h1>'
           + (f'<button id="eye"{" class=on" if screen else ""} aria-label="Terminal">&gt;_</button>' if row["agent"] else "") + "</header>")
    if start:
        out += f'<p id="older"><a href="?from={max(0, start - WEB_MORE)}">↑ {start} earlier</a></p>'
    if before.strip() and not start:
        out += f'<div class="turn" id="before">{web_screen(before, "" if said or row["pane"].alternate_on != "1" else row["pane"].width)}</div>'
    for i, (who, text) in enumerate(said[start:], start):
        look = ""
        if who == "👤 YOU":  # another agent's message comes in as if you had sent it
            look = " you" + (" peer" if text.startswith("Another Claude session sent") else "") + (" folds" if len(text) > 500 or text.count("\n") > 9 else "")
        out += f'<div class="turn{look}" id="t{i}">{web_message(text)}</div>'
    out += "".join(f'<div class="turn you waits" id="w{i}">{web_message(text)}</div>' for i, text in enumerate(waiting))
    if menu:
        out += web_options(menu)
    elif state == "run":
        out += '<p id="busy">Working</p>'
    if screen:
        keys = "".join(f'<button data-key="{key}">{sign}</button>' for key, sign in WEB_KEYS.items()) if takes_input(row) else ""
        out += f'<section id="screen">{screen}{keys}</section>'
    return out


WEB_CSS = """:root{color-scheme:dark;overflow-anchor:none;--bg:#16161e;--up:#1f2030;--line:#2a2b3d;--dim:#9499b3;--you:#4c1d95;--side:16px}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}[hidden]{display:none!important}
body{margin:0;background:var(--bg);color:#e2e8f0;font:16px/1.55 -apple-system,system-ui,sans-serif;-webkit-text-size-adjust:100%;
min-height:100dvh;display:flex;flex-direction:column;padding-inline:env(safe-area-inset-left) env(safe-area-inset-right)}main{flex:1}a{color:#93c5fd;text-decoration:none}small{font-weight:400;color:var(--dim)}
button{font:inherit;color:inherit;background:var(--line);border:0;border-radius:12px;padding:9px 16px;touch-action:manipulation}
button:active,.row:active{opacity:.6}input,textarea{font:inherit;color:inherit;background:var(--up);border:1px solid #3b3d57;border-radius:12px;outline:0}
header,.top{position:sticky;top:0;z-index:1;background:var(--bg);padding:calc(8px + env(safe-area-inset-top)) 16px 8px}
.top{display:flex;align-items:center;gap:12px}#find{flex:1;min-width:0;padding:9px 14px;border-color:transparent;-webkit-appearance:none}
#live{font-size:13px;color:#4ade80;white-space:nowrap}#live::before{content:"";display:inline-block;width:7px;height:7px;margin-right:6px;border-radius:4px;background:currentColor}
#live.old{color:#fcd34d}
.row.run b+i::before,#pull::before{content:"";display:inline-block;width:9px;height:9px;border:2px solid;border-right-color:transparent;border-radius:50%}
#pull{height:0;overflow:hidden;display:grid;place-items:center;font-size:14px;color:var(--dim);transition:height .2s}#pull.drag{transition:none}
#pull::before{width:20px;height:20px;transform:rotate(var(--turn))}#pull.spin::before{animation:spin .8s linear infinite}
#pull.done::before{all:unset;content:"Updated"}@keyframes spin{to{transform:rotate(1turn)}}
#rows h2{font-size:13px;color:var(--dim);margin:0;padding:14px 16px 4px}#rows h2 button{background:none;padding:14px 0}
#rows:not(.all,.found) .other{display:none}
.row{display:grid;grid-template-columns:1fr auto;gap:1px 12px;padding:9px 16px 10px 28px;border-bottom:1px solid #22232f;color:inherit;position:relative}
.row b,.row span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.row b{font-weight:400}.row.new b{font-weight:700}
.row i{font:12px/1.9 -apple-system,system-ui,sans-serif;color:var(--dim);text-align:right}
.row span{font-size:14px;color:var(--dim)}.row .asks,.row.new span{white-space:normal;display:-webkit-box;-webkit-box-orient:vertical;-webkit-line-clamp:2}
.row.new span{color:inherit}.row .asks,.row.new .asks{color:#fcd34d}
.row.new::before{content:"";position:absolute;left:10px;top:17px;width:10px;height:10px;border-radius:5px;background:#f87171}
.row.run b+i{color:#4ade80}.row.run b+i::before{margin-right:6px;animation:spin 1.2s linear infinite}
#head{display:flex;align-items:center;gap:4px;padding-inline:4px 10px;border-bottom:1px solid var(--line)}
.back{font-size:30px;line-height:44px;min-width:44px;text-align:center;color:inherit}.back[data-n]::after{content:attr(data-n);font-size:13px;
vertical-align:5px;background:#dc2626;border-radius:9px;padding:2px 6px;margin-left:4px}
h1{flex:1;min-width:0;margin:0;font-size:16px;line-height:1.35;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
h1 small{display:block;font-size:12px;overflow:hidden;text-overflow:ellipsis}.input h1 small{color:#fca5a5}.run h1 small{color:#86efac}
#eye{font:600 13px/1 ui-monospace,Menlo,monospace;padding:0 10px;min-width:44px;height:44px}#eye.on{background:#6d28d9}
.turn{margin:18px var(--side);overflow-wrap:anywhere;scroll-margin-top:calc(76px + env(safe-area-inset-top))}
.you{background:var(--you);width:fit-content;max-width:84%;margin-left:auto;padding:9px 14px;border-radius:16px}.waits{opacity:.65;white-space:pre-line}.peer{background:var(--up);color:var(--dim)}
.turn:not(.you)+.turn:not(.you){border-top:1px solid var(--line);padding-top:18px}
.folds:not(.open){max-height:9.6em;overflow:hidden;-webkit-mask-image:linear-gradient(#000 55%,#0003);mask-image:linear-gradient(#000 55%,#0003)}
.turn>:first-child{margin-top:0}.turn>:last-child{margin-bottom:0}p,pre,blockquote,.table{margin:.6em 0}
.turn h2,.turn h3,.turn h4{margin:1.2em 0 .4em;line-height:1.35}.turn h2{font-size:20px}.turn h3{font-size:18px}.turn h4{font-size:16px}
.li{margin:.3em 0;padding-left:1.4em;text-indent:-1.4em}.li>:first-child{display:inline-block;min-width:1.4em;text-indent:0;color:#a5b4fc}
blockquote{margin-inline:0;border-left:3px solid #4c4f72;padding-left:12px;color:#b4b9d0}
hr{border:0;border-top:1px solid #2f3146;margin:1.2em 0}pre,code{font-family:ui-monospace,Menlo,monospace}
pre{font-size:12px;line-height:1.4;background:#0e0e15;border-radius:10px;padding:10px 12px;white-space:pre;overflow-x:auto;overflow-wrap:normal}
code{font-size:.86em;background:var(--line);border-radius:5px;padding:.12em .35em;-webkit-box-decoration-break:clone;box-decoration-break:clone}
.table{overflow-x:auto}table{border-collapse:collapse;font-size:14px;line-height:1.4}th{background:var(--up)}
th,td{border:1px solid #34364d;padding:5px 9px;text-align:left;vertical-align:top;min-width:4.5em;max-width:16em;overflow-wrap:break-word}
#older{text-align:center;font-size:14px;margin:12px 0 0}#older a{display:block;padding:8px}
#busy{margin:18px var(--side);color:#86efac;font-size:14px;animation:busy 1.6s ease-in-out infinite alternate}@keyframes busy{to{opacity:.35}}
#menu{margin:18px calc(var(--side) - 4px);padding:14px;background:var(--up);border:1px solid #4c4f72;border-radius:16px}
.ask{margin:0 0 12px;white-space:pre-wrap;overflow-wrap:anywhere}#menu button{display:block;width:100%;text-align:left;margin-top:8px;position:relative}
#menu button:has(i){padding-left:38px}#menu i{position:absolute;left:16px;font-style:normal;color:#a5b4fc}
#menu small{display:block;font-size:13px;line-height:1.4}#menu .plain{background:none;color:#93c5fd;text-align:center}#menu :disabled{opacity:.5}#menu.sent{opacity:.5;pointer-events:none}
#before,#screen{container-type:inline-size}.turn:has(>.fit),#screen{margin-inline:4px}
.fit{font:min(12px,calc((100cqw - 8px)/var(--columns)/.603))/1.15 Menlo,monospace;padding:8px 4px}.fit span{padding-block:.05em}#screen{margin-block:18px}#screen button{margin-left:8px}
footer{position:sticky;bottom:0;background:var(--bg);border-top:1px solid var(--line);padding:8px calc(var(--side) - 4px) calc(8px + env(safe-area-inset-bottom))}
#note{margin:0 4px 8px;font-size:14px;color:#fca5a5}#note:empty{display:none}
#down{position:absolute;right:14px;bottom:calc(100% + 12px);min-width:44px;max-width:calc(100% - 28px);max-height:66px;overflow:hidden;padding:9px 14px;
border-radius:22px;border:1px solid #4c4f72;background:var(--up);text-align:left;line-height:1.5}
#down.new{background:#6d28d9}#off{position:fixed;z-index:2;left:0;right:0;top:calc(64px + env(safe-area-inset-top));margin:auto;width:fit-content;padding:5px 14px;
font-size:14px;border-radius:14px;background:#7f1d1d}
#quick{display:flex;gap:8px;margin-bottom:8px}#quick button{padding:0 16px;height:40px;font-size:15px;border-radius:20px}@media(max-height:500px){#quick{display:none}}
footer.run #quick,footer.menu #quick,main:has(.waits)+footer #quick,footer:has(textarea:focus,:disabled) #quick,footer:has(textarea:not(:placeholder-shown)) #quick{display:none}
form{display:flex;align-items:end;gap:8px}textarea{flex:1;min-width:0;padding:9px 14px;border-radius:22px;resize:none;field-sizing:content;max-height:36dvh}
form button{width:44px;height:44px;padding:0;border-radius:22px;background:#6d28d9;font-size:20px}#add{background:var(--line)}textarea:placeholder-shown+button,textarea+:disabled{opacity:.4}
@media(min-width:1000px){:root{--side:max(16px,50% - 380px)}body{padding-left:calc(340px + env(safe-area-inset-left))}aside[hidden]{display:block!important}
aside{position:fixed;top:0;bottom:0;left:env(safe-area-inset-left);width:340px;padding-bottom:env(safe-area-inset-bottom);overflow-y:auto;overscroll-behavior:contain;border-right:1px solid var(--line)}
.row.here{background:var(--up)}.back{display:none}#head{padding-left:16px}
#pane:empty{display:grid!important;height:90dvh;place-content:center;color:var(--dim)}#pane:empty::before{content:"Pick a pane"}}
@media(prefers-reduced-motion:reduce){*,::before{animation-duration:4s!important}}"""


# One page for both views: the list keeps its place while a pane is open, and what was shown once shows again at once.
# A redirect means that the page has to load anew: a login in front of the server (Cloudflare Access) ran out, or the server is a
# newer version than the page, which may stay open for days. ask() then reloads it. What you write for a pane stays in storage until the Mac has it, so it is back afterwards.
WEB_JS = r"""
const $ = s => document.querySelector(s), all = s => [...document.querySelectorAll(s)], root = location.pathname.match(/^\/[^/]+\//)[0];
const [side, rows, pane, foot, form, box, find, down, live, puller] = ['aside', '#rows', '#pane', 'footer', 'form', 'textarea', '#find', '#down', '#live', '#pull'].map($);
const wide = matchMedia('(min-width:1000px)'); // an iPad on its side, a laptop: the list stays beside the pane and scrolls by itself
const views = {}, here = () => location.pathname.slice(root.length), view = path => views[path ?? here()] ??= {};
// What shows of the page. On iOS 27 a page goes past its end while the keyboard is up, by as much as Safari's bar is high: that stayed blank under the
// box. From there Safari tells only what is left of the page, so that is no news, and the page comes back. No keyboard is as low as that bar
let free = 0; box.onblur = () => { free = 0 };
const shows = () => free || innerHeight, left = () => document.body.scrollHeight - scrollY;
const bottom = () => scrollTo(0, document.body.scrollHeight - shows()), atEnd = () => left() < shows() + 80;
if (CSS.supports('-webkit-touch-callout', 'none')) visualViewport.addEventListener('resize', () => { // Safari on iOS, where scrollY is what shows
  const h = visualViewport.height, less = free - h;
  if (document.activeElement != box || Math.abs(less) < 2 || less > 0 && less < 120 && left() < h + 2) return;
  free = h; if (down.hidden) bottom();
});
document.addEventListener('scrollend', () => { if (left() < free - 1) bottom() });
const last = () => all('#pane .turn:not(:has(>.fit))').pop()?.was, question = () => $('#menu')?.dataset.ask, offers = () => [question(), !!$('[data-pick]:enabled'), !!$('#quick').offsetHeight].join(), note = text => { $('#note').textContent = text };
const sleep = ms => new Promise(r => setTimeout(r, ms));
let shown = here(), newAt = 0, beats = 0, misses = 0, lastY = 0, okAt = Date.now();

// Only the parts that changed are swapped. The others keep their element, and with it a selection, a sideways scroll, an open fold.
function patch(into, html) {
  const t = document.createElement('template'), stay = {}; t.innerHTML = html;
  const next = [...t.content.children], now = new Map(next.map(n => [n.id, n.was = n.outerHTML]));
  for (const e of [...into.children]) if (e.was && e.was == now.get(e.id)) stay[e.id] = e; else e.remove();
  let at = into.firstElementChild;
  for (const n of next) if (at && at == stay[n.id]) at = at.nextElementSibling; else into.insertBefore(stay[n.id] ?? n, at);
}
// And what you are looking at stays where it is, whatever comes or goes above it. Only the top of the list shows what is new there
function swap(into, html) {
  const own = into == rows && wide.matches, seen = [...into.children].map(e => [e, e.getBoundingClientRect()]).filter(([, r]) => r.bottom > 90 && r.top < innerHeight);
  patch(into, html);
  const [e, r] = seen.find(([e]) => e.isConnected) ?? []; if (e && (own ? side.scrollTop : scrollY || shown)) (own ? side : window).scrollBy(0, e.getBoundingClientRect().top - r.top);
}

// A new reply is read from its start, or from your message right before it, and a monitor from its top. That one says something new all the time
const land = () => {
  const turns = all('#pane .turn:not(#before)'), it = turns.pop(), you = turns.pop(), from = you?.matches('.you') ? you : it;
  $('#before .fit') ? scrollTo(0, 0) : from && !$('#menu, #screen') ? from.scrollIntoView() : bottom();
};

function draw() {
  const v = view(); if (!shown) return swap(rows, v.html), filter();
  const end = atEnd(), was = last(), asked = question(), offered = offers();
  swap(pane, v.html); badge();
  const head = $('#head'), now = $('#menu'), moved = last() != was; v.from = +head.dataset.from; v.total = +head.dataset.total;
  foot.className = head.className + (now ? ' menu' : ''); form.hidden = $('#quick').hidden = !('types' in head.dataset);
  box.placeholder = $('[data-pick]:enabled') ? 'Or type an answer' : 'Message'; document.title = $('h1').firstChild.textContent;
  if (offers() != offered) newAt = Date.now(); // buttons came up, maybe under a finger on its way elsewhere
  if (v.land || moved && (end || v.fresh)) land(); else if (end) bottom();
  if ((moved || now && question() != asked) && !v.land && !atEnd()) down.classList.add('new');
  v.land = 0; down.hidden = atEnd(); down.textContent = '↓ ' + (head.dataset.asks ?? ''); // with the question that waits there
  if ('bell' in head.dataset && !now && !document.hidden) load({seen: 1}).then(() => load(0, '')); // a menu is not answered by looking at it
}

const badge = () => { const me = 'r' + shown.slice(2), n = all('.row.new').filter(r => r.id != me).length, b = $('.back'); for (const r of all('.row')) r.classList.toggle('here', r.id == me); if (b) n ? b.dataset.n = n : delete b.dataset.n };

async function ask(url, o) {
  const wait = o.method ? 20000 : 8000 * Math.min(misses + 1, 3); // longer after each miss: a Mac at its limits may need more than 8 s
  let r; try {
    r = await fetch(url, {redirect: 'manual', signal: AbortSignal.timeout(wait), ...o});
    if (r.type == 'opaqueredirect') { location.reload(); await new Promise(() => 0) }
    r = r.headers.has('X-Tag') && {code: r.status, text: await r.text(), tag: r.headers.get('X-Tag')}; // anything else is not the Mac
  } catch { r = 0 }
  misses = r ? 0 : misses + 1; if (r) okAt = Date.now(); clock(); $('#off').hidden = misses < 2; return r;
}
// The list keeps itself up to date and says so, or how old it is: on a busy Mac or a bad network an answer takes its time
const clock = () => { const s = Math.round((Date.now() - okAt) / 1000), old = s > 6 || misses > 1; live.className = old ? 'old' : ''; live.textContent = !old ? 'Live' : s < 60 ? s + 's ago' : Math.round(s / 60) + 'm ago' };
setInterval(clock, 1000);

// Says what went wrong where you are now, even if that is no longer the pane it went wrong in
const fail = (path, text) => {
  if (path == shown) note(text); else alert(`${document.getElementById('r' + path.slice(2))?.querySelector('b').textContent}: ${text}`);
  return false;
};

// Every answer is a whole view, so one that comes after a newer one is dropped. True once the Mac has done what was asked. What is
// asked has a number: on a bad network a browser sends it again by itself, and so may you, but the Mac does it once.
const number = () => Math.random().toString(36).slice(2);
async function load(post, path = shown, from = view(path).from) {
  const v = view(path), n = v.asked = (v.asked ?? 0) + 1, q = new URLSearchParams({...from >= 0 && {from}, ...v.screen && {screen: 1}});
  v.flying = (v.flying ?? 0) + 1;
  const r = await ask(root + path + '?' + q, {headers: {'X-Have': v.tag ?? '', 'X-Page': document.body.dataset.page}, ...post && {method: 'POST', body: new URLSearchParams({id: number(), ...post})}});
  v.flying--;
  if (!r) return !!post && !post.seen && fail(path, !navigator.onLine ? 'Not sent: no network.' : 'No answer from the Mac. '
    + (post.text ? 'Send it again: it will not go out twice.' : 'Look at the pane before you tap again.'));
  if (r.code > 400) return (post || path == shown) && fail(path, r.code == 404 ? 'This pane is closed.' : r.text);
  if (r.code == 200 && n > (v.done ?? 0) && (post || !v.sends)) {
    v.done = n; v.html = r.text; v.tag = r.tag;
    if (path == shown) draw(); else if (!path) swap(rows, v.html), filter(), badge();
  }
  if (path == shown) v.fresh = 0;
  return true;
}

function show() {
  const old = view(shown); old.y = atEnd() ? 1e9 : scrollY; old.last = last();
  shown = here(); newAt = Date.now(); lastY = 0; const v = view(), row = document.getElementById('r' + shown.slice(2));
  side.hidden = !!shown; pane.hidden = foot.hidden = !shown; note(''); box.value = localStorage[shown] ?? ''; resume(); adding(); down.classList.remove('new');
  if (!shown) document.title = 'Agents', pane.replaceChildren(), scrollTo(0, v.y ?? 0);
  else {
    pane.innerHTML = '<header id="head"><a class="back" href="../">‹</a><h1></h1></header><p class="turn"></p><p id="busy">Loading</p>';
    $('h1').textContent = row?.querySelector('b').textContent ?? ''; $('.turn').textContent = row?.querySelector('span').textContent ?? '';
    v.fresh = 1; v.land = 0; down.hidden = true; foot.className = ''; form.hidden = $('#quick').hidden = !row || !('types' in row.dataset);
    if (v.html) { draw(); v.last == last() ? scrollTo(0, v.y) : land() } else v.land = 1;
  }
  badge();
  if (!v.flying) load();
}
// Beside the list one pane takes the place of another, so that back leads to the list once you turn the iPad upright
const go = path => { shown && wide.matches ? history.replaceState(history.state, '', root + path) : history.pushState({in: 1}, '', root + path); show() };

async function climb() {
  const v = view(); if (v.climbs || !(v.from > 0)) return;
  const a = $('#older a'), was = a.textContent; v.climbs = 1; a.textContent = 'Loading…';
  await load(0, shown, Math.max(0, v.from - MORE)); a.textContent = was; v.climbs = 0;
}
const filter = () => {
  const words = find.value.toLowerCase().split(/\s+/);
  for (const r of all('.row')) r.hidden = !words.every(w => r.textContent.toLowerCase().includes(w));
  for (const h of all('#rows h2')) h.hidden = !!find.value;
  rows.classList.toggle('found', !!find.value);
};

const store = (key, text) => text ? localStorage[key] = text : delete localStorage[key];
const keep = (text, path = shown) => { store(path, text); if (path == shown && box.value != text) box.value = text };
box.oninput = () => { store(shown, box.value); store('tried ' + shown); if (free && down.hidden) bottom() }; // what you write anew is a new message, even if it reads the same
// A text on its way is stored apart, with its number: in the box, too, it would go out twice. Puts back what did not make it
const unsent = path => {
  const [text, id] = JSON.parse(localStorage['sending ' + path] ?? '[]'), since = localStorage[path]; if (!text) return false;
  store('sending ' + path); store('tried ' + path, JSON.stringify([text, id])); keep(text + (since ? '\n' + since : ''), path); return true;
};
// The page may have been closed, or killed by the phone, in the middle of a send
const resume = () => { if (!view().sends && unsent(shown)) note('This was on its way when the page closed. Send it again: it will not go out twice.') };
async function send(text, more) {
  const path = shown, v = view(); if (!text.trim() || v.sends) return;
  const b = document.createElement('div'); b.className = 'turn you waits'; b.textContent = text; pane.insertBefore(b, $('#busy, #menu, #screen'));
  const [tried, last] = JSON.parse(localStorage['tried ' + path] ?? '[]'), id = tried == text ? last : number();
  v.sends = 1; store('sending ' + path, JSON.stringify([text, id])); keep(''); box.blur(); note(''); bottom();
  const sent = await load({text, id, ...more}, path); v.sends = 0;
  if (sent) store('sending ' + path), store('tried ' + path), load(0, ''); else b.remove(), unsent(path), load(0, path); // the list you go back to has it on top
}
form.onsubmit = e => { e.preventDefault(); send(box.value) };
// On a real keyboard Enter sends, as in the agents themselves, and you type on; Shift+Enter is a new line. Return on the glass stays one: that
// keyboard sends the same codes, but takes half of the page. The Enter that ends a word in Pinyin has another code.
// shortcut: one that floats over the page takes nothing of it, and counts as a real one; ask for a modifier if that ever bites
box.onkeydown = e => {
  if (e.keyCode != 13 || e.isComposing || e.shiftKey || e.altKey || Math.max(free, visualViewport.height) < document.documentElement.clientHeight - 150) return;
  e.preventDefault(); $('textarea+button').click(); box.focus();
};
// A picture goes to the Mac once it is chosen, and the message, which waits for it, names it by its path there. It goes as a JPEG of up to
// 4 megapixels: quick to send, never a HEIC, which not every agent reads, and without the place where it was taken
const adding = () => { const on = !!view().adds; $('#add').textContent = on ? '…' : '＋'; for (const b of all('form button')) b.disabled = on };
$('#file').onchange = async e => {
  const path = shown, v = view(); v.adds = 1; adding(); note('');
  try {
    for (const file of [...e.target.files]) {
      const pic = await createImageBitmap(file), k = Math.min(1, Math.sqrt(4e6 / pic.width / pic.height)), c = new OffscreenCanvas(pic.width * k, pic.height * k), to = c.getContext('2d');
      to.fillStyle = '#fff'; to.fillRect(0, 0, c.width, c.height); to.drawImage(pic, 0, 0, c.width, c.height); // a clear background would turn black
      const r = await ask(root, {method: 'POST', body: await c.convertToBlob({type: 'image/jpeg', quality: .85}), signal: AbortSignal.timeout(60000)});
      if (r.code != 200) throw 0;
      keep((localStorage[path] ?? '').replace(/\S$/, '$&\n') + r.text + '\n', path);
    }
  } catch { fail(path, 'Picture not added. Try again.') }
  v.adds = 0; adding();
};
document.addEventListener('click', e => {
  const t = e.target.closest('a, button, .folds'), v = view(), d = t?.dataset; if (!t || e.metaKey || e.ctrlKey) return;
  if ((d.say || d.pick || d.walk) && Date.now() - newAt < 500) return; // too soon to be meant
  if (t.matches('.row, .back') || t.closest('#older')) e.preventDefault();
  if (t.matches('.row')) go(t.getAttribute('href'));
  else if (t.matches('.back')) history.state?.in ? history.back() : go('');
  else if (t.closest('#older')) climb();
  else if (t.matches('.folds')) getSelection().isCollapsed && t.classList.toggle('open');
  else if (t == down) bottom();
  else if (t.id == 'eye') { if ((v.screen = !v.screen)) v.read = scrollY; load().then(() => v.screen ? bottom() : scrollTo(0, v.read)) }
  else if (d.say) send(d.say, {last: $('#head').dataset.last});
  else if (t.id == 'add') $('#file').value = '', $('#file').click();
  else if (d.all) rows.classList.toggle('all');
  else if (d.key) load({key: d.key});
  else if (d.pick || d.walk || d.aside) {
    if (/^(\[.\] )?(Type|Tell|Write)/.test(d.name)) box.focus();
    $('#menu').classList.add('sent'); load(d.walk ? {walk: 1} : d.aside ? {aside: 1} : {pick: d.pick, name: d.name, ask: question()}).then(() => $('#menu')?.classList.remove('sent'));
  }
});
// Pulling the list down asks the Mac at once. News would come by itself within 3 s, but the hand that asks wants an answer
let pulled = 0, startY = 0;
const pull = (px, state = '') => { puller.className = state; puller.style.height = px + 'px'; puller.style.setProperty('--turn', px * 6 + 'deg') };
addEventListener('touchstart', e => { startY = (wide.matches ? side.scrollTop <= 0 : !shown && scrollY <= 0) && !puller.className && e.touches.length == 1 ? e.touches[0].clientY : 0; pulled = 0 }, {passive: true});
side.addEventListener('touchmove', e => {
  if (!startY) return;
  pulled = e.touches[0].clientY - startY;
  if (pulled <= 0 && !puller.className || !e.cancelable) startY = 0; else { e.preventDefault(); pull(Math.max(0, Math.min(pulled, 160)) / 2, 'drag') }
}, {passive: false});
const letGo = async () => {
  if (!startY) return; startY = 0; if (pulled < 100) return pull(0);
  pull(44, 'spin'); const [ok] = await Promise.all([load(0, ''), sleep(500)]); if (ok) pull(44, 'done'), await sleep(700); pull(0);
};
addEventListener('touchend', letGo); addEventListener('touchcancel', letGo);
document.addEventListener('pointerdown', e => { const p = e.target.closest('.row')?.getAttribute('href'); if (p && !view(p).html && !view(p).flying) load(0, p) });
document.addEventListener('touchmove', () => { view().fresh = 0 }, {passive: true});
addEventListener('scroll', () => {
  const up = scrollY < lastY; lastY = scrollY; if (!shown) return;
  if (up && scrollY < innerHeight * 3) climb();
  if ((down.hidden = atEnd())) down.classList.remove('new');
}, {passive: true});
addEventListener('offline', () => { misses = 2; $('#off').hidden = false }); addEventListener('online', () => load());
addEventListener('popstate', show); find.oninput = () => { filter(); (wide.matches ? side : window).scrollTo(0, 0) };
setInterval(() => {
  const v = view(); if (document.hidden || !getSelection().isCollapsed) return;
  if (!v.flying) load(0, shown, atEnd() && v.total - v.from > 60 ? -1 : v.from);
  if (shown && (wide.matches || ++beats % 5 == 0) && !view('').flying) load(0, '');
}, 3000);
document.addEventListener('visibilitychange', () => document.hidden || load());

history.scrollRestoration = 'manual';
box.value = localStorage[shown] ?? ''; resume();
Object.assign(view(), {html: (shown ? pane : rows).innerHTML, tag: document.body.dataset.tag, land: 1});
for (const e of [...rows.children, ...pane.children]) e.was = e.outerHTML;
draw(); if (shown) load(0, '');
""".replace("MORE", str(WEB_MORE))
WEB_PAGE = f"{zlib.crc32((WEB_CSS + WEB_JS + str(WEB_REPLIES)).encode()):x}"  # tells a page of another version, see WEB_JS


def serve_web(port: int, rows: Callable[..., List[Dict[str, Any]]], dialogue: Callable[[Dict[str, Any]], str]) -> None:
    """Serve the phone view on loopback until killed. rows gives the CLI's own list, or one pane of it, dialogue a row's messages."""
    import hmac  # here, since every other command would load these in vain, for 20 ms each time
    import socket
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    secret, typing, listing, reading = web_secret(), threading.Lock(), threading.Lock(), threading.Lock()
    quotes: Dict[str, Tuple[Any, Tuple[str, str]]] = {}  # pane -> (when it last said something, its words on the list)
    waiting: Dict[str, List[Tuple[float, int, str]]] = {}  # pane -> texts sent from here: when, after how many messages, what
    walked: Dict[str, Tuple[str, List[List[Any]]]] = {}  # pane -> a question and all its options, once asked for
    done: List[str] = []  # numbers of the last requests that did something

    def words(row: Dict[str, Any], until: float) -> Tuple[str, str]:
        """Read again only after the pane said something. What this request has no time for, the next one reads."""
        pane, key = row["pane"].tmux_id, (row["order"], row["title"])
        if row["agent"] and quotes.get(pane, ("",))[0] != key and time.time() < until:
            quotes[pane] = key, web_words(dialogue(row))
        return quotes[pane][1] if pane in quotes and row["agent"] else ("", "")

    def still_waiting(at: str, said: List[Tuple[str, str]], works: bool) -> List[str]:
        """Texts sent from here that the dialogue does not hold yet: an agent at work takes them up later."""
        def bare(text: str) -> str:
            return re.sub(r"\[Image[ #\d]*\]|\s+", "", text)  # agents number their pictures
        waiting[at] = [(sent, after, text) for sent, after, text in waiting.get(at, []) if time.time() - sent < (3600 if works else 20)
                       and not any(bare(text) in bare(t) for who, t in said[after:] if who == "👤 YOU")]
        return [text for _, _, text in waiting[at]]

    class Page(BaseHTTPRequestHandler):
        def target(self) -> str:
            """"/" for the list, "%7" for a pane, "" for anything else, a wrong secret above all."""
            path, _, query = self.path.partition("?")
            m = re.fullmatch(r"/([^/]+)/(?:p/(\d+)(?:-(\d*))?)?", path)
            self.query = {k: v[0] for k, v in parse_qs(query).items()}
            if not m or not hmac.compare_digest(m[1].encode(), secret.encode()):
                return ""
            self.server_pid = m[3]
            return f"%{m[2]}" if m[2] else "/"

        def row(self, at: str) -> Dict[str, Any]:
            """The pane, {} if it is gone. After a restart of tmux another one has its %id."""
            return next((r for r in rows(at) if r["pane"].server == self.server_pid), {})

        def view(self, at: str) -> str:
            """The html of the list or of a pane, "" for a pane that is gone."""
            if at == "/":
                until = time.time() + 0.6
                listed = rows()
                return web_list(listed, lambda row: words(row, until), open_menus([r["pane"].tmux_id for r in listed if r["agent"]]))
            row = self.row(at)
            if row:
                text = dialogue(row)
                screen = tmux_text("capture-pane", "-p", "-S", "-60", "-t", at) if row["agent"] else ""
                menu = web_menu(screen)
                asked, options = walked.get(at, ("", []))
                if not menu or menu["id"] != asked or any(o not in options for o in menu["options"]):
                    walked.pop(at, None)
                elif menu["more"]:
                    menu.update(options=options, more=False)
                shown = web_screen(tmux_text("capture-pane", "-ep", "-t", at).rstrip("\n"), row["pane"].width) if self.query.get("screen") else ""
                start = self.query.get("from", "")
                return web_pane(row, text, int(start) if re.fullmatch(r"\d{1,7}", start) else -1,
                                still_waiting(at, web_said(text)[1], row["status"] == "⚡ run"), menu, shown)
            return ""

        def reply(self, code: int, body: str, kind: str = "text/plain", tag: str = "-", **headers: str) -> None:
            data = body.encode("utf-8", "replace")
            if len(data) > 1000 and "gzip" in self.headers.get("Accept-Encoding", ""):
                data, headers["Content-Encoding"] = gzip.compress(data, 5), "gzip"  # "no-transform" keeps Cloudflare from doing it
            self.send_response(code)
            for k, v in {"Content-Type": f"{kind}; charset=utf-8", "Content-Length": str(len(data)),
                         "Cache-Control": "no-store, no-transform",  # Cloudflare turns addresses into "[email protected]" without it
                         "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
                         "X-Tag": tag, **headers}.items():  # what comes without it, the script knows, is some proxy's own page
                self.send_header(k.replace("_", "-"), v)
            try:
                self.end_headers()
                self.wfile.write(data)
            except ConnectionError:  # the phone went to sleep or lost its network
                pass

        def gone(self) -> bool:
            """Whether the phone gave up waiting: then it has hung up."""
            try:
                return not self.connection.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT)
            except BlockingIOError:  # nothing to read, but still there
                return False
            except OSError:
                return True

        def reply_view(self, at: str) -> None:
            """The whole page, or for its script just the view: nothing at all if that has not changed."""
            have = self.headers.get("X-Have")
            if have is not None and self.command == "GET" and self.headers.get("X-Page") != WEB_PAGE:
                return self.reply(302, "", Location="./")
            with listing if at == "/" else reading:  # one at a time: on a Mac at its limits, tries given up on piled up and took what was left
                if self.gone():
                    return
                part = self.view(at)
            tag = f"{hash(part):x}"
            if not part and at != "/":  # the script says so; an address opened by hand leads to the list
                return self.reply(404, "Not found") if have is not None else self.reply(302, "", Location="../")
            if have is not None:
                return self.reply(200, part, "text/html", tag) if have != tag else self.reply(204, "")
            nonce = os.urandom(12).hex()  # only this script runs, whatever a dialogue holds
            quick = "".join(f'<button data-say="{word}">{word}</button>' for word in WEB_REPLIES)
            hide = ("", " hidden") if at == "/" else (" hidden", "")
            self.reply(200, '<!doctype html><html lang="en"><head><meta name="viewport" content="width=device-width,initial-scale=1,'
                       'viewport-fit=cover"><meta name="apple-mobile-web-app-capable" content="yes"><title>Agents</title>'
                       f'<style>{WEB_CSS}</style></head><body data-tag="{tag}" data-page="{WEB_PAGE}"><main>'
                       f'<aside{hide[0]}><div class="top"><input id="find" type="search" placeholder="Search" autocomplete="off"><span id="live">Live</span></div><div id="pull"></div>'
                       f'<div id="rows">{part if at == "/" else ""}</div></aside><div id="pane"{hide[1]}>{part if at != "/" else ""}</div></main>'
                       f'<footer{hide[1]}><button id="down" aria-label="Latest" hidden>↓</button><p id="note" role="status"></p>'
                       f'<div id="quick">{quick}</div><form><button type="button" id="add" aria-label="Add pictures">＋</button>'
                       '<input type="file" id="file" accept="image/*" multiple hidden><textarea rows="1" placeholder="Message" aria-label="Message"></textarea>'
                       '<button aria-label="Send">↑</button></form></footer><p id="off" role="status" hidden>No connection to the Mac</p>'
                       f'<script nonce="{nonce}">{WEB_JS}</script></body></html>',
                       "text/html", tag, Content_Security_Policy=f"default-src 'none'; style-src 'unsafe-inline'; "
                       f"script-src 'nonce-{nonce}'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")

        def do_GET(self) -> None:
            at = self.target()
            self.reply_view(at) if at else self.reply(404, "Not found")

        def do_POST(self) -> None:
            at = self.target()
            size = int(self.headers.get("Content-Length") or 0)
            if at == "/" and size < 5_000_000:
                return self.keep_picture(self.rfile.read(size), size)
            if at in ("", "/") or size > 200_000:
                return self.reply(404, "Not found")
            form = {k: v[0] for k, v in parse_qs(self.rfile.read(size).decode("utf-8", "replace")).items()}
            with typing:  # what two requests type must not mix
                refused = self.act(at, form)
                if refused:
                    return self.reply(409, refused)
                done[:] = [*done[-99:], form.get("id", "")]
            self.reply_view(at)

        def keep_picture(self, data: bytes, size: int) -> None:
            """Save a picture for a message, and say where."""
            if len(data) < size or not data.startswith(b"\xff\xd8\xff"):  # cut off on its way, or no JPEG
                return self.reply(400, "Not a picture")
            path = f"/tmp/phone-{os.urandom(4).hex()}.jpg"
            with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
                f.write(data)
            self.reply(200, path)

        def act(self, at: str, form: Dict[str, str]) -> str:
            """Do to a pane what the phone asks. Returns why not, if so."""
            if form.get("id") in done:  # sent again because its answer got lost
                return ""
            row = self.row(at)
            if not row:
                return "Not sent: this pane is closed."
            if "seen" in form:  # reading a reply here answers its alert, as going to the pane does
                handle_clear(at)
                return ""
            if not reads_keys(row):
                return "Not sent: no agent is running in this pane."
            tmux_text("copy-mode", "-q", "-t", at)  # scrolled back on the Mac, the pane would take Enter for itself: the text stayed unsent
            text, screen = form.get("text", "").replace("\r\n", "\n"), tmux_text("capture-pane", "-p", "-t", at)
            if form.get("key") in WEB_KEYS:
                tmux_text("send-keys", "-t", at, form["key"])
            elif "walk" in form:
                walked[at] = read_menu(at).get("id", ""), all_options(at)
                return ""
            elif "aside" in form:
                if web_menu(screen).get("draft"):  # a second tap would bring it back
                    tmux_text("send-keys", "-t", at, "C-s")
                    for _ in range(40):  # the menu takes keys 0.7 s later
                        time.sleep(0.1)
                        if read_menu(at):
                            break
                return ""
            elif form.get("pick", "").isdigit():
                walked.pop(at, None)
                if not pick(at, form.get("ask", ""), int(form["pick"]), form.get("name", "")):
                    return "Not chosen: it asks something else now, or did not react. Look again."
            elif text.strip():
                lines = int(row["pane"].height or 99)
                if lines < WEB_LINES.get(row["agent"], 0):  # typed all the same, it would pile up in there with every new try
                    return (f"Not sent: this pane is only {lines} lines high on the Mac, too low for its agent to show an input box. Make it "
                            "higher there, then send it again.")
                said = web_said(dialogue(row))[1]
                if form.get("last", web_last(said)) != web_last(said):
                    return "Not sent: it has said something new. Look again."
                if not type_text(at, text):
                    return ("Not sent: the text did not show in the input box. The agent may be asking something, or the text is still on "
                            "its way there: look at its terminal (>_) before you send it again.")
                waiting.setdefault(at, []).append((time.time(), len(said), WEB_PICTURE.sub("[Image] ", text)))
            else:
                return "Nothing to send."
            for _ in range(10):  # the view that goes back shows what this did
                time.sleep(0.05)
                if tmux_text("capture-pane", "-p", "-t", at) != screen:
                    time.sleep(0.05)
                    break
            return ""

        def log_message(self, *args: Any) -> None:  # the path holds the secret
            pass

    # Every log is read whole once, seconds in all: do it now, so that the first list does not wait for it
    threading.Thread(target=lambda: [words(row, time.time() + 60) for row in rows()], daemon=True).start()
    server = ThreadingHTTPServer(("127.0.0.1", port), Page)
    print(f"http://127.0.0.1:{server.server_port}/{secret}/", flush=True)
    server.serve_forever()
