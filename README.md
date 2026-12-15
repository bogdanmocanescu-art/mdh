# MDH (Model Dual Harness)

MDH puts your two AI subscriptions, Claude (Claude Code login) and ChatGPT (Codex login), behind one terminal
chat and one local web app. Each message goes to the model that suits it best, a model that runs out of
allowance hands over to the other, and each model is told what the other said and changed, so the work carries
on as one conversation.

It drives the official `claude` and `codex` command-line tools with your own subscription logins and uses no
API keys (see [Subscription logins only](#subscription-logins-only) for exactly what is removed from their
environment). It is not made by or affiliated with Anthropic or OpenAI.

Two parts:

- `mdh`: a chat in your terminal, in any folder, like Claude Code or Codex, with both models working on that
  folder.
- The web app (`mdh web`, served on 127.0.0.1:7788): an index of the Markdown files on your disk with full-text search,
  scenarios that ask or edit those files through either subscription (edits are shown as a diff and written
  only when you approve), and a page with each subscription's limits and a forecast of when it runs out.

## Requirements

- Linux (the web app runs as a systemd user service; the chat works anywhere Python and the CLIs run)
- Python 3.10 or newer. On 3.10 MDH reads only the top-level `key = "value"` lines of `~/.codex/config.toml`
  (Python's TOML reader arrived in 3.11); everything else works the same.
- `claude` (Claude Code) logged in with a Claude subscription, and/or `codex` (Codex CLI) logged in with ChatGPT.
  One is enough; with both you get routing and fallback.
- `git` for the change tracking in repositories (other folders work without it)

## Install

```
git clone https://github.com/bogdanmocanescu-art/mdh && cd mdh
python3 install.py               # .venv + dependencies, ~/.local/bin/mdh, web app service + rescan timer
python3 install.py --no-systemd  # only the chat
python3 install.py --uninstall   # remove the launcher and the units; data/ and .venv are kept
python3 install.py --force       # also replace a launcher or unit file the installer did not write
```

Before you install the web app: a few minutes after install its rescan timer starts a full scan of the folders
in `data/config.json` `"roots"`, which is `"/"` (the whole disk, skipping `/proc`, `/sys`, `/dev` and pseudo
filesystems) unless you change it, at low CPU and disk priority, for Markdown files only. Change `"roots"` in
the web app's Index tab or in `data/config.json` to index less, or install with `--no-systemd` for the chat only.

The installer derives every path from where you cloned the repo and from `$HOME`. It uses `uv` when it finds
it, otherwise `venv` and `pip`. Dependencies: `rich`, `prompt_toolkit` and `signafaide`. It writes `~/.local/bin/mdh` and the
three `md-harness*` systemd user units, each with a marker line; it replaces or removes only files that carry
that marker, and refuses (saying which file) otherwise, unless you pass `--force`.

Everything MDH stores is in `data/` in the repo folder (or `$MDH_DATA`): the file index, the web app's access
token, chats, settings and the signafAIde records. `data/` is created readable by you only (0700, files 0600;
every MDH process runs with umask 077) and is in `.gitignore`; never commit it.

## The chat: mdh

```
mdh                                  # new chat in this folder, mode edit
mdh --dangerously-skip-permissions   # mode full for both models (no permission checks, no sandbox)
mdh --mode read                      # read-only
mdh -c                               # continue the last chat in this folder (also --continue)
mdh --resume                         # pick from a numbered list (newest first), see Resuming
mdh --resume <id>                    # an mdh chat id, or a Claude Code / Codex session id of this folder
mdh verify                           # check the signafAIde records
mdh web                              # open the web app, logged in
```

Type a message and press Enter. A line ending in `\`, or Alt-Enter, continues on the next line. The input stays
at the bottom of the screen while a reply runs, so you can keep typing: a message sent during a reply is queued
(shown above the input as `↳ queued: ...`) and goes out when the reply ends, in order. `/help`, `/status`,
`/usage` and `/tools` answer at once instead. Esc or Ctrl-C stops the reply in progress (the CLI and
everything it started are killed) and puts any queued messages back into the input; Ctrl-D exits. Input
history is kept in `data/chat_history.ptk`. When input is not a terminal (a pipe), mdh reads one line at a time
and runs each reply before reading the next.

Each reply starts with a line naming the model that answers, its model id, the mode and why it was chosen.
Assistant text is shown as it arrives (Codex sends whole messages, not single tokens). Tool calls between two
pieces of text are shown as one line, like Claude Code (`⏺ Ran 6 commands, read 3 files, searched 2 times`);
while they run, the status line above the input shows the count and the current call. File edits keep a line
each (`⏺ Edit src/app.py`), and a failed call is shown in full with the start of its output. `/tools` or ctrl-o
lists every tool call of the reply with its result. After the reply one dim line lists the files that changed
(`changed: app.py, README.md (+2 more)`).

### Routing

- Only one subscription available (logged in, not at a limit, not blocked after a limit error): that one.
- Both available: a short, cheap Claude Haiku call with no tools reads the routing rules, which model answered
  last and the last few turns, and answers `claude`, `codex` or `either`. `either` goes to the one with
  more forecast headroom. If the classifier fails, the one with more headroom answers.
- `/claude` or `/codex` sends every message to that model until `/auto`.

The rules are plain text in `data/config.json`, key `chat_routing_rules`. Default: Claude for writing, planning,
explaining, reviews, documentation and design; Codex for heavy coding, debugging, running and fixing tests,
refactors, build and shell work; follow-ups stay with the model that gave the last answer.

### Fallback

If the chosen model's call fails, for a usage limit or any other error, MDH records the failure (a limit error
blocks that subscription until its reset), prints one dim line and sends the same message to the other model,
telling it that the first attempt stopped partway, what it had said, which files it had already changed (with
the diff), and to check the folder before continuing.

### Continuity between the two models

Each model keeps its own native session: Claude through `--session-id` then `--resume <uuid>`, Codex through
its thread id and `codex exec resume <id>`. When a model takes a turn after missing some, its message starts
with a context block that holds:

- the turns it did not see: your message and the other model's reply (the most recent about 12,000 characters);
- the files the other model changed in each of those turns, with a unified diff (about 8,000 characters in total,
  marked "truncated, read the file" where cut), and the commands it ran;
- files that changed between turns that neither model touched (you, or another program), so it re-reads them
  before editing.

Changes are found two ways: from the tool calls (Claude's Edit, Write, MultiEdit, NotebookEdit and Bash, Codex's
file changes and commands), and by checking the folder before and after each turn, which also catches files
changed by shell commands. Secrets in diffs and commands (tokens, keys, passwords, private keys, credentials in
URLs) are masked before anything is stored or handed over, by a pattern list (signafAIde has no public function
for its secret check), and files that hold credentials by their name (`.env*`, `*.pem`, `*.key`, `id_*`,
`credentials*.json` and similar) are only listed as "changed (contents withheld)". A tool call signafAIde
blocked did not run, so it is left out of the handoff altogether. In a git repository MDH uses `git status` and keeps the content of files that were
already modified, so each diff is exactly that turn's change. Outside git it compares sizes and modification
times of up to 20,000 files (skipping `.git`, `node_modules`, virtual environments, caches and the CLIs' own
state files) within 2 seconds; in a bigger folder the check is capped and the handoff says so. Outside git a
diff needs an earlier copy of the file, which MDH keeps for files it has seen change; otherwise it uses the edit
from the tool call, or shows the start of the file.

### Resuming

`mdh --resume` (and `/resume`) lists, newest first, with source, time and first message:

- MDH's own chats (from any folder; the folder is shown when it is not this one);
- Claude Code conversations of this folder (`~/.claude/projects/<folder>/*.jsonl`);
- Codex sessions of this folder (`~/.codex/sessions`, matched on the session's working folder).

An MDH chat brings back both native sessions and what each model has already seen. Picking a Claude Code
conversation makes an MDH chat that continues it as Claude's own session (`claude --resume <id>`); Codex gets
the tail of that transcript as catch-up on its first turn. A Codex session works the same way the other round.
MDH only reads those files, and only their last 4 MB; the CLI itself appends to its own session when it resumes
it. Secrets in the imported text are masked before it is stored or handed to the other model. Conversations an MDH
chat already uses are not listed twice.

If a saved session can no longer be resumed (deleted or expired), MDH starts a new one for that model, sends it
the saved chat instead, and prints one dim line saying so. If you stop a reply with Ctrl-C, the session it had
started is kept, and the next message continues it.

Chats are saved in `data/chats/<id>.jsonl`.

### Permission modes

Default `edit`. `/mode` (also `/permissions`, `/approvals`) switches during a chat; the prompt shows the mode.
A resumed chat starts in `edit` unless you pass the flag again.

| mode | Claude | Codex |
|---|---|---|
| read | `--permission-mode plan` | `--sandbox read-only` |
| edit | `--permission-mode acceptEdits` | `--sandbox workspace-write` |
| full | `--dangerously-skip-permissions` | `--dangerously-bypass-approvals-and-sandbox` |

The calls are headless, so nobody can answer a permission prompt: in `edit` mode Claude edits files but a shell
command that would need your approval is refused, and Codex runs commands inside its workspace sandbox.

### Commands

Headless calls do not run the CLIs' interactive commands, so MDH implements the ones Claude Code and Codex have
in common and maps each to both:

| command | what it does | Claude | Codex |
|---|---|---|---|
| `/help (/?)` | this list | - | - |
| `/model [claude\|codex] [name]` | show or set the model per provider; a bare name goes to its vendor | `--model <name>` | `-m <name>` |
| `/effort [claude\|codex] <level> (/reasoning)` | reasoning effort per provider | `--effort low\|medium\|high\|xhigh\|max` | `-c model_reasoning_effort=<level>` |
| `/mode read\|edit\|full (/permissions, /approvals)` | permission mode for both | `--permission-mode plan / acceptEdits / --dangerously-skip-permissions` | `--sandbox read-only / workspace-write / --dangerously-bypass-approvals-and-sandbox` |
| `/claude` | send every message to Claude until /auto | - | - |
| `/codex` | send every message to Codex until /auto | - | - |
| `/auto` | route each message again | - | - |
| `/clear (/new)` | start a fresh chat in this folder | new --session-id | new thread |
| `/compact` | summarise the chat, start fresh sessions for both seeded with the summary | summary turn, then new --session-id | summary turn, then new thread |
| `/status` | folder, mode, models, session ids, routing, short usage | - | - |
| `/tools` | every tool call of the last reply, with its result (also ctrl-o) | - | - |
| `/usage` | limits and forecast per subscription | - | - |
| `/resume [id]` | pick a saved mdh chat, or a Claude Code or Codex conversation of this folder | `--resume <uuid>` | `exec resume <id>` |
| `/init` | write AGENTS.md for the folder, and CLAUDE.md = @AGENTS.md | routed turn | routed turn |
| `/review` | review the uncommitted git changes (Claude unless forced) | routed turn | routed turn |
| `/diff` | git diff --stat and the diff, paged | - | - |
| `/mcp` | MCP servers configured for each CLI (read-only) | `claude mcp list` | `codex mcp list` |
| `/verify` | check the signafAIde records | - | - |
| `/exit (/quit)` | leave (Ctrl-D too) | - | - |

Any other `/command` is passed through as the prompt to the current model: Claude runs skills and custom
commands that way (for example `/code-review`); Codex reads it as plain text.

`/init` asks the routed model to write `AGENTS.md` (or update the existing one in place), then writes
`CLAUDE.md` with the single line `@AGENTS.md` so both models read the same instructions. An existing
`CLAUDE.md` is not changed; MDH tells you to add the line.

### Subscription logins only

Every `claude` and `codex` process MDH starts gets your environment minus: any variable ending in
`_API_KEY`, `_AUTH_TOKEN` or `_BASE_URL`; any starting with `AZURE_`, `ANTHROPIC_VERTEX_`, `ANTHROPIC_BEDROCK_`,
`ANTHROPIC_FOUNDRY_` or `VERTEX_REGION_`; and `CODEX_API_KEY`, `CLAUDE_CODE_USE_BEDROCK`, `CLAUDE_CODE_USE_VERTEX`,
`CLAUDE_CODE_USE_FOUNDRY`, `ANTHROPIC_MODEL`, `ANTHROPIC_SMALL_FAST_MODEL`, `CLAUDECODE`,
`CLAUDE_CODE_ENTRYPOINT`, `CLAUDE_CODE_SSE_PORT`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN`,
`AWS_PROFILE`, `AWS_BEARER_TOKEN_BEDROCK`, `AWS_WEB_IDENTITY_TOKEN_FILE`, `AWS_ROLE_ARN`,
`AWS_CONTAINER_CREDENTIALS_FULL_URI`, `AWS_CONTAINER_CREDENTIALS_RELATIVE_URI`, `GOOGLE_APPLICATION_CREDENTIALS`,
`GOOGLE_CLOUD_PROJECT`, `CLOUDSDK_CONFIG`, `CLOUD_ML_REGION`. The tools the models run inherit the same
environment, so a project that needs one of those variables in its tests won't see it inside MDH.

At start, MDH warns if `~/.codex/config.toml` sets a `model_provider` other than `openai`, or an API-key
`preferred_auth_method` / `forced_login_method`, or if Codex is logged in with anything other than ChatGPT:
in those cases Codex may not use your subscription.

### Your Claude Code settings and hooks are not used

MDH runs `claude` with `--setting-sources ""` and its own `--settings` file. No user, project or local
settings file is loaded, so the hooks, plugins, permission lists and default model in your
`~/.claude/settings.json` do not run inside MDH, also when the folder is your home folder (where the project
settings file and the user settings file are the same file). `CLAUDE.md` files and Claude's own memory still
load. `--bare` is not used because it turns off the subscription login. MCP servers are not loaded
(`--strict-mcp-config`) unless you set `chat_claude_mcp` to `true` in `data/config.json`. MDH streams hook
events and prints `hook ran: ...` for any hook that is not its own, so a leak would show.

Codex runs with your `~/.codex/config.toml` (MDH only reads it) plus MDH's hook, passed with `-c`. Codex
skips a hook it has not trusted, so MDH also passes a trust entry for its own hook and nothing else
(`-c hooks.state={...}`, with the hash Codex's app-server reports for that hook, kept in `data/`; your own
`hooks.state` entries are kept in it). It does not use `--dangerously-bypass-hook-trust`, which would also run
every other enabled hook without review, such as a trusted repository's own `.codex` hooks. Only if Codex
can't report the hash does MDH fall back to that flag, and it says so in yellow. (A repository you have not
trusted in Codex has its project config, hooks included, ignored either way; tested with codex-cli 0.171.0.)

## signafAIde: checks before tool calls, and a signed record

MDH embeds [signafAIde](https://pypi.org/project/signafaide/) (0.7). Its store is `data/signafaide`. MDH will
not start without the `signafaide` package.

- No key (the default): local-first mode, no account, nothing sent.
- With a key: run `signafaide init` inside `data/signafaide` to create a sandbox; the key is saved in that
  folder's `.env`. From then on the records are also sent to that sandbox (claim it to keep it), and the CLIs'
  tools are protected: each call waits for the service's ruling before it runs, and does not run if no ruling
  comes (the service can't be reached, the key is refused or the quota is used up). The console shows them as
  protected by the checks file. Remove the key from that `.env` to go back to local only.
- Only the store's `.env` counts: a `SIGNAFAIDE_API_KEY` in your environment or in a worked-on folder's `.env`
  is ignored. MDH rewrites `data/signafaide/signafaide.checks.json` to match, so edits to it don't last.

- Before a tool runs. Both CLIs call MDH's PreToolUse hook for every tool call they hand to hooks: Claude
  through MDH's settings file (matcher `*`), Codex through `-c hooks.PreToolUse=[...]` plus the trust entry
  above. The hook runs as `<mdh's python> -I <repo>/bin/mdh-guard-hook claude|codex`: isolated mode, so the
  folder being worked on (the hook's working folder) and `PYTHON*` variables never reach its import path, and a
  `json.py`, `signafaide.py` or `mdh/` there can't run inside it. It runs signafAIde's checks on the tool name
  and input through the SDK's public `record()` wrapper, with a checks file that sets the CLIs' tools to
  enforce (and to protected, when the store has a key). A block (for example a token in a command's arguments) is a deny with signafAIde's reason: the tool
  does not run, the model is told why, and MDH prints `✗ signafAIde blocked ...`. Each check is a signed
  decision record in the chain of agent `mdh-claude` or `mdh-codex`.
- The hook fails closed where it can: unreadable input, a missing SDK, an import error or a check that raises
  all give a deny with the reason.
- Where it can't: if the hook process itself can't start (exit 127), crashes before it answers, or times out,
  the CLI decides. Tested with codex-cli 0.171.0: Codex runs the tool in all three cases and reports nothing.
  Claude Code treats a hook exit code other than 0 and 2 as a non-blocking error and runs the tool; it does
  report it, and MDH prints `⚠ the signafAIde hook did not finish ...`. For both, MDH compares the tool calls in
  the turn with the checks the hook logged, and prints `⚠ N tool call(s) ran without a signafAIde check: ...`
  for any call with no check (Claude: matched by tool-use id; Codex: counted per kind, since its event ids are
  not the hook's). Those calls are listed under `unchecked_tool_calls` in the turn's signed record.
- Each turn. One signed record (`signafaide.note`, agent `mdh`): chat and turn number, folder, mode, the routing
  decision and its reason, every attempt (provider, ok or error), the model, the tool calls (secrets masked),
  the checks and their outcome, calls that ran unchecked, hook failures, the files changed, and the outcome.
  Arguments of blocked calls are not copied into it.
- `mdh verify` (or `/verify`) runs the SDK's `verify()` over the local store in `data/signafaide`.

What this covers, as tested with claude 2.1.333 and codex-cli 0.171.0:

- Claude: every tool call goes through the hook before it runs.
- Codex: shell commands and `apply_patch` file edits were seen going through the hook before they ran. Other
  Codex tool kinds (MCP tools, web search) were not tested; if Codex does not send them to hooks, MDH shows them
  as unchecked.
- What blocks is signafAIde's local checks: secrets in a call's arguments (tested: a GitHub token in a shell
  command), and private addresses where its address check recognises them (a cloud metadata IP inside a curl
  command string was not blocked in testing). Hidden-instruction phrases in arguments are noted in the record,
  not blocked. The checks that need a signafAIde account (rule sets, the shared list of known-bad tools) are
  active only with a key in the store. The tool-definition checks (the CLIs' tools are not shown to MDH) are
  not active.
- Without a key the records are signed and chained on this machine only. With one, each protected call also
  gets the service's co-signed receipt and, later, a public timestamp.

## Limits

- Each auto-routed message costs one short Haiku call on your Claude subscription and a few seconds.
- MDH sees each subscription's limits through the web app's poller (Claude's usage endpoint read with Claude
  Code's stored login, and the rate-limit data Codex writes into its session files); the chat refreshes it once
  at start. If neither shows data, both are tried.
- Codex's text arrives a message at a time, not token by token.
- No interactive approvals (see Permission modes).
- The change check is capped in very large folders (see above), and binary files are listed without a diff.
- MDH depends on the CLIs' JSON output formats, which can change between versions.

## The web app

Open it with `mdh web`, the app icon, or `./open.sh` (which also starts the service). It binds to 127.0.0.1
only, and every API call needs a token; the page itself never contains one. To log in, `mdh web`:

1. writes a one-time code (good for 2 minutes, one attempt) to `data/web-login`, mode 0600;
2. writes a small redirect page, also 0600, in `data/` (a folder only you can read) and starts the browser with
   that file's path. The code is inside the file, never in the browser's command line, so another user who
   reads the process list (`/proc/<pid>/cmdline`) learns nothing;
3. the page sends the code to `/api/login`. Claiming it is atomic (the code file is renamed away before it is
   read), so it works once, and a wrong guess uses it up too. The redirect page is deleted when the code is
   claimed; anything left over is removed after 2 minutes.

Each login gets its own session token, valid 12 hours, kept in that tab's sessionStorage; only the 8 newest
are accepted, so a token copied out of a browser does not last. Opening http://127.0.0.1:7788 directly shows
"Not logged in". POSTs from any other web origin are refused. The long-lived token in `data/token` (0600) is
for local programs such as the rescan timer.

What the web app can't do, even when logged in:

- Change the programs MDH runs (`claude_bin`, `codex_bin`), the index scope (`roots`, `extensions`,
  `exclude_paths`) or the chat defaults (`chat_default_mode`, `chat_claude_mcp`). Those are edited only in
  `data/config.json`; the Index tab shows them read-only and says so. (A wider index scope would make, say,
  `~/.bashrc` an indexed file.)
- Read a file that is not in the index (also when a scenario lists paths).
- Write anything but an indexed Markdown file (`.md`, `.markdown`) with an absolute, normalised path, no symlink
  and no part starting with a dot (so nothing under `~/.config`, `~/.ssh` and the like, and no dot-files),
  that is a regular file. The old content is backed up under `data/backups/` (mode 0600) and a backup can't
  land outside that folder.

The file index covers the roots in `data/config.json` (default `/`, Markdown files only); the rescan timer
refreshes it at 09:00 and 21:00 and catches up after the machine was off.

## Tests

```
.venv/bin/python -m pytest -q tests
```

The tests use a temporary data folder and replace the CLIs with fakes; the event parsers are tested against
events captured from real runs (`tests/fixtures`).

## License

MIT, see [LICENSE](LICENSE).
