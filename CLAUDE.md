# yuki-conductor Development Reference

## Shared Agent Instructions

`CLAUDE.md` is the single source for this development reference. `AGENTS.md`
is a relative symlink to it so Codex reads the same instructions. Likewise,
`.agents/skills` links to `../.claude/skills` for Codex's native project skill
discovery. Edit the Claude paths to update both tools; keep the links intact.
`.codex/config.toml` raises Codex's instruction size limit to 64 KiB so this
reference fits (project config is loaded for trusted projects).

## Project Structure

```
src/yuki_conductor/
  cli.py            — argparse entry point (run, daemon, simulate)
  config.py         — env loading, path constants, CHANNELS override parsing
  model_config.py   — per-harness aliases, connections and secret references
  plugins.py        — plugin identity, injection points, discovery + status
  plugin_config.py  — plugins.yaml parsing and surgical field edits
  store.py          — SQLite-backed session & model stores
  task_store.py     — SQLite-backed taskboard tasks + comments, pause switch
  taskboard/        — the taskboard (see docs/plans/2026-10-18-taskboard*.md)
    transitions.py     — the only code that changes a task's status; listener hooks
    harvester.py       — pickup loop: per-harness limits, pause, restart recovery
    runner.py          — one task turn: worktree, prompt, run_agent, next status
    prompts.py         — first-turn / follow-up / fresh-session prompts
    worktree.py        — per-task git worktrees
    live.py            — live steps + change broadcasts to the web UI
    actions.py         — create/edit/comment/cancel/done: what the API and CLI call
    routes.py          — /api/tasks + /api/taskboard HTTP routes
    notify.py          — web push when a task needs the user
    pr_watcher.py      — `gh` check of Ready for Review PRs, run when the Tasks tab opens
    cleanup.py         — removes a Done task's worktree + branches
  cli_task.py       — `yuki-conductor task …` (show/list/comment/ask/pr/create)
  db_backup.py      — DB snapshots: VACUUM INTO, retention, the backup loop
  cli_db.py         — `yuki-conductor db backup|list|restore`
  heartbeat.py      — heartbeats: scheduler loop, conversation ticks, lifecycle, API actions
  heartbeat_store.py — SQLite `heartbeats` + `heartbeat_ticks`
  heartbeat_routes.py — /api/heartbeats/{kind}/{id}
  cli_heartbeat.py  — `yuki-conductor heartbeat …` (set/status/pause/resume/stop)
  cli_search.py     — `yuki-conductor search` + `conversation show`, with web UI links
  cli_http.py       — CLI → daemon HTTP helper (shared with `send`)
  harness/          — the agent CLIs a turn can run on (see Harnesses)
    base.py            — StreamEvent, RunResult, Harness / StreamParser protocols
    process.py         — run_agent: subprocess, idle watchdog, cancel registry
    claude_code.py     — Claude Code: command line + stream-json parser
    pi.py              — pi: command line + `--mode json` parser
    codex.py           — Codex: `codex exec --json` command line + parser
  skills.py         — skill discovery + system-prompt synthesis for spawned sessions
  runtime.py        — process orchestrator (starts receivers + web + cron)
  slack_app.py      — Slack Bolt handlers + SlackSocketReceiver + create_receiver
  messaging/        — platform-agnostic messaging core
    platform.py        — MessagingPlatform / ChatAppReceiver Protocols + types
    conversation.py    — handle_incoming_message: harness choice + run_agent orchestration
    slack_platform.py  — Slack adapter
    web_platform.py    — Web chat adapter
  cron_scheduler.py — cron task scheduler (reads ~/.yuki-conductor/workspace/cron.yaml)
  cron_config.py    — cron.yaml parsing, cadence prose, surgical field edits
  daemon.py         — daemon management dispatcher (daemon_macos / daemon_linux / daemon_windows)
  web_server.py     — FastAPI HTTP server (agent conductor web UI)
  web_push.py       — browser push notifications (VAPID key, subscriptions, fan-out)
  apns.py           — Apple push for the iOS/macOS apps (device table, JWT, HTTP/2 send)
  updater.py        — self-update: git fetch + rebase onto upstream (see Self-update)
web/                — React + Vite frontend (pnpm, TypeScript)
  src/tasks/          — the Tasks tab (list, detail, form)
  src/heartbeat/      — read-only heartbeat indicators, shared by Chat and Tasks
  src/Markdown.tsx    — shared Markdown renderer; ```mermaid via pele; `breaks` (softBreaks.ts) keeps single newlines in user-typed text
plugins/
  yuki-conductor/   — bundled skill plugin, injected into every session (cron, send, task, heartbeat skills)
  slack/            — bundled channel plugin (Slack Socket Mode)
examples/
  echo-plugin/      — reference plugin: manifest, channel, skill dir
