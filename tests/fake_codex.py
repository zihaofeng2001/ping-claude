#!/usr/bin/env python3
"""A stand-in for the Codex CLI, so the subagent tests need no network and no account.

It understands `codex exec [resume <session>] --json ... -`, prints the same kind of
JSON events as the real CLI, records every finished call in $FAKE_LOG, and sleeps
$FAKE_SLEEP seconds. A model the account cannot use is an error, as with the real CLI.
"""
import json
import os
import sys
import time
import uuid

args = sys.argv[1:]
prompt = sys.stdin.read()
started = time.time()


def value(flag):
    return args[args.index(flag) + 1] if flag in args else None


def emit(event):
    print(json.dumps(event), flush=True)


pid_file = os.environ.get("FAKE_PID")
if pid_file:
    with open(pid_file, "w") as f:
        f.write(str(os.getpid()))

resumed = args[2] if args[:2] == ["exec", "resume"] else None
emit({"type": "thread.started", "thread_id": resumed or str(uuid.uuid4())})
# like the real CLI: a warning arrives as an error item, and is not a failure
emit({"type": "item.completed", "item": {"id": "item_0", "type": "error", "message": "A warning."}})
emit({"type": "turn.started"})

model = value("--model")
if model == "unavailable-model":
    message = "The '%s' model is not supported when using Codex with a ChatGPT account." % model
    emit({"type": "error", "message": message})
    emit({"type": "turn.failed", "error": {"message": message}})
    sys.exit(1)

time.sleep(float(os.environ.get("FAKE_SLEEP", "0")))

with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps({"args": args, "prompt": prompt, "cwd": os.getcwd(),
                        "subagents": os.environ.get("PING_CLAUDE_SUBAGENTS"),
                        "start": started, "end": time.time()}) + "\n")

task = prompt.split("Task:\n", 1)[-1].splitlines()[0]
emit({"type": "item.completed", "item": {"id": "item_1", "type": "agent_message", "text": "Working on it."}})
emit({"type": "item.completed", "item": {"id": "item_2", "type": "agent_message",
                                         "text": "FAKE REPORT on: " + task}})
emit({"type": "turn.completed", "usage": {"output_tokens": 40}})
