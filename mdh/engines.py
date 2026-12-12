"""Runs one chat turn on a subscription CLI, streaming its events.

claude: `claude -p --output-format stream-json`, first turn `--session-id <uuid>`, later `--resume <uuid>`.
codex:  `codex exec --json`, first turn captures the thread id, later `codex exec resume <id>`.

Neither call loads the owner's own CLI hooks: claude runs with `--setting-sources ""` (no user, project or
local settings file, so no hooks or plugins from them) plus mdh's own `--settings` file, which holds only
mdh's signafAIde PreToolUse hook. Codex keeps its config (no hooks there) and gets mdh's hook with `-c`.
"""
import json
import os
import signal
import subprocess
import tempfile
import threading
import time

from . import db, guard
from .events import ClaudeParser, CodexParser, parse_line
from .providers import _env

MODES = ("read", "edit", "full")
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
CLAUDE_MODELS = ("fable", "opus", "sonnet", "haiku")
CODEX_EFFORTS_DEFAULT = ("low", "medium", "high", "xhigh")
SETTINGS_PATH = os.path.join(db.DATA, "claude-chat-settings.json")
CODEX_HOME = os.path.join(os.path.expanduser("~"), ".codex")
RESUME_GONE = ("no conversation found", "not found", "no rollout", "no such session", "unknown session",
               "could not find", "does not exist")


class TurnError(Exception):
    def __init__(self, msg, partial_text="", resume_failed=False, session=None):
        super().__init__(msg)
        self.partial_text = partial_text
        self.resume_failed = resume_failed
        self.session = session


class Cancelled(Exception):
    pass


# ---- settings / flags -------------------------------------------------------

def claude_settings():
    """mdh's own Claude settings: only the signafAIde pre-run hook. Written next to the data."""
    s = {"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [
        {"type": "command", "command": guard.hook_command("claude"), "timeout": 30}]}]}}
    os.makedirs(db.DATA, exist_ok=True)
    tmp = SETTINGS_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(s, f, indent=2)
    os.replace(tmp, SETTINGS_PATH)
    return SETTINGS_PATH


def codex_hook_override():
    cmd = guard.hook_command("codex")
    return ('hooks.PreToolUse=[{matcher="*", hooks=[{type="command", command=%s, timeout=30}]}]'
            % json.dumps(cmd))


def claude_mode_flags(mode):
    return {"full": ["--dangerously-skip-permissions"],
            "edit": ["--permission-mode", "acceptEdits"],
            "read": ["--permission-mode", "plan"]}[mode]


def codex_mode_flags(mode, resume):
    if mode == "full":
        return ["--dangerously-bypass-approvals-and-sandbox"]
    sandbox = "workspace-write" if mode == "edit" else "read-only"
    # `codex exec resume` has no --sandbox flag; the config key does the same for both.
    return ["-c", f'sandbox_mode="{sandbox}"'] if resume else ["--sandbox", sandbox]


def claude_cmd(cfg, session_id, started, mode, model="", effort="", mcp=False):
    cmd = [cfg.get("claude_bin", "claude"), "-p", "--output-format", "stream-json", "--verbose",
           "--include-partial-messages", "--include-hook-events",
           "--setting-sources", "", "--settings", claude_settings()]
    if not mcp:
        cmd.append("--strict-mcp-config")
    cmd += ["--resume", session_id] if started else ["--session-id", session_id]
    cmd += claude_mode_flags(mode)
    if model:
        cmd += ["--model", model]
    if effort:
        cmd += ["--effort", effort]
    return cmd


def codex_cmd(cfg, thread_id, mode, cwd, model="", effort=""):
    base = [cfg.get("codex_bin", "codex"), "exec"]
    if thread_id:
        base += ["resume", thread_id]
    cmd = base + ["--json", "--skip-git-repo-check", "--dangerously-bypass-hook-trust",
                  "-c", codex_hook_override()]
    cmd += codex_mode_flags(mode, bool(thread_id))
    if not thread_id:
        cmd += ["-C", cwd]
    if model:
        cmd += ["-m", model]
    if effort:
        cmd += ["-c", f'model_reasoning_effort="{effort}"']
    return cmd + ["-"]


def codex_default_model():
    """What codex will use with no -m: its own config's model (read only)."""
    try:
        import tomllib
        with open(os.path.join(CODEX_HOME, "config.toml"), "rb") as f:
            return str(tomllib.load(f).get("model") or "")
    except (OSError, ValueError, ImportError):
        return ""