.claude/skills/     — project-scoped skills, only advertised when cwd is this repo
```

## Workspace

The data dir lives outside the repo at `~/.yuki-conductor/` (override with `YUKI_CONDUCTOR_DATA_DIR`). This is where all personal information — cron task definitions, secrets, attachments, the SQLite DB — is stored. Inside it, `workspace/` holds the user's config files and artifacts and is meant to be synced (cloud drive, git); `YUKI_CONDUCTOR_WORKSPACE_DIR` (`.env`, `~` expanded) puts it anywhere, e.g. straight into a synced folder. Everything else stays in the data dir, which is never synced. **Do not include any personal information in the repo itself** — anything in the repo can end up in git.

Key files:
- `~/.yuki-conductor/.env` — secrets and env overrides (loaded at startup, overrides the Claude env file)
- `~/.yuki-conductor/favicon.png` — optional personal web favicon, served by `/api/favicon` when `.env` sets `WEB_FAVICON` (falls back to the bundled `favicon.svg`)
- `~/.zshenv.d/claude.zsh` — exports `ANTHROPIC_AUTH_TOKEN` (read from `.secrets/claude-auth-token`), shared with interactive shells; `config.py` sources this one file under `zsh -f` at startup so the LaunchAgent authenticates the same way a terminal does. The endpoint is *not* here — `ANTHROPIC_BASE_URL` lives in `~/.claude/settings.json` under `env`, which applies to Claude Code only rather than every process that starts a zsh.
- `~/.yuki-conductor/.secrets/` — one secret per file, mode 600 (referenced by the above; never in the workspace, which is synced)
- `~/.yuki-conductor/yuki-conductor.db` — SQLite database for session and model tracking. Deliberately *not* in the workspace: a sync tool touching a live SQLite file corrupts it (the snapshots in `DB_BACKUP_DIR` are what to sync). `config.migrate_db_file` runs at import, before any store opens the DB: if the data dir has no DB but the workspace does (the old location), it moves it and its `-journal`/`-wal`/`-shm` over — unless a daemon answers on `WEB_PORT`, in which case that old daemon still has it open, so this process uses the workspace copy and the move happens at the next start.
- `~/.yuki-conductor/backups/` — hourly DB snapshots (see Database Backups; `DB_BACKUP_DIR` in `.env` moves it)
- `~/.yuki-conductor/workspace/cron.yaml` — Cron task definitions (see `cron.example.yaml` for format)
- `~/.yuki-conductor/workspace/plugins.yaml` — plugin registry: installed and enabled (see `plugins.example.yaml`)
- `~/.yuki-conductor/workspace/models.yaml` — per-harness model aliases, connections and defaults (see `models.example.yaml`)
- `~/.yuki-conductor/workspace/skills.yaml` — promotes user-scope skills to "always available" (see `skills.example.yaml` and Skill Discovery)
- `~/.yuki-conductor/workspace/system-prompt.md` — optional personal system prompt appended to every spawned Claude run (see Skill Discovery)
- `~/.yuki-conductor/workspace/attachments/`, `uploads/` — runtime file storage
- `~/.yuki-conductor/daemon.log`, `daemon.err.log` — daemon logs (LaunchAgent / systemd unit)

## Plugins and Channels

A **plugin** is a named unit that contributes capability at one or more
**injection points**. `plugins.py` owns the concept; `plugin_config.py` owns the
registry file.

| Injection point | Status | Contribution |
| --- | --- | --- |
| `channels` | implemented | a `ChatAppReceiver` factory — a chat surface the daemon listens on |
| `skills` | implemented | a Claude Code plugin dir injected via `--plugin-dir` |
| `cli` | implemented | subcommands grafted onto `yuki-conductor` |
| `triggers` | planned | a source of automation events |

Plugins reach the registry three ways, merged in that precedence order:

1. **builtin** — bundled in-tree under `plugins/<name>/`, with its own
   `yuki-plugin.yaml` like any other plugin. Slack is the only one. There is no
   built-in code path: `_builtin_descriptor` just resolves the directory from
   the repo instead of the registry record, then runs the same manifest
   discovery, and `runtime._build_receiver` calls the same `module:attr`
   factory with the same arguments. "builtin" means *where it lives*, not a
   different kind of plugin. It can be disabled but not removed, since deleting
   the record wouldn't delete the code.
2. **path** — a directory registered in `~/.yuki-conductor/workspace/plugins.yaml`,
   declaring itself in a `yuki-plugin.yaml` manifest at its root. See
   `examples/echo-plugin` for a complete one. If the manifest sets
   `python_path:`, those dirs are **appended** to `sys.path` (appended, not
   prepended, so a plugin can't shadow a stdlib module) when the plugin is
   enabled — that's what makes "just point at a folder" work without an
   editable install.
3. **entry_point** — an installed package declaring `yuki_conductor.chat_plugins`
   / `.skill_plugins` / `.cli_plugins`. Still supported with no manifest; the
   three groups are merged by entry-point name into one plugin.

`discover_plugins()` **never raises.** A missing path yields `status="missing"`,
a failed import `status="error"` with the message; both still render in the UI
and neither is fatal at startup. A *disabled* plugin is never imported at all —
discovery reads manifests without executing plugin code.

Enablement lives in `plugins.yaml`, not the environment. `CHANNELS` is only an
override/ordering escape hatch: when set it wins outright (`none`/empty = no
channels), and `runtime.start()` logs which source resolved the channel list.
Order matters — the cron scheduler uses the first enabled platform as its
default notification target.

Toggling a plugin off also stops advertising its **skills** to spawned sessions
(`skills.skill_plugin_dirs` → `plugins.enabled_skill_dirs`), which is what a
user toggling it off expects.

### Plugins tab

`/api/plugins` (GET/POST/PATCH/DELETE) plus `POST /api/daemon/restart`, surfaced
by `web/src/PluginsView.tsx`. Every mutation is a `plugins.yaml` edit that only
takes effect when receivers are rebuilt, i.e. at startup — so each response
carries `restart_required: true` and the UI shows a banner until a restart. This
is deliberate: hot-swapping live receivers is a much bigger change than
pretending to.

`POST /api/daemon/restart` must not kill its own caller, since the web server
runs *inside* the daemon. `daemon.spawn_detached_restart()` dispatches to
`daemon_windows` (schedule `os._exit(0)` a few seconds out and let yuki-watcher
relaunch), `daemon_macos` (`setsid` + `launchctl kickstart -k`), or
`daemon_linux` (delayed `systemctl --user restart --no-block`), returns 202 at
once with the daemon's `boot_id`, and the frontend polls `/api/daemon` until it
reports a different one. Neither a reply nor an error alone means anything: the
old daemon answers for a few seconds, and while it's down `tailscale serve`
returns 502 instead of failing the request.

### Self-update

The daemon assumes it runs from a git checkout. `GET /api/update` fetches
origin and lists the commits on the branch's upstream (`@{upstream}`) that the
checkout lacks; `POST /api/update` fetches, `git rebase`s onto it, rebuilds the
frontend if `web/` changed, and restarts via `spawn_detached_restart()` — or
returns `restarting: false` when already current. Tracked local changes, a
detached HEAD, no upstream, a conflicting rebase (always aborted) or a failed
frontend build are a 409 with a readable `detail`. `updater.py` serializes git
behind one lock, since every open browser tab polls. The GET also reports `running`,
the in-flight agent runs by kind (`chat`, `task`, `automation`), counted by
`run_agent`'s `kind=` argument in `harness/process.py` — an update restarts
the daemon and would kill them.

The frontend (`UpdatePrompt.tsx`, mounted in `App`) polls every 5 minutes and,
unless an agent run is in flight, pops a modal listing the new commits with **Update & restart**, **Cancel**
(back at the next poll) and **Snooze 1 hour** (`localStorage`). The Plugins tab has an **Update** button beside
Restart daemon. Either reloads the page once the daemon is back.

### Archived conversations

The chat menu's **Archive** sets `conversations.archived_at`. An archived
conversation keeps its rows but never appears in the web UI again: it's dropped
from `/api/conversations`, and `GET /api/conversations/{id}` and its
`/messages` 404. There's no unarchive and no UI to browse them — query the DB
directly (`SELECT … FROM conversations WHERE archived_at IS NOT NULL`).

### Pinned conversations

The chat menu's **Pin to Top** / **Unpin** (`PATCH /api/conversations/{id}`
with `pinned`) sets or clears `conversations.pinned_at`, leaving `updated_at`
alone. `/api/conversations` lists pinned conversations first, most recently
pinned on top, then the rest by `updated_at`; the sidebar sorts the same way
(`byPinThenRecency`) and marks them 📌. Pinning doesn't touch status, so the
Active/All filter still hides a pinned conversation that is done.

### Queued messages

While a turn runs, the chat composer stays enabled: submitting queues the
message on the server (`POST /api/conversations/{id}/queue`, stored in the
`queued_messages` table) instead of sending it. The queue shows above the
input with edit / remove (`DELETE .../queue/{item}`, a 404 once it's been
sent, so edit only pulls back what's still queued); browsers follow it via
`GET /api/chat/queued` and `{"type": "queue", "items": [...]}` broadcasts.
When a conversation's last web turn ends, `web_server.drain_queue` sends
every queued message as one message (joined by blank lines, attachments
concatenated), so the queue costs one turn, not one per message. Nothing
needs a tab open. `_turns` counts web turns per conversation; queuing stores
then drains, a turn's end uncounts then drains, so whichever is second sends
the item (never stranded), and queuing with no web turn running sends at once.
At startup (`start_web_server`) every leftover queue is sent, since the turn
it waited on died with the old daemon. Archive and delete drop the queue.
Heartbeat ticks don't count as turns: a message sent during one waits on the
turn guard as before.

### Recent setups

A **Recent** button beside **+ New** in the chat sidebar and the Tasks header
(`RecentSetupsButton` in `web/src/chat/shared.tsx`) lists the last five
distinct (harness, project, model) combinations and starts with one in a
click, skipping the agent and project picker: a chat is created at once
(`POST /api/conversations` takes `model`), a task opens its form prefilled
(applied over a saved draft). Nothing is stored for it; the lists are queries
over existing rows, newest `created_at` first, archived rows included:
`ConversationStore.recent_setups` (`GET /api/conversations/recent-setups`,
web conversations with at least one user message, so cron threads and
abandoned chats don't count; a conversation's *current* model) and
`TaskStore.recent_setups` (`GET /api/tasks/recent-setups`). The menu drops a
setup whose harness, project or model alias no longer exists.

### Conversation search

The search box at the top of the chat sidebar calls `GET /api/search?q=`,
which is `ConversationStore.search()`: keyword search over web messages
through `messages_fts`, a regular FTS5 table of each message's text, keyed by
`messages.rowid`. The store's own writes keep it in step from Python (no
triggers), so a raw SQL write isn't indexed. `search_indexes` records each
index's `SEARCH_INDEX_VERSION`; `_init_search_index` rebuilds an index only
when that differs, in one `BEGIN IMMEDIATE` transaction, so CLI processes that
open the store don't redo it. Bump the version whenever what an index holds
changes (columns, tokenizer, `cjk_split`). Chinese, Japanese and Korean have no
spaces, so `cjk_split` surrounds every CJK character with U+200B, which the
tokenizer treats as a separator: each character is a token. Only the index
holds the split text; `messages` is never touched. Each whitespace-separated
query term is split the same way and becomes a quoted prefix phrase, ANDed
together (`fts_query`), so 认证 matches inside 认证方式 like a substring and FTS
syntax in the box is just text. Snippets are `cjk_unsplit` back. You get one hit per
conversation (its best message), and archived conversations are excluded.
The snippet wraps matched terms in `\x02…\x03` (`SNIPPET_MARK`), which the
sidebar renders as `<mark>`. Clicking a hit opens `#chat/<id>` and scrolls to
and flashes that message. Tasks have the same search over title, description
and non-system comments (`TaskStore.search`, `tasks_fts` + `task_comments_fts`,
`GET /api/tasks/search`), one hit per task; a match in the task itself
ranks above any comment match, title over description. The Tasks sidebar has
the same search box: a hit opens the task and scrolls to the matching comment.

