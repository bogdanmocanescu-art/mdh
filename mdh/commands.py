"""In-chat slash commands. Headless CLI calls do not run the CLIs' own interactive commands, so mdh
implements the ones Claude Code and Codex have in common itself and maps each to both providers.
Any other /command is sent as the prompt to the current provider (claude -p runs skills and custom
commands that way; codex gets it as plain text)."""

from .engines import CLAUDE_EFFORTS, MODES

# name: (aliases, usage, what it does, Claude, Codex)
TABLE = [
    ("help", ("?",), "/help", "this list", "-", "-"),
    ("model", (), "/model [claude|codex] [name]", "show or set the model per provider; a bare name goes to its vendor",
     "--model <name>", "-m <name>"),
    ("effort", ("reasoning",), "/effort [claude|codex] <level>", "reasoning effort per provider",
     "--effort low|medium|high|xhigh|max", "-c model_reasoning_effort=<level>"),
    ("mode", ("permissions", "approvals"), "/mode read|edit|full", "permission mode for both",
     "--permission-mode plan / acceptEdits / --dangerously-skip-permissions",
     "--sandbox read-only / workspace-write / --dangerously-bypass-approvals-and-sandbox"),
    ("claude", (), "/claude", "send every message to Claude until /auto", "-", "-"),
    ("codex", (), "/codex", "send every message to Codex until /auto", "-", "-"),
    ("auto", (), "/auto", "route each message again", "-", "-"),
    ("clear", ("new",), "/clear", "start a fresh chat in this folder", "new --session-id", "new thread"),
    ("compact", (), "/compact", "summarise the chat, start fresh sessions for both seeded with the summary",
     "summary turn, then new --session-id", "summary turn, then new thread"),
    ("status", (), "/status", "folder, mode, models, session ids, routing, short usage", "-", "-"),
    ("tools", (), "/tools", "every tool call of the last reply, with its result (also ctrl-o)", "-", "-"),
    ("usage", (), "/usage", "limits and forecast per subscription", "-", "-"),
    ("resume", (), "/resume [id]", "pick a saved mdh chat, or a Claude Code or Codex conversation of this folder",
     "--resume <uuid>", "exec resume <id>"),
    ("init", (), "/init", "write AGENTS.md for the folder, and CLAUDE.md = @AGENTS.md",
     "routed turn", "routed turn"),
    ("review", (), "/review", "review the uncommitted git changes (Claude unless forced)", "routed turn",
     "routed turn"),
    ("diff", (), "/diff", "git diff --stat and the diff, paged", "-", "-"),
    ("mcp", (), "/mcp", "MCP servers configured for each CLI (read-only)", "claude mcp list", "codex mcp list"),
    ("verify", (), "/verify", "check the signafAIde records", "-", "-"),
    ("exit", ("quit",), "/exit", "leave (also: exit, quit, Ctrl-D, Ctrl-C twice)", "-", "-"),
]

ALIASES = {}
for _name, _al, *_ in TABLE:
    ALIASES[_name] = _name
    for _a in _al:
        ALIASES[_a] = _name


def parse(line):
    """'/model codex gpt-x' -> ('model', ['codex', 'gpt-x']); unknown '/foo bar' -> ('pass', ['/foo bar']);
    plain text -> (None, [text])."""
    s = line.strip()
    if not s.startswith("/") or s.startswith("//") or len(s) == 1:
        return None, [line]
    word, _, rest = s[1:].partition(" ")
    name = ALIASES.get(word.lower())
    if not name:
        return "pass", [s]
    return name, rest.split()


def parse_model(args, vendor_of):
    """-> (provider or None, model or None, error). No args = show."""
    if not args:
        return None, None, ""
    if args[0] in ("claude", "codex"):
        if len(args) < 2:
            return args[0], None, ""
        return args[0], args[1], ""
    v = vendor_of(args[0])
    if not v:
        return None, None, f"can't tell which provider '{args[0]}' belongs to; say /model claude {args[0]} or /model codex {args[0]}"
    return v, args[0], ""


def parse_effort(args, codex_levels):
    """-> (providers, level or None, error). '/effort high' sets both; '/effort codex xhigh' one;
    'default' clears."""
    if not args:
        return [], None, ""
    provs = ["claude", "codex"]
    if args[0] in provs:
        provs = [args[0]]
        args = args[1:]
        if not args:
            return provs, None, ""
    level = args[0].lower()
    if level == "default":
        return provs, "", ""
    for p in provs:
        ok = CLAUDE_EFFORTS if p == "claude" else codex_levels
        if level not in ok:
            return [], None, f"{p} takes: {', '.join(ok)}"
    return provs, level, ""


def parse_mode(args):
    if not args:
        return None, ""
    m = args[0].lower()
    if m in MODES:
        return m, ""
    return None, "modes: read, edit, full"


def help_text():
    rows = [f"  {u:<34} {what}" + (f"  (also /{', /'.join(al)})" if al else "") for _n, al, u, what, *_ in TABLE]
    return ("Commands:\n" + "\n".join(rows) + "\n"
            "  Any other /command is passed through as the prompt to the current provider: Claude runs its skills\n"
            "  and custom commands that way (e.g. /code-review); Codex reads it as plain text.\n"
            "  A line ending in \\ continues on the next line. Ctrl-C stops the running reply; at the prompt, Ctrl-C twice, Ctrl-D, exit or quit leaves.")


def readme_table():
    lines = ["| command | what it does | Claude | Codex |", "|---|---|---|---|"]
    def cell(t):
        return t.replace("|", "\\|")
    for _n, al, u, what, c, x in TABLE:
        name = u + (" (" + ", ".join("/" + a for a in al) + ")" if al else "")
        code = [("`" + cell(v) + "`") if v not in ("-",) and not v.startswith(("routed", "summary", "new ")) else v
                for v in (c, x)]
        lines.append(f"| `{cell(name)}` | {cell(what)} | {code[0]} | {code[1]} |")
    return "\n".join(lines)