def codex_models():
    """(model slugs listed by codex's own model cache, {slug: [efforts]})."""
    try:
        with open(os.path.join(CODEX_HOME, "models_cache.json")) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return [], {}
    slugs, efforts = [], {}
    for m in d.get("models") or []:
        if not isinstance(m, dict) or not m.get("slug"):
            continue
        efforts[m["slug"]] = [x.get("effort") for x in m.get("supported_reasoning_levels") or [] if x.get("effort")]
        if m.get("visibility", "list") == "list":
            slugs.append(m["slug"])
    return slugs, efforts


def vendor_of(model):
    m = (model or "").lower()
    if m in CLAUDE_MODELS or m.startswith("claude"):
        return "claude"
    slugs, _ = codex_models()
    if m in slugs or m.startswith(("gpt", "codex", "o1", "o3", "o4")):
        return "codex"
    return None


# ---- running ----------------------------------------------------------------

def child_env(guard_log):
    env = _env()
    env["MDH_GUARD_LOG"] = guard_log
    env["MDH_DATA"] = db.DATA
    return env


def run(provider, cmd, prompt, cwd, guard_log, on_event):
    """Run one turn. on_event(event) gets the parsed events (see events.py) plus ("guard", entry) for
    each signafAIde check. Returns the parser. Raises TurnError or Cancelled."""
    parser = ClaudeParser() if provider == "claude" else CodexParser()
    err_f = tempfile.TemporaryFile(mode="w+")
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err_f, cwd=cwd,
                         env=child_env(guard_log), text=True, bufsize=1, start_new_session=True)

    def feed():
        try:
            p.stdin.write(prompt)
            p.stdin.close()
        except (BrokenPipeError, OSError):
            pass
    threading.Thread(target=feed, daemon=True).start()
    tail = GuardTail(guard_log)
    finished = None
    limit_msg = None
    try:
        for line in p.stdout:
            for ev in parse_line(parser, line):
                if ev[0] == "limit":
                    limit_msg = ev[1]
                if ev[0] == "result":
                    finished = ev
                on_event(ev)
            for entry in tail.new():
                on_event(("guard", entry))
        p.wait()
    except KeyboardInterrupt:
        kill(p)
        raise Cancelled()
    for entry in tail.new():
        on_event(("guard", entry))
    err_f.seek(0)
    stderr = err_f.read().strip()
    err_f.close()
    if finished and finished[1] and p.returncode == 0:
        return parser
    msg = (finished[2] if finished and finished[2] else "") or parser.error or limit_msg or stderr[-600:] \
        or f"{provider} exited with code {p.returncode}"
    if limit_msg and limit_msg not in msg:
        msg = f"{msg} ({limit_msg})"
    gone = any(s in (msg + " " + stderr).lower() for s in RESUME_GONE) and not parser.text
    raise TurnError(msg.strip(), parser.text, resume_failed=gone, session=parser.session)


def kill(p):
    """Stop the child and everything it started (its own process group)."""
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(p.pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        try:
            p.wait(timeout=2)
            return
        except subprocess.TimeoutExpired:
            continue


class GuardTail:
    """Reads the signafAIde hook's log as it grows (one JSON line per checked tool call)."""

    def __init__(self, path):
        self.path = path
        self.pos = os.path.getsize(path) if os.path.exists(path) else 0

    def new(self):
        try:
            with open(self.path) as f:
                f.seek(self.pos)
                data = f.read()
                self.pos = f.tell()
        except OSError:
            return []
        out = []
        for line in data.splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
        return out


# ---- one-shot helper calls ---------------------------------------------------

def classify(cfg, prompt, timeout=60):
    """A cheap routing call: haiku, no tools, no settings, no session. Returns the reply text."""
    work = os.path.join(db.DATA, "work")
    os.makedirs(work, exist_ok=True)
    cmd = [cfg.get("claude_bin", "claude"), "-p", "--model", cfg.get("chat_classifier_model", "haiku"),
           "--tools", "", "--setting-sources", "", "--strict-mcp-config", "--no-session-persistence",
           "--output-format", "json"]
    t0 = time.time()
    r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=timeout, cwd=work, env=_env())
    try:
        data = json.loads(r.stdout)
    except ValueError:
        raise RuntimeError(f"classifier exit {r.returncode}: {(r.stderr or r.stdout).strip()[-200:]}")
    if r.returncode != 0 or data.get("is_error"):
        raise RuntimeError(f"classifier: {str(data.get('result'))[:200]}")
    return str(data.get("result") or ""), time.time() - t0
