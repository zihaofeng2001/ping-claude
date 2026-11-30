#!/usr/bin/env python3
"""ping-claude: one read-only Claude advisor that any coding agent can ping.

A zero-dependency MCP server (stdio). Every agent session that loads it gets
two tools, ask_claude and claude_reply. All sessions that work on the same
repository share ONE persistent Claude Code session per advisor model,
serialized by a file lock and started with read-only tools, so the advisor
cannot change code.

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

__version__ = "0.3.0"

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

ADVISOR_PROMPT = (
    "You are a standing second-opinion advisor for several coding agents (workers) that "
    "work in parallel. You are read-only: you cannot edit files or run commands. Each "
    "message is a ping from one worker, tagged with its thread and working directory. "
    "You keep your memory across pings and threads, so say so when one thread's plan "
    "conflicts with another's. The worker's context is unverified: read the code yourself "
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
    return ASK_DESCRIPTION % (CHECKPOINTS if proactive() else "")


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
    os.makedirs(os.path.join(path, "cwd"), exist_ok=True)
    os.chmod(path, 0o700)  # the log holds questions, code excerpts and answers
    return path


class FileLock:
    """Exclusive lock shared by every ping-claude process and thread on this machine."""

    def __init__(self, path):
        self.path = path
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
                    fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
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
    """The advisor sessions of one repository: one per model."""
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


def stop(signum, frame):
    """The agent session is shutting us down: take Claude along, or it would run on unlocked."""
    STOPPING.set()
    for proc in list(RUNNING):
        proc.terminate()
    raise SystemExit(128 + signum)


def run_cli(cmd, prompt, cwd, name, env=None):
    """Run one agent CLI to its end: exit code, stdout, stderr. The code is None after a timeout."""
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
    try:
        stdout, stderr = proc.communicate(prompt, timeout=seconds("TIMEOUT", "1800") or None)
    except subprocess.TimeoutExpired:
        proc.kill()
        stdout, stderr = proc.communicate()
        return None, stdout, stderr
    finally:
        RUNNING.discard(proc)
    return proc.returncode, stdout, stderr


def run_claude(prompt, workdir, home, model, effort, session_flag, session_id):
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
        session_flag, session_id,
        "--output-format", "json",
    ]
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
        detail = data.get("result") or stderr.strip() or stdout.strip() or "no output"
        raise AdvisorError(str(detail)[-2000:])
    # Claude Code may also bill a small helper model. The advisor is the entry that carries
    # the requested name ("fable" in "claude-fable-5-2"), else the one that wrote the most.
    usage = data.get("modelUsage")
    usage = {name: stats.get("outputTokens") or 0
             for name, stats in (usage if isinstance(usage, dict) else {}).items() if isinstance(stats, dict)}
    named = {name: tokens for name, tokens in usage.items() if model.split("[")[0] in name}
    answered_by = max(named or usage, key=(named or usage).get) if usage else model
    return {"answer": data["result"], "model": answered_by, "effort": effort}


def ask(question, workdir, thread, context="", paths=(), model=None, effort=None):
    """Send one ping to the repository's advisor and return its reply: answer, model, effort."""
    model, effort = advisor_model(model), advisor_effort(effort)
    workdir = os.path.realpath(workdir)
    if not os.path.isdir(workdir):
        raise AdvisorError("workdir is not a directory: %s" % workdir)
    home = state_dir(repo_scope(workdir))
    parts = ["[ping from worker thread %s | workdir %s]" % (thread, workdir), "", "Question:", question.strip()]
    if context and context.strip():
        parts += ["", "Worker's context (unverified; check it against the code):", context.strip()]
    if paths:  # Claude runs in a neutral directory, so relative paths are anchored here
        parts += ["", "Files the worker points at:"] + [
            "- %s" % os.path.join(workdir, str(p)) for p in paths]
    changes = uncommitted(workdir)
    if changes:
        parts += ["", "Uncommitted changes in the worker's checkout (collected by ping-claude, "
                  "not by the worker):", changes]
    prompt = "\n".join(parts)

    started = time.time()
    record = {"ts": started, "thread": thread, "workdir": workdir, "model": model, "effort": effort,
              "question": question, "context": context}
    with FileLock(os.path.join(home, "lock")):
        sessions = read_sessions(home)
        # Each model is its own advisor, with its own memory. An alias such as "fable"
        # points at the full model name it resolved to, so both reach the same advisor.
        key = sessions.get(model, {}).get("alias_of") or model
        session = sessions.get(key) or {}
        session_id = session.get("session_id")
        try:
            reply = None
            if session_id:
                try:
                    reply = run_claude(prompt, workdir, home, model, effort, "--resume", session_id)
                except AdvisorError as e:
                    if "No conversation found" not in str(e):
                        raise
                    session = {}  # the stored session is gone; start a new one
            if reply is None:
                session_id = str(uuid.uuid4())
                reply = run_claude(prompt, workdir, home, model, effort, "--session-id", session_id)
            if key == model and reply["model"] != model:  # first ping under this name
                key = reply["model"]
                sessions[model] = {"alias_of": key}
                known = sessions.get(key) or {}
                if known.get("session_id"):  # the advisor already exists under its full name
                    session, session_id = known, known["session_id"]
            sessions[key] = {"session_id": session_id, "pings": session.get("pings", 0) + 1,
                             "updated": time.time()}
            write_sessions(home, sessions)
            record["answer"], record["answered_by"] = reply["answer"], reply["model"]
            return reply
        except AdvisorError as e:
            record["error"] = str(e)
            raise
        except BaseException:  # SIGTERM or Ctrl-C during a shell `ask`
            record["error"] = "interrupted"
            raise
        finally:
            record["seconds"] = round(time.time() - started, 1)
            with open(os.path.join(home, "log.jsonl"), "a") as f:
                f.write(json.dumps(record) + "\n")