`yuki-conductor search [--conversations|--tasks] TERMS` (`cli_search.py`)
runs both over HTTP and prints Markdown hits, each with a link into the web
UI (`#chat/<id>`, `#tasks/<id>`); `conversation show <id>` prints a
conversation's messages, and `task show` a link too. Links are built on
`WEB_PUBLIC_URL` (`.env`, e.g. the `tailscale serve` URL; defaults to
`http://127.0.0.1:<WEB_PORT>`). The bundled `yuki-conductor-search` skill
documents it for agents. Semantic search is
planned behind the same `search()`: see
`docs/plans/2026-10-19-conversation-semantic-search.md`.

### Web tabs

The tab bar holds four: Chat, Tasks, Automations, and a `⋯` overflow.
Projects, Sessions, Status, and Plugins live behind the overflow
(`OVERFLOW_TABS` in `App.tsx`), which renders a list view and shows as active
whenever one of its children is current. Deep links (`#projects`, `#plugins`,
`#tasks/<id>`, …) remain valid.


## Skill Discovery

yuki-conductor spawns headless `claude -p` runs whose working directory often
points at some other project. The goal is that such a run sees the same skills an
interactive session in that directory would.

**A headless `claude -p` run receives no available-skills listing, in any scope.**
Verified empirically: even with `--setting-sources user,project,local` *and*
`--plugin-dir`, the model reports no skills — plugin, user-scope, and
project-scope alike. But *resolution* works in all three: a skill invoked by name
via the `Skill` tool runs fine. The gap is purely advertisement, so synthesizing
the listing into `--append-system-prompt` is the only mechanism available.

`skills.resolve_skills(cwd, plugin_dirs)` therefore builds that listing itself,
reading `name`/`description` frontmatter from every `*/SKILL.md` it finds and
tagging each with a **tier**. A skill declares its tier by where it lives:

| Tier | Source | Scope |
| --- | --- | --- |
| `YUKI` | injected plugin dirs (`--plugin-dir`) | every session, every cwd |
| `PROJECT` | `<cwd>/.claude/skills` | only when that project is the cwd |
| `ALWAYS` | `~/.claude/skills`, named in `workspace/skills.yaml` | every session, emphasized |
| `USER` | rest of `~/.claude/skills` | every session, plain listing |

Names are deduplicated across tiers in that priority order, and each tier renders
under its own heading in the prompt. **No skill name is hardcoded anywhere in
`skills.py`** — routing emphasis belongs in each skill's own `description`.

Plugin dirs (tier `YUKI`) come from:

- the bundled `plugins/yuki-conductor` plugin — `yuki-conductor-cron` only, since
  everything here is advertised globally;
- any dirs contributed by installed packages through the
  `yuki_conductor.skill_plugins` entry-point group (each entry point is a
  zero-arg callable returning a plugin dir path). This lets an installed chat
  plugin ship its own skill without this public repo naming it.

Because `--plugin-dir` is session-scoped, these are invisible when the user runs
Claude Code directly — nothing is written to `~/.claude/skills`.

The repo's own `.claude/skills/` holds `yuki-conductor-restart`, which only makes
sense while working *in* this repo, so it is project-scoped rather than bundled.

`ClaudeCodeHarness` passes `--setting-sources user,project,local`; without it a
headless run loads no settings at all and the last three tiers aren't even
resolvable.

All of this is **Claude Code only**. pi lists skills natively, so it gets
`skills.core_prompt()` instead: the attachment contract, the conversation id and
the workspace prompt, without the synthesized listing. Codex lists its own
skills (`~/.codex/skills`) but has no `--plugin-dir` and ignores
`.claude/skills`, so `skills.codex_prompt()` is `core_prompt()` plus the
`YUKI` and `PROJECT` tiers, each named with its `SKILL.md` path for the model
to read. It reaches Codex as `developer_instructions` in a unique temporary
`$CODEX_HOME/yuki-*.config.toml` profile, selected with `exec --profile`.
The task prompt is a UTF-8 file supplied on stdin with `-` as the prompt
argument. Both files are removed when the run ends (including launch failure).
This keeps large instructions and task histories off the Windows command line
while retaining the real Codex home for config, authentication and sessions.

Finally, if `~/.yuki-conductor/workspace/system-prompt.md` exists, its contents
are appended verbatim. That file is outside the repo, so it's where private
*usage guidance* belongs — internal CLI invocation details, gotchas, examples.
Registration of private user-scope skills belongs in `workspace/skills.yaml`
instead. **Never name private capabilities in the repo-side prompt.** Absent or
empty file is a no-op.

After that come the run's **project instructions**, set per project in the
Projects view's configuration (⚙ on a project row → `PATCH
/api/projects/{name}` with `instructions`, stored in `projects.instructions`).
`skills._finish` appends them under `## Project instructions: <name>` for all
three harnesses. The project is found from the run's cwd, not passed in:
`ProjectStore.for_cwd` picks the innermost registered project containing it,
so chats, tasks (whose worktrees sit under `<repo>/.claude/worktrees/`), cron
and heartbeat runs all get them. Empty instructions add nothing.

The spawned run also gets `YUKI_CONDUCTOR_PROJECT` in its env so injected skills
can locate and invoke the yuki-conductor CLI.

## Cron Scheduler

The daemon supports scheduled tasks via `~/.yuki-conductor/workspace/cron.yaml`. Each task specifies a cron expression, a description, a Claude prompt, and optionally `chat_app` (`slack` or an installed chat plugin's name) to control where the notification goes. When the cron fires, the routed platform opens a new thread and runs Claude Code with the prompt, posting the result. The thread is session-tracked, so follow-up replies in that thread continue the conversation.

A task may also set `paused: true`, which keeps the definition and its run history
but excludes it from the scheduler entirely (`_build_task_state` filters it out, so
it holds no croniter state at all). Manual "Run now" still fires a paused task —
pausing suspends the *schedule*, not the task. The Automations tab toggles it via
`PATCH /api/automations/{name}`; resuming deletes the key rather than writing
`paused: false`.

Routing rule when `chat_app:` is omitted: pick the first enabled platform, with `slack` preferred. If `chat_app:` names a platform that isn't enabled, the task is skipped with a warning rather than misrouted.

**Failure alerts.** A failed run (an `is_error` result, an exception, or a
disabled harness) notifies through the same routing regardless of
`<notify>`/`<silence>`, once `CronRunStore.failure_streak` — consecutive
`error` rows, newest first — reaches the task's `alert_after` (default 1,
`0` = never). Each streak alerts exactly once; the first success after an
alerted streak prepends a "succeeded again" line and notifies. The streak is
read from `cron_runs`, so there is no extra state, and it can't exceed the 30
retained runs.

Required env var (only when the Slack channel is enabled): `SLACK_CRON_CHANNEL` — the Slack channel ID to post cron results to.

**Slack slash commands are `/<prefix>-…`**, where the prefix is
`SLACK_COMMAND_PREFIX` (default `yuki`, validated at startup). Each machine
runs its own Slack app; command names are workspace-wide, so a second machine
in the same workspace sets its own prefix (e.g. `skirk`). `slack_app.create_app`
registers `/<prefix>-harness`, `-model`, `-title`, `-usage` and the
`/<prefix>-<skill>` catch-all, and never claims another prefix's commands.
Channel settings (model, harness) are keyed by channel, not command name.

### Automations tab

The web UI surfaces cron tasks as **Automations** (`web/src/AutomationsView.tsx`,
`/api/automations`). The sidebar lists tasks by `display_name` → `description` →
truncated prompt; the detail pane shows a link back to `origin_conversation`, a
foldable prompt with the cron string plus a plain-English cadence, and the run
history with a "Run now" button.

`cron_config.py` owns everything about the file that isn't scheduling:

- `load_tasks()` — the single parser. `cron_scheduler` uses it too; there is no
  second copy of the YAML schema.
- `describe_schedule()` — cron expression → prose. Pure string work, no deps.
- `set_task_field()` — **line-based**, not a PyYAML round trip. Rewriting the
  document would reflow every `prompt: >` block and drop comments, so renames
  find the task's `name:` line and patch one key inside its block. Only fields
  in `EDITABLE_FIELDS` may be written; everything else is read-only from the UI.

