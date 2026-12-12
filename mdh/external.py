"""Conversations started outside mdh, in this folder: Claude Code (~/.claude/projects/<folder slug>/*.jsonl)
and Codex (~/.codex/sessions/**/rollout-*.jsonl whose session cwd is this folder).

Read only. mdh never writes these files; resuming one makes an mdh chat that uses the conversation's id as
that CLI's native session (`claude --resume <id>`, `codex exec resume <id>`), and the other model gets the
tail of the transcript as catch-up on its first turn.
"""
import glob
import json
import os
import re

from .redact import redact

HOME = os.path.expanduser("~")
CLAUDE_PROJECTS = os.path.join(HOME, ".claude", "projects")
CODEX_SESSIONS = os.path.join(HOME, ".codex", "sessions")
MAX_LINES = 400
MAX_CODEX_FILES = 600
TAIL_BYTES = 4_000_000     # an import reads only the end of a transcript
NOISE = ("<environment_context", "<user_instructions", "<command-", "<local-command", "# AGENTS.md",
         "Caveat: The messages below", "<system-reminder", "[mdh context]")


def claude_slug(cwd):
    """Claude Code's folder name for a project: every character that is not a letter or digit becomes '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def _lines(path, limit=MAX_LINES, tail=0):
    """JSON objects from a JSONL file: the first `limit` lines, or with tail > 0 the lines in its last `tail`
    bytes (the partial line the seek lands in is skipped)."""
    try:
        with open(path, "rb") as fb:
            if tail:
                size = os.fstat(fb.fileno()).st_size
                if size > tail:
                    fb.seek(size - tail)
                    fb.readline()
            f = (line.decode("utf-8", "replace") for line in fb)
            for i, line in enumerate(f):
                if limit and i >= limit:
                    return
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                if isinstance(o, dict):
                    yield o
    except OSError:
        return


def _text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(c.get("text") or "") for c in content
                         if isinstance(c, dict) and c.get("type") in ("text", "input_text", "output_text", "Text"))
    return ""


def _real_user(text):
    t = (text or "").strip()
    return bool(t) and not t.startswith(NOISE)


# ---- Claude Code --------------------------------------------------------------

def claude_messages(path, limit=0, tail=TAIL_BYTES):
    """[(role, text)] of a Claude Code transcript: the user's own messages and Claude's text replies.
    Reads the first `limit` lines, or (limit=0) only the last `tail` bytes."""
    out = []
    for o in _lines(path, limit, 0 if limit else tail):
        m = o.get("message") or {}
        if o.get("type") == "user" and not o.get("isMeta") and m.get("role") == "user":
            t = _text(m.get("content"))
            if _real_user(t):
                out.append(("user", t))
        elif o.get("type") == "assistant" and m.get("role") == "assistant":
            t = _text(m.get("content"))
            if t.strip():
                out.append(("assistant", t))
    return out


def list_claude(cwd, exclude=()):
    d = os.path.join(CLAUDE_PROJECTS, claude_slug(cwd))
    out = []
    for path in glob.glob(os.path.join(d, "*.jsonl")):
        sid = os.path.basename(path)[:-6]
        if sid in exclude:
            continue
        first, folder = "", None
        for o in _lines(path):
            folder = folder or o.get("cwd")
            m = o.get("message") or {}
            if o.get("type") == "user" and not o.get("isMeta") and m.get("role") == "user":
                t = _text(m.get("content"))
                if _real_user(t):
                    first = t
                    break
        if folder and os.path.realpath(folder) != os.path.realpath(cwd):
            continue   # the slug is lossy: another folder can map to the same name
        if not first:
            continue
        out.append({"source": "claude", "id": sid, "path": path, "cwd": cwd, "mtime": os.path.getmtime(path),
                    "first": first})
    return out


# ---- Codex ----------------------------------------------------------------------

def codex_meta(path):
    for o in _lines(path, 5):
        if o.get("type") == "session_meta":
            p = o.get("payload") or {}
            return p.get("id"), p.get("cwd")
    return None, None


def codex_messages(path, limit=0, tail=TAIL_BYTES):
    """[(role, text)] of a Codex session file: from item_completed UserMessage/AgentMessage events (0.171),
    or the older user_message / agent_message events. Like claude_messages, limit=0 reads only the tail."""
    out, seen_new = [], False
    legacy = []
    for o in _lines(path, limit, 0 if limit else tail):
        if o.get("type") != "event_msg":
            continue
        p = o.get("payload") or {}
        if p.get("type") == "item_completed":
            it = p.get("item") or {}
            if it.get("type") == "UserMessage":
                t = _text(it.get("content"))
                if _real_user(t):
                    out.append(("user", t))
                seen_new = True
            elif it.get("type") == "AgentMessage":
                t = _text(it.get("content"))
                if t.strip():
                    out.append(("assistant", t))
                seen_new = True
        elif p.get("type") == "user_message" and _real_user(p.get("message")):
            legacy.append(("user", p["message"]))
        elif p.get("type") == "agent_message" and (p.get("message") or "").strip():
            legacy.append(("assistant", p["message"]))
    return out if seen_new else legacy


def list_codex(cwd, exclude=()):
    files = glob.glob(os.path.join(CODEX_SESSIONS, "*", "*", "*", "rollout-*.jsonl"))
    files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    out = []
    real = os.path.realpath(cwd)
    for path in files[:MAX_CODEX_FILES]:
        sid, folder = codex_meta(path)
        if not sid or sid in exclude or not folder or os.path.realpath(folder) != real:
            continue
        msgs = codex_messages(path, MAX_LINES)
        first = next((t for r, t in msgs if r == "user"), "")
        if not first:
            continue
        out.append({"source": "codex", "id": sid, "path": path, "cwd": cwd, "mtime": os.path.getmtime(path),
                    "first": first})
    return out


# ---- import -------------------------------------------------------------------

def as_exchanges(messages, provider, keep=20):
    """Pair a transcript's messages into mdh exchanges (user + the replies after it), newest `keep` only.
    Secrets are masked: these turns are handed to the other vendor's model as catch-up."""
    exs, cur = [], None
    for role, text in messages:
        text = redact(text)
        if role == "user":
            cur = {"user": text, "provider": provider, "text": "", "changes": {"files": []}, "commands": [],
                   "external": [], "imported": True, "outcome": "ok"}
            exs.append(cur)
        elif cur is not None:
            cur["text"] = (cur["text"] + "\n\n" + text).strip()
    exs = exs[-keep:]
    for i, e in enumerate(exs, 1):
        e["n"] = i
    return exs


def import_session(item):
    """(provider, session id, exchanges) for an entry from list_claude / list_codex."""
    if item["source"] == "claude":
        return "claude", item["id"], as_exchanges(claude_messages(item["path"]), "claude")
    return "codex", item["id"], as_exchanges(codex_messages(item["path"]), "codex")
