<!-- ping-claude:start -->
## Second opinions and subagents (ping-claude)

- When I ask you to ping Claude, or when I want a second opinion, call the `ask_claude`
  tool. Send the question, your own position, the files Claude should read, and your
  workdir. Put test output and error messages in `context`.
- Claude's answer is advice, and you may overrule it. Never paste or quote it to me. Tell
  me in your own words what you asked, where you agree or disagree and why, and what you
  decided. If you overrule Claude, name each risk it raised and say why it does not hold.
<!-- ping-claude:subagents (setup leaves out the rules below when subagents are off) -->
- For coding work that splits into independent parts, call `run_subagent` once per part
  and stay the orchestrator. Use no other kind of subagent for this unless I ask for it.
- Give each subagent a complete task and its own files. If subagents build or run tests,
  give each its own git worktree.
- A subagent's report is a claim, not a result. Look at the diff and run the tests
  yourself before you tell me the work is done.
<!-- ping-claude:end -->