Run history lives in the `cron_runs` table of the same workspace DB, via
`CronRunStore`. A row is inserted as `running` when a task fires and updated on
completion, so an in-flight run is visible; the last 30 runs per task are kept
and older rows are pruned on insert. History is keyed by `name`, so renaming a
task's `name` (as opposed to its `display_name`) orphans its history.

Deleting a task from `cron.yaml` leaves that history behind, so
`/api/automations` unions the YAML tasks with `CronRunStore.task_names()` and
emits a synthetic `active: false` entry for every name that only has history.
Those sort after every live task regardless of recency, render dimmed and
labelled "Removed from cron.yaml", and their detail pane drops Rename / Pause /
Run now. `GET /api/automations/{name}` serves them too, and only 404s once a
name has neither a definition nor a run.

Manual runs go through `cron_scheduler.trigger_task()`, which reuses the exact
scheduled path — same prompt prefix, same notification routing — and tags the
row `trigger='manual'`. It notifies via the platforms `start_cron_scheduler()`
registered, so it only works in the daemon process.

Tests that exercise a cron run must not touch the real workspace DB; the autouse
`isolated_cron_run_store` fixture in `tests/conftest.py` rebinds the store.


## Taskboard

A queue of agent tasks the daemon works through on its own: the Tasks tab
(`web/src/tasks/`), `/api/tasks`, and `src/yuki_conductor/taskboard/`. The
PRD and implementation plan are `docs/plans/2026-10-18-taskboard*.md`.

- **States**: (Draft →) To Do → In Progress → Needs Input / Ready for Review → Done
  (`task_store.STATUSES`), plus **Waiting**: no turn running, the task waits
  on its dependencies (never picked up: `Task.waits_on_dependencies`, i.e.
  `started_at` is NULL) or on an active heartbeat (it has run). Waiting →
  In Progress is only a heartbeat claim, never for a dependency wait; Waiting
  → To Do, Needs Input (cancel, "Stop waiting"), Done. `taskboard/transitions.py` is the only code that
  changes a status; it enforces the allowed moves, writes compare-and-set
  (a move that loses a race raises `InvalidTransition`), leaves a system
  comment, and calls listeners. Side effects subscribe as listeners in
  `start_taskboard()`: web broadcast, harvester wake-up, notifications,
  worktree cleanup. Tests clear the listener list (`isolated_task_store`).
- **Drafts**: a task created with `draft` (the form's "Save as draft",
  `task create --draft`) starts in Draft, which the harvester never looks
  at. It stays editable and takes comments; Queue (`POST
  /api/tasks/{id}/queue`, `actions.queue`, `task queue <id>`) is its only
  way on, to the end of To Do.
- **Sparse presets**: a project's named sets of directories
  (`sparse_presets` table, `ProjectStore.presets/set_presets`, edited on the
  project's ⚙ page, `PUT /api/projects/{name}/presets`; autocomplete from
  `GET /api/projects/{name}/dirs`, which lists `origin/<default>`). A worktree
  task stores a snapshot, `sparse_preset` + `sparse_paths`, picked in the form
  ("Checkout") or with `task create --sparse/--no-sparse`; left out, it's the
  parent's (follow-ups) or the project's ★ default. `worktree._create` adds
  every worktree `--no-checkout`, then `sparse-checkout set --cone` with the
  paths plus `sparse.ALWAYS_SPARSE` (`.claude`, `.agents`, `.github`), or
  `disable` if it inherited a sparse main checkout, then `checkout`. The
  prompt tells the agent (`prompts.sparse_note`). Plan:
  `docs/plans/2026-11-18-sparse-checkout-presets.md`.
- **Dependencies**: `tasks.depends_on` (a JSON list of ids; the form's
  "Waits for", `task create --depends-on ID`) holds a task's *first* pickup
  until each of them is Ready for Review or Done (`task_store.DEPENDENCY_MET`:
  work up for review is enough to build on, so a chain runs in parallel with
  review); once it has run, a dependency that moves back no longer holds it
  back. Its prompts' header lists each dependency's status, PR and branch
  (`prompts.dependencies_note`), and warns when one isn't merged, so its
  changes aren't in the worktree and the agent has to pull its branch in. `TaskStore.blocked_by()` is the one query for that
  (an archived dependency stops counting); the API serves it as
  `blocked_by`, and the detail as `dependencies` / `dependents`.
  `actions._check_dependencies` rejects unknown ids, self and cycles.
  Editable like any field while the task is editable (Draft, To Do or a
  dependency Waiting). A held-back task sits in Waiting, not To Do:
  `transitions.settle_dependencies()` moves blocked To Do tasks to Waiting
  and freed never-started Waiting tasks back to To Do (keeping their
  `sort_order`). `actions` call it after create, queue, a `depends_on` edit,
  a comment and archive; the harvester runs it at the top of every tick
  (paused or not), which catches a dependency reaching review or Done (its transition
  wakes the harvester), archives and restarts. The harvester still skips
  blocked To Do tasks as a safety net. The board shows To Do in `sort_order`.
- **Harvester** (`harvester.py`): picks To Do tasks in `sort_order`, per
  harness up to `TASKBOARD_CONCURRENCY` (`.env`, e.g. `claude-code:10,pi:1`;
  defaults 10 / 1 / 1 for anything else), unless paused (`taskboard_state`
  table, survives restarts; pausing never stops a running turn). On startup
  it moves every In Progress task back to the top of To Do; its session is
  kept, so the next pickup resumes it. Waiting tasks are left alone.
- **A turn** (`runner.py`): a worktree task runs in
  `<repo>/.claude/worktrees/task-<id>` on `task/<id>-<slug>` from the
  remote's default branch (`worktree.py`, one git writer per repo); others
  run in the project dir. One task is one session: a turn resumes it with
  the undelivered comments, or — if `Harness.session_exists` says it's gone —
  starts fresh with the whole timeline (`prompts.py`). The reply becomes an
  agent comment. Where the task goes next, first match wins: new user
  comment during the turn → To Do; cancelled → Needs Input; failed → Needs
  Input; agent ran `task ask` → Needs Input; agent ran `task done` → Done; a
  PR registered → Ready for Review; an active (unpaused) heartbeat → Waiting,
  no notification; else Ready for Review.
- **Comments** requeue: a user comment on Waiting / Needs Input / Ready for
  Review sends the task to the end of To Do (a task its dependencies still
  hold back then goes straight back to Waiting, the comment kept undelivered
  for its first turn); on In Progress it waits for the turn's end;
  Done never reopens on a comment; only Reopen does. Comments are stored before the status is read, and the
  runner re-checks after its own move, so one racing the end of a turn is
  never stranded. `delivered` marks what the agent has been sent.
- **Reopen** (`POST /api/tasks/{id}/reopen`, `actions.reopen`, the Reopen
  button) is the only way out of Done: it runs `cleanup.run` first (so the
  old worktree is gone), clears `worktree_path`, and sends the task to the
  end of To Do with its session kept. The next turn gets a new worktree and
  resumes the session with a "you were reopened" preface
  (`prompts.was_reopened`), or starts fresh with the full timeline if the
  session is gone. A merged/closed PR is dropped (noted on the timeline) along
  with the branch, so the PR watcher can't re-close the task and the worktree
  starts from the default branch; a still-open PR keeps its branch, which
  `ensure_worktree` checks out from `origin/<branch>`.
- **Agents** get a "Taskboard" system-prompt section and `YUKI_TASK_ID`
  (`run_agent(task_id=...)`), and the bundled `yuki-conductor-task` skill
  documents `yuki-conductor task show|list|comment|ask|done|pr|create`
  (`cli_task.py`, over HTTP like `send`).
