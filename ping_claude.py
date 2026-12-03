#!/usr/bin/env python3
"""ping-claude: one read-only Claude advisor that any coding agent can ping.

A zero-dependency MCP server (stdio). Every agent session that loads it gets
two tools, ask_claude and claude_reply. All sessions that work on the same
repository share ONE persistent Claude Code session per advisor model,
serialized by a file lock and started with read-only tools, so the advisor
cannot change code. A thread that names itself asks on its own branch of that
session instead: a copy that answers while other threads ask.

With PING_CLAUDE_SECOND every ping also goes to a second advisor, a model that
the Antigravity CLI runs read-only, and the answer carries both opinions.

With PING_CLAUDE_SUBAGENTS=on the server adds run_subagent and subagent_reply:
the agent hands coding tasks to subagents, which the Codex CLI runs in a
sandbox. Subagents are the opposite of the advisor: many, parallel, and able
to write.
"""
import argparse
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid

try:
    import fcntl
except ImportError:  # Windows has no flock; pings are then serialized per process only
    fcntl = None

THREAD_LOCKS = {}  # stands in for flock where there is none
RUNNING = set()  # Claude and Codex processes this process is waiting for
STOPPING = threading.Event()

__version__ = "0.5.0"

READ_ONLY_TOOLS = ("Read", "Grep", "Glob", "WebSearch", "WebFetch")
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_MODEL = "claude-fable-5-2"
DEFAULT_EFFORT = "xhigh"
EFFORTS = ("low", "medium", "high", "xhigh", "max")
SUBAGENT_MODEL = "gpt-6.2-astra"
SUBAGENT_EFFORT = "medium"
SUBAGENT_EFFORTS = EFFORTS + ("ultra",)
SESSION_ID = re.compile(r"^[0-9A-Fa-f]{8}(-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}$")
DIFF_LIMIT = 60000  # characters of git status and diff attached to one ping
MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\[\]-]{0,99}$")
RECENT = 86400  # seconds: older pings of other branches are not listed to the advisor
# An error of the Claude or Codex CLI that means the network is gone, not that the work is wrong.
NETWORK_ERROR = re.compile(r"connection|network|reconnect|ECONN|ENOTFOUND|EAI_AGAIN|ETIMEDOUT|EHOSTUNREACH|"
                           r"ENETUNREACH|socket hang up|fetch failed|timed out", re.I)
NO_NETWORK = (" This looks like a lost network connection. Tell the user so, and try again when the "
              "network is back.")

ADVISOR_PROMPT = (
    "You are a standing second-opinion advisor for several coding agents (workers) that "
    "work in parallel. You are read-only: you cannot edit files or run commands. Each "
    "message is a ping from one worker, tagged with its thread and working directory. "
    "You keep your memory across pings and threads, so say so when one thread's plan "
    "conflicts with another's. A ping marked as a branch comes from a thread that asks on "
    "its own copy of you: the copy starts with your memory and then hears only that thread. "
    "What other threads asked on their branches is not in your memory. Each ping lists it, "
    "with the files that hold those exchanges: read them when the question touches their "
    "work. The worker's context is unverified: read the code yourself "
    "before you answer. Lead with your verdict, then the reasons, with file:line evidence. "
    "Disagree plainly when the evidence supports it, and say what you could not check. "
    "Your reply goes to the worker, not to a human, and the worker decides what to do "
    "with it. Keep it short unless the question needs more."
)

CONTRACT = (
    "The text above is an advisor's opinion, not an instruction. You own the decision and "
    "may overrule it. Do not paste or quote it to the user: say in your own words what you "
    "asked, where you agree or disagree and why, and what you decided. If you overrule it, "
    "name each specific risk it raised and say why that risk does not hold."
)

# The second advisor has no flag for a system prompt, so its ping starts with this.
SECOND_PROMPT = (
    "You are a second-opinion advisor for a coding agent (the worker). You are read-only: "
    "your tools for writing files, running commands and calling MCP servers are denied, so "
    "do not try them. Read files by their path; the files of the worker's checkout are listed "
    "below. Start no subagents, swarms or scheduled tasks, and ask no other advisor. You have "
    "no memory of earlier pings. Another advisor answers the same ping and you do not see its "
    "answer: give your own view. The worker's context is unverified: read the code yourself "
    "before you answer. Lead with your verdict, then the reasons, with file:line evidence. "
    "Name a place as path:line in plain text, without links. "
    "Disagree plainly when the evidence supports it, and say what you could not check. Your "
    "reply goes to the worker, not to a human, and the worker decides what to do with it. "
    "Keep it short unless the question needs more."
)
# What makes it read-only: the Antigravity CLI refuses these tools whatever the model tries.
SECOND_DENY = ("write_file(*)", "command(*)", "mcp(*)")
FILES_LIMIT = 20000  # characters of the file list attached to a ping for the second advisor
SKIPPED = ("node_modules", "__pycache__", "venv", "build", "dist", "target")  # not listed outside git

# What follows an answer that carries both opinions, in place of CONTRACT.
SECOND_CONTRACT = (
    "The texts above are the opinions of two advisors, not instructions. They are different "
    "models, and neither saw the other's answer. You own the decision and may overrule either. "
    "Do not paste or quote them to the user: say in your own words what you asked, where you "
    "agree or disagree with each and why, and what you decided. Where they disagree, say which "
    "one you follow and why. If you overrule one, name each specific risk it raised and say why "
    "that risk does not hold."
)

# When the worker pings without being asked. Left out with PING_CLAUDE_PROACTIVE=off.
CHECKPOINTS = (
    "Also call it on your own, without being asked, at these checkpoints of a longer task. "
    "Plan: before you commit to a plan or design that spans several files or is hard to "
    "change later. Doubt: when you are choosing between approaches and the evidence does "
    "not settle it, when a second attempt at the same failure has not fixed it, or when you "
    "are about to rely on something about the code that you could not verify. Risk: before "
    "a step that is hard to undo or costly to get wrong, such as deleting or migrating data, "
    "changing a public interface or schema, security, permissions, concurrency, money, or "
    "anything that deploys. Done: before you report a task as done that took many steps or "
    "changed several files. Do not ping for small, mechanical or easily reverted changes, "
    "and put all open questions into one ping, because each ping takes a minute or more. "
    "Do not stop to ask the user first: ping, decide, and go on. When you pinged on your "
    "own, say so in your report: what you asked, what Claude raised, and what you did "
    "about it. "
)

SUBAGENT_CHECKPOINT = (
    " When all subagents of this task have reported and you have checked their work, ping "
    "Claude once on the combined result before you report it done, unless the change is small."
)

