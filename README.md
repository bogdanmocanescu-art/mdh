# MDH (Model Dual Harness)

MDH puts your two AI subscriptions, Claude (Claude Code login) and ChatGPT (Codex login), behind one terminal
chat and one local web app. Each message goes to the model that suits it best, a model that runs out of
allowance hands over to the other, and each model is told what the other said and changed, so the work carries
on as one conversation.

It drives the official `claude` and `codex` command-line tools with your own subscription logins. It uses no
API keys: `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` and similar variables are removed from every call it makes.
It is not made by or affiliated with Anthropic or OpenAI.

Two parts:

- `mdh`: a chat in your terminal, in any folder, like Claude Code or Codex, with both models working on that
  folder.
- The web app (http://127.0.0.1:7788): an index of the Markdown files on your disk with full-text search,
  scenarios that ask or edit those files through either subscription (edits are shown as a diff and written
  only when you approve), and a page with each subscription's limits and a forecast of when it runs out.

## Requirements

- Linux (the web app runs as a systemd user service; the chat works anywhere Python and the CLIs run)
- Python 3.10 or newer (3.11+ to read Codex's model from its config)
- `claude` (Claude Code) logged in with a Claude subscription, and/or `codex` (Codex CLI) logged in with ChatGPT.
  One is enough; with both you get routing and fallback.
- `git` for the change tracking in repositories (other folders work without it)

## Install

```
git clone https://github.com/bogdanmocanescu-art/mdh && cd mdh
python3 install.py               # .venv + dependencies, ~/.local/bin/mdh, web app service + rescan timer
python3 install.py --no-systemd  # only the chat
python3 install.py --uninstall   # remove the launcher and the units; data/ and .venv are kept
```

The installer derives every path from where you cloned the repo and from `$HOME`. It uses `uv` when it finds
it, otherwise `venv` and `pip`. Dependencies: `rich` and `signafaide`.

Everything MDH stores is in `data/` in the repo folder (or `$MDH_DATA`): the file index, the web app's access
token, chats, settings and the signafAIde records. `data/` is in `.gitignore`; never commit it.

## The chat: mdh

```
mdh                                  # new chat in this folder, mode edit
mdh --dangerously-skip-permissions   # mode full for both models (no permission checks, no sandbox)
mdh --mode read                      # read-only
mdh -c                               # continue the last chat in this folder (also --continue)
mdh --resume                         # pick a saved chat from a numbered list (newest first)
mdh --resume <id>                    # resume that chat
mdh verify                           # check the signafAIde records
```

Type a message and press Enter. A line ending in `\` continues on the next line. Ctrl-C stops the reply in
progress (the CLI and everything it started are killed); Ctrl-D exits. Input history is kept in
`data/chat_history`.

Each reply starts with a line naming the model that answers, its model id, the mode and why it was chosen.
Assistant text is shown as it arrives (Codex sends whole messages, not single tokens), each tool call as a dim
one-liner (`· Bash: pytest -q`, `· Edit: src/app.py`), and after the reply one dim line lists the files that
changed (`changed: app.py, README.md (+2 more)`).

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
changed by shell commands. In a git repository MDH uses `git status` and keeps the content of files that were
already modified, so each diff is exactly that turn's change. Outside git it compares sizes and modification
times of up to 20,000 files (skipping `.git`, `node_modules`, virtual environments, caches and the CLIs' own
state files) within 2 seconds; in a bigger folder the check is capped and the handoff says so. Outside git a
diff needs an earlier copy of the file, which MDH keeps for files it has seen change; otherwise it uses the edit
from the tool call, or shows the start of the file.

Resuming (`-c`, `--resume`, `/resume`) brings back both native sessions and what each model has already seen.
If a saved session can no longer be resumed (deleted or expired), MDH starts a new one for that model, sends it
the saved chat instead, and prints one dim line saying so.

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
| `/usage` | limits and forecast per subscription | - | - |
| `/resume [id]` | pick a saved chat (both native sessions come back) | `--resume <uuid>` | `exec resume <id>` |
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

### Your Claude Code settings and hooks are not used

MDH runs `claude` with `--setting-sources ""` and its own `--settings` file. No user, project or local
settings file is loaded, so the hooks, plugins, permission lists and default model in your
`~/.claude/settings.json` do not run inside MDH, also when the folder is your home folder (where the project
settings file and the user settings file are the same file). `CLAUDE.md` files and Claude's own memory still
load. `--bare` is not used because it turns off the subscription login. MCP servers are not loaded
(`--strict-mcp-config`) unless you set `chat_claude_mcp` to `true` in `data/config.json`. MDH streams hook
events and prints `hook ran: ...` for any hook that is not its own, so a leak would show.

Codex runs with your `~/.codex/config.toml` (MDH only reads it) plus MDH's hook, passed with `-c`.

## signafAIde: checks before tool calls, and a signed record

MDH embeds [signafAIde](https://pypi.org/project/signafaide/) (0.7, local-first mode: no account, no API key,
nothing sent; any `SIGNAFAIDE_API_KEY` in your environment or a folder's `.env` is ignored by MDH).

- Before a tool runs. Both CLIs call MDH's PreToolUse hook (`python -m mdh.guard hook claude|codex`) for every
  tool call: Claude through MDH's settings file (matcher `*`), Codex through
  `-c hooks.PreToolUse=[...]` with `--dangerously-bypass-hook-trust` so the hook runs without a stored trust
  entry. The hook runs signafAIde's checks on the tool name and input through the SDK's public `record()`
  wrapper, with a checks file that sets the CLIs' tools to enforce. A block (for example a secret such as a
  token in a command's arguments) is a deny with signafAIde's reason: the tool does not run, the model is told
  why, and MDH prints `✗ signafAIde blocked ...`. Each check is a signed decision record in the chain of agent
  `mdh-claude` or `mdh-codex`.
- Each turn. One signed record (`signafaide.note`, agent `mdh`): chat and turn number, folder, mode, the routing
  decision and its reason, every attempt (provider, ok or error), the model, the tool calls, the checks and their
  outcome, the files changed, and the outcome. Arguments of blocked calls are not copied into it.
- `mdh verify` (or `/verify`) runs the SDK's `verify()` over the local store in `data/signafaide`.

What this does and does not cover, as tested with claude 2.1.333 and codex-cli 0.171.0:

- Claude: every tool call goes through the hook before it runs.
- Codex: shell commands and `apply_patch` file edits were seen going through the hook before they ran. Other
  Codex tool kinds (MCP tools, web search) were not tested; if Codex does not send them to PreToolUse hooks they
  are shown in the chat but not checked.
- What blocks is signafAIde's local checks: secrets in a call's arguments (tested: a GitHub token in a shell
  command), and private addresses where its address check recognises them (a cloud metadata IP inside a curl
  command string was not blocked in testing). Hidden-instruction phrases in arguments are noted in the record,
  not blocked. The checks that need a signafAIde account (rule sets, the shared list of known-bad tools) and the
  tool-definition checks (the CLIs' tools are not shown to MDH) are not active.
- Local only: the records are signed and chained on this machine. Co-signature and public timestamps need a
  signafAIde witness, which MDH does not set up.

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

`systemctl --user status md-harness.service`; open http://127.0.0.1:7788 (or `./open.sh` for an app window).
It binds to 127.0.0.1 only and every API call needs the token in `data/token`. The file index covers the
roots in `data/config.json` (default `/`, Markdown files only); the rescan timer refreshes it at 09:00 and 21:00
and catches up after the machine was off.

## Tests

```
.venv/bin/python -m pytest -q tests
```

The tests use a temporary data folder and replace the CLIs with fakes; the event parsers are tested against
events captured from real runs (`tests/fixtures`).

## License

MIT, see [LICENSE](LICENSE).
