# Set up ping-claude with the Antigravity CLI

These steps are written for a coding agent that runs in the Antigravity CLI (`agy`) on
the user's machine. Do them in order. Change nothing that a step does not name. Do not
install or sign in to the Claude Code CLI or the Codex CLI yourself: if one is missing,
say so and go on as the step tells you.

Steps 3 to 5 change files under `~/.gemini`, which the Antigravity sandbox protects. Ask
the user for permission to run those steps outside the sandbox. If a step fails or the
user refuses it, stop there and report the step and the error; do not try another way.

## 1. Check what is installed

Run `claude --version`, `codex --version` and `uv --version`.

- No `claude`: stop. Tell the user to install Claude Code and sign in, then to run this
  setup again.
- No `codex`: go on with subagents off. Steps 3, 4 and 5 say what that changes.
- No `uv`: use the second command in step 2.

## 2. Install the command

```bash
uv tool install --force git+https://github.com/zihaofeng2001/ping-claude
```

Without `uv`:

```bash
mkdir -p ~/.local/bin && curl -fsSL https://raw.githubusercontent.com/zihaofeng2001/ping-claude/main/ping_claude.py \
  -o ~/.local/bin/ping-claude && chmod +x ~/.local/bin/ping-claude
```

Find the absolute path of the command: `command -v ping-claude`, or
`~/.local/bin/ping-claude` if that prints nothing. Run `<that path> --version`. It must
print a version number. Use this absolute path in step 3.

If `command -v ping-claude` printed nothing, the command is not on the user's `PATH`.
Go on, and say so in step 6: agents without MCP tools, such as the workers of a swarm,
call `ping-claude` by its name and do not find it until its directory is on the `PATH`.

## 3. Register the MCP server

With `codex` installed:

```bash
agy mcp add --env PING_CLAUDE_WAIT=150 --env PING_CLAUDE_SUBAGENTS=on ping-claude -- <absolute path>
```

Without `codex`, leave out `--env PING_CLAUDE_SUBAGENTS=on`.

Only if the user asked for a second advisor, add `--env PING_CLAUDE_SECOND=<model>` with
the model they named, as `agy models` lists it. Otherwise leave it out: it doubles the
opinions and uses the user's Gemini quota on every ping.

## 4. Allow the tools

In `~/.gemini/antigravity-cli/settings.json`, add these five entries to the list
`permissions.allow`. With subagents off, add only the first three. Create the file, the `permissions` object or the list if it is not
there. Keep every other key and every entry that is already in the file.

```json
"mcp(ping-claude/ask_claude)",
"mcp(ping-claude/claude_reply)",
"command(ping-claude)",
"mcp(ping-claude/run_subagent)",
"mcp(ping-claude/subagent_reply)"
```

The third entry is for agents that have no MCP tools, such as the workers of a swarm:
it lets them run `ping-claude ask` in a shell, outside the terminal sandbox, without
asking the user.

Check that the file is still valid JSON.

## 5. Add the rules

Fetch the rules:

```bash
curl -fsSL https://raw.githubusercontent.com/zihaofeng2001/ping-claude/main/GEMINI.sample.md
```

With subagents off, remove the line that starts with `<!-- ping-claude:subagents` and
every line after it up to, but not including, `<!-- ping-claude:end -->`. Those rules
name a tool that the server does not offer then.

If `~/.gemini/GEMINI.md` already contains the line `<!-- ping-claude:start -->`,
replace everything from that line to `<!-- ping-claude:end -->` with the rules. If not,
append the rules to the end of the file, after one empty line if the file has text in
it; create the file if it does not exist. Never remove or change anything else in that
file.

## 6. Check and report

Run `agy mcp list` and `<absolute path> status`. Then tell the user:

- what you installed and where,
- whether subagents are on, and why not if they are off,
- which files you changed,
- that the new tools appear in the next `agy` session, not in this one.