- **PRs** (`pr_watcher.py`): a `taskboard-pr-watcher` thread runs `poll()`
  every `TASKBOARD_PR_POLL_INTERVAL` seconds (`.env`, default 300, `0` =
  off). It asks about every Ready for Review PR in **one** GraphQL query
  (`statuses`, `_BATCH` PRs per query, across repos) and only acts on the
  state: merged or closed → Done, otherwise `pr_state` is updated. Comments
  are only read by the full check: each time the Tasks tab loads (page load,
  refresh, switching to the tab) it calls `POST /api/taskboard/pr-refresh`,
  which starts one background `check_all` (`pr_watcher.refresh`; skipped,
  like a poll round, while one is already running). The ↻ beside
  a task's PR calls `POST /api/tasks/{id}/pr-refresh` (`actions.refresh_pr`),
  which checks just that PR and waits: the full check in Ready for Review,
  only `pr_state` otherwise. The task skill also tells agents that merge a PR
  to `task done` its task, so dependents don't wait for the next poll. The full
  check reads each Ready for Review PR over the GitHub REST API via `gh api` (not
  `gh pr view`: its GraphQL authors can't tell bots apart). Merged or closed →
  Done; new comments → imported as `github` comments (once each, by URL) and
  the task goes to To Do; the page picks the changes up as task broadcasts.
  Comments carrying `skills.GITHUB_AGENT_MARKER` — the footer agents must
  append to everything they post — are ignored, since the agent may post as
  the user's own account. Each check also records the PR's `pr_state` (OPEN /
  DRAFT / MERGED / CLOSED; a newly registered PR starts OPEN, and Done cleanup
  refreshes it), which the Tasks tab draws as GitHub's octicon, coloured by
  state, in the list and the detail header.
- **Done** cleanup (`cleanup.py`, background): removes the worktree, the
  local `task/` branch and the remote branch. It keeps a local branch whose
  commits no remote has, and the remote branch of a PR that's still open
  (deleting it would close the PR); what it kept is noted on the timeline,
  failures go to `cleanup_error` with a retry button.
- **Notifications** (`notify.py`): only moves flagged `notify` (into Needs
  Input or Ready for Review, including failed runs; never Waiting) and comments posted with
  `notify` (an agent's `yuki-conductor send`) — a web push targeting
  `#tasks/<id>`. Never Slack: Slack only carries replies to Slack-started
  conversations, cron results and the daemon restart message.
- **Live steps** go through the same `ConnectionManager` as chat, keyed
  `task:<id>`; Chat ignores those keys. `live.py` is the only link from the
  board to the web layer.
- **Board** (`TasksView.tsx`): a Kanban of four columns, each grouping
  statuses (`COLUMNS`): Draft; Queued (To Do, Waiting, In Progress); Review
  (Needs Input, Ready for Review); Done. A multi-status column shows a
  section per non-empty status, in that order, with a small heading (label +
  count). A phone shows one column, picked from a dropdown, or Active (the
  default): Review, then Queued, then Draft, stacked. Cards never move across
  sections by hand, only the Draft and To Do sections reorder by drag
  (`PUT /api/tasks/order`, all ids in one of those two statuses). A Waiting
  card says why: its heartbeat chip, or "waits for #N". The open task is a resizable pane on the right. A card
  shows the task's latest picture: `/api/tasks` serves `thumbnail_url`
  (`routes.thumbnails`: the newest comment with an image attachment or a
  Markdown image, else the description). A picture whose file is gone (a
  missing attachment path, an `/api/files/<id>` that no longer resolves) is
  skipped for an older one, and the card hides an image that fails to load.
- Done tasks older than 30 days are hidden from the list unless asked for
  (`?old=true`, `task list --old`, the "Show done over 30 days ago" toggle).
- **Archive** (`POST /api/tasks/{id}/archive`, `actions.archive`) sets
  `tasks.archived_at`, like an archived conversation: the row stays, but the
  task drops out of every list, `list_status` (so neither the harvester nor
  the PR watcher sees it), its parent's follow-ups, and `actions.get` 404s
  it. In Progress must be cancelled first; To Do is cancelled on the way;
  Waiting is archived as it is.
  The worktree and branches are cleaned up (`cleanup.run`) *before* the
  archive, and a failed cleanup fails the archive with `cleanup_error` set
  ("Retry archive" in the UI). The final write is compare-and-set on the
  status, so a task requeued during cleanup isn't archived. No unarchive.
- **Pasted files**: pasting into the chat composer, the task form or a task
  comment uploads the clipboard's files (`web/src/paste.ts`). In tasks, a
  pasted image also gets an inline `![name](/api/files/<id>)` marker so
  Preview and the timeline show it; `prompts.py` rewrites those URLs to the
  file's path on disk before the agent sees the text.

## Heartbeat

A recurring wake-up attached to **one** conversation (web or Slack) or task,
which resumes that target's own session with a prompt; cron, by contrast,
runs a fresh session each time. Design: `docs/plans/2026-11-10-heartbeat.md`.

- **Rows**: `heartbeats` (one per `(target_kind, target_id)`) and
  `heartbeat_ticks` (last 50 per target), via `heartbeat_store.store`
  (rebound by the autouse `isolated_heartbeats` fixture). Interval default
  270s (keeps the prompt cache warm), minimum 60s. Expiry is a hard 7-day cap:
  `lifetime_s`/`--for` may only be shorter, and renewing means setting it
  again, which restarts the clock. The next tick is one interval after the
  previous tick *or turn* ended (`postpone`), so ticks never overlap.
- **Scheduler** (`heartbeat.start`, from `runtime.start()`): every 15s or on
  `wake()` it deletes expired rows (with a note on the target) and fires due
  conversation ticks. Overdue rows are spread over 0–60s at startup. Three
  errors in a row pause a heartbeat with a note; failures are always
  surfaced.
- **Turn guard**: `messaging.conversation.begin/try_begin/end` — one turn per
  conversation. A user message waits for a running tick
  (`handle_incoming_message` shows it as processing meanwhile); a tick never
  waits (`try_begin` fails → it stays due). Ticks call `run_claimed` with
  `IncomingMessage(kind="heartbeat")`, so harness, model, cwd and the
  MCP/permission settings resolve like a user turn. A tick shows no live steps
  or Slack status; its prompt isn't stored; only a reply containing
  `<notify>` is delivered, as a push tagged `HEARTBEAT_MARKER`.
- **Task ticks** go through the **harvester** (`Harvester._heartbeats`, after
  the To Do queue), so concurrency limits and the board pause apply. Only
  Waiting (on a heartbeat, never on dependencies: `heartbeat_claimable`) /
  Needs Input / Ready for Review tasks are claimed, by the quiet
  `transitions.claim_heartbeat`, which records `tasks.heartbeat_return_status`
  (cleared by any other status write). The runner uses `prompts.heartbeat`;
  `resolve_outcome` is unchanged up to `task ask`/`task done`, then a PR
  registered during the tick or `<notify>` → Ready for Review (notified),
  else a `quiet` transition back to the return status with no comment. An
  ordinary turn that ends with an active heartbeat and no PR goes to Waiting,
  so a quiet tick returns it there; stopping, pausing or expiring the heartbeat moves
  a Waiting task to Needs Input (notified), so it never waits on nothing. `recover()` returns an interrupted tick to its
  return status instead of To Do. An ordinary turn's end postpones the next
  tick (`heartbeat.on_task_transition`), which also deletes the heartbeat on
  Done. Archive deletes it too; reopening doesn't bring it back.
- **Targets** for the CLI: `YUKI_TASK_ID`, else `YUKI_CONVERSATION_ID` (set
  by `run_agent` from `push_conversation_id`), else `-c`/`--task`. The CLI
  warns on 5–30 minute intervals (cache-cold every tick). There's no editing
  UI: the user asks the agent, which runs the CLI; the agent isn't told when
  a heartbeat is stopped outside its session.
- **UI** (`web/src/heartbeat/`): read-only. A 🕒 chip
  (`🕒 4m30s · next in 2m · last: quiet`, prompt in the tooltip) in the chat
  header and task meta (icon-only in a phone's chat header), and a 🕒 mark on
  conversation and task list rows. `/api/conversations` and `/api/tasks`
  carry each target's `heartbeat`. Conversation changes are broadcast as
  `{"type": "heartbeat"}`; task ones as task changes.
- Not yet: the Slack `/<prefix>-heartbeat` command.

## Key Commands

- `uv run pytest` — run all tests
- `uv run ruff check .` — run linter
- `uv run ruff check --fix .` — run linter with auto-fix
- `uv run yuki-conductor --help` — show CLI help
- `uv run yuki-conductor simulate message "test"` — test without Slack
- `uv run yuki-conductor send -c <conv-id> "text"` — push a message (and `--attach` files) into a web or Slack conversation (see Outbound Messages)
- `uv run yuki-conductor task show|list|comment|ask|done|pr|create` — the taskboard from a shell (see Taskboard)
- `uv run yuki-conductor heartbeat set|status|pause|resume|stop` — wake this conversation or task on an interval (see Heartbeat)
- `uv run yuki-conductor db backup|list|restore` — snapshot the DB now, list snapshots, restore one (daemon stopped; see Database Backups)
- `uv run yuki-conductor search [--conversations|--tasks] TERMS` / `conversation show <id>` — find and read past work (see Conversation search)
- `uv run yuki-conductor web rebuild` — rebuild frontend + auto-reload connected browsers
- `cd web && pnpm dev` — start frontend dev server (proxies /api to port 2333)
- `cd web && pnpm build` — build frontend for production (output: web/dist/)

## Database Backups

The daemon snapshots `yuki-conductor.db` into `DB_BACKUP_DIR` (`.env`;
default `~/.yuki-conductor/backups`; unlike the live DB, the snapshots are safe
to put in a synced folder). `db_backup.py`:

- **Never copy the live file.** A copy taken mid-write is torn, and a sync
  tool writing into a live SQLite file corrupts it. A snapshot is
  `VACUUM INTO` a `.<name>.partial` file (consistent while other connections
  write), then `PRAGMA quick_check`, then an atomic rename to
  `yuki-conductor-<UTC stamp>.db`. The folder only ever holds complete files
  that are never modified, which is what makes it safe to point at OneDrive
  or hand to restic/Kopia for an off-machine copy.
- **Cadence**: a `db-backup` thread started by `runtime.start()` checks every
  5 minutes (first check a minute after startup) and snapshots when the
  newest snapshot is an hour old *and* the DB's mtime is newer than it, so an
  idle daemon or frequent restarts don't pile up copies.
- **Retention**: the newest snapshot in each of the last 24 hours, 14 days and
  8 ISO weeks that have one; other snapshots are deleted after each backup.
  Only files matching the snapshot name are ever deleted.
- **Status**: `/api/status` carries a `db-backup` entry (last backup and its
  age, or the last error), shown on the Status tab.
- **Restore**: `yuki-conductor db restore <name-or-path>` checks the snapshot,
  moves the current DB *and any `-journal`/`-wal`/`-shm` beside it* to
  `yuki-conductor.db.before-restore-<stamp>` (a leftover hot journal would be
  rolled back into the restored file), then copies the snapshot in. It
  refuses while the daemon answers; on Windows quit yuki-watcher first.
- Only the DB is covered. Harness sessions live in `~/.claude/projects` and
  `~/.codex/sessions`; after a restore, resuming an old conversation may start
  a fresh session (tasks already handle that, see Taskboard).
- Tests never start the loop or touch the real DB: the autouse
  `isolated_db_backup` fixture points `DB_FILE` and `DB_BACKUP_DIR` at
  `tmp_path` and no-ops `db_backup.start`.

## Daemon Management

The `daemon` subcommand (`install`/`uninstall`/`restart`/`status`/`log`) is
dispatched by platform in `daemon.py`:

- macOS (`daemon_macos.py`) — a per-user LaunchAgent (`launchctl` + plist).
  Shared helpers (uv discovery, web build, log tailing) live in
  `daemon_common.py`.
- Linux (`daemon_linux.py`) — a systemd user service,
  `~/.config/systemd/user/yuki-conductor.service`, driven by `systemctl --user`.
  It has `Restart=always`; run `loginctl enable-linger` for it to start at boot
  rather than at login. `spawn_detached_restart()` can't use the macOS `setsid`
  trick — `KillMode=control-group` kills every process in the unit's cgroup,
  detached or not — so it queues `systemctl --user restart --no-block` on a
  timer thread instead; the job then belongs to the systemd manager and
  survives the kill.
- Windows (`daemon_windows.py`) — **unsupported**; every action prints a message
  and exits 1. yuki-watcher (`C:\Git\yuki-watcher`, a WinForms tray app) owns
  the daemon there: it runs `uv run --project <repo> yuki-conductor run` and
  relaunches it shortly after it exits. Don't reintroduce a Task Scheduler task
  or an in-repo supervisor script — two supervisors race and produce duplicate
  daemons fighting over port 2333.

Because yuki-watcher restarts the process on exit, **restarting on Windows means
exiting**: `spawn_detached_restart()` just schedules `os._exit(0)` a few seconds
out so the HTTP response gets away first. That's what the web UI's Restart
daemon button and the project-scoped `yuki-conductor-restart` skill both use.

## Outbound Messages

Every message to the user, whatever produced it, ends up as one
`OutgoingMessage(text, attachments)` handed to the owning platform's `send()`.
There are three producers:

| Producer | How the model speaks | Parsed by |
| --- | --- | --- |
| Reply to a turn | final response text | `handle_incoming_message` → `split_response` |
| Cron result | final response text + `<notify>`/`<silence>` | `cron_scheduler._execute` → `split_response` |
| Push (mid-turn) | `yuki-conductor send [-c id] [--attach PATH] "text"` | `/api/push` |

Files in a final response are `<attachment>/abs/path</attachment>` tags (bare
names resolve under `workspace/attachments/`). `split_response` strips them and
returns the paths as attachments. The same tag carries user uploads *into* the
prompt (`_build_prompt`). `skills._ATTACHMENTS` documents the tag for the
model, because nothing else tells it the tag exists; both `system_prompt()` and
`core_prompt()` include it, so it works on every harness.

`/api/push` looks up the platform that owns the conversation: a
`ConversationStore` row means web, and otherwise the `SessionStore`
`session_type` names a receiver's platform (Slack). Omitting `-c` opens a new
web conversation — unless the run is a task turn (`YUKI_TASK_ID`), where the
CLI posts an agent comment on that task instead and never calls `/api/push`.
That comment carries `notify: true`, so `actions.add_comment` pings the user
through `notify.on_comment` (web push), as a push would; a plain
`task comment` stays silent. The message is sent with `pushed=True`; `WebPlatform` uses
that to tag the WebSocket payload (drives the notification sound) and mark the
conversation unread. `web_server.PUSH_MARKER` is appended to the text itself so
a push still reads differently from a reply after a reload. Attachment paths
must be absolute, since the daemon reads them from the same disk as the run.

For the run to address its thread it must know the conversation id, so
`skills.system_prompt(conversation_key=...)` (and `core_prompt`) renders a "Your
conversation" section and `run_agent(push_conversation_id=...)` threads it through. Turns
pass their own key when the platform is in `messaging.PUSHABLE_PLATFORMS`.

Cron tasks get the same treatment via `WebPlatform.reserve_thread()`, which
allocates the conversation *before* the run so a long task can post progress
into the same thread its final result lands in. `discard_thread()` cleans up the
empty reservation when the run ends in `<silence>` and posted nothing. Slack has
no reservation, so a cron run on Slack can't push until its thread exists.

The `yuki-conductor-send` skill (bundled plugin) documents `send` for the model.

### Browser notifications

Every assistant message `WebPlatform` delivers — a reply, a cron result
(`start_thread` or `send`), a push — also goes out as a Web Push
notification, whether or not a browser has the chat open. Task status
notifications only go out for flagged moves into Needs Input or Ready for
Review, never Done. Explicit task comment notifications also
remain available. Notifications are sent by
(`web_push.py`) to each browser subscribed via the 🔔 toggle in the chat
sidebar. Each push names a target, `{kind: "conversation" | "task", id}`
(`web_push.conversation_target` / `task_target`). A notification names the
conversation or task and what happened ("Responded to a conversation",
"Moved to Needs Input", "Agent posted a comment"), never the content. The service worker
`web/public/sw.js` shows it, unless a focused window is already on that
target; a click focuses the app and opens `#chat/<id>` or `#tasks/<id>`. Subscriptions live in the `push_subscriptions` table and are
dropped when the push service answers 404/410. The VAPID key is generated on
first use at `~/.yuki-conductor/.secrets/vapid-private.pem`; deleting it
invalidates every subscription. Push needs a secure context, so it only works
through HTTPS (`tailscale serve`) or localhost. Slack threads aren't covered —
Slack notifies on its own. Tests are isolated by the autouse
`isolated_push_subscriptions` fixture.

### Apple push (APNs)

The iOS and macOS apps (yuki-conductor-ios) get the same notifications
through APNs, sent by the daemon itself (`apns.py`), so it works wherever the
daemon runs, including a systemd service inside WSL. `web_push.notify` hands
every notification to `apns.notify` too, on its own thread.

- **Registration**: the apps `POST /api/apns/devices` through the tunnel
  after every connect, `{token, environment, bundleId, deviceName?, backend:
  {readmePath, tunnelId?}}` → 204, 400 on a non-hex token, another
  environment or a bundle ID not in `APNS_TOPICS`. `DELETE` with `{token}`
  removes it. Rows live in `apns_devices`, keyed by the lowercased token.
  `backend` is the app's own name for this daemon (its tunnel page and
  tunnel ID), echoed back in each payload so a tap opens the right backend
  when the app talks to several boxes; the daemon needs no tunnel config.
- **Sending**: `.env` `APNS_KEY_PATH` (`.p8` in `.secrets/`), `APNS_KEY_ID`,
  `APNS_TEAM_ID`; any missing or an unreadable key → sends are skipped (logged
  once), devices still register. An ES256 provider JWT, cached and re-minted
  every 40 minutes, over HTTP/2 (`httpx[http2]`), sandbox or production host
  by the device's environment, `apns-topic` = its bundle ID. Payload `{aps:
  {alert, sound, thread-id}, target: {kind, id (string)}, backend}`;
  `thread-id` and `apns-collapse-id` are `<first 8 hex of
  sha256(lowercased readmePath)>:kind:id`, so a newer push replaces the older
  one for the same chat or task on the same box.
- **Errors**: 410, or 400 `BadDeviceToken` / `DeviceTokenNotForTopic` → the
  device is dropped. 403 `ExpiredProviderToken` / `InvalidProviderToken` →
  the JWT is re-minted once and the send retried. Logs carry status, reason
  and the token's first 8 hex — never the token, JWT or body.
- Tests: `test_apns.py`; the autouse `isolated_push_subscriptions` fixture
  also rebinds `apns.devices` and clears the `APNS_*` env.

## Frontend Deployment Gotchas

The production daemon serves the **built** frontend from `web/dist/`, which is
**never in git**: each machine builds its own, so it always matches that
checkout. Don't commit a build (not even `index.html`) — its hashed asset names
change on every build, so it would conflict across PRs and go stale on merge.

What builds it:
- **Daemon startup** — `runtime.start()` builds when `config.web_frontend_stale()`
  finds `web/dist/index.html` missing or older than any frontend source (fresh
  clone, a pull, Windows' yuki-watcher, the Restart daemon button).
- `uv run yuki-conductor web rebuild` — rebuilds and, if the daemon is running,
  reloads every connected browser. Use it after frontend-only changes; no
  restart needed.
- `yuki-conductor daemon restart` (macOS/Linux) and self-update (when the
  update touched `web/`).

**After backend changes** (Python code), you must restart the daemon — the running process keeps old code in memory.

A build in a git worktree only lands in that worktree's `web/dist/`; the daemon
serves the main checkout's.

## Pre-commit / Pre-PR Checks

Before making any commit or creating a PR, you MUST run both:

1. `uv run pytest` — all tests must pass
2. `uv run ruff check .` — linter must report no errors

Do not commit or open a PR if either fails.

**UI changes:** whenever a change touches what the web UI looks like, finish by
screenshotting the affected view (the `playwright-cli` skill against the daemon
at `http://127.0.0.1:2333`, desktop and a ~390px-wide mobile viewport) and send
the screenshots to the user with your reply. Remember the daemon serves the main
checkout's `web/dist/`, so build there (or point the browser at a `pnpm dev`
server in the worktree) before capturing.

