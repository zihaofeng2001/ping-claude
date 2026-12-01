#!/usr/bin/env python3
"""A stand-in for the Codex CLI, so the subagent tests need no network and no account.

It understands `codex exec [resume <session>] --json ... -`, prints the same kind of
JSON events as the real CLI, records every finished call in $FAKE_LOG, and sleeps
$FAKE_SLEEP seconds. A model the account cannot use is an error, as with the real CLI.

$FAKE_COMMAND is a command the subagent runs; with $FAKE_CHILD_PID a real process stands
in for it, in a process group of its own as Codex starts them. $FAKE_OFFLINE is how many
seconds the network is gone: the fake prints what the real CLI prints while it reconnects.
$FAKE_FAIL is the message of a turn that fails. $FAKE_STDERR is what a call prints to
stderr when it fails without a JSON event.
"""
import json
import os
import subprocess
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


def command_event(kind, command, exit_code=None):
    emit({"type": kind, "item": {"id": "item_c", "type": "command_execution", "command": command,
                                 "aggregated_output": "", "exit_code": exit_code,
                                 "status": "in_progress" if exit_code is None else "completed"}})


command = os.environ.get("FAKE_COMMAND")
if command:
    command_event("item.started", command)
    if os.environ.get("FAKE_CHILD_PID"):  # it also inherits our stdout, the pipe ping-claude reads
        child = subprocess.Popen(["sleep", "30"], start_new_session=True)
        with open(os.environ["FAKE_CHILD_PID"], "w") as f:
            f.write(str(child.pid))

offline = float(os.environ.get("FAKE_OFFLINE", "0"))
if offline:
    emit({"type": "error", "message": "Reconnecting... 2/5 (stream disconnected before completion: "
                                      "Connection reset by peer (os error 54))"})
    emit({"type": "item.completed", "item": {"id": "item_e", "type": "error",
                                             "message": "stream disconnected before completion"}})
    emit({"type": "error", "message": "Reconnecting... waiting for network (Connection failed: "
                                      "error sending request)"})
    time.sleep(offline)
    command_event("item.completed", "echo back", 0)

if os.environ.get("FAKE_STDERR"):
    sys.stderr.write(os.environ["FAKE_STDERR"] + "\n")
    sys.exit(1)

if os.environ.get("FAKE_FAIL"):
    emit({"type": "error", "message": os.environ["FAKE_FAIL"]})
    emit({"type": "turn.failed", "error": {"message": os.environ["FAKE_FAIL"]}})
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
