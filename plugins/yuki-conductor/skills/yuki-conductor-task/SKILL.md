---
name: yuki-conductor-task
description: >
  Use when working on a yuki-conductor taskboard task (your system prompt has a
  "Taskboard" section): read your task and its comment timeline, post progress
  comments or quote-replies, ask the user for input when blocked, register the
  pull request you opened, mark the task done, or create follow-up tasks. Also use in any session
  when the user asks to "create a task", "add this to the taskboard", "queue
  this for later", or "have an agent work on this in the background".
---

# The yuki-conductor taskboard

The taskboard is a queue of agent tasks. yuki-conductor picks each one up as
its harness has capacity, runs an agent on it in the task's project (often in
its own git worktree), and moves it through **To Do → In Progress → Needs
Input / Ready for Review → Done**. A task can also sit in **Waiting**: before
its first turn while the tasks it depends on aren't Ready for Review or Done
yet, or between turns
while a heartbeat watches something for it. The user follows along in the web
UI's Tasks tab and gets a notification when a task needs them (never for
Waiting).

Every command talks to the daemon's HTTP API, so the daemon must be running.
Inside a task run, `YUKI_TASK_ID` is set and every command defaults to your own
task, so you can leave out the id.

If `yuki-conductor` isn't on PATH, run it from the project directory named by
`YUKI_CONDUCTOR_PROJECT`:
`uv run --directory "$YUKI_CONDUCTOR_PROJECT" yuki-conductor task ...`

## Reading

```
yuki-conductor task show          # your task: status, body, every comment
yuki-conductor task show 12       # another task
yuki-conductor task list --status todo --project my-app
```

The timeline numbers every comment (`#42`), so you can quote-reply to one.

## Commenting

Your **final response is already posted** to the task as a comment, so don't
repeat it with this command. Use `comment` for a checkpoint worth keeping
mid-turn, or to attach a file:

```
yuki-conductor task comment "Schema migrated; starting on the API layer."
yuki-conductor task comment --quote 42 "> Should it be cached?

Yes, for 5 minutes, see the new CACHE_TTL setting."
yuki-conductor task comment --attach /abs/path/diagram.png "Current architecture"
yuki-conductor task comment - <<'EOF'
Long, multi-line Markdown. Mermaid diagrams in ```mermaid blocks render in the UI.
EOF
```

## Asking for input

When you're blocked, or a decision belongs to the user, ask, then **end your
turn**:

```
yuki-conductor task ask "Postgres or SQLite for the cache table? Postgres needs a migration."
```

Nobody answers mid-turn. The task moves to Needs Input and the user is
notified. Their reply starts your next turn in the same session, with the
reply as the prompt. Don't loop waiting, and don't guess on decisions the user
would want to make.

## Finishing without a pull request

When the task is complete and there's nothing for the user to review or
merge — a question answered, a report delivered, a change pushed that needs
no PR — close it yourself:

```
yuki-conductor task done
```

The task moves to Done when your turn ends, and its worktree and branches are
cleaned up then (a branch with commits no remote has is kept). Your final
response is still posted, so end with the summary as usual. Don't use it when
you opened a PR (merging that finishes the task), when you've asked a
question, or when the user would want to check the result first; a user
comment during the turn also overrides it.

## Waiting on a heartbeat

If your task has an active heartbeat (see `yuki-conductor-heartbeat`) and you
end a turn without `task ask`, `task done` or a registered PR, the task goes
to **Waiting** quietly instead of Ready for Review: nothing needs the user
yet. Each heartbeat tick wakes you there; a tick that finds nothing leaves it
in Waiting, a `<notify>` or a newly registered PR moves it to Ready for
Review. If the heartbeat is stopped, paused or expires, the task goes to Needs
Input.
A user comment sends it back to To Do, like any waiting task.

## Registering a pull request

After opening a PR, register it:

```
yuki-conductor task pr https://github.com/owner/repo/pull/123
```

The task then goes to Ready for Review when your turn ends (even at the end
of a heartbeat tick that didn't `<notify>`), and the board watches the PR:
- New review comments come back to you as a new turn.
- A merge (or close) finishes the task and cleans up its worktree.

The board only checks PRs every few minutes, so if you merge a PR yourself,
mark its task done in the same turn: `yuki-conductor task done` for your own task's PR, or
`yuki-conductor task done <id>` for another task's PR (`task list --status
ready_for_review` shows which task owns it).

**Everything you post to GitHub must end with the agent footer.** That covers
the PR description, PR comments and review replies. The agent may post as the
user's own account, so this footer is the only way the board can tell your
comments from the user's:

```
_🤖 Posted by yuki-conductor agent (Task <id>)_
<!-- yuki-conductor:agent -->
```

## Creating a task

```
yuki-conductor task create --project my-app --title "Add rate limiting" --worktree \
  "Limit /api/login to 5 attempts per minute per IP. See #12 for context."
```

- `--project` must be a project registered in the web UI's Projects tab. Run
  `yuki-conductor task list` to see which projects tasks already use.
- `--title` is optional: without it the title is the body, trimmed onto one
  line and cut to 80 characters.
- `--worktree` gives the task its own branch and checkout. Use it for anything
  that changes code. Leave it off for read-only work like research or reports.
- `--sparse PRESET` limits that worktree to one of the project's sparse
  checkout presets (named sets of directories, set up in the Projects tab);
  `--no-sparse` forces a full checkout. Without either, a follow-up gets its
  parent's checkout and any other task the project's default preset, if it
  has one. `task show` prints a task's preset as `Sparse:`.
- `--harness` picks the agent CLI and `--model` picks a harness-native model id.
  Both inherit the current agent run's selection (conversation, cron, or task).
  Outside an agent run, the machine's defaults apply. Changing `--harness`
  clears the inherited model; pass `--model` to select one for that harness.
- The body is Markdown. Pass `-` to read it from stdin.
- `--wait-for-mcp` waits up to 30 seconds for MCP startup (Claude Code and Codex).
- `--skip-permissions` bypasses approval checks and the Codex sandbox.
  Both options default off and apply to every turn of the new task.
- `--draft` saves the task without queueing it: no agent picks it up until
  the user (or `yuki-conductor task queue <id>`) queues it. Use it when the
  user wants to write a task now and start it later.
- `--depends-on ID` (repeatable) keeps the task in Waiting until each of
  those tasks is Ready for Review or Done, then moves it to To Do, e.g. to
  chain "implement" → "write the migration guide". A dependency in review
  isn't merged yet; the dependent's first prompt lists each dependency's
  state, PR and branch so its agent can build on that branch if it needs to.
  Only its first pickup waits; an archived dependency stops counting.

A task created from inside a task is linked to it as a follow-up. That link is
informational only: the new task runs on its own, and nothing waits for it
(use `--depends-on` for that).
