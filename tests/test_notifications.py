"""Regression tests for pane ownership resolution and notification suppression."""

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch, MagicMock

from tmux_agent_switcher.notifications.context import (
    resolve_agent_pane,
    get_pane_processes,
    resolve_client_context,
    resolve_notification_context,
)
from tmux_agent_switcher.notifications.gateway import handle_notify, handle_clear


class TestPaneContextResolution(unittest.TestCase):
    def setUp(self):
        self.current = {
            "pane": "%45",
            "location": "misc:1.3",
            "pid": "100",
            "pane_tty": "/dev/test-current",
            "cwd": "/project",
            "title": "⠋ [Tmux] | project",
        }
        self.other = {
            "pane": "%42",
            "location": "misc:3.4",
            "pid": "300",
            "pane_tty": "/dev/test-other",
            "cwd": "/other",
            "title": "[GPU] | other",
        }
        self.live = [self.current, self.other]
        self.procs = {
            "100": ("1", "test-current", "zsh"),
            "200": ("100", "test-current", "node /bin/codex resume"),
            "201": ("200", "test-current", "/bin/codex resume"),
            "300": ("1", "test-other", "zsh"),
            "400": ("300", "test-other", "/bin/codex resume"),
        }
        self.meta = {"name": "[Tmux]", "cwd": "/project", "source": "cli"}
        self.payload = {"session_id": "root-thread", "hook_event_name": "Stop"}

    def resolve(self, **kw):
        return resolve_agent_pane("Codex", self.payload, self.live, self.procs, self.meta, **kw)

    def test_closed_daemon_pane_is_replaced_by_live_session(self):
        res = self.resolve(inherited="%19")
        self.assertIsNotNone(res)
        self.assertEqual(res["pane"], "%45")
        res_empty = self.resolve(inherited="")
        self.assertIsNotNone(res_empty)
        self.assertEqual(res_empty["pane"], "%45")

    def test_reused_pane_and_bad_tag_on_another_agent_are_not_ownership(self):
        wrong = dict(self.other, pane="%19", pid="500", title="AGY", cwd="/project", codex_session_id="root-thread")
        self.live.append(wrong)
        self.procs["500"] = ("1", "test-other", "/bin/agy")
        res = self.resolve(inherited="%19")
        self.assertIsNotNone(res)
        self.assertEqual(res["pane"], "%45")

    def test_duplicate_title_is_ambiguous_even_with_old_resume_argv(self):
        self.live.append(dict(self.current, pane="%99", pid="900", pane_tty="/dev/test-third"))
        self.procs["900"] = ("1", "test-third", "/bin/codex resume")
        self.assertIsNone(self.resolve(inherited="%19"))
        self.procs["201"] = ("200", "test-current", "/bin/codex resume root-thread")
        self.assertIsNone(self.resolve())

    def test_changed_thread_and_non_cli_thread_do_not_use_old_context(self):
        self.current["title"] = "[Another conversation] | project"
        self.procs["201"] = ("200", "test-current", "/bin/codex resume root-thread")
        self.assertIsNone(self.resolve(inherited="%45"))
        self.meta["source"] = "exec"
        self.assertIsNone(self.resolve(inherited="%45"))

    def test_thread_resumed_from_another_client_still_finds_its_pane(self):
        # source is where the thread was created: one started in VS Code and resumed in this pane is this pane's
        self.meta["source"] = "vscode"
        self.assertEqual(self.resolve()["pane"], "%45")
        self.meta["source"] = '{"subagent":{"other":"guardian"}}'
        self.assertIsNone(self.resolve())

    def test_non_interactive_codex_and_wrong_tty_are_not_clients(self):
        self.procs["200"] = ("100", "test-current", "/bin/codex review")
        self.procs["201"] = ("200", "other-tty", "/bin/codex resume")
        self.assertIsNone(self.resolve(inherited="%45"))

    def test_explicit_target_must_exist(self):
        self.assertIsNone(self.resolve(explicit="%19"))
        res = self.resolve(explicit="misc:3.4")
        self.assertIsNotNone(res)
        self.assertEqual(res["pane"], "%42")

    def test_agy_alert_goes_to_the_pane_its_hook_runs_in(self):
        # agy runs its Stop hook itself: $TMUX_PANE is its pane, untagged or with %42 still tagged from a switch
        payload = {"conversationId": "conv-1", "hookEventName": "Stop"}
        with patch("tmux_agent_switcher.notifications.context._tmux_cmd", return_value="%45\t\n%42\tconv-1\n"):
            self.assertEqual(resolve_agent_pane("AGY", payload, self.live, {}, {}, inherited="%45")["pane"], "%45")
            self.assertEqual(resolve_agent_pane("AGY", payload, self.live, {}, {}, inherited="")["pane"], "%42")

    def test_process_lookup_is_bounded_to_candidate_ttys(self):
        with patch("tmux_agent_switcher.notifications.context._tmux_cmd", return_value="100 1 test-current zsh\n") as run:
            result = get_pane_processes([self.current])
        self.assertEqual(result["100"], ("1", "test-current", "zsh"))
        self.assertEqual(run.call_args[0][0], ["ps", "-t", "test-current", "-o", "pid=,ppid=,tty=,command="])

    def test_only_focused_client_viewing_this_pane_suppresses(self):
        focused = [["%45", "/dev/client", "attached,focused,UTF-8", "misc"]]
        self.assertTrue(resolve_client_context(self.current, focused)["focused"])
        self.assertFalse(resolve_client_context(self.other, focused)["focused"])
        self.assertFalse(resolve_client_context(self.current, [["%45", "/dev/client", "attached,UTF-8", "misc"]])["focused"])
        self.assertEqual(resolve_client_context(None, focused)["location"], "")

    def test_background_remote_pane_uses_only_its_own_session_client(self):
        clients = [["%45", "/dev/client", "attached,focused,UTF-8", "misc"]]
        result = resolve_client_context(self.other, clients)
        self.assertFalse(result["focused"])
        self.assertEqual(result["client_tty"], "/dev/client")
        self.assertEqual(resolve_client_context(self.other, clients + [["%9", "/dev/second", "attached", "misc"]])["client_tty"], "")

    def test_main_tags_resolved_client_instead_of_daemon_pane(self):
        calls = []
        def fake_tmux_cmd(args, timeout=0.5):
            calls.append(args)
            if args[1] == "list-clients":
                return "%45\t/dev/client\tattached,focused,UTF-8\tmisc\n"
            return ""

        with patch("tmux_agent_switcher.notifications.context._tmux_cmd", side_effect=fake_tmux_cmd), \
             patch("tmux_agent_switcher.notifications.context.list_context_panes", return_value=self.live), \
             patch("tmux_agent_switcher.notifications.context.get_pane_processes", return_value=self.procs), \
             patch("tmux_agent_switcher.notifications.context.get_codex_thread_metadata", return_value=self.meta), \
             patch.dict(os.environ, {"TMUX_PANE": "%19"}):
            ctx = resolve_notification_context("Codex", self.payload, tag_session=True)

        self.assertEqual(ctx["pane"], "%45")
        self.assertIn(["tmux", "set-option", "-p", "-t", "%45", "@codex-session-id", "root-thread"], calls)
        self.assertFalse(any("%19" in call for call in calls))

    def test_each_client_env_tells_remote_from_local_and_its_app(self):
        # The hook's env shows how the server started (here from Terminal); only a client's own env shows where it sits
        envs = {"11": "tmux a TERM_PROGRAM=ghostty __CFBundleIdentifier=com.mitchellh.ghostty",
                "22": "tmux a SSH_CONNECTION=10.0.0.2 50000 10.0.0.1 22 __CFBundleIdentifier=com.apple.Terminal"}
        def fake_tmux_cmd(args, timeout=0.5):
            if args[1] == "list-clients":
                return "%45\t/dev/local\tattached\tmisc\t11\txterm-ghostty\n%42\t/dev/remote\tattached\tmisc\t22\txterm-256color\n"
            return envs.get(args[-1], "") if args[0] == "ps" else ""

        with patch("tmux_agent_switcher.notifications.context._tmux_cmd", side_effect=fake_tmux_cmd), \
             patch("tmux_agent_switcher.notifications.context.list_context_panes", return_value=self.live):
            ctx = resolve_notification_context("Claude", {}, target_pane="%45", tag_session=False)

        self.assertEqual(ctx["remote_clients"], [("/dev/remote", "xterm-256color")])
        self.assertEqual(ctx["local_clients"], [("/dev/local", "com.mitchellh.ghostty")])


