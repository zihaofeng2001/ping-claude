#!/usr/bin/env python3
"""A stand-in for the Claude Code CLI, so the tests need no network and no account.

It understands the flags ping-claude passes, records every call in $FAKE_LOG,
sleeps $FAKE_SLEEP seconds, and remembers sessions in $FAKE_SESSIONS the way
the real CLI does: --resume fails for a session that --session-id never created,
--resume with --fork-session copies a session under the new --session-id,
and a model the account cannot use is an error. $FAKE_ERROR is the message of a call
that fails, such as the one the real CLI prints when the network is gone.
"""
import json
import os
import sys
import time

ALIASES = {"fable": "claude-fable-5-2", "opus": "claude-opus-5-5"}

args = sys.argv[1:]
prompt = sys.stdin.read()
started = time.time()


def value(flag):
    return args[args.index(flag) + 1] if flag in args else None


pid_file = os.environ.get("FAKE_PID")
if pid_file:
    with open(pid_file, "w") as f:
        f.write(str(os.getpid()))

model = value("--model")
if model == "unavailable-model":
    print(json.dumps({"type": "result", "is_error": True, "result":
                      "There's an issue with the selected model (%s). It may not exist "
                      "or you may not have access to it." % model}))
    sys.exit(1)

if os.environ.get("FAKE_ERROR"):
    print(json.dumps({"type": "result", "is_error": True, "result": os.environ["FAKE_ERROR"]}))
    sys.exit(1)

sessions_path = os.environ["FAKE_SESSIONS"]  # one id per line, so that parallel calls can add theirs
try:
    with open(sessions_path) as f:
        sessions = f.read().split()
except OSError:
    sessions = []

resume, new, fork = value("--resume"), value("--session-id"), "--fork-session" in args
if resume and new and not fork:
    sys.stderr.write("Error: --session-id can only be used with --continue or --resume if "
                     "--fork-session is also specified.\n")
    sys.exit(1)
if resume and resume not in sessions:
    sys.stderr.write("No conversation found with session ID: %s\n" % resume)
    sys.exit(1)
if new:
    with open(sessions_path, "a") as f:
        f.write(new + "\n")

time.sleep(float(os.environ.get("FAKE_SLEEP", "0")))

with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps({"args": args, "prompt": prompt, "cwd": os.getcwd(),
                        "start": started, "end": time.time()}) + "\n")

question = prompt.split("Question:\n", 1)[-1].splitlines()[0]
print(json.dumps({"type": "result", "is_error": False, "session_id": new if fork else resume or new,
                  "result": "FAKE ANSWER to: " + question,
                  # like the real CLI: the full name of the advisor model, plus a small helper model
                  "modelUsage": {ALIASES.get(model, model): {"outputTokens": 40},
                                 "claude-haiku-5-5": {"outputTokens": int(os.environ["FAKE_HELPER_TOKENS"])
                                                      if "FAKE_HELPER_TOKENS" in os.environ else None}}}))
