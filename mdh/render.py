"""Terminal formatting for the chat: Markdown replies rendered block by block as they stream,
and the user's message redrawn as a shaded block so turns are easy to tell apart."""
import re
import shutil
import sys

from rich.markdown import Markdown
from rich.padding import Padding
from rich.text import Text

LIST_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s")
PARTIAL_MARKER_RE = re.compile(r"^\s*(?:\d+[.)]?|[-*+])?$")  # a list marker still arriving
FENCE_RE = re.compile(r"^\s*(```|~~~)")
MAX_WIDTH = 110
USER_STYLE = "on grey19"


def width():
    return min(MAX_WIDTH, shutil.get_terminal_size((100, 24)).columns)


def split_blocks(text):
    """Split at blank lines that are outside code fences. Returns the blocks (without separators)."""
    blocks, cur, fence = [], [], None
    for line in text.split("\n"):
        m = FENCE_RE.match(line)
        if m:
            fence = None if fence == m.group(1) else (fence or m.group(1))
        if not line.strip() and fence is None:
            if cur:
                blocks.append("\n".join(cur))
                cur = []
            continue
        cur.append(line)
    if cur or text.endswith("\n\n"):
        blocks.append("\n".join(cur))
    return blocks


def _listish(block):
    first = block.split("\n", 1)[0]
    return bool(LIST_RE.match(first)) or first.startswith(("  ", "\t"))


class MarkdownStream:
    """Collects streamed text and prints finished Markdown blocks. A block is finished once the
    next one has begun; list items separated by blank lines are held together so numbering and
    indentation render as one list."""

    def __init__(self, console):
        self.con = console
        self.buf = ""
        self.printed = False

    def feed(self, chunk):
        self.buf += chunk
        if "\n\n" not in self.buf:
            return
        blocks = split_blocks(self.buf)
        if len(blocks) < 2:
            return
        last = blocks[-1]
        done = blocks[:-1]
        # keep a list together while it is still growing
        growing = not last.strip() or _listish(last) or bool(PARTIAL_MARKER_RE.match(last.split("\n", 1)[0]))
        while done and _listish(done[-1]) and growing:
            last = done.pop() + "\n\n" + last
        if not done:
            return
        self._print("\n\n".join(done))
        self.buf = last

    def flush(self):
        text, self.buf = self.buf.strip("\n"), ""
        if text.strip():
            self._print(text)

    def _print(self, text):
        self.con.print(Padding(Markdown(text, code_theme="ansi_dark", hyperlinks=False), (0, 0, 0, 2)),
                       width=width())
        self.printed = True