## Code Style

Keep the code clean. **No backward compatibility is required.** This project has a single user and no external consumers, so:

- Don't support old formats of `.env`, `cron.yaml`, the SQLite schema, CLI flags, or any other config. When a format changes, update the file in place and delete the old code path.
- Don't add migration shims, deprecated-field fallbacks, or "if old format then…" branches. Just change the format and the code together.
- Don't keep removed functions/flags as aliases or re-exports. Delete them.
- Don't write `# kept for backwards compatibility` comments — there is no such requirement.
- When renaming or restructuring, update all call sites and config files in the same change. Don't leave a transition period.

## Architecture

- **Session tracking**: SQLite database at `~/.yuki-conductor/yuki-conductor.db` maps `thread_ts → (session_id, channel_id, harness)` and `<channel>:<harness> → model`
- **Web server**: FastAPI on 127.0.0.1:2333 (env: `WEB_HOST`, `WEB_PORT`), serves React frontend and `/api/sessions` + chat endpoints. Starts in a daemon thread alongside any enabled chat-app receivers.
- **Concurrency**: slack-bolt's default thread pool (10 threads); each handler blocks on `subprocess.run`
- **Agent invocation**: `harness.process.run_agent(harness, prompt, ...)` spawns the harness's CLI and reads its stdout line by line; the harness's parser turns each record into a `StreamEvent` (tool calls, text, thinking, tool results) delivered live via `on_event`, and its final state into the returned `RunResult`. See Harnesses.
- **Progress surfaces**: platforms opt into live steps by implementing `on_stream_event`. Web buffers steps in `ConnectionManager` (memory only — never persisted) and broadcasts `{"type": "step"}`; `GET /api/chat/steps` replays the buffer so a reconnecting browser resumes mid-run. Slack folds steps into the shimmering assistant status (coalesced to one `setStatus` call per couple of seconds) and posts nothing until the final reply. Platforms without the hook just get the final response.
- **Environment**: Must unset `CLAUDECODE` env var in subprocess to avoid nested session errors