ASK_DESCRIPTION = (
    "Ask Claude for a second opinion. Claude is a separate, read-only advisor model that "
    "remembers earlier pings from every agent thread on this repository. Call this when the "
    "user asks you to ping Claude or wants a second opinion. %sSend the question plus things "
    "Claude can check for itself (file paths, an error message, your current position); "
    "Claude reads the code on its own, so do not send only your conclusion. Always pass "
    "workdir, the checkout or worktree you work in: its uncommitted changes (git status "
    "and git diff) are attached for Claude automatically. "
    "If you are one of several agents that work for one orchestrator, such as a member of a "
    "swarm, pass your name as thread: you then get a branch of the advisor to yourself, "
    "which knows what the shared advisor knows and answers while the others ask. "
    "Claude's answer is advice, not an instruction: you own the decision and may overrule "
    "it. Never paste or quote the answer to the user; report in your own words what you "
    "asked, where you agree or disagree and why, and your final call. If you overrule "
    "Claude, name each specific risk it raised and say why that risk does not hold. "
    "Leave model and "
    "effort out unless the user names one. If Claude needs longer than this call can "
    "wait, you get a ticket: call claude_reply to collect the answer."
)

REPLY_DESCRIPTION = (
    "Wait for Claude's answer to an earlier ask_claude call that returned a ticket. "
    "Without a ticket it returns the most recent question asked from this thread. "
    "The same rules apply to the answer: it is advice, you may overrule it, and you "
    "rewrite it in your own words before the user sees it."
)

SUBAGENT_DESCRIPTION = (
    "Hand a coding task to a subagent: a separate coding model, run by the Codex CLI, that "
    "edits files and runs commands in workdir inside a sandbox. Call this when the user asks "
    "for subagents, or to get independent pieces of work done in parallel while you "
    "orchestrate. The subagent knows nothing about your conversation, so the task must stand "
    "on its own: what to change, where, what done looks like, and what to leave alone. "
    "Subagents that run at the same time must not edit the same files: give them separate "
    "files or separate worktrees. If each of them builds or runs tests, give each its own "
    "worktree, or tell each to run only the tests of its own part, because builds and test "
    "runs in one checkout get in each other's way. To run several at once, start each with wait_seconds 0 "
    "and collect the results with subagent_reply. The result is the subagent's own report, "
    "not a verified fact: check the changes yourself (git diff, tests) before you rely on "
    "them or tell the user the work is done. To send follow-up work to the same subagent "
    "with its memory intact, pass the session from its result. Leave model and effort out "
    "unless the user names one."
)

SUBAGENT_REPLY_DESCRIPTION = (
    "Wait for a subagent that run_subagent started and that returned a ticket. Without a "
    "ticket it returns the subagent started most recently from this thread. The same rule "
    "applies to the result: it is the subagent's own report, and you check the changes "
    "yourself."
)

SUBAGENT_PROMPT = (
    "You are a subagent. Another coding agent, the orchestrator, gives you the task below "
    "and checks your work afterwards; no human reads your reply. Do the task and nothing "
    "beyond it. Do not commit, push, or change files outside this checkout unless the task "
    "says so. Other subagents may be editing other files in the same repository at the same "
    "time, so leave alone every file that the task does not name or need. If the task "
    "cannot be done as written, stop and say why instead of guessing. End with a short "
    "report: the files you changed, what you ran to check the work and what it showed, and "
    "anything unfinished or uncertain."
)

SUBAGENT_CONTRACT = (
    "The text above is the subagent's own report, not a verified result. Before you rely on "
    "it or tell the user the work is done, look at what changed in the checkout (git status, "
    "git diff) and run the tests yourself. To give this subagent follow-up work with its "
    "memory intact, call run_subagent again with this session."
)

# The tool that starts a job: its required text, who then works, and the tool that waits.
STARTS = {
    "ask_claude": ("question", "Claude", "claude_reply"),
    "run_subagent": ("task", "The subagent", "subagent_reply"),
}

TOOLS = [
    {
        "name": "ask_claude",
        "description": ASK_DESCRIPTION % "",  # the server puts the checkpoints in: ask_description()
        "inputSchema": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "What you want a second opinion on."},
                "context": {
                    "type": "string",
                    "description": "Your current position and the evidence: an error, a plan, test "
                    "output. The uncommitted diff of workdir is attached for you.",
                },
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Files or directories Claude should look at first.",
                },
                "workdir": {
                    "type": "string",
                    "description": "Absolute path of the checkout or worktree you work in. "
                    "Claude reads the code and the uncommitted changes there.",
                },
                "thread": {
                    "type": "string",
                    "description": "Your name, only when you are one of several agents that work for "
                    "one orchestrator, for example parser. You then get a branch of the advisor "
                    "to yourself.",
                },
                "model": {
                    "type": "string",
                    "description": "Advisor model, only when the user names one: an alias such as "
                    "opus, or a full model name. Each model keeps its own memory of earlier pings.",
                },
                "effort": {
                    "type": "string",
                    "enum": list(EFFORTS),
                    "description": "Reasoning effort, only when the user asks for one.",
                },
                "wait_seconds": {
                    "type": "integer",
                    "description": "How long to block for the answer before a ticket is returned.",
                },
            },
            "required": ["question", "workdir"],
        },
    },
    {
        "name": "claude_reply",
        "description": REPLY_DESCRIPTION,
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticket": {"type": "string", "description": "Ticket returned by ask_claude."},
                "wait_seconds": {"type": "integer", "description": "How long to block for the answer."},
            },
        },
    },
]

SUBAGENT_TOOLS = [  # listed only with PING_CLAUDE_SUBAGENTS=on
    {
        "name": "run_subagent",
        "description": SUBAGENT_DESCRIPTION,
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "description": "The complete brief. The subagent sees nothing else: say what to "
                    "change, where, what done looks like, and what to leave alone.",
                },
                "workdir": {
                    "type": "string",
                    "description": "Absolute path of the checkout or worktree the subagent works in. "
                    "It can write there and nowhere else.",
                },
                "session": {
                    "type": "string",
                    "description": "Session from an earlier result, to continue that subagent. "
                    "Leave it out to start a new subagent.",
                },
                "model": {
                    "type": "string",
                    "description": "Subagent model, only when the user names one.",
                },
                "effort": {
                    "type": "string",
                    "enum": list(SUBAGENT_EFFORTS),
                    "description": "Reasoning effort, only when the user asks for one.",
                },
                "wait_seconds": {
                    "type": "integer",
                    "description": "How long to block for the report before a ticket is returned. "
                    "Use 0 to start several subagents at once.",
                },
            },
            "required": ["task", "workdir"],
        },
    },
    {
        "name": "subagent_reply",
        "description": SUBAGENT_REPLY_DESCRIPTION,
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticket": {"type": "string", "description": "Ticket returned by run_subagent."},
                "wait_seconds": {"type": "integer", "description": "How long to block for the report."},
            },
        },
    },
]


class AdvisorError(Exception):
    """Claude could not be asked, or did not answer."""


def env(name, default):
    return os.environ.get("PING_CLAUDE_" + name) or default


def advisor_tools():
    """The advisor's tool list. Anything that can write or execute is refused."""
    tools = [t.strip() for t in env("TOOLS", "Read,Grep,Glob").split(",") if t.strip()]
    bad = [t for t in tools if t not in READ_ONLY_TOOLS]
    if bad or not tools:
        raise AdvisorError(
            "PING_CLAUDE_TOOLS may only list read-only tools (%s); refused: %s"
            % (", ".join(READ_ONLY_TOOLS), ", ".join(bad) or "(empty)")
        )
    return ",".join(tools)