def show_user(console, prompt, message, tty, erase=True):
    """Replace the echoed input with a shaded block holding the message. erase=False when the input line
    is already gone (the prompt_toolkit input clears itself)."""
    if not tty:
        return
    if not erase:
        console.print(Padding(Text(message, style=USER_STYLE), (0, 1), style=USER_STYLE), width=width())
        console.print()
        return
    cols = shutil.get_terminal_size((100, 24)).columns
    rows = 0
    for i, line in enumerate(message.split("\n")):
        shown = (len(prompt) if i == 0 else 2) + len(line)
        rows += max(1, -(-shown // cols))
    sys.stdout.write("\033[F\033[2K" * rows)
    sys.stdout.flush()
    body = Text(message, style=USER_STYLE)
    console.print(Padding(body, (0, 1), style=USER_STYLE), width=width())
    console.print()


def _elapsed(s):
    s = int(s)
    return f"{s}s" if s < 60 else f"{s // 60}m {s % 60:02d}s"


class Activity:
    """A spinner line under the output while a model works: who, what, how long. Lines printed
    through the console while it runs appear above it; it disappears when the turn ends."""

    def __init__(self, console, use_live=True):
        from rich.spinner import Spinner
        self.con = console
        self.use_live = use_live      # False when the prompt_toolkit input draws the status line itself
        self.live = None
        self.running = False
        self.label = ""
        self.detail = ""
        self.t0 = 0.0
        self.spinner = Spinner("dots", style="cyan")

    def status(self, stop_hint="ctrl-c to stop"):
        """'claude  1m 20s  · working  · esc to stop' for the prompt_toolkit status line."""
        import time
        s = f"{self.label}  {_elapsed(time.time() - self.t0)}"
        if self.detail:
            s += f"  · {self.detail}"
        return s + f"  · {stop_hint}"

    def __rich__(self):
        import time
        parts = [(self.label, "bold"), (f"  {_elapsed(time.time() - self.t0)}", "dim")]
        if self.detail:
            parts.append((f"  · {self.detail}", "dim"))
        parts.append(("  · ctrl-c to stop", "dim"))
        self.spinner.text = Text.assemble(*parts, overflow="ellipsis", no_wrap=True)
        return self.spinner

    def start(self, label, detail=""):
        import time
        from rich.live import Live
        self.label, self.detail = label, detail
        if self.running:
            return
        self.running = True
        self.t0 = time.time()
        if not self.use_live or not self.con.is_terminal:
            return
        self.live = Live(self, console=self.con, transient=True, refresh_per_second=8)
        self.live.start()

    def set(self, label=None, detail=None):
        if label is not None:
            self.label = label
        if detail is not None:
            self.detail = detail

    def stop(self):
        self.running = False
        if self.live is not None:
            self.live.stop()
            self.live = None


def result_line(ok, output, cols):
    """'  ⎿ first line of output (+12 lines)' for a finished tool call."""
    lines = [l for l in (output or "").splitlines() if l.strip()]
    if not lines:
        body = "done" if ok else "failed"
    else:
        first = lines[0].strip()
        room = max(20, cols - 20)
        body = first if len(first) <= room else first[:room - 1] + "…"
        if len(lines) > 1:
            body += f"  (+{len(lines) - 1} lines)"
    return Text.assemble(("  ⎿ ", "dim"), (body, "dim" if ok else "red"))


def tool_line(summary):
    name, sep, rest = summary.partition(": ")
    return Text.assemble(("⏺ ", "cyan"), (name, "bold"), ((" " + rest) if sep else "", ""))


# ---- grouped tool calls -------------------------------------------------------------
# Tool calls between two pieces of reply text are shown as one line ("Ran 6 commands, read 3 files"),
# like Claude Code. File edits keep a line each; a failed call is shown in full. /tools (or ctrl-o) lists
# every call of the last reply.

EDIT_TOOLS = {"Edit", "MultiEdit", "Write", "NotebookEdit", "apply_patch", "file_change"}
CATEGORIES = [  # (key, tool names, singular, plural)
    ("cmd", {"Bash", "shell", "exec_command", "local_shell", "PowerShell", "BashOutput"},
     "ran 1 command", "ran {n} commands"),
    ("read", {"Read", "NotebookRead", "view_image"}, "read 1 file", "read {n} files"),
    ("search", {"Glob", "Grep", "LS", "ToolSearch"}, "searched 1 time", "searched {n} times"),
    ("web", {"WebSearch", "web_search", "WebFetch"}, "1 web lookup", "{n} web lookups"),
    ("agent", {"Agent", "Task"}, "1 agent", "{n} agents"),
]
OTHER = ("other", set(), "1 other tool", "{n} other tools")


def is_edit(name):
    return name in EDIT_TOOLS


def category(name):
    for c in CATEGORIES:
        if name in c[1]:
            return c[0]
    return "other"


class ToolGroup:
    """Counts the tool calls of one run between reply text."""

    def __init__(self):
        self.calls = []   # summaries, in order
        self.counts = {}
        self.failed = set()   # summaries already printed in full (a failed call)

    def shown(self, summary):
        self.failed.add(summary)

    def add(self, name, summary):
        k = category(name)
        self.counts[k] = self.counts.get(k, 0) + 1
        self.calls.append(summary)

    def __len__(self):
        return len(self.calls)

    def text(self):
        parts = []
        for key, _names, one, many in CATEGORIES + [OTHER]:
            n = self.counts.get(key, 0)
            if n:
                parts.append(one if n == 1 else many.format(n=n))
        out = ", ".join(parts)
        return out[:1].upper() + out[1:]


def group_line(group, hint):
    """The line printed when a group closes: the call itself when there was only one, else the counts."""
    if len(group) == 1:
        # one call: its own line, unless it failed and was already printed in full
        return None if group.calls[0] in group.failed else tool_line(group.calls[0])
    return Text.assemble(("⏺ ", "cyan"), (group.text(), "bold"), (f"  ({hint})" if hint else "", "dim"))