class TestNotificationGatewayRegression(unittest.TestCase):
    def setUp(self):
        self.tmux_calls = []
        self.popen_calls = []
        self.popen_input = []
        # osascript unless a test installs terminal-notifier: the machine running the tests must not pick the path
        which = patch("tmux_agent_switcher.notifications.gateway.shutil.which", return_value=None)
        which.start()
        self.addCleanup(which.stop)

    def _mock_run(self, cmd, *args, **kwargs):
        self.tmux_calls.append(cmd)
        m = MagicMock()
        m.stdout = ""
        m.returncode = 0
        return m

    def _mock_popen(self, cmd, *args, **kwargs):
        self.popen_calls.append(cmd)
        m = MagicMock()
        m.stdin.write.side_effect = lambda data: self.popen_input.append(data.decode("utf-8"))
        return m

    def test_focused_session_emits_no_banner_or_attention_marker(self):
        mock_ctx = {"pane": "%45", "location": "misc:1.3", "focused": True, "pane_tty": "", "client_tty": ""}
        with patch("tmux_agent_switcher.notifications.gateway.resolve_notification_context", return_value=mock_ctx), \
             patch("tmux_agent_switcher.notifications.gateway._tmux_option", side_effect=lambda k, d: "all" if "notify" in k else "on"), \
             patch("subprocess.run", side_effect=self._mock_run), \
             patch("subprocess.Popen", side_effect=self._mock_popen):
            handle_notify("Codex", "Done", target_pane="%45", force=False)

        self.assertEqual(len(self.popen_calls), 0)
        self.assertFalse(any("pane-border-style" in cmd for cmd in self.tmux_calls))

    def test_background_session_notifies_and_marks_correct_pane(self):
        mock_ctx = {"pane": "%45", "location": "misc:1.3", "focused": False, "pane_tty": "", "client_tty": ""}
        with patch("tmux_agent_switcher.notifications.gateway.resolve_notification_context", return_value=mock_ctx), \
             patch("tmux_agent_switcher.notifications.gateway._tmux_option", side_effect=lambda k, d: "all" if "notify" in k else "on"), \
             patch("subprocess.run", side_effect=self._mock_run), \
             patch("subprocess.Popen", side_effect=self._mock_popen), \
             patch("platform.system", return_value="Darwin"):
            handle_notify("Codex", "Done", target_pane="%45", force=False)

        # Marked border on %45
        self.assertTrue(any("%45" in cmd and "fg=yellow" in cmd for cmd in self.tmux_calls))
        # Sent desktop banner mentioning Codex and misc:1.3
        self.assertEqual(len(self.popen_calls), 1)
        osascript_arg = self.popen_calls[0][2]
        self.assertIn("🔵 Codex", osascript_arg)
        self.assertIn("misc:1.3", osascript_arg)

    def test_banner_click_switches_a_local_client_to_the_pane(self):
        # osascript's banner belongs to Script Editor, which a click opens. terminal-notifier runs a command on click
        mock_ctx = {"pane": "%45", "location": "misc:1.3", "focused": False, "pane_tty": "", "client_tty": "/dev/fake-remote",
                    "remote_clients": [("/dev/fake-remote", "xterm-256color")],
                    "local_clients": [("/dev/fake-local", "com.mitchellh.ghostty")]}
        tools = {"terminal-notifier": "/opt/homebrew/bin/terminal-notifier", "tmux": "/opt/homebrew/bin/tmux"}
        with patch("tmux_agent_switcher.notifications.gateway.resolve_notification_context", return_value=mock_ctx), \
             patch("tmux_agent_switcher.notifications.gateway._tmux_option", side_effect=lambda k, d: "desktop" if "notify" in k else "on"), \
             patch("tmux_agent_switcher.notifications.gateway.shutil.which", side_effect=tools.get), \
             patch.dict(os.environ, {"TMUX": "/private/tmp/tmux-501/default,123,0"}), \
             patch("subprocess.run", side_effect=self._mock_run), \
             patch("subprocess.Popen", side_effect=self._mock_popen), \
             patch("platform.system", return_value="Darwin"):
            handle_notify("Codex", "(done)", target_pane="%45")

        args = self.popen_calls[0]
        self.assertEqual(args[0], tools["terminal-notifier"])
        # The pane's client is remote, so the click switches the local one and brings its app forward
        self.assertEqual(args[args.index("-execute") + 1],
                         "/opt/homebrew/bin/tmux -S /private/tmp/tmux-501/default switch-client -c /dev/fake-local -t %45")
        self.assertEqual(args[args.index("-activate") + 1], "com.mitchellh.ghostty")
        self.assertEqual(args[args.index("-group") + 1], "%45")  # a newer banner for the pane replaces this one
        self.assertEqual(self.popen_input, ["(done)"])  # as -message, "(done)" parses as a plist and shows nothing

    def test_a_terminal_that_takes_nothing_more_holds_up_no_alert(self):
        # behind an SSH client gone to sleep: every alert left two processes waiting for it, for hours
        awake, asleep = os.openpty(), os.openpty()
        os.set_blocking(asleep[1], False)
        with self.assertRaises(BlockingIOError):
            while True:
                os.write(asleep[1], b"x" * 1000)
        mock_ctx = {"pane": "%45", "location": "misc:1.3", "focused": False, "pane_tty": "", "client_tty": "",
                    "remote_clients": [(os.ttyname(pty[1]), "xterm-256color") for pty in (asleep, awake)]}
        with patch("tmux_agent_switcher.notifications.gateway.resolve_notification_context", return_value=mock_ctx), \
             patch("tmux_agent_switcher.notifications.gateway._tmux_option", side_effect=lambda k, d: "desktop" if "notify" in k else "on"), \
             patch("subprocess.run", side_effect=self._mock_run):
            alert = threading.Thread(target=handle_notify, args=("Codex", "Done", "%45"), daemon=True)
            alert.start()
            alert.join(5)
            waits = alert.is_alive()
            os.read(asleep[0], 100_000)  # lets it go on, if it does
            alert.join(5)
        self.assertFalse(waits)
        self.assertIn(b"\x1b]9;", os.read(awake[0], 1000))  # the next terminal still gets it
        for fd in (*awake, *asleep):
            os.close(fd)

    def test_reaching_the_pane_takes_its_banner_out_of_notification_center(self):
        with patch("tmux_agent_switcher.notifications.gateway.shutil.which", return_value="/opt/homebrew/bin/terminal-notifier"), \
             patch("subprocess.run", side_effect=self._mock_run), \
             patch("subprocess.Popen") as popen:
            handle_clear("%45")

        # stdin too: inheriting the hook job's socket would keep pane-focus-in waiting until terminal-notifier exits
        popen.assert_called_once_with(["/opt/homebrew/bin/terminal-notifier", "-remove", "%45"],
                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def test_border_and_flag_are_written_in_one_tmux_call(self):
        # pane-focus-in clears only a pane whose flag it sees: written apart, a timed-out flag write strands the border
        mock_ctx = {"pane": "%45", "location": "misc:1.3", "focused": False, "pane_tty": "", "client_tty": ""}
        with patch("tmux_agent_switcher.notifications.gateway.resolve_notification_context", return_value=mock_ctx), \
             patch("tmux_agent_switcher.notifications.gateway._tmux_option", side_effect=lambda k, d: "none" if "notify" in k else "on"), \
             patch("subprocess.run", side_effect=self._mock_run):
            handle_notify("Codex", "Done", target_pane="%45", force=False)
            handle_clear("%45")

        flag_calls = [cmd for cmd in self.tmux_calls if "@pane-needs-input" in cmd]
        self.assertEqual(len(flag_calls), 2)  # the mark, then the clear
        for cmd in flag_calls:
            self.assertIn("pane-border-style", cmd)
            self.assertIn("pane-active-border-style", cmd)
            self.assertEqual(cmd.count(";"), cmd.count("set") - 1)  # one command list: unseparated, tmux rejects the whole call
        self.assertFalse(any("pane-border-style" in cmd and "@pane-needs-input" not in cmd for cmd in self.tmux_calls))

    def test_unresolved_context_does_not_create_bogus_location_or_mark_wrong_pane(self):
        mock_ctx = {"pane": "", "location": "", "focused": False, "pane_tty": "", "client_tty": ""}
        with patch("tmux_agent_switcher.notifications.gateway.resolve_notification_context", return_value=mock_ctx), \
             patch("tmux_agent_switcher.notifications.gateway._tmux_option", side_effect=lambda k, d: "all" if "notify" in k else "on"), \
             patch("subprocess.run", side_effect=self._mock_run), \
             patch("subprocess.Popen", side_effect=self._mock_popen), \
             patch("platform.system", return_value="Darwin"):
            handle_notify("Codex", "Done", force=False)

        # No pane marked
        self.assertFalse(any("pane-border-style" in cmd for cmd in self.tmux_calls))
        # Sent desktop banner without ':.'
        self.assertEqual(len(self.popen_calls), 1)
        osascript_arg = self.popen_calls[0][2]
        self.assertNotIn(":.", osascript_arg)

    def test_headless_run_inside_a_pane_stays_silent(self):
        stop_payload = {
            "hook_event_name": "Stop",
            "session_id": "nested",
            "background_tasks": [],
            "last_assistant_message": "probe done"
        }
        with patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}), \
             patch("subprocess.run", side_effect=self._mock_run), \
             patch("subprocess.Popen", side_effect=self._mock_popen):
            handle_notify("Claude", "Done", stdin_data=json.dumps(stop_payload))

        self.assertEqual(len(self.tmux_calls), 0)
        self.assertEqual(len(self.popen_calls), 0)

    def test_only_busy_teammates_hold_stop_alert(self):
        # Teammates stay "running" in background_tasks after going idle. Only one put back to work holds the alert.
        idle = '<teammate-message teammate_id="{0}">\n{{"type":"idle_notification","from":"{0}"}}\n</teammate-message>'
        spawn = [{"type": "tool_use", "name": "Agent", "input": {"name": n, "description": "Plan " + n}} for n in "ab"]
        resend = [{"type": "tool_use", "name": "SendMessage", "input": {"to": "b", "message": "send the report"}}]
        stop = {"hook_event_name": "Stop", "background_tasks": [
            {"id": "t" + n, "type": "teammate", "status": "running", "description": "Plan " + n} for n in "ab"]}
        waits = []
        with tempfile.TemporaryDirectory() as tmp, \
             patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "cli", "AGENT_NOTIFY_SETTLE_S": "3", "AGENT_NOTIFY_HOLD_S": "1800"}), \
             patch("tmux_agent_switcher.notifications.gateway._dispatch_claude_settle_daemon",
                   side_effect=lambda mark, wait_s, payload, *a: waits.append(payload["hold_s"])):
            stop["transcript_path"] = os.path.join(tmp, "t.jsonl")
            for extra in ([], [("assistant", resend)]):
                turns = [("assistant", spawn), ("user", idle.format("a")), ("user", idle.format("b"))] + extra
                with open(stop["transcript_path"], "w") as f:
                    # Claude Code writes compact JSON lines
                    f.writelines(json.dumps({"type": r, "uuid": str(i), "message": {"content": c}}, separators=(",", ":")) + "\n" for i, (r, c) in enumerate(turns))
                handle_notify("Claude", stdin_data=json.dumps(stop))

        self.assertEqual(waits, [0.0, 1800.0])

    def test_watched_turn_end_leaves_nothing_to_alert_later(self):
        # A reply you watched arrive is seen, answered or not: nothing is held back to raise once you leave the pane
        with tempfile.TemporaryDirectory() as tmp, \
             patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "cli"}), \
             patch("tmux_agent_switcher.notifications.gateway.resolve_notification_context",
                   return_value={"pane": "%45", "location": "misc:1.3", "focused": True, "pane_tty": "", "client_tty": ""}), \
             patch("tmux_agent_switcher.notifications.gateway._tmux_option", side_effect=lambda k, d: "all" if "notify" in k else "on"), \
             patch("subprocess.run", side_effect=self._mock_run), \
             patch("subprocess.Popen", side_effect=self._mock_popen):
            stop = {"hook_event_name": "Stop", "settled": True, "transcript_path": os.path.join(tmp, "t.jsonl"), "last_assistant_message": "Done"}
            with open(stop["transcript_path"], "w") as f:
                f.write('{"type":"user","uuid":"1"}\n{"type":"assistant","uuid":"2"}\n')
            handle_notify("Claude", stdin_data=json.dumps(stop))

        self.assertEqual(self.tmux_calls, [])  # no border, and no pane option to raise one from later
        self.assertEqual(self.popen_calls, [])

    def test_watched_turn_end_holds_nothing_for_later(self):
        # Background work holds a turn's alert for Claude to wake. Checking focus only once the hold ran out raised
        # a banner for a reply read 30 minutes before; the settle's check decides instead
        dispatched = []
        with tempfile.TemporaryDirectory() as tmp, \
             patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "cli"}), \
             patch("tmux_agent_switcher.notifications.gateway._tmux_option", side_effect=lambda k, d: "all" if "notify" in k else "on"), \
             patch("tmux_agent_switcher.notifications.gateway._dispatch_claude_settle_daemon",
                   side_effect=lambda mark, wait_s, payload, *a: dispatched.append((mark, wait_s, payload["hold_s"], payload["held"]))), \
             patch("subprocess.run", side_effect=self._mock_run), \
             patch("subprocess.Popen", side_effect=self._mock_popen):
            settled = {"hook_event_name": "Stop", "settled": True, "settle_mark": "1", "hold_s": 1800.0,
                       "transcript_path": os.path.join(tmp, "t.jsonl"), "last_assistant_message": "Watcher started"}
            with open(settled["transcript_path"], "w") as f:
                f.write('{"type":"user","uuid":"1"}\n{"type":"assistant","uuid":"2"}\n')
            for focused in (True, False):
                with patch("tmux_agent_switcher.notifications.gateway.resolve_notification_context",
                           return_value={"pane": "%45", "location": "misc:1.3", "focused": focused, "pane_tty": "", "client_tty": ""}):
                    handle_notify("Claude", stdin_data=json.dumps(settled))

        self.assertEqual(dispatched, [("1", 1800.0, 0, True)])  # only the unseen turn waits out the hold, once
        # Neither is marked or bannered before then. The held one is flagged, so reaching its pane can drop it
        self.assertEqual(self.tmux_calls, [["tmux", "set", "-p", "-t", "%45", "@pane-alert-held", "1"]])
        self.assertEqual(self.popen_calls, [])

    def test_reaching_the_pane_during_the_hold_drops_its_alert(self):
        # Reading a held reply and leaving answered it: the alert at the end of the hold called you back for nothing
        flag = {"value": ""}
        def run(cmd, *args, **kwargs):
            m = self._mock_run(cmd)
            m.stdout = flag["value"] if "@pane-alert-held" in cmd else ""
            return m
        with tempfile.TemporaryDirectory() as tmp, \
             patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "cli"}), \
             patch("tmux_agent_switcher.notifications.gateway.resolve_notification_context",
                   return_value={"pane": "%45", "location": "misc:1.3", "focused": False, "pane_tty": "", "client_tty": ""}), \
             patch("tmux_agent_switcher.notifications.gateway._tmux_option", side_effect=lambda k, d: "all" if "notify" in k else "on"), \
             patch("subprocess.run", side_effect=run), \
             patch("subprocess.Popen", side_effect=self._mock_popen), \
             patch("platform.system", return_value="Darwin"):
            held = {"hook_event_name": "Stop", "settled": True, "settle_mark": "1", "hold_s": 0, "held": True,
                    "transcript_path": os.path.join(tmp, "t.jsonl"), "last_assistant_message": "Watcher started"}
            with open(held["transcript_path"], "w") as f:
                f.write('{"type":"user","uuid":"1"}\n{"type":"assistant","uuid":"2"}\n')
            handle_notify("Claude", stdin_data=json.dumps(held))  # pane-focus-in's clear took the flag
            self.assertFalse(any("fg=yellow" in cmd for cmd in self.tmux_calls))
            self.assertEqual(self.popen_calls, [])

            flag["value"] = "1\n"  # never reached: the hold ends in the alert
            handle_notify("Claude", stdin_data=json.dumps(held))
            self.assertTrue(any("fg=yellow" in cmd for cmd in self.tmux_calls))
            self.assertEqual(len(self.popen_calls), 1)

        with patch("subprocess.run", side_effect=self._mock_run), patch("subprocess.Popen"):
            handle_clear("%45")
        # clear, which pane-focus-in runs, takes the flag
        self.assertEqual(self.tmux_calls[-1][-5:], ["set", "-pu", "-t", "%45", "@pane-alert-held"])

    def test_explicit_force_still_notifies(self):
        mock_ctx = {"pane": "%45", "location": "misc:1.3", "focused": True, "pane_tty": "", "client_tty": ""}
        with patch("tmux_agent_switcher.notifications.gateway.resolve_notification_context", return_value=mock_ctx), \
             patch("tmux_agent_switcher.notifications.gateway._tmux_option", side_effect=lambda k, d: "all" if "notify" in k else "on"), \
             patch("subprocess.run", side_effect=self._mock_run), \
             patch("subprocess.Popen", side_effect=self._mock_popen), \
             patch("platform.system", return_value="Darwin"):
            handle_notify("Codex", "Done", target_pane="%45", force=True)

        self.assertTrue(any("%45" in cmd and "fg=yellow" in cmd for cmd in self.tmux_calls))
        self.assertEqual(len(self.popen_calls), 1)
        self.assertIn("🔵 Codex", self.popen_calls[0][2])


if __name__ == "__main__":
    unittest.main()