def wrap(reply):
    return '<claude_opinion model="%s" effort="%s">\n%s\n</claude_opinion>\n\n%s' % (
        reply["model"], reply["effort"], reply["answer"].strip(), CONTRACT)


def delegate(task, workdir, session=None, model=None, effort=None):
    """Run one subagent turn with the Codex CLI and return its report, session, model and effort."""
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
    code, stdout, stderr = run_cli(cmd, prompt, workdir, "Codex",
                                   dict(os.environ, PING_CLAUDE_SUBAGENTS="off"))

    report = error = ""
    for line in stdout.splitlines():  # one JSON event per line; the last agent message is the report
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind, item = event.get("type"), event.get("item")
        if kind == "thread.started":
            session = str(event.get("thread_id") or session)
        elif kind == "item.completed" and isinstance(item, dict) and item.get("type") == "agent_message":
            report = str(item.get("text") or report)
        elif kind == "turn.failed" and isinstance(event.get("error"), dict):
            error = str(event["error"].get("message") or error)
        elif kind == "error":
            error = str(event.get("message") or error)
    if code is None:
        raise AdvisorError(
            "The subagent did not finish within PING_CLAUDE_TIMEOUT and was stopped. What it changed "
            "so far is in the checkout.%s" % (" To continue it, pass session %s." % session if session else ""))
    if code != 0 or not report:
        raise AdvisorError((error or stderr.strip() or "no output")[-2000:])
    return {"report": report, "session": session, "model": model, "effort": effort}


def wrap_report(result):
    return '<subagent_report model="%s" effort="%s" session="%s">\n%s\n</subagent_report>\n\n%s' % (
        result["model"], result["effort"], result["session"], result["report"].strip(),
        SUBAGENT_CONTRACT + (SUBAGENT_CHECKPOINT if proactive() else ""))


class Job:
    def __init__(self, who):
        self.who = who  # "Claude" or "The subagent"
        self.ticket = uuid.uuid4().hex[:8]
        self.started = time.time()
        self.done = threading.Event()
        self.answer = None
        self.error = None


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
            job = Job(who)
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
        if not job.done.wait(wait):
            waiter = "claude_reply" if job.who == "Claude" else "subagent_reply"
            return (
                "%s is still working (ticket %s, %d s so far). Call %s with this ticket to keep "
                "waiting. Do not guess the result."
                % (job.who, job.ticket, time.time() - job.started, waiter)
            ), False
        if job.error:
            return "%s could not finish: %s" % (job.who, job.error), True
        return job.answer, False

    def run_job(self, job, name, args):
        workdir = args.get("workdir") or os.getcwd()
        try:
            if name == "ask_claude":
                job.answer = wrap(ask(
                    args["question"], workdir, self.thread, args.get("context") or "",
                    args.get("paths") or (), args.get("model"), args.get("effort"),
                ))
            else:
                job.answer = wrap_report(delegate(
                    args["task"], workdir, args.get("session"), args.get("model"), args.get("effort")))
        except Exception as e:
            job.error = str(e)
        finally:
            job.done.set()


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
    asker.add_argument("--thread", default=env("THREAD", "cli"), help="name of the asking thread")
    asker.add_argument("--model", help="advisor model for this question (default: PING_CLAUDE_MODEL)")
    asker.add_argument("--effort", choices=EFFORTS, help="effort for this question (default: PING_CLAUDE_EFFORT)")
    status = sub.add_parser("status", help="show the advisor session for this repository")
    reset = sub.add_parser("reset", help="forget the advisor session; the next ping starts a new one")
    reset.add_argument("--model", help="forget only this model's session (default: all of them)")
    for command in (asker, status, reset):
        command.add_argument("--workdir", default=os.getcwd(), help="checkout or worktree (default: here)")
    args = parser.parse_args(argv)

    try:
        tools = advisor_tools()  # fail at startup, not on the first ping
        model, effort = advisor_model(), advisor_effort()
        seconds("WAIT", "50")
        seconds("TIMEOUT", "1800")
        subagents = subagent_settings() if subagents_enabled() else None
        checkpoints = proactive()
        if threading.current_thread() is threading.main_thread():
            for name in ("SIGTERM", "SIGHUP"):
                if hasattr(signal, name):
                    signal.signal(getattr(signal, name), stop)
        if args.command in (None, "serve"):
            Server().serve()
        elif args.command == "ask":
            question = sys.stdin.read() if args.question == "-" else args.question
            print(wrap(ask(question, args.workdir, args.thread, args.context,
                           model=args.model, effort=args.effort)))
        else:
            scope = repo_scope(os.path.realpath(args.workdir))
            home = state_dir(scope)
            if args.command == "reset":
                with FileLock(os.path.join(home, "lock")):
                    sessions = read_sessions(home)
                    if args.model:
                        gone = sessions.get(args.model, {}).get("alias_of") or args.model
                        sessions = {name: entry for name, entry in sessions.items()
                                    if gone not in (name, entry.get("alias_of"))}
                    else:
                        sessions = {}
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
                print("subagents: %s" % ("%s, effort %s, fast %s" % (
                    subagents[0], subagents[1], "on" if subagents[2] else "off") if subagents else "off"))
                for name in sorted(sessions):
                    if sessions[name].get("alias_of"):
                        print("alias:    %s -> %s" % (name, sessions[name]["alias_of"]))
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