## Harnesses

Claude Code turns default to `--permission-mode auto`; Codex turns default to
`--approve-for-me` (automatic review with a workspace-write sandbox), including
headless and resumed turns. Web conversations can enable **Skip Permissions** in
their menu to use Claude's `bypassPermissions` or Codex's
`--dangerously-bypass-approvals-and-sandbox` on subsequent turns. The setting
is stored as `conversations.skip_permissions`, defaults off, and never changes
a turn already running. Unavailable review models or reviewer denials do not
fall back to bypass. An `endpoint` connection sets
`CLAUDE_CODE_AUTO_MODE_SERVER=0`: a gateway rejects the server-side review's
beta, and Claude Code then denies every action needing a verdict rather than
falling back. So LiteLLM must serve Claude's local classifier model as well as
the conversation model (currently `claude-sonnet-5[1m]` by default). It must also
serve `codex-auto-review` when Codex advertises that dedicated reviewer; otherwise
Codex's custom provider uses the conversation model for review.

Web conversations have an optional **Wait for MCP** checkbox in the same separated menu section
(default off). It is stored as `conversations.wait_for_mcp` and applies to
subsequent turns, including resumed sessions. Codex receives a shared 30-second
optional-server startup grace; Claude receives blocking startup with a
30-second connection join deadline. After the deadline, each CLI can continue
with the available tools. This does not change tool execution timeouts or
require servers to succeed.

Task creation/editing exposes both options, stored on each task and used on
every turn, including resumed sessions. Unlike the task's other fields they
stay changeable after pickup, in any status (`actions.RUN_OPTIONS`: a PATCH
naming only these skips the editable check), from the task's ⋯ menu; a change
applies from the next turn. Cron definitions accept `wait_for_mcp`
and `skip_permissions` booleans for scheduled and manual runs. Both default off
and do not inherit the originating conversation's settings. The task CLI also
accepts `--wait-for-mcp` and `--skip-permissions` when creating a task.

A turn runs on one **harness**, an agent CLI. `harness/__init__.py` knows these
(`KNOWN_HARNESSES`):

| Name | CLI | Notes |
| --- | --- | --- |
| `claude-code` | `claude -p --permission-mode auto --output-format stream-json --verbose …` | Windows shims; skill listing synthesized (see Skill Discovery) |
| `pi` | `pi --mode json --no-approve --model <provider/id> …` | label `Pi`; `PI_BIN`; aliases in `workspace/models.yaml` pick the `<provider/id>` and, through a `cli` connection's `bin`, the executable (e.g. a sandbox wrapper). Providers and keys live in `~/.pi/agent`, not here |
| `codex` | `codex exec --approve-for-me [resume] --json …` | `CODEX_BIN`; aliases and connections live in `workspace/models.yaml`. On Windows the npm `.cmd` shim is skipped for the vendored `codex.exe`, since cmd.exe mangles a multi-line argument |

**Which exist on a machine is the `HARNESSES` setting** in
`~/.yuki-conductor/.env`, e.g. `HARNESSES=claude-code,pi`. It's a
comma-separated list in preference order; the first entry is the default for a
new conversation. It defaults to `claude-code` alone, since pi and Codex need their own
install and config. Only enabled harnesses are registered (`HARNESSES` in
`harness/__init__.py`), so a disabled one is never offered, scheduled or run:

- the web picker lists only enabled harnesses whose CLI is on PATH;
- a cron task naming a disabled harness is recorded as an error run and not run,
  like a missing `chat_app`;
