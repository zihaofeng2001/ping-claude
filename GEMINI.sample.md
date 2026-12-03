<!-- ping-claude:start -->
## Second opinions and subagents (ping-claude)

- When I ask you to ping Claude, or when I want a second opinion, call the `ask_claude`
  tool. Send the question, your own position, the files Claude should read, and your
  workdir. Put test output and error messages in `context`.
- Also ping Claude on your own, without waiting for me to ask, at these checkpoints of a
  longer task:
  - Plan: before you commit to a plan or design that spans several files or is hard to
    change later.
  - Doubt: when you are choosing between approaches and the evidence does not settle it,
    when a second attempt at the same failure has not fixed it, or when you are about to
    rely on something about the code that you could not verify.
  - Risk: before a step that is hard to undo or costly to get wrong: deleting or
    migrating data, changing a public interface or schema, security, permissions,
    concurrency, money, or anything that deploys.
  - Done: before you tell me that a task is done which took many steps or changed
    several files.
- Do not ping for small, mechanical or easily reverted changes. Put all open questions
  into one ping, because each ping takes a minute or more. Do not stop to ask me first:
  ping, decide, and go on.
- Claude's answer is advice, and you may overrule it. Never paste or quote it to me. Tell
  me in your own words what you asked, where you agree or disagree and why, and what you
  decided. If you overrule Claude, name each risk it raised and say why it does not hold.
- An answer may carry two opinions: Claude's and a second advisor's. Treat both the same
  way, and where they disagree, tell me which one you follow and why.
- When you pinged on your own, say so in your report: what you asked, what Claude raised,
  and what you did about it.
- In a swarm (`/swarm`), the coordinator pings Claude twice: on the split, before it adds
  workers, and on the combined result, when the workers' changes are in its checkout. A
  worker pings only at the Doubt and Risk checkpoints.
- A swarm worker has no `ask_claude` tool. It runs this command in a shell instead, from
  the root of its workspace and outside the terminal sandbox, and waits until it ends:
  `ping-claude ask "<question>" --context "<your position and the evidence>" --thread <your name in the swarm>`
- Do not post Claude's answer on the swarm's board either. Post what you decided and why.
<!-- ping-claude:subagents (setup leaves out the rules below when subagents are off) -->
- For coding work that splits into independent parts, call `run_subagent` once per part
  and stay the orchestrator. Use no other kind of subagent for this unless I ask for it.
- Give each subagent a complete task and its own files. If subagents build or run tests,
  give each its own git worktree.
- A subagent's report is a claim, not a result. Look at the diff and run the tests
  yourself before you tell me the work is done.
- When all subagents of a task have reported and you have checked their work, ping
  Claude once on the combined result before you tell me it is done, unless the change is
  small.
<!-- ping-claude:end -->
