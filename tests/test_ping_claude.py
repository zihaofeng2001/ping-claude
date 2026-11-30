"""Offline tests: the real server process, driven over stdio, against a fake Claude CLI."""
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(HERE), "ping_claude.py")
FAKE = os.path.join(HERE, "fake_claude.py")
FAKE_CODEX = os.path.join(HERE, "fake_codex.py")
sys.path.insert(0, os.path.dirname(HERE))
import ping_claude  # noqa: E402


class Client:
    """A minimal MCP client: one server process, JSON-RPC over its stdio."""

    def __init__(self, env, cwd):
        self.proc = subprocess.Popen(
            [sys.executable, SCRIPT], cwd=cwd, env=env, text=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.next_id = 0

    def request(self, method, params=None):
        self.next_id += 1
        message = {"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params or {}}
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise AssertionError("server closed its output: " + self.proc.stderr.read())
            reply = json.loads(line)
            if reply.get("id") == self.next_id:
                return reply

    def tool(self, name, **arguments):
        result = self.request("tools/call", {"name": name, "arguments": arguments})["result"]
        return result["content"][0]["text"], result["isError"]

    def close(self):
        self.proc.stdin.close()
        self.proc.wait(timeout=30)
        self.proc.stdout.close()
        self.proc.stderr.close()


class PingClaudeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="ping-claude-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.workdir = os.path.join(self.tmp, "work")
        os.mkdir(self.workdir)
        fake_bin, fake_codex_bin = os.path.join(self.tmp, "claude"), os.path.join(self.tmp, "codex")
        for path, script in ((fake_bin, FAKE), (fake_codex_bin, FAKE_CODEX)):
            with open(path, "w") as f:
                f.write('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, script))
            os.chmod(path, 0o755)
        self.env = dict(
            os.environ,
            PING_CLAUDE_BIN=fake_bin,
            PING_CLAUDE_CODEX_BIN=fake_codex_bin,
            PING_CLAUDE_HOME=os.path.join(self.tmp, "state"),
            PING_CLAUDE_SCOPE="test",
            FAKE_LOG=os.path.join(self.tmp, "calls.jsonl"),
            FAKE_SESSIONS=os.path.join(self.tmp, "sessions.json"),
        )
        for name in ("PING_CLAUDE_TOOLS", "PING_CLAUDE_WAIT", "PING_CLAUDE_MODEL", "PING_CLAUDE_EFFORT",
                     "PING_CLAUDE_THREAD", "PING_CLAUDE_TIMEOUT", "PING_CLAUDE_SUBAGENTS", "PING_CLAUDE_PROACTIVE",
                     "PING_CLAUDE_SUBAGENT_MODEL", "PING_CLAUDE_SUBAGENT_EFFORT", "PING_CLAUDE_SUBAGENT_FAST"):
            self.env.pop(name, None)

    def client(self, **extra):
        client = Client(dict(self.env, **extra), self.workdir)
        self.addCleanup(client.close)
        return client

    def calls(self):
        """Every successful call the fake Claude CLI received, oldest first."""
        try:
            with open(self.env["FAKE_LOG"]) as f:
                return sorted((json.loads(line) for line in f), key=lambda call: call["start"])
        except OSError:
            return []

    def cli(self, *args, **extra):
        return subprocess.run(
            [sys.executable, SCRIPT] + list(args), cwd=self.workdir, env=dict(self.env, **extra),
            capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60,
        )

    @staticmethod
    def flag(call, name):
        return call["args"][call["args"].index(name) + 1]

    def test_handshake_lists_both_tools(self):
        client = self.client()
        init = client.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})["result"]
        self.assertEqual(init["protocolVersion"], "2025-06-18")
        self.assertEqual(init["capabilities"], {"tools": {}})
        newer = client.request("initialize", {"protocolVersion": "2099-01-01"})["result"]
        self.assertEqual(newer["protocolVersion"], "2025-11-25")
        tools = client.request("tools/list")["result"]["tools"]
        self.assertEqual([tool["name"] for tool in tools], ["ask_claude", "claude_reply"])
        self.assertEqual(client.request("ping")["result"], {})
        self.assertEqual(client.request("resources/list")["error"]["code"], -32601)

    def test_answer_carries_the_contract_and_the_advisor_is_read_only(self):
        text, failed = self.client().tool(
            "ask_claude", question="Is the retry loop safe?", context="I think yes", paths=["a.py"])
        self.assertFalse(failed)
        self.assertIn("FAKE ANSWER to: Is the retry loop safe?", text)
        self.assertIn("may overrule it", text)
        self.assertIn("in your own words", text)
        self.assertIn("name each specific risk", text)
        self.assertIn('<claude_opinion model="claude-fable-5-2" effort="xhigh">', text)

        call = self.calls()[0]
        self.assertEqual(self.flag(call, "--model"), "claude-fable-5-2")
        self.assertEqual(self.flag(call, "--effort"), "xhigh")
        self.assertEqual(self.flag(call, "--tools"), "Read,Grep,Glob")
        for switch in ("--strict-mcp-config", "--restricted", "--disable-slash-commands"):
            self.assertIn(switch, call["args"])
        self.assertEqual(self.flag(call, "--add-dir"), self.workdir)
        self.assertNotEqual(os.path.realpath(call["cwd"]), self.workdir)
        self.assertIn("I think yes", call["prompt"])
        self.assertIn("- %s" % os.path.join(self.workdir, "a.py"), call["prompt"])  # not Claude's cwd

    def test_every_ping_resumes_the_same_session(self):
        self.client().tool("ask_claude", question="first")
        self.client().tool("ask_claude", question="second")  # a second agent session
        first, second = self.calls()
        self.assertEqual(self.flag(second, "--resume"), self.flag(first, "--session-id"))

    def test_model_and_effort_can_be_chosen_for_one_ping(self):
        client = self.client()
        client.tool("ask_claude", question="default advisor")
        text, failed = client.tool("ask_claude", question="another model", model="opus", effort="low")
        client.tool("ask_claude", question="default advisor again")
        self.assertFalse(failed)
        self.assertIn('<claude_opinion model="claude-opus-5-5" effort="low">', text)  # what really answered

        default, chosen, again = self.calls()
        self.assertEqual((self.flag(chosen, "--model"), self.flag(chosen, "--effort")), ("opus", "low"))
        self.assertIn("--session-id", chosen["args"])  # each model has its own memory
        self.assertEqual(self.flag(again, "--resume"), self.flag(default, "--session-id"))

    def test_alias_and_full_name_reach_the_same_advisor(self):
        client = self.client()
        client.tool("ask_claude", question="full name")
        client.tool("ask_claude", question="alias, not yet known", model="fable")
        client.tool("ask_claude", question="alias again", model="fable")
        client.tool("ask_claude", question="full name again")
        first, _, alias, full = self.calls()
        self.assertEqual(self.flag(alias, "--model"), "fable")
        self.assertEqual(self.flag(alias, "--resume"), self.flag(first, "--session-id"))
        self.assertEqual(self.flag(full, "--resume"), self.flag(first, "--session-id"))

    def test_alias_first_then_full_name(self):
        client = self.client()
        client.tool("ask_claude", question="alias", model="fable")
        client.tool("ask_claude", question="full name")
        first, second = self.calls()
        self.assertEqual(self.flag(second, "--resume"), self.flag(first, "--session-id"))

    def test_environment_sets_the_default_model_and_effort(self):
        self.client(PING_CLAUDE_MODEL="sonnet", PING_CLAUDE_EFFORT="High").tool("ask_claude", question="q")
        call = self.calls()[0]
        self.assertEqual((self.flag(call, "--model"), self.flag(call, "--effort")), ("sonnet", "high"))

    def test_bad_model_or_effort_never_reaches_claude(self):
        client = self.client()
        for arguments in ({"model": "--dangerously-skip-permissions"}, {"effort": "bogus"}):
            text, failed = client.tool("ask_claude", question="q", **arguments)
            self.assertTrue(failed, text)
        self.assertEqual(self.calls(), [])
        run = self.cli("serve", PING_CLAUDE_EFFORT="bogus")
        self.assertEqual(run.returncode, 1)
        self.assertIn("effort must be one of", run.stderr)

    def test_model_the_account_cannot_use_is_reported_to_the_agent(self):
        text, failed = self.client().tool("ask_claude", question="q", model="unavailable-model")
        self.assertTrue(failed)
        self.assertIn("may not have access", text)

    def test_slow_answer_returns_a_ticket_then_the_reply(self):
        client = self.client(FAKE_SLEEP="1.5")
        text, failed = client.tool("ask_claude", question="slow one", wait_seconds=0)
        self.assertFalse(failed)
        ticket = re.search(r"ticket (\w+)", text).group(1)
        self.assertNotIn("FAKE ANSWER", text)
        text, failed = client.tool("claude_reply", ticket=ticket, wait_seconds=30)
        self.assertFalse(failed)
        self.assertIn("FAKE ANSWER to: slow one", text)
        self.assertIn("FAKE ANSWER to: slow one", client.tool("claude_reply")[0])  # no ticket: latest

    def test_claude_reply_without_a_question_is_an_error(self):
        client = self.client()
        for arguments in ({}, {"ticket": "nope"}):
            text, failed = client.tool("claude_reply", **arguments)
            self.assertTrue(failed, text)
            self.assertIn("No question is waiting", text)

    def test_claude_that_never_answers_is_stopped_at_the_timeout(self):
        pid_file = os.path.join(self.tmp, "pid")
        text, failed = self.client(FAKE_SLEEP="30", FAKE_PID=pid_file, PING_CLAUDE_TIMEOUT="1").tool(
            "ask_claude", question="hello?")
        self.assertTrue(failed)
        self.assertIn("PING_CLAUDE_TIMEOUT", text)
        self.assertGone(pid_file)

    def test_closed_session_lets_claude_finish(self):
        client = self.client(FAKE_SLEEP="1.5")
        client.tool("ask_claude", question="still wanted", wait_seconds=0)
        client.close()  # the agent session ends; the server waits for Claude
        self.assertEqual(len(self.calls()), 1)
        with open(os.path.join(self.env["PING_CLAUDE_HOME"], "test", "log.jsonl")) as f:
            self.assertIn("FAKE ANSWER to: still wanted", json.loads(f.readline())["answer"])

    def wait_for_pid(self, pid_file):
        for _ in range(200):
            try:
                with open(pid_file) as f:
                    if f.read():
                        return
            except OSError:
                pass
            time.sleep(0.05)
        self.fail("the fake Claude CLI never started")

    def test_terminated_server_takes_claude_with_it(self):
        pid_file = os.path.join(self.tmp, "pid")
        client = self.client(FAKE_SLEEP="30", FAKE_PID=pid_file)
        client.tool("ask_claude", question="long one", wait_seconds=0)
        self.wait_for_pid(pid_file)
        client.proc.send_signal(signal.SIGTERM)
        self.assertEqual(client.proc.wait(timeout=10), 128 + signal.SIGTERM)
        self.assertGone(pid_file)
        with open(os.path.join(self.env["PING_CLAUDE_HOME"], "test", "log.jsonl")) as f:
            self.assertIn("error", json.loads(f.readline()))

    def test_terminated_while_waiting_for_its_turn_exits_at_once(self):
        pid_file = os.path.join(self.tmp, "pid")
        holder = self.client(FAKE_SLEEP="4", FAKE_PID=pid_file)
        holder.tool("ask_claude", question="holds the lock", wait_seconds=0)
        self.wait_for_pid(pid_file)
        waiting = self.client()
        waiting.tool("ask_claude", question="queued", wait_seconds=0)
        waiting.proc.send_signal(signal.SIGTERM)
        self.assertEqual(waiting.proc.wait(timeout=2), 128 + signal.SIGTERM)
        self.assertEqual(self.calls(), [])  # the holder is still busy, and the queued ping never ran

    def test_terminated_shell_ask_logs_the_interruption(self):
        pid_file = os.path.join(self.tmp, "pid")
        proc = subprocess.Popen([sys.executable, SCRIPT, "ask", "from the shell"], cwd=self.workdir,
                                env=dict(self.env, FAKE_SLEEP="30", FAKE_PID=pid_file),
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.wait_for_pid(pid_file)
        proc.send_signal(signal.SIGTERM)
        self.assertEqual(proc.wait(timeout=10), 128 + signal.SIGTERM)
        with open(os.path.join(self.env["PING_CLAUDE_HOME"], "test", "log.jsonl")) as f:
            self.assertEqual(json.loads(f.readline())["error"], "interrupted")

    def test_talkative_helper_model_is_not_taken_for_the_advisor(self):
        text, _ = self.client(FAKE_HELPER_TOKENS="999").tool("ask_claude", question="q", model="fable")
        self.assertIn('<claude_opinion model="claude-fable-5-2"', text)
        self.assertIn("alias:    fable -> claude-fable-5-2", self.cli("status").stdout)

    def assertGone(self, pid_file):
        with open(pid_file) as f:
            pid = int(f.read())
        with self.assertRaises(ProcessLookupError):  # no orphan left to write to the session
            os.kill(pid, 0)

    def test_without_flock_threads_still_take_turns(self):
        self.addCleanup(setattr, ping_claude, "fcntl", ping_claude.fcntl)
        ping_claude.fcntl = None
        path, inside, overlaps = os.path.join(self.tmp, "lock"), [], []

        def work():
            with ping_claude.FileLock(path):
                overlaps.append(len(inside))
                inside.append(1)
                time.sleep(0.05)
                inside.pop()

        workers = [threading.Thread(target=work) for _ in range(4)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        self.assertEqual(overlaps, [0, 0, 0, 0])

    def test_parallel_threads_take_turns(self):
        clients = [self.client(FAKE_SLEEP="1"), self.client(FAKE_SLEEP="1")]
        workers = [
            threading.Thread(target=client.tool, args=("ask_claude",),
                             kwargs={"question": "q%d" % i, "wait_seconds": 60})
            for i, client in enumerate(clients)
        ]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        first, second = self.calls()
        self.assertGreaterEqual(second["start"], first["end"])
        self.assertEqual(self.flag(second, "--resume"), self.flag(first, "--session-id"))

    def test_lost_session_starts_a_new_one(self):
        state = os.path.join(self.env["PING_CLAUDE_HOME"], "test")
        os.makedirs(state)
        with open(os.path.join(state, "sessions.json"), "w") as f:
            json.dump({"claude-fable-5-2": {"session_id": "gone", "pings": 7}}, f)
        text, failed = self.client().tool("ask_claude", question="still there?")
        self.assertFalse(failed)
        self.assertIn("FAKE ANSWER", text)
        with open(os.path.join(state, "sessions.json")) as f:
            stored = json.load(f)["claude-fable-5-2"]["session_id"]
        self.assertEqual(stored, self.flag(self.calls()[0], "--session-id"))

    def test_write_capable_tools_are_refused(self):
        run = self.cli("serve", PING_CLAUDE_TOOLS="Read,Edit")
        self.assertEqual(run.returncode, 1)
        self.assertIn("read-only", run.stderr)
        self.assertIn("Edit", run.stderr)

    def test_missing_claude_cli_is_reported_to_the_agent(self):
        text, failed = self.client(PING_CLAUDE_BIN=os.path.join(self.tmp, "nope")).tool(
            "ask_claude", question="anyone?")
        self.assertTrue(failed)
        self.assertIn("not found", text)

    def test_cli_ask_status_and_reset(self):
        run = self.cli("ask", "From the shell?", "--model", "opus", "--effort", "max")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("FAKE ANSWER to: From the shell?", run.stdout)
        call = self.calls()[0]
        self.assertEqual((self.flag(call, "--model"), self.flag(call, "--effort")), ("opus", "max"))
        self.assertEqual(self.cli("ask", "And the default?").returncode, 0)
        status = self.cli("status").stdout
        self.assertIn("session:  claude-opus-5-5  pings=1", status)
        self.assertIn("alias:    opus -> claude-opus-5-5", status)
        self.assertIn("session:  claude-fable-5-2  pings=1", status)
        self.assertIn("model:    claude-fable-5-2 (default)", status)
        self.assertIn("effort:   xhigh (default)", status)
        self.assertEqual(self.cli("reset", "--model", "opus").returncode, 0)
        status = self.cli("status").stdout
        self.assertNotIn("opus", status)
        self.assertIn("session:  claude-fable-5-2  pings=1", status)
        self.assertEqual(self.cli("reset").returncode, 0)
        self.assertIn("(none yet)", self.cli("status").stdout)

    def test_worker_is_told_to_ping_on_its_own_unless_that_is_turned_off(self):
        def told(client):
            return (client.request("initialize")["result"]["instructions"],
                    client.request("tools/list")["result"]["tools"][0]["description"])

        for text in told(self.client()):
            self.assertIn("on your own, without being asked", text)
            self.assertIn("before a step that is hard to undo", text)
            self.assertNotIn("%s", text)
        for text in told(self.client(PING_CLAUDE_PROACTIVE="off")):
            self.assertNotIn("on your own", text)
            self.assertIn("Call this when the user asks you to ping Claude", text)
            self.assertNotIn("%s", text)

        report, _ = self.subagent_client().tool("run_subagent", task="t", workdir=self.workdir)
        self.assertIn("ping Claude once on the combined result", report)
        report, _ = self.subagent_client(PING_CLAUDE_PROACTIVE="off").tool(
            "run_subagent", task="t", workdir=self.workdir)
        self.assertNotIn("ping Claude", report)

        self.assertIn("proactive: on", self.cli("status").stdout)
        run = self.cli("serve", PING_CLAUDE_PROACTIVE="sometimes")
        self.assertEqual(run.returncode, 1)
        self.assertIn("PING_CLAUDE_PROACTIVE must be on or off", run.stderr)

    def subagent_client(self, **extra):
        return self.client(PING_CLAUDE_SUBAGENTS="on", **extra)

    def test_subagents_are_off_until_they_are_turned_on(self):
        client = self.client()
        self.assertEqual(len(client.request("tools/list")["result"]["tools"]), 2)
        self.assertNotIn("subagent", client.request("initialize")["result"]["instructions"])
        refused = client.request("tools/call", {"name": "run_subagent", "arguments": {"task": "t"}})
        self.assertIn("Unknown tool", refused["error"]["message"])
        self.assertEqual(self.calls(), [])
        self.assertIn("subagents: off", self.cli("status").stdout)

        client = self.subagent_client()
        self.assertEqual([tool["name"] for tool in client.request("tools/list")["result"]["tools"]],
                         ["ask_claude", "claude_reply", "run_subagent", "subagent_reply"])
        self.assertIn("subagent", client.request("initialize")["result"]["instructions"])
        self.assertIn("subagents: gpt-6.2-astra, effort medium, fast on",
                      self.cli("status", PING_CLAUDE_SUBAGENTS="on").stdout)
        run = self.cli("serve", PING_CLAUDE_SUBAGENTS="maybe")
        self.assertEqual(run.returncode, 1)
        self.assertIn("PING_CLAUDE_SUBAGENTS", run.stderr)

    def test_subagent_works_in_the_checkout_inside_the_sandbox(self):
        text, failed = self.subagent_client().tool(
            "run_subagent", task="Add a retry to fetch()\nKeep the API.", workdir=self.workdir)
        self.assertFalse(failed, text)
        self.assertIn("FAKE REPORT on: Add a retry to fetch()", text)
        self.assertNotIn("Working on it.", text)  # only the final message is the report
        self.assertIn("not a verified result", text)
        session = re.search(r'<subagent_report model="gpt-6.2-astra" effort="medium" '
                            r'session="([0-9a-f-]{36})">', text).group(1)

        call = self.calls()[0]
        self.assertEqual(call["args"][0], "exec")
        self.assertEqual(self.flag(call, "--model"), "gpt-6.2-astra")
        self.assertIn('sandbox_mode="workspace-write"', call["args"])
        self.assertIn('model_reasoning_effort="medium"', call["args"])
        self.assertIn('service_tier="fast"', call["args"])
        self.assertIn('approval_policy="never"', call["args"])
        self.assertEqual(call["subagents"], "off")  # a ping-claude inside Codex starts no subagents
        self.assertFalse([arg for arg in call["args"] if "danger" in arg])
        self.assertEqual(os.path.realpath(call["cwd"]), self.workdir)
        self.assertIn("You are a subagent.", call["prompt"])
        self.assertTrue(call["prompt"].endswith("Task:\nAdd a retry to fetch()\nKeep the API."))

        text, failed = self.subagent_client().tool(  # another agent session can continue it
            "run_subagent", task="Now add a test.", workdir=self.workdir, session=session,
            model="gpt-6.2-sol", effort="High")
        self.assertFalse(failed, text)
        self.assertIn('model="gpt-6.2-sol" effort="high" session="%s"' % session, text)
        again = self.calls()[1]
        self.assertEqual(again["args"][:3], ["exec", "resume", session])
        self.assertEqual(self.flag(again, "--model"), "gpt-6.2-sol")
        self.assertIn('model_reasoning_effort="high"', again["args"])
        self.assertIn('sandbox_mode="workspace-write"', again["args"])
        self.assertEqual(again["prompt"], "Now add a test.")  # it already knows its role

    def test_environment_sets_the_subagent_model_and_effort(self):
        self.subagent_client(PING_CLAUDE_SUBAGENT_MODEL="gpt-6.2-sol", PING_CLAUDE_SUBAGENT_EFFORT="ultra",
                             PING_CLAUDE_SUBAGENT_FAST="off").tool("run_subagent", task="t", workdir=self.workdir)
        call = self.calls()[0]
        self.assertEqual(self.flag(call, "--model"), "gpt-6.2-sol")
        self.assertIn('model_reasoning_effort="ultra"', call["args"])
        self.assertFalse([arg for arg in call["args"] if "service_tier" in arg])
        run = self.cli("serve", PING_CLAUDE_SUBAGENTS="on", PING_CLAUDE_SUBAGENT_FAST="ultrafast")
        self.assertEqual(run.returncode, 1)
        self.assertIn("PING_CLAUDE_SUBAGENT_FAST must be on or off", run.stderr)
        run = self.cli("serve", PING_CLAUDE_SUBAGENTS="on", PING_CLAUDE_SUBAGENT_EFFORT='x" -c y="')
        self.assertEqual(run.returncode, 1)
        self.assertIn("effort must be one of", run.stderr)

    def test_bad_subagent_input_never_reaches_codex(self):
        client = self.subagent_client()
        for arguments in ({"session": "--dangerously-bypass-approvals-and-sandbox"}, {"session": "last"},
                          {"model": "--oss"}, {"effort": 'high" -c sandbox_mode="danger-full-access'},
                          {"task": " "}, {"workdir": os.path.join(self.tmp, "missing")}):
            text, failed = client.tool("run_subagent", **dict({"task": "t", "workdir": self.workdir}, **arguments))
            self.assertTrue(failed, text)
        self.assertEqual(self.calls(), [])

    def test_subagent_failure_is_reported_to_the_agent(self):
        client = self.subagent_client()
        text, failed = client.tool("run_subagent", task="t", workdir=self.workdir, model="unavailable-model")
        self.assertTrue(failed)
        self.assertIn("The subagent could not finish", text)
        self.assertIn("is not supported", text)
        self.assertNotIn("A warning.", text)
        text, failed = self.subagent_client(PING_CLAUDE_CODEX_BIN=os.path.join(self.tmp, "nope")).tool(
            "run_subagent", task="t", workdir=self.workdir)
        self.assertTrue(failed)
        self.assertIn("Codex CLI not found", text)

    def test_subagents_run_side_by_side_and_are_collected_by_ticket(self):
        client = self.subagent_client(FAKE_SLEEP="1")
        tickets = []
        for name in ("one", "two"):
            text, failed = client.tool("run_subagent", task=name, workdir=self.workdir, wait_seconds=0)
            self.assertFalse(failed)
            self.assertIn("subagent_reply", text)
            tickets.append(re.search(r"ticket (\w+)", text).group(1))
        for name, ticket in zip(("one", "two"), tickets):
            self.assertIn("FAKE REPORT on: " + name, client.tool("subagent_reply", ticket=ticket, wait_seconds=30)[0])
        self.assertIn("FAKE REPORT on: two", client.tool("subagent_reply")[0])  # no ticket: latest
        self.assertIn("No question is waiting", client.tool("claude_reply")[0])  # not mixed up with pings
        first, second = self.calls()
        self.assertLess(second["start"], first["end"])  # no lock: they overlap

    def test_subagent_that_runs_too_long_is_stopped_and_can_be_continued(self):
        pid_file = os.path.join(self.tmp, "pid")
        text, failed = self.subagent_client(FAKE_SLEEP="30", FAKE_PID=pid_file, PING_CLAUDE_TIMEOUT="1").tool(
            "run_subagent", task="endless", workdir=self.workdir)
        self.assertTrue(failed)
        self.assertRegex(text, r"PING_CLAUDE_TIMEOUT.*pass session [0-9a-f-]{36}\.")
        self.assertGone(pid_file)

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_uncommitted_changes_are_attached_without_the_worker(self):
        def git(*args):
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com"] + list(args),
                           cwd=self.workdir, check=True, capture_output=True)

        def write(name, text):
            with open(os.path.join(self.workdir, name), "w") as f:
                f.write(text)

        self.client().tool("ask_claude", question="not a repository")
        git("init", "-q")
        write("retry.py", "attempts = 3\n")
        git("add", ".")
        git("commit", "-q", "-m", "init")
        self.client().tool("ask_claude", question="clean")
        write("retry.py", "attempts = 5\n")
        write("new.py", "")
        self.client().tool("ask_claude", question="dirty", workdir=self.workdir)
        plain, clean, dirty = self.calls()
        for call in (plain, clean):
            self.assertNotIn("Uncommitted changes", call["prompt"])
        self.assertIn("-attempts = 3\n+attempts = 5", dirty["prompt"])
        self.assertIn("?? new.py", dirty["prompt"])

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_worktrees_share_an_advisor_and_repositories_do_not(self):
        def git(cwd, *args):
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com"] + list(args),
                           cwd=cwd, check=True, capture_output=True)

        def scope(path):
            env = {key: value for key, value in self.env.items() if key != "PING_CLAUDE_SCOPE"}
            run = subprocess.run([sys.executable, SCRIPT, "status", "--workdir", path],
                                 env=env, capture_output=True, text=True, check=True)
            return re.search(r"scope:\s+(\S+)", run.stdout).group(1)

        repo_a, repo_b = os.path.join(self.tmp, "a"), os.path.join(self.tmp, "b")
        for repo in (repo_a, repo_b):
            os.mkdir(repo)
            git(repo, "init", "-q")
            git(repo, "commit", "-q", "--allow-empty", "-m", "init")
        worktree = os.path.join(self.tmp, "a-feature")
        git(repo_a, "worktree", "add", "-q", worktree)

        self.assertEqual(scope(repo_a), scope(worktree))
        self.assertNotEqual(scope(repo_a), scope(repo_b))
        plain = os.path.join(self.tmp, "plain")  # outside git: one advisor per directory
        os.mkdir(plain)
        self.assertEqual(scope(self.workdir), scope(self.workdir))
        self.assertNotEqual(scope(self.workdir), scope(plain))


if __name__ == "__main__":
    unittest.main()
