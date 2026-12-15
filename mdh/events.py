"""Parsers for the two CLIs' streaming output, written against real captured events
(tests/fixtures). Each parser turns one JSON line into zero or more normalised events:

  ("session", id)              native session / thread id
  ("model", name)              model the CLI reports
  ("text", chunk)              assistant text as it arrives
  ("tool", name, input, id)    a tool call (shown as a one-liner)
  ("tool_done", id, ok, output)  a tool call finished (output may be '')
  ("thinking",)                the model is reasoning (status line only)
  ("hook", name)               a hook the CLI ran (mdh only expects its own PreToolUse hook)
  ("hook_result", name, outcome, exit_code, stderr)   how it ended (claude only)
  ("warning", message)
  ("limit", message)           the subscription refused for a usage limit
  ("result", ok, error_text)   the turn ended
"""
import json
import re

PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", re.M)


def _result_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(c.get("text") or "") for c in content if isinstance(c, dict) and c.get("type") == "text")
    return ""


def summarize(name, inp):
    """One line for a tool call: '· Bash: pytest -q', '· Edit: path'."""
    inp = inp if isinstance(inp, dict) else {"input": inp}
    pick = None
    if name in ("Bash", "shell", "exec_command", "local_shell", "PowerShell"):
        pick = inp.get("command") or inp.get("cmd")
        if isinstance(pick, list):
            pick = " ".join(map(str, pick))
    elif name == "apply_patch":
        files = PATCH_FILE_RE.findall(str(inp.get("command") or inp.get("input") or inp.get("patch") or ""))
        pick = ", ".join(files) if files else "patch"
    elif name in ("Edit", "MultiEdit", "Write", "Read", "NotebookEdit"):
        pick = inp.get("file_path") or inp.get("notebook_path") or inp.get("path")
    elif name in ("Glob", "Grep"):
        pick = inp.get("pattern")
        if inp.get("path"):
            pick = f"{pick} in {inp['path']}"
    elif name == "WebFetch":
        pick = inp.get("url")
    elif name in ("WebSearch", "web_search"):
        pick = inp.get("query")
    elif name in ("Agent", "Task"):
        pick = inp.get("description") or inp.get("prompt")
    elif name == "file_change":
        pick = ", ".join(f"{c.get('kind', '?')} {c.get('path')}" for c in inp.get("changes") or [])
    if pick is None:
        for v in inp.values():
            if isinstance(v, str) and v.strip():
                pick = v
                break
    pick = " ".join(str(pick or "").split())
    name = "Edit" if name == "file_change" else name
    return f"{name}: {pick[:120] + ('…' if len(pick) > 120 else '')}" if pick else name