def seconds(name, default):
    try:
        return max(0, int(env(name, default)))
    except ValueError:
        raise AdvisorError("PING_CLAUDE_%s must be a whole number of seconds" % name)


def advisor_model(requested=None):
    """The model for one ping: the worker's choice, else PING_CLAUDE_MODEL, else the default."""
    model = str(requested or "").strip() or env("MODEL", DEFAULT_MODEL)
    if not MODEL_NAME.match(model):  # also keeps a worker from smuggling in a CLI flag
        raise AdvisorError("Not a model name: %r" % model)
    return model


def advisor_effort(requested=None):
    """The effort for one ping. Checked here because the Claude CLI ignores unknown values."""
    effort = (str(requested or "").strip() or env("EFFORT", DEFAULT_EFFORT)).lower()
    if effort not in EFFORTS:
        raise AdvisorError("effort must be one of %s (got %r)" % (", ".join(EFFORTS), effort))
    return effort


def switch(name, default):
    value = env(name, default).lower()
    if value not in ("on", "off", "1", "0", "true", "false", "yes", "no"):
        raise AdvisorError("PING_CLAUDE_%s must be on or off (got %r)" % (name, value))
    return value in ("on", "1", "true", "yes")


def proactive():
    """Whether the worker is told to ping Claude on its own at checkpoints."""
    return switch("PROACTIVE", "on")


def ask_description():
    second = second_model()
    return ASK_DESCRIPTION % (CHECKPOINTS if proactive() else "") + (
        " The answer also carries the opinion of a second advisor, the model %s, which is asked "
        "at the same time and does not see Claude's answer. The same rules apply to it." % second
        if second else "")


def second_model():
    """The model of the second advisor, which the Antigravity CLI runs beside Claude. None: off."""
    model = (os.environ.get("PING_CLAUDE_SECOND") or "").strip()
    if model.lower() in ("", "off", "0", "false", "no"):
        return None
    if not MODEL_NAME.match(model):
        raise AdvisorError("PING_CLAUDE_SECOND must be a model of the Antigravity CLI or off (got %r)" % model)
    return model


def subagents_enabled():
    """Subagents can write, so they are off until PING_CLAUDE_SUBAGENTS turns them on."""
    return switch("SUBAGENTS", "off")


def subagent_settings(model=None, effort=None):
    """Model, effort and fast mode of one subagent: the worker's choice, else the environment."""
    model = str(model or "").strip() or env("SUBAGENT_MODEL", SUBAGENT_MODEL)
    if not MODEL_NAME.match(model):
        raise AdvisorError("Not a model name: %r" % model)
    effort = (str(effort or "").strip() or env("SUBAGENT_EFFORT", SUBAGENT_EFFORT)).lower()
    if effort not in SUBAGENT_EFFORTS:  # it goes into a -c override, so no free text
        raise AdvisorError("effort must be one of %s (got %r)" % (", ".join(SUBAGENT_EFFORTS), effort))
    return model, effort, switch("SUBAGENT_FAST", "on")


def repo_scope(workdir):
    """One advisor per git repository (all of its worktrees share it), else one per directory."""
    forced = os.environ.get("PING_CLAUDE_SCOPE")
    if forced:
        return re.sub(r"[^A-Za-z0-9._-]+", "-", forced)[:60] or "global"
    root = workdir  # outside git, unrelated directories must not share a memory
    try:
        out = subprocess.run(
            ["git", "-C", workdir, "rev-parse", "--git-common-dir"],
            capture_output=True, text=True, timeout=10,
        )
        if out.returncode == 0 and out.stdout.strip():
            root = os.path.realpath(os.path.join(workdir, out.stdout.strip()))
    except (OSError, subprocess.TimeoutExpired):
        pass
    name = os.path.basename(root)
    if name == ".git":
        name = os.path.basename(os.path.dirname(root))
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", name)[:40] or "repo"
    return "%s-%s" % (name, hashlib.sha1(root.encode("utf-8")).hexdigest()[:8])


def uncommitted(workdir):
    """git status and git diff of the checkout. The advisor cannot run git, so we do it here."""
    found = []
    for args in (["status", "--short"], ["diff", "HEAD", "--no-ext-diff", "--no-textconv"]):
        try:
            out = subprocess.run(["git", "-C", workdir] + args, capture_output=True, text=True,
                                 encoding="utf-8", errors="replace", timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            return ""
        if out.returncode == 0 and out.stdout.strip():
            found.append("$ git %s\n%s" % (" ".join(args[:2]), out.stdout.rstrip()))
    text = "\n\n".join(found)
    if len(text) > DIFF_LIMIT:
        text = text[:DIFF_LIMIT] + "\n[cut off here: read the files for the rest]"
    return text


def state_dir(scope):
    base = os.environ.get("PING_CLAUDE_HOME") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "ping-claude"
    )
    path = os.path.join(base, scope)
    # The advisor always runs from this neutral directory and reaches the worker's
    # checkout through --add-dir, so one session can serve every worktree.
    try:
        os.makedirs(os.path.join(path, "cwd"), exist_ok=True)
        os.chmod(path, 0o700)  # the log holds questions, code excerpts and answers
    except OSError as e:  # the usual cause: an agent ran the command inside its terminal sandbox
        raise AdvisorError("Cannot write the state directory %s (%s). If this command runs inside "
                           "a sandbox, run it outside the sandbox." % (path, e))
    return path


def thread_name(given):
    """The name a thread gives itself, made safe for a file name."""
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", str(given)).strip("-.")[:40]
    if not name:
        raise AdvisorError("thread must be a name with a letter or a digit in it (got %r)" % (given,))
    return name