- an existing conversation bound to a disabled harness gets a "not enabled on
  this machine" reply rather than switching harness, since another harness
  couldn't resume its session anyway;
- a *new* conversation asking for a disabled harness falls back to the default.

- **A conversation keeps its harness for life**, since a session id only works
  with the harness that made it. Web stores it on the conversation row when the
  conversation is created; Slack stores it on the `sessions` row at the first
  write (`SessionStore.set` never changes it); cron's `harness:` key is recorded
  on the reserved thread up front.
- **How a turn's harness is chosen:** `conversation.resolve_harness` takes the
  platform's record first, then `IncomingMessage.harness`, then
  `default_harness()`.
- **How a new one is chosen:**
  - web: the toggle in the new-chat picker (`GET /api/harnesses`);
  - Slack: the channel's `/<prefix>-harness` pin (`HarnessStore`, per channel),
    else the default. A new thread's `sessions` row is pre-created with that
    harness; since the first write fixes it, writing the default there would
    lock every Slack thread to it;
  - cron: a task's `harness:`;
  - otherwise the default (first in `HARNESSES`).
- **Context occupation is measured on the turn's last model call.**
  `RunResult.context_tokens` is that call's prompt-side tokens — Claude Code:
  `input + cache_creation + cache_read` of the last *top-level* assistant record
  (a subagent's own small context is ignored); pi: `input + cacheRead +
  cacheWrite` of the last `message_end`; Codex: `input_tokens` (cache
  included) of the last call. The result record's own `usage` sums
  every call of the turn, so it is never the window size. `context_window` is
  the window that call ran against: Claude Code reports it per model in
  `modelUsage`, pi never reports it at all, so pi's is read from pi's own
  catalogs — `<agent-dir>/models.json` (or `PI_CODING_AGENT_DIR`) over the
  cached `models-store.json`. Codex's stream has only the turn total, so both
  come from the last `token_count` event in the session's rollout file
  (`$CODEX_HOME/sessions/…/rollout-…-<id>.jsonl`), read after the run. Both are stored per assistant message in
  `message_usage` and reach the chat through the message list: a meter in the
  thread header plus a label on each reply.
- **Slack's `/<prefix>-model` pins a model for the channel's current harness**
  (its `/<prefix>-harness` pin, else the default), from that harness's
  `model_aliases()` — `/yuki-model sonnet` on a Claude channel,
  `/yuki-model astra` on a Codex one. `ModelStore` keys pins
  `<channel>:<harness>`, so switching harness never carries a model id to a
  CLI that doesn't know it, and each harness keeps its own pin. A thread uses
  the pin for the harness *it* runs on.
- **Model selection is a per-harness alias ID**, stored on conversations,
  tasks, Slack pins and cron's optional `model:` field. The model reported in
  message usage is still the actual model that answered. `model_config.py`
  reads `workspace/models.yaml`, with a top-level `harness` mapping. Each
  harness has `connections`, `aliases` and a `default` alias ID. An alias
  names `model`, `connection` and optional display `label`. `ConfiguredModels`
  (`harness/models.py`) supplies the picker and Slack's label-to-ID mapping.
  There are no hardcoded alias tables or Claude/Codex model-default env vars.
- **Connections** are `subscription` (the CLI's signed-in account) or `endpoint`
  (`base_url` and `api_key: {env: NAME}` or `{file: PATH}`) for Claude Code and
  Codex. pi takes only `cli` connections, since pi reads providers and keys from
  its own `~/.pi/agent`: a `cli` connection's optional `bin` (`~` expanded) is the
  executable launched with pi's arguments instead of `PI_BIN`, e.g.
  `pi-sandboxed`; the alias's `model` is pi's `<provider/id>`. Claude subscription
  connections may set `oauth_token: {file: PATH}` for a `claude setup-token`
  token, enabling unattended launches without Keychain access. The token is
  read at launch, passed as `CLAUDE_CODE_OAUTH_TOKEN` in the child environment,
  and redacted from results and live events. A missing or invalid token file
  fails the launch without falling back to saved login. Codex subscription
  credentials use the CLI's own storage (`cli_auth_credentials_store = "file"`
  avoids Keychain access). Codex subscription launches pin the built-in OpenAI
  provider to `https://chatgpt.com/backend-api/codex`; an explicit
  `https://api.openai.com/v1` override would send OAuth credentials to the API
  endpoint rather than use subscription routing. Never store literal
  keys in YAML, argv or generated files. Credentials are resolved at launch,
  passed via the child's environment and redacted from surfaced stream events
  and results. Claude uses an explicit settings file and an `apiKeyHelper`
  reading the child env; Codex layers a provider into its unique temporary
  profile. Both override inherited routing without editing permanent CLI
  settings or changing the CLI home/session directory. Endpoint requests are
  authenticated independently of the saved subscription login: Codex endpoint
  launches must not set `forced_login_method = "api"`, which logs out a saved
  ChatGPT account and deletes its credentials. Endpoint protocols are
  Anthropic Messages for Claude and Responses for Codex; URLs are used exactly
  as configured. Missing aliases/keys fail without a route fallback.
- **Config edits** apply on subsequent launches; listing models never reads key
  values. A null selection follows the configured default. Existing stored
  selections must be updated in place when changing alias IDs; there are no
  legacy model-ID fallbacks. A deleted alias is marked unavailable in the UI.
- **Automation replies** keep an explicit cron alias on the reserved web
  conversation or a Slack thread pin (`ModelStore` key `<thread>:<harness>`),
  which takes precedence over that Slack channel's pin.
- **Slack shows the harness** two ways: the shimmering status is tagged
  `(<label>) is thinking...`, and every thread's root message (user-started
  or cron's `start_thread`) gets a reaction from `HARNESS_EMOJI` in
  `slack_platform.py` (`:large_orange_diamond:` Claude Code, `:pie:` pi,
  `:large_blue_diamond:` Codex).
  Both are best-effort; a new harness without an emoji just gets no reaction.
- **Slack's `/<prefix>-<skill>` catch-all** forwards Claude's `/<skill>` syntax, so it
  always runs on Claude Code.
- **pi exits 0 even when the model call failed.** `PiStreamParser` reads the
  outcome from the last assistant message's `stopReason`.
- **Codex exits 1 on a failed turn with nothing useful on stderr.** The reason
  is in the stream (`turn.failed`); `StreamParser.failure()` hands it to
  `run_agent`, which prefers it over stderr. Codex also reads an open stdin as
  more prompt, so `run_agent` supplies a finite prompt file for Codex and
  DEVNULL for other harnesses; stdin is never inherited.
- **pi and the GPU:** pi usually runs on Strata, which shares the GPU with
  ComfyUI. That sharing is handled entirely outside this repo, by
  vhotseat (`~/Projects/vhotseat`). yuki-conductor never checks or switches the
  GPU; when Strata refuses with its "before_load command failed" 503, the parser
  just turns that into a readable "GPU busy" reply.
- Adding a harness means a module in `harness/` with a `launch()` and a
  stateful parser, plus fixtures recorded from real runs. See
  `docs/plans/2026-10-12-multi-harness.md`.

## Testing

- `test_store.py` — unit tests for SQLite store (roundtrip, concurrent access, separate tables)
- `test_harness_claude_code.py` — Claude Code through `run_agent` with a mocked subprocess (flag construction, errors, timeouts, cancel)
- `test_harness_pi.py` — pi command line, plus its parser against real recorded runs in `tests/fixtures/harness/pi/` (system prompt scrubbed)
- `test_harness_codex.py` — Codex command line, parser against real runs in `tests/fixtures/harness/codex/`, rollout-file context, `run_agent` end to end
- `test_cli_simulate.py` — integration tests via simulate commands
- `test_db_backup.py` — snapshots against a temp DB, retention, the due check, the loop, status, restore and the `db` CLI
- `test_heartbeat.py` — heartbeats: store, turn guard, conversation ticks through the web API, task ticks through a real harvester and runner (fake `run_agent`), API, CLI
- `test_task_store.py`, `test_taskboard_*.py`, `test_tasks_api.py`, `test_cli_task.py` — the taskboard: store, state machine, harvester, runner (fake `run_agent`), worktrees and cleanup against a temp repo with a bare origin, PR watcher with `gh` mocked, API, CLI end to end through the API. The autouse `no_stray_harvester` fixture fails any test that leaves a real board loop running.