class ClaudeParser:
    """claude -p --output-format stream-json --verbose --include-partial-messages --include-hook-events"""

    def __init__(self):
        self.text_parts = []      # final assistant text, one entry per text block
        self.session = None
        self.model = None
        self.tools = []           # (name, input)
        self._streamed = set()    # message ids whose text came as deltas
        self._cur_msg = None
        self.error = None

    def _sep(self):
        return "\n\n" if self.text_parts and self.text_parts[-1].strip() else ""

    def feed(self, ev):
        t = ev.get("type")
        out = []
        if t == "system":
            st = ev.get("subtype")
            if st == "init":
                self.session = ev.get("session_id") or self.session
                self.model = ev.get("model") or self.model
                out += [("session", self.session), ("model", self.model)]
            elif st == "hook_started":
                out.append(("hook", ev.get("hook_name") or ev.get("hook_event") or "?"))
            elif st == "hook_response":
                out.append(("hook_result", ev.get("hook_name") or ev.get("hook_event") or "?",
                            ev.get("outcome") or "", ev.get("exit_code"), (ev.get("stderr") or "")[:300]))
        elif t == "stream_event":
            e = ev.get("event") or {}
            et = e.get("type")
            if et == "message_start":
                self._cur_msg = (e.get("message") or {}).get("id")
            elif et == "content_block_start" and (e.get("content_block") or {}).get("type") in ("thinking",
                                                                                              "redacted_thinking"):
                out.append(("thinking",))
            elif et == "content_block_start" and (e.get("content_block") or {}).get("type") == "text":
                sep = self._sep()
                self.text_parts.append(sep)
                if sep:
                    out.append(("text", sep))
            elif et == "content_block_delta" and (e.get("delta") or {}).get("type") == "text_delta":
                chunk = e["delta"].get("text") or ""
                if self._cur_msg:
                    self._streamed.add(self._cur_msg)
                if not self.text_parts:
                    self.text_parts.append("")
                self.text_parts[-1] += chunk
                out.append(("text", chunk))
        elif t == "assistant":
            msg = ev.get("message") or {}
            for block in msg.get("content") or []:
                bt = block.get("type")
                if bt == "tool_use":
                    self.tools.append((block.get("name"), block.get("input")))
                    out.append(("tool", block.get("name"), block.get("input") or {}, block.get("id")))
                elif bt == "text" and msg.get("id") not in self._streamed:
                    # no partial messages for this one: print the whole block
                    sep = self._sep()
                    self.text_parts.append(sep + (block.get("text") or ""))
                    out.append(("text", sep + (block.get("text") or "")))
        elif t == "user":
            for block in (ev.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    out.append(("tool_done", block.get("tool_use_id"), not block.get("is_error"),
                                _result_text(block.get("content"))))
        elif t == "rate_limit_event":
            info = ev.get("rate_limit_info") or {}
            if info.get("status") not in (None, "allowed", "allowed_warning"):
                out.append(("limit", f"usage limit reached ({info.get('rateLimitType') or 'limit'}, "
                                     f"status {info.get('status')})"))
        elif t == "result":
            bad = bool(ev.get("is_error")) or ev.get("subtype") not in ("success", None)
            if bad:
                errs = ev.get("errors")
                self.error = str(ev.get("result") or (errs and "; ".join(map(str, errs))) or ev.get("subtype"))
            if not self.text_parts and ev.get("result") and not bad:
                self.text_parts.append(str(ev["result"]))
                out.append(("text", str(ev["result"])))
            out.append(("result", not bad, self.error))
        return out

    @property
    def text(self):
        return "".join(self.text_parts).strip()


class CodexParser:
    """codex exec --json (and codex exec resume <id> --json)"""

    TRUST_NOISE = "dangerously-bypass-hook-trust"

    def __init__(self):
        self.text_parts = []
        self.session = None
        self.model = None
        self.tools = []
        self.error = None
        self._seen_items = set()

    def feed(self, ev):
        t = ev.get("type")
        out = []
        if t == "thread.started":
            self.session = ev.get("thread_id")
            out.append(("session", self.session))
        elif t == "turn.started":
            self._seen_items = set()   # item ids (item_0, item_1, ...) start again each turn
        elif t in ("item.started", "item.completed"):
            it = ev.get("item") or {}
            it_type, iid = it.get("type"), it.get("id")
            if it_type == "agent_message" and t == "item.completed":
                sep = "\n\n" if self.text_parts else ""
                self.text_parts.append(sep + (it.get("text") or ""))
                out.append(("text", sep + (it.get("text") or "")))
            elif it_type == "reasoning" and t == "item.started":
                out.append(("thinking",))
            elif it_type == "command_execution" and t == "item.completed" and iid in self._seen_items:
                code = it.get("exit_code")
                out.append(("tool_done", iid, code in (0, None) and it.get("status") != "failed",
                            str(it.get("aggregated_output") or "")))
            elif it_type == "command_execution" and iid not in self._seen_items:
                self._seen_items.add(iid)
                inp = {"command": it.get("command") or ""}
                self.tools.append(("Bash", inp))
                out.append(("tool", "Bash", inp, iid))
            elif it_type == "file_change" and t == "item.completed" and iid not in self._seen_items:
                self._seen_items.add(iid)
                inp = {"changes": it.get("changes") or []}
                self.tools.append(("file_change", inp))
                out.append(("tool", "file_change", inp, iid))
                # codex reports a file change only once it is applied: its result comes with it
                out.append(("tool_done", iid, it.get("status") != "failed", ""))
            elif it_type == "mcp_tool_call" and t == "item.completed" and iid in self._seen_items:
                out.append(("tool_done", iid, it.get("status") != "failed", ""))
            elif it_type == "mcp_tool_call" and iid not in self._seen_items:
                self._seen_items.add(iid)
                name = f"mcp:{it.get('server', '?')}.{it.get('tool', '?')}"
                inp = it.get("arguments") if isinstance(it.get("arguments"), dict) else {"arguments": it.get("arguments")}
                self.tools.append((name, inp))
                out.append(("tool", name, inp, iid))
            elif it_type == "web_search" and t == "item.completed" and iid in self._seen_items:
                out.append(("tool_done", iid, it.get("status") != "failed", ""))
            elif it_type == "web_search" and iid not in self._seen_items:
                self._seen_items.add(iid)
                inp = {"query": it.get("query") or ""}
                self.tools.append(("web_search", inp))
                out.append(("tool", "web_search", inp, iid))
                if t == "item.completed":
                    out.append(("tool_done", iid, it.get("status") != "failed", ""))
            elif it_type == "error" and t == "item.completed":
                msg = it.get("message") or ""
                if self.TRUST_NOISE not in msg:
                    out.append(("warning", msg))
        elif t == "turn.completed":
            out.append(("result", True, None))
        elif t == "turn.failed":
            self.error = ((ev.get("error") or {}).get("message")) or "turn failed"
            out.append(("result", False, self.error))
        elif t == "error":
            self.error = ev.get("message") or "error"
            out.append(("warning", self.error))
        return out

    @property
    def text(self):
        return "".join(self.text_parts).strip()


def parse_line(parser, line):
    line = line.strip()
    if not line.startswith("{"):
        return []
    try:
        ev = json.loads(line)
    except ValueError:
        return []
    return parser.feed(ev) if isinstance(ev, dict) else []