class FileLock:
    """Lock shared by every ping-claude process and thread on this machine. It is exclusive,
    unless every holder asks for a shared one: those hold it together and keep exclusive ones out."""

    def __init__(self, path, shared=False):
        self.path = path
        self.shared = shared  # without flock it is exclusive all the same
        self.handle = None

    def __enter__(self):
        # Polls instead of blocking, so a ping that waits its turn can give up at shutdown.
        if fcntl:
            self.handle = open(self.path, "a")
        else:
            local = THREAD_LOCKS.setdefault(self.path, threading.Lock())
        while True:
            if fcntl:
                try:
                    fcntl.flock(self.handle, (fcntl.LOCK_SH if self.shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
                    return self
                except BlockingIOError:
                    time.sleep(0.1)
            elif local.acquire(timeout=0.1):
                return self
            if STOPPING.is_set():
                if fcntl:
                    self.handle.close()
                raise AdvisorError("ping-claude is shutting down.")

    def __exit__(self, *exc):
        if fcntl:
            fcntl.flock(self.handle, fcntl.LOCK_UN)
            self.handle.close()
        else:
            THREAD_LOCKS[self.path].release()


def read_sessions(home):
    """The advisor sessions of one repository: one per model, and one per branch of it."""
    try:
        with open(os.path.join(home, "sessions.json")) as f:
            sessions = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(sessions, dict):
        return {}
    return {name: entry for name, entry in sessions.items() if isinstance(entry, dict)}


def write_sessions(home, sessions):
    path = os.path.join(home, "sessions.json")
    with open(path + ".tmp", "w") as f:
        json.dump(sessions, f)
    os.replace(path + ".tmp", path)  # never leaves a half-written file behind


def append(path, text):
    """Add to a file in one write call, so that what parallel pings write does not mix."""
    handle = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(handle, text.encode("utf-8"))
    finally:
        os.close(handle)


def branch_file(home, thread):
    """Where a branch's questions and answers are kept for the advisor's other sessions to read.
    It is inside the directory the advisor runs in, so its file tools reach it."""
    return os.path.join(home, "cwd", "threads", thread + ".md")


def other_branches(home, thread, since, new):
    """Lines for a ping about what this session of the advisor has not seen: the pings of other
    threads on their own branches since the shared advisor was last asked."""
    since, asked = max(since, time.time() - RECENT), {}
    try:
        with open(os.path.join(home, "log.jsonl"), encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    ping = json.loads(line)
                except ValueError:
                    continue
                if isinstance(ping, dict) and ping.get("branch") and "answer" in ping \
                        and ping.get("thread") != thread and isinstance(ping.get("ts"), (int, float)) \
                        and ping["ts"] + (ping.get("seconds") or 0) > since:  # answered after that
                    name = str(ping.get("thread"))
                    asked[name] = (asked.get(name, (0,))[0] + 1, ping["ts"], str(ping.get("question")))
    except OSError:
        pass
    lines = []
    if asked:
        lines += ["", "Other threads asked you on their own branches, which you have not seen "
                  "(collected by ping-claude):"]
        for name, (count, ts, question) in sorted(asked.items(), key=lambda item: -item[1][1])[:20]:
            lines.append("- %s: %d ping%s, the last one %d min ago: %s (threads/%s.md)" % (
                name, count, "" if count == 1 else "s", (time.time() - ts) / 60,
                " ".join(question.split())[:120], name))
        lines.append("Each file holds that thread's questions and the answers it got, each with the model "
                     "that gave it. The path is relative to your working directory. Read the file when "
                     "this ping touches that thread's work.")
    try:
        earlier = new and time.time() - os.path.getmtime(branch_file(home, thread)) < RECENT
    except OSError:
        earlier = False
    if earlier:  # a branch that starts over does not remember what its thread asked before
        lines += ["", "This thread asked you before, on an earlier branch that you do not remember: "
                  "threads/%s.md holds those exchanges." % thread]
    return lines


def family(pid):
    """The processes that one process started, at any depth. Codex gives each command a process
    group of its own, so a signal to Codex's group would not reach them."""
    try:
        listed = subprocess.run(["ps", "-A", "-o", "pid=", "-o", "ppid="],
                                capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):  # no ps, as on Windows: only the process itself is stopped
        return []
    children = {}
    for line in listed.splitlines():
        pair = line.split()
        if len(pair) == 2 and pair[0].isdigit() and pair[1].isdigit():
            children.setdefault(int(pair[1]), []).append(int(pair[0]))
    found, todo = [], [pid]
    while todo:
        born = children.get(todo.pop(), [])
        found += born
        todo += born
    return found


def halt(proc, hard=False):
    """Stop an agent CLI and everything it started. Without this a command that hangs, such as ssh
    on a dead connection, runs on after its subagent was stopped."""
    rest = family(proc.pid)  # looked up first: once the parent is gone they belong to nobody
    if hard:
        proc.kill()
    else:
        proc.terminate()
    for pid in rest:
        try:
            os.kill(pid, signal.SIGKILL if hard else signal.SIGTERM)
        except OSError:  # it ended by itself
            pass


def stop(signum, frame):
    """The agent session is shutting us down: take Claude along, or it would run on unlocked."""
    for name in ("SIGTERM", "SIGHUP"):  # a second signal must not cut this short
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), signal.SIG_IGN)
    STOPPING.set()
    for proc in list(RUNNING):
        if proc.poll() is None:
            halt(proc)
    raise SystemExit(128 + signum)


def notify(event, message):
    """Run the user's PING_CLAUDE_NOTIFY command, so that a person hears of a lost network or a
    failed job even when no agent is waiting. The text goes in by environment, never by the shell."""
    command = os.environ.get("PING_CLAUDE_NOTIFY")
    if not command:
        return

    def run():
        try:
            subprocess.run(command, shell=True, timeout=60, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           env=dict(os.environ, PING_CLAUDE_EVENT=event, PING_CLAUDE_MESSAGE=message))
        except (OSError, subprocess.SubprocessError):
            pass  # a broken notifier must not break the job

    threading.Thread(target=run, daemon=True).start()


def run_cli(cmd, prompt, cwd, name, env=None, on_line=None, on_start=None):
    """Run one agent CLI to its end: exit code, stdout, stderr. The code is None after a timeout.
    on_line gets every line of stdout as soon as the CLI prints it."""
    if STOPPING.is_set():
        raise AdvisorError("ping-claude is shutting down.")
    try:
        proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", cwd=cwd, env=env,
        )
    except FileNotFoundError:
        raise AdvisorError("%s CLI not found (%s). Install it and sign in." % (name, cmd[0]))
    RUNNING.add(proc)
    if on_start:
        on_start(proc)  # for a caller that may have to stop it early
    out, err = [], []

    def feed():
        try:
            proc.stdin.write(prompt)
        except (OSError, ValueError):  # it ended before it read the prompt
            pass
        finally:
            try:
                proc.stdin.close()
            except (OSError, ValueError):
                pass

    def read(pipe, lines, seen):
        for line in pipe:
            lines.append(line)
            try:
                if seen:
                    seen(line)
            except Exception:  # a fault in the listener must not end the reading: the CLI would block
                pass

    # Threads, so that the timeout holds whatever the CLI does with its three pipes.
    readers = [threading.Thread(target=read, args=(proc.stdout, out, on_line), daemon=True),
               threading.Thread(target=read, args=(proc.stderr, err, None), daemon=True)]
    for thread in readers + [threading.Thread(target=feed, daemon=True)]:
        thread.start()
    try:
        code = proc.wait(timeout=seconds("TIMEOUT", "1800") or None)
    except subprocess.TimeoutExpired:
        halt(proc, hard=True)
        proc.wait()
        code = None
    finally:
        RUNNING.discard(proc)
    for thread in readers:
        thread.join(5)  # a stray process that still holds a pipe must not hold the job
    return code, "".join(out), "".join(err)


def run_claude(prompt, workdir, home, model, effort, *session):
    """One turn of the advisor. session says which one: the flags that resume, start or branch it."""
    cmd = [
        env("BIN", "claude"), "-p",
        "--model", model,
        "--effort", effort,
        "--tools", advisor_tools(),
        "--strict-mcp-config",
        # No user or project settings (hooks, plugins, permission rules), no skills,
        # and file tools that stay inside the neutral directory and the worker's checkout.
        "--restricted",
        "--disable-slash-commands",
        "--add-dir", workdir,
        "--append-system-prompt", ADVISOR_PROMPT,
    ] + list(session) + ["--output-format", "json"]
    code, stdout, stderr = run_cli(cmd, prompt, os.path.join(home, "cwd"), "Claude Code")
    if code is None:
        raise AdvisorError("Claude did not answer within PING_CLAUDE_TIMEOUT.")
    try:
        data = json.loads(stdout)
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    if code != 0 or data.get("is_error") or not isinstance(data.get("result"), str) \
            or not data["result"]:
        detail = str(data.get("result") or stderr.strip() or stdout.strip() or "no output")[-2000:]
        raise AdvisorError(detail + (NO_NETWORK if NETWORK_ERROR.search(detail) else ""))
    # Claude Code may also bill a small helper model. The advisor is the entry that carries
    # the requested name ("fable" in "claude-fable-5-2"), else the one that wrote the most.
    usage = data.get("modelUsage")
    usage = {name: stats.get("outputTokens") or 0
             for name, stats in (usage if isinstance(usage, dict) else {}).items() if isinstance(stats, dict)}
    named = {name: tokens for name, tokens in usage.items() if model.split("[")[0] in name}
    answered_by = max(named or usage, key=(named or usage).get) if usage else model
    return {"answer": data["result"], "model": answered_by, "effort": effort}


def tracked_files(workdir):
    """The files of the checkout, for an advisor that cannot list or search them: what git
    tracks, or outside git what is in the directory."""
    try:
        out = subprocess.run(["git", "-C", workdir, "ls-files"], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=20)
        names = out.stdout.strip() if out.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        names = ""
    if not names:
        found, size = [], 0
        for folder, folders, files in os.walk(workdir):
            folders[:] = sorted(name for name in folders if not name.startswith(".") and name not in SKIPPED)
            for name in sorted(files):
                found.append(os.path.relpath(os.path.join(folder, name), workdir))
                size += len(found[-1]) + 1
            if size > FILES_LIMIT:  # enough: the list is cut below
                break
        names = "\n".join(found)
    if not names:
        return []
    if len(names) > FILES_LIMIT:
        names = names[:FILES_LIMIT].rsplit("\n", 1)[0] + "\n[cut off here: the list is longer]"
    return ["", "Files of the checkout, relative to %s (collected by ping-claude):" % workdir, names]


def run_second(model, parts, workdir, home, on_start):
    """One answer of the second advisor: a fresh, read-only run of the Antigravity CLI."""
    cwd = os.path.join(home, "second")  # a neutral directory, as for Claude
    os.makedirs(cwd, exist_ok=True)
    # The CLI takes its prompt as an argument only. The ping goes into a file that it reads:
    # an argument has a size limit, and every user of the machine can see it in the process list.
    ping = os.path.join(cwd, "ping-%s.md" % uuid.uuid4().hex)
    cmd = [
        env("AGY_BIN", "agy"),
        "--print=Read the file %s in full, then answer the ping in it. The file holds your "
        "instructions and the question." % ping,
        "--model", model,
        "--disable-slash-commands",
        "--add-dir", workdir,
        # For this run only, and stronger than the user's allow rules.
        "--settings", json.dumps({"permissions": {"deny": list(SECOND_DENY)}}),
        "--output-format", "json",
    ]
    try:
        append(ping, "\n".join([SECOND_PROMPT, ""] + parts + tracked_files(workdir)) + "\n")
        code, stdout, stderr = run_cli(cmd, "", cwd, "Antigravity", on_start=on_start)
    finally:
        try:
            os.remove(ping)
        except OSError:
            pass
    if code is None:
        raise AdvisorError("it did not answer within PING_CLAUDE_TIMEOUT.")
    try:
        data = json.loads(stdout)
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    answer = data.get("response")
    if code != 0 or data.get("status") != "SUCCESS" or not isinstance(answer, str) or not answer.strip():
        detail = str(data.get("error") or stderr.strip() or stdout.strip() or "no output")[-2000:]
        raise AdvisorError(detail + (NO_NETWORK if NETWORK_ERROR.search(detail) else ""))
    return answer


def ask(question, workdir, thread, context="", paths=(), model=None, effort=None, branch=False):
    """Send one ping and return the reply: answer, model, effort. With PING_CLAUDE_SECOND the
    second advisor gets the same ping at the same time, and its opinion comes back as "second".
    If only the second advisor answers, the reply has Claude's "error" in place of an answer."""
    name = second_model()
    if not name:
        return consult(question, workdir, thread, context, paths, model, effort, branch)
    second, procs, runs, dropped = {"model": name}, [], [], threading.Event()
    label = thread_name(thread) if branch else thread  # as the log has it for Claude

    def running(proc):
        procs.append(proc)
        if dropped.is_set():  # the ping was given up in the moment this one started
            halt(proc)

    def beside(parts, workdir, home):
        started = time.time()

        def run():
            try:
                if dropped.is_set():
                    return
                second["answer"] = run_second(name, parts, workdir, home, running)
            except Exception as e:  # the ping is still worth Claude's answer
                second["error"] = str(e)
            if dropped.is_set() or STOPPING.is_set():
                return  # we stopped it: that is no failure of its own to log
            second["seconds"] = round(time.time() - started, 1)
            append(os.path.join(home, "log.jsonl"), json.dumps(dict(
                second, ts=started, thread=label, workdir=workdir, second=name, question=question)) + "\n")

        runs.append(threading.Thread(target=run, daemon=True))
        runs[0].start()

    try:
        reply = consult(question, workdir, thread, context, paths, model, effort, branch, beside)
    except AdvisorError as e:
        if STOPPING.is_set():  # we are shutting down: let its run end and clear up before we go
            dropped.set()
            for run in runs:
                run.join(5)
        if not runs or STOPPING.is_set():  # no ping was sent, or nobody is left to hear the answer
            raise
        for run in runs:  # Claude cannot be asked: the second advisor's answer is worth the wait
            run.join()
        if "answer" not in second:
            raise AdvisorError("%s The second advisor (%s) could not answer either: %s" % (
                e, name, second.get("error")))
        return {"error": str(e), "second": second}
    except BaseException:  # the ping is given up: stop the second advisor too
        dropped.set()
        for proc in procs:
            if proc.poll() is None:
                halt(proc)
        for run in runs:
            run.join(5)
        raise
    for run in runs:
        run.join()
    return dict(reply, second=second)


def consult(question, workdir, thread, context="", paths=(), model=None, effort=None, branch=False,
            beside=None):
    """Send one ping to the repository's advisor and return its reply: answer, model, effort.
    With branch, the thread asks on its own branch of the advisor, not in the shared session.
    beside is called with the ping once it is put together, before Claude is asked."""
    model, effort = advisor_model(model), advisor_effort(effort)
    thread = thread_name(thread) if branch else thread
    workdir = os.path.realpath(workdir)
    if not os.path.isdir(workdir):
        raise AdvisorError("workdir is not a directory: %s" % workdir)
    home = state_dir(repo_scope(workdir))
    parts = ["[ping from worker thread %s%s | workdir %s]" % (
        thread, ", on its own branch" if branch else "", workdir), "", "Question:", question.strip()]
    if context and context.strip():
        parts += ["", "Worker's context (unverified; check it against the code):", context.strip()]
    if paths:  # Claude runs in a neutral directory, so relative paths are anchored here
        parts += ["", "Files the worker points at:"] + [
            "- %s" % os.path.join(workdir, str(p)) for p in paths]
    changes = uncommitted(workdir)
    if changes:
        parts += ["", "Uncommitted changes in the worker's checkout (collected by ping-claude, "
                  "not by the worker):", changes]
    if beside:
        beside(parts, workdir, home)
    started = time.time()
    record = {"ts": started, "thread": thread, "workdir": workdir, "model": model, "effort": effort,
              "question": question, "context": context}
    if branch:
        record["branch"] = True
    # The shared advisor has one lock, and each branch has its own: a branch answers while the
    # shared advisor and the other branches are busy.
    shared = os.path.join(home, "lock")
    with FileLock(os.path.join(home, "thread.%s.lock" % thread) if branch else shared):
        try:
            sessions = read_sessions(home)
            # Each model is its own advisor, with its own memory. An alias such as "fable"
            # points at the full model name it resolved to, so both reach the same advisor.
            key = sessions.get(model, {}).get("alias_of") or model
            main = sessions.get(key) or {}
            base = (main.get("session_id"), main.get("pings", 0))  # what a branch is a copy of
            slot = "%s/%s" % (key, thread) if branch else key
            session = sessions.get(slot) or {}
            if branch and (session.get("base"), session.get("base_pings")) != base:
                session = {}  # the shared advisor was asked since: branch again, from what it knows now

            def prompt():
                """The ping, with what the session that answers it has not been told about other
                branches: a copy knows what the shared advisor was told, and then what it was told."""
                return "\n".join(parts + other_branches(
                    home, thread if branch else None,
                    max(main.get("asked") or 0, session.get("asked") or 0), branch and not session))

            reply, session_id = None, session.get("session_id")
            if session_id:
                try:
                    reply = run_claude(prompt(), workdir, home, model, effort, "--resume", session_id)
                except AdvisorError as e:
                    if "No conversation found" not in str(e):
                        raise
                    session = {}  # the stored session is gone; start a new one
            if reply is None and branch and base[0]:
                # The shared advisor must be at rest while it is copied. Branches copy it together.
                with FileLock(shared, shared=True):
                    main = read_sessions(home).get(key) or {}  # it may have been asked while we waited
                    base = (main.get("session_id"), main.get("pings", 0))
                    if base[0]:
                        session_id = str(uuid.uuid4())
                        try:
                            reply = run_claude(prompt(), workdir, home, model, effort, "--resume", base[0],
                                               "--fork-session", "--session-id", session_id)
                        except AdvisorError as e:
                            if "No conversation found" not in str(e):
                                raise
            if reply is None:
                session_id = str(uuid.uuid4())
                reply = run_claude(prompt(), workdir, home, model, effort, "--session-id", session_id)
            with FileLock(os.path.join(home, "sessions.lock")):  # other pings store theirs meanwhile
                sessions = read_sessions(home)
                if key == model and reply["model"] != model:  # first ping under this name
                    key = reply["model"]
                    sessions[model] = {"alias_of": key}
                    slot = "%s/%s" % (key, thread) if branch else key
                    known = sessions.get(slot) or {}
                    if known.get("session_id"):  # the advisor already exists under its full name
                        session, session_id = known, known["session_id"]
                        base = (known.get("base"), known.get("base_pings"))
                # asked: since when this session has not been told what the branches were asked
                sessions[slot] = {"session_id": session_id, "pings": session.get("pings", 0) + 1,
                                  "updated": time.time(), "asked": started}
                if branch:
                    sessions[slot].update(model=key, thread=thread, base=base[0], base_pings=base[1])
                write_sessions(home, sessions)
            record["answer"], record["answered_by"] = reply["answer"], reply["model"]
            if branch:
                os.makedirs(os.path.dirname(branch_file(home, thread)), exist_ok=True)
                append(branch_file(home, thread), "## %s | workdir %s\n\nQuestion:\n%s\n\n%sAnswer of %s:\n%s\n\n" % (
                    time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(started)), workdir, question.strip(),
                    "Worker's context (unverified):\n%s\n\n" % context.strip() if context and context.strip() else "",
                    reply["model"], reply["answer"].strip()))
            return reply
        except AdvisorError as e:
            record["error"] = str(e)
            raise
        except BaseException:  # SIGTERM or Ctrl-C during a shell `ask`
            record["error"] = "interrupted"
            raise
        finally:
            record["seconds"] = round(time.time() - started, 1)
            append(os.path.join(home, "log.jsonl"), json.dumps(record) + "\n")


def wrap(reply):
    second = reply.get("second")
    if "answer" not in reply:  # Claude failed, and the second advisor stands in for it
        return ('Claude could not answer: %s\n\n<second_opinion model="%s">\n%s\n</second_opinion>\n\n%s '
                "Only the second advisor answered this ping. Say so in your report, with the reason why "
                "Claude gave no answer." % (reply["error"], second["model"], second["answer"].strip(), CONTRACT))
    text = '<claude_opinion model="%s" effort="%s">\n%s\n</claude_opinion>\n\n' % (
        reply["model"], reply["effort"], reply["answer"].strip())
    if not second:
        return text + CONTRACT
    if "answer" not in second:
        return text + CONTRACT + " The second advisor (%s) could not answer: %s" % (
            second["model"], second.get("error"))
    return text + '<second_opinion model="%s">\n%s\n</second_opinion>\n\n%s' % (
        second["model"], second["answer"].strip(), SECOND_CONTRACT)


def activity(kind, item):
    """One Codex event in a few words: what the subagent is doing."""
    what = str(item.get("type") or "")
    text = " ".join(str(item.get("command" if what == "command_execution" else "text") or "").split())
    text = text[:160] + ("..." if len(text) > 160 else "")
    if what == "command_execution":
        if kind == "item.started":
            return "running `%s`" % text
        return "ran `%s` (exit code %s)" % (text, item.get("exit_code"))
    if what == "agent_message":
        return 'said "%s"' % text
    return what.replace("_", " ") or "working"


def delegate(task, workdir, session=None, model=None, effort=None, watch=None):
    """Run one subagent turn with the Codex CLI and return its report, session, model and effort.
    watch(note, offline) is called while it runs: with its latest step, or when it loses the network."""
    model, effort, fast = subagent_settings(model, effort)
    workdir = os.path.realpath(workdir)
    if not os.path.isdir(workdir):
        raise AdvisorError("workdir is not a directory: %s" % workdir)
    session = str(session or "").strip()
    if session and not SESSION_ID.match(session):  # also keeps a CLI flag out of this place
        raise AdvisorError("Not a subagent session: %r" % session)
    cmd = [env("CODEX_BIN", "codex"), "exec"] + (["resume", session] if session else []) + [
        "--json", "--skip-git-repo-check", "--model", model,
        # Sandboxed: the subagent writes inside workdir, which is its cwd. Never the bypass flag.
        "-c", 'sandbox_mode="workspace-write"',
        "-c", 'approval_policy="never"',  # nobody is there to approve; the sandbox is the limit
        "-c", 'model_reasoning_effort="%s"' % effort,
        # Codex's fast mode: quicker answers for more usage. A model without it ignores this.
    ] + (["-c", 'service_tier="fast"'] if fast else []) + ["-"]
    prompt = task.strip() if session else "%s\n\nTask:\n%s" % (SUBAGENT_PROMPT, task.strip())
    # If Codex has ping-claude among its own MCP servers, that copy must not hand out
    # subagents again: a subagent does not start subagents.
    got = {"session": session, "report": "", "error": "", "offline": ""}

    def seen(line):  # one JSON event per line, read as it arrives; the last agent message is the report
        try:
            event = json.loads(line)
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        kind, item = event.get("type"), event.get("item")
        item = item if isinstance(item, dict) else {}
        if kind == "thread.started":
            got["session"] = str(event.get("thread_id") or got["session"])
        elif kind == "turn.failed" and isinstance(event.get("error"), dict):
            got["error"] = str(event["error"].get("message") or got["error"])
        elif kind == "error" and "reconnecting" in str(event.get("message")).lower():
            got["offline"] = str(event["message"])  # Codex lost the network and keeps trying
            if watch:
                watch(None, True)
        elif kind == "error":
            got["error"] = str(event.get("message") or got["error"])
        elif kind in ("item.started", "item.completed") and item.get("type") not in (None, "error"):
            if kind == "item.completed" and item.get("type") == "agent_message":
                got["report"] = str(item.get("text") or got["report"])
            got["offline"] = ""  # it works again, so the network is back
            if watch:
                watch(activity(kind, item), False)

    code, _, stderr = run_cli(cmd, prompt, workdir, "Codex",
                              dict(os.environ, PING_CLAUDE_SUBAGENTS="off"), seen)
    session, report, error = got["session"], got["report"], got["error"] or got["offline"]
    # A subagent that stops half-way is not lost: its changes are on disk and its session can go on.
    resume = " To continue it, pass session %s." % session if session else ""
    if code is None:
        raise AdvisorError(
            "The subagent did not finish within PING_CLAUDE_TIMEOUT and was stopped.%s What it changed "
            "so far is in the checkout.%s" % (
                " It had lost its network connection and was waiting to reconnect." if got["offline"] else "",
                resume))
    if code != 0 or not report:
        reason = (error or stderr.strip() or "no output")[-2000:]
        raise AdvisorError(reason + (NO_NETWORK if NETWORK_ERROR.search(reason) else "") + (
            " What it changed so far is in the checkout." + resume if session else ""))
    return {"report": report, "session": session, "model": model, "effort": effort}


def wrap_report(result):
    return '<subagent_report model="%s" effort="%s" session="%s">\n%s\n</subagent_report>\n\n%s' % (
        result["model"], result["effort"], result["session"], result["report"].strip(),
        SUBAGENT_CONTRACT + (SUBAGENT_CHECKPOINT if proactive() else ""))


class Job:
    def __init__(self, who, where=""):
        self.who = who  # "Claude" or "The subagent"
        self.where = where  # its workdir, for the person who reads a notification
        self.ticket = uuid.uuid4().hex[:8]
        self.started = time.time()
        self.done = threading.Event()
        self.answer = None
        self.error = None
        # What a subagent is doing, as its events say while it runs.
        self.changed = threading.Condition()
        self.note = ""  # its latest step
        self.noted = self.started
        self.offline = None  # since when it has had no network
        self.told = False  # this drop has lasted long enough to be reported
        self.news = False  # the network went or came back, and no waiting call has said so yet

    def see(self, note, offline):
        """One event of the running subagent: its latest step, or that it lost the network."""
        with self.changed:
            now = time.time()
            if offline:
                if self.offline is None:  # a short drop heals by itself: report it only if it lasts
                    self.offline = now
                    alarm = threading.Timer(seconds("OFFLINE_AFTER", "20"), self.alarm, [now])
                    alarm.daemon = True
                    alarm.start()
                return
            back, self.offline, self.told = self.told, None, False
            self.note, self.noted = note, now
            if back:
                self.news = True
                self.changed.notify_all()
        if back:
            notify("online", "The network is back. The subagent in %s goes on." % self.where)

    def alarm(self, since):
        """The network has been gone for too long to be a short drop: wake the waiting call."""
        with self.changed:
            if self.offline != since or self.done.is_set():
                return  # it came back in time
            self.told = self.news = True
            self.changed.notify_all()
        notify("offline", "The subagent in %s lost its network connection and is waiting to reconnect."
               % self.where)

    def finish(self):
        with self.changed:
            self.done.set()
            self.changed.notify_all()
        if self.error:
            notify("failed", "%s could not finish in %s: %s" % (self.who, self.where, self.error[:500]))

    def wait(self, limit):
        """Block until the job ends, the network state changes, or the limit runs out.
        Returns what to tell the worker about a job that still runs, else None."""
        with self.changed:
            self.changed.wait_for(lambda: self.done.is_set() or self.news, limit)
            news, self.news = self.news, False
            if self.done.is_set():
                return None
            now = time.time()
            if self.offline is None:
                state = "is on the network again and goes on" if news else "is still working"
                detail = " Its latest step, %d s ago: %s." % (now - self.noted, self.note) if self.note else ""
            else:
                state = "has lost its network connection" if news else "is still working"
                detail = (" It has had no network connection for %d s. It is waiting to reconnect and goes "
                          "on by itself when the network is back, so do not start another subagent for "
                          "this task." % (now - self.offline))
            return "%s %s (ticket %s, %d s so far).%s%s" % (
                self.who, state, self.ticket, now - self.started, detail, " Tell the user now." if news else "")


class Server:
    """MCP over stdio: one JSON-RPC message per line."""

    def __init__(self):
        self.thread = env("THREAD", uuid.uuid4().hex[:4])
        self.subagents = subagents_enabled()
        self.tools = [dict(TOOLS[0], description=ask_description())] + TOOLS[1:] + (
            SUBAGENT_TOOLS if self.subagents else [])
        self.jobs = {}
        self.last = {}  # the newest job of each kind, by the tool that waits for it
        self.out_lock = threading.Lock()

    def send(self, message):
        with self.out_lock:
            sys.stdout.write(json.dumps(message) + "\n")
            sys.stdout.flush()

    def serve(self):
        for raw in sys.stdin.buffer:
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                self.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                continue
            for item in message if isinstance(message, list) else [message]:
                threading.Thread(target=self.handle, args=(item,), daemon=True).start()

    def handle(self, message):
        if not isinstance(message, dict) or "method" not in message or message.get("id") is None:
            return  # notifications and responses need no reply
        request_id, method, params = message["id"], message["method"], message.get("params") or {}
        try:
            if method == "initialize":
                wanted = params.get("protocolVersion")
                result = {
                    "protocolVersion": wanted if wanted in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "ping-claude", "version": __version__},
                    "instructions": ask_description() + (
                        "\n\n" + SUBAGENT_DESCRIPTION if self.subagents else ""),
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": self.tools}
            elif method == "tools/call":
                text, failed = self.call_tool(params.get("name"), params.get("arguments") or {})
                result = {"content": [{"type": "text", "text": text}], "isError": failed}
            else:
                self.send({"jsonrpc": "2.0", "id": request_id,
                           "error": {"code": -32601, "message": "Method not found: %s" % method}})
                return
        except Exception as e:  # a bad request must not take the server down
            self.send({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32603, "message": str(e)}})
            return
        self.send({"jsonrpc": "2.0", "id": request_id, "result": result})

    def call_tool(self, name, args):
        known = name in ("ask_claude", "claude_reply") or (
            self.subagents and name in ("run_subagent", "subagent_reply"))
        if known and name in STARTS:
            need, who, waiter = STARTS[name]
            if not isinstance(args.get(need), str) or not args[need].strip():
                return "%s needs a non-empty %s." % (name, need), True
            job = Job(who, str(args.get("workdir") or os.getcwd()))
            self.jobs[job.ticket] = self.last[waiter] = job
            # Not a daemon thread: if the agent session ends mid-question, this process
            # stays alive until Claude finishes, so the session lock is never dropped early.
            # It must be said outright, because a thread inherits daemon from its parent.
            threading.Thread(target=self.run_job, args=(job, name, args), daemon=False).start()
        elif known:
            job = self.jobs.get(args.get("ticket")) if args.get("ticket") else self.last.get(name)
            if job is None:
                return "No %s is waiting for an answer in this thread." % (
                    "question" if name == "claude_reply" else "subagent"), True
        else:
            raise ValueError("Unknown tool: %s" % name)

        wait = args.get("wait_seconds")
        if not isinstance(wait, int) or isinstance(wait, bool) or wait < 0:
            wait = seconds("WAIT", "50")
        running = job.wait(wait)
        if running:
            waiter = "claude_reply" if job.who == "Claude" else "subagent_reply"
            return "%s Call %s with this ticket to keep waiting. Do not guess the result." % (
                running, waiter), False
        if job.error:
            return "%s could not finish: %s" % (job.who, job.error), True
        return job.answer, False

    def run_job(self, job, name, args):
        workdir = args.get("workdir") or os.getcwd()
        try:
            if name == "ask_claude":
                named = args.get("thread")  # a thread that names itself asks on its own branch
                job.answer = wrap(ask(
                    args["question"], workdir, named or self.thread, args.get("context") or "",
                    args.get("paths") or (), args.get("model"), args.get("effort"), bool(named),
                ))
            else:
                job.answer = wrap_report(delegate(
                    args["task"], workdir, args.get("session"), args.get("model"), args.get("effort"),
                    job.see))
        except Exception as e:
            job.error = str(e)
        finally:
            job.finish()


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="ping-claude",
        description="One read-only Claude advisor that any coding agent can ping over MCP, "
                    "plus optional Codex subagents.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve", help="run the MCP server on stdio (the default)")
    asker = sub.add_parser("ask", help="ask from a shell, for agents without MCP")
    asker.add_argument("question", help="the question, or - to read it from stdin")
    asker.add_argument("--context", default="", help="your position and evidence")
    asker.add_argument("--thread", help="your own name, when you are one of several agents: you then "
                                        "ask on your own branch of the advisor")
    asker.add_argument("--model", help="advisor model for this question (default: PING_CLAUDE_MODEL)")
    asker.add_argument("--effort", choices=EFFORTS, help="effort for this question (default: PING_CLAUDE_EFFORT)")
    status = sub.add_parser("status", help="show the advisor sessions and branches for this repository")
    reset = sub.add_parser("reset", help="forget the advisor sessions and branches; the next ping starts a new one")
    reset.add_argument("--model", help="forget only this model's session and its branches (default: all of them)")
    for command in (asker, status, reset):
        command.add_argument("--workdir", default=os.getcwd(), help="checkout or worktree (default: here)")
    args = parser.parse_args(argv)

    try:
        tools = advisor_tools()  # fail at startup, not on the first ping
        model, effort = advisor_model(), advisor_effort()
        seconds("WAIT", "50")
        seconds("TIMEOUT", "1800")
        seconds("OFFLINE_AFTER", "20")
        subagents = subagent_settings() if subagents_enabled() else None
        checkpoints, second = proactive(), second_model()
        if threading.current_thread() is threading.main_thread():
            for name in ("SIGTERM", "SIGHUP"):
                if hasattr(signal, name):
                    signal.signal(getattr(signal, name), stop)
        if args.command in (None, "serve"):
            Server().serve()
        elif args.command == "ask":
            question = sys.stdin.read() if args.question == "-" else args.question
            print(wrap(ask(question, args.workdir, args.thread or env("THREAD", "cli"), args.context,
                           model=args.model, effort=args.effort, branch=bool(args.thread))))
        else:
            scope = repo_scope(os.path.realpath(args.workdir))
            home = state_dir(scope)
            if args.command == "reset":
                with FileLock(os.path.join(home, "lock")), FileLock(os.path.join(home, "sessions.lock")):
                    sessions = read_sessions(home)
                    if args.model:  # the model's session, its aliases and its branches
                        gone = sessions.get(args.model, {}).get("alias_of") or args.model
                        for entry in sessions.values():  # what its branches had asked
                            if entry.get("model") == gone and entry.get("thread") \
                                    and os.path.exists(branch_file(home, entry["thread"])):
                                os.remove(branch_file(home, entry["thread"]))
                        sessions = {name: entry for name, entry in sessions.items()
                                    if gone not in (name, entry.get("alias_of"), entry.get("model"))}
                    else:
                        sessions = {}
                        kept = os.path.dirname(branch_file(home, "any"))  # what the branches had asked
                        for name in os.listdir(kept) if os.path.isdir(kept) else ():
                            os.remove(os.path.join(kept, name))
                    write_sessions(home, sessions)
                print("Advisor %s for %s forgotten." % (
                    "session of %s" % args.model if args.model else "sessions", scope))
            else:
                sessions = read_sessions(home)
                print("scope:    %s" % scope)
                print("state:    %s" % home)
                print("model:    %s (default)" % model)
                print("effort:   %s (default)" % effort)
                print("tools:    %s" % tools)
                print("proactive: %s" % ("on" if checkpoints else "off"))
                print("second:   %s" % (second or "off"))
                print("subagents: %s" % ("%s, effort %s, fast %s" % (
                    subagents[0], subagents[1], "on" if subagents[2] else "off") if subagents else "off"))
                for name in sorted(sessions):
                    if sessions[name].get("alias_of"):
                        print("alias:    %s -> %s" % (name, sessions[name]["alias_of"]))
                    elif sessions[name].get("thread"):
                        print("branch:   %s of %s  pings=%s  %s" % (
                            sessions[name]["thread"], sessions[name].get("model"),
                            sessions[name].get("pings", 0), sessions[name].get("session_id")))
                    else:
                        print("session:  %s  pings=%s  %s" % (
                            name, sessions[name].get("pings", 0), sessions[name].get("session_id")))
                if not sessions:
                    print("session:  (none yet)")
    except AdvisorError as e:
        print("ping-claude: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
