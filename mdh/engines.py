"""Runs one chat turn on a subscription CLI, streaming its events.

claude: `claude -p --output-format stream-json`, first turn `--session-id <uuid>`, later `--resume <uuid>`.
codex:  `codex exec --json`, first turn captures the thread id, later `codex exec resume <id>`.

Neither call loads the owner's own CLI hooks: claude runs with `--setting-sources ""` (no user, project or
local settings file, so no hooks or plugins from them) plus mdh's own `--settings` file, which holds
mdh's signafAIde PreToolUse hook and the owner's own `permissions` (nothing else) from ~/.claude/settings.json,
since `claude -p` cannot show a permission prompt and denies anything not allowed up front. Codex keeps its config (no hooks there) and gets mdh's hook with `-c`.
"""
import json
import os
import shutil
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
    """Ctrl-C. session: the native session id the CLI had reported before it was stopped, if any."""

    def __init__(self, session=None, partial_text=""):
        super().__init__("cancelled")
        self.session = session
        self.partial_text = partial_text


# ---- settings / flags -------------------------------------------------------

# Tools that only read or look things up: allowed in every mode, since `claude -p` cannot ask.
READ_ONLY_TOOLS = ("Read", "Glob", "Grep", "WebSearch", "WebFetch")
USER_SETTINGS = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude"),
                             "settings.json")


def owner_permissions(path=None):
    """The owner's permissions.allow / deny / additionalDirectories from their Claude settings (nothing else)."""
    try:
        with open(path or USER_SETTINGS) as f:
            perms = json.load(f).get("permissions") or {}
    except (OSError, ValueError, AttributeError):
        return {}
    if not isinstance(perms, dict):
        return {}
    return {k: [str(x) for x in perms[k]] for k in ("allow", "deny", "additionalDirectories")
            if isinstance(perms.get(k), list)}


def claude_permissions(mode, path=None):
    """read mode keeps only the read-only tools and the owner's denies; edit/full add the owner's allow list."""
    own = owner_permissions(path)
    allow = list(READ_ONLY_TOOLS)
    if mode != "read":
        allow += [r for r in own.get("allow", []) if r not in allow]
    out = {"allow": allow}
    if own.get("deny"):
        out["deny"] = own["deny"]
    if own.get("additionalDirectories"):
        out["additionalDirectories"] = own["additionalDirectories"]
    return out


def claude_settings(mode="edit"):
    """mdh's own Claude settings: the signafAIde pre-run hook plus permissions. One file per mode."""
    s = {"permissions": claude_permissions(mode),
         "hooks": {"PreToolUse": [{"matcher": "*", "hooks": [
             {"type": "command", "command": guard.hook_command("claude"), "timeout": 30}]}]}}
    os.makedirs(db.DATA, exist_ok=True)
    path = SETTINGS_PATH.replace(".json", f"-{mode}.json")
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(s, f, indent=2)
    os.replace(tmp, path)
    return path


def codex_hook_override():
    cmd = guard.hook_command("codex")
    return ('hooks.PreToolUse=[{matcher="*", hooks=[{type="command", command=%s, timeout=30}]}]'
            % json.dumps(cmd))


TRUST_CACHE = os.path.join(db.DATA, "codex-hook-trust.json")


def _toml_value(v):
    if isinstance(v, dict):
        return "{" + ", ".join(f"{json.dumps(str(k))}={_toml_value(x)}" for k, x in v.items()) + "}"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, list):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    return json.dumps(str(v))


def codex_hook_trust(cfg):
    """The `-c` entry that trusts mdh's hook, and only it: Codex skips hooks it has not trusted, and
    --dangerously-bypass-hook-trust would also trust every other enabled hook (a trusted repo's own
    .codex hooks too). Codex names a session-flag hook /<session-flags>/config.toml:pre_tool_use:0:0 and
    hashes it; mdh asks Codex's app-server (hooks/list) for the hash once and keeps it in data/.
    Your own trust entries (hooks.state in ~/.codex/config.toml) are kept in the same entry.
    Returns None when the hash can't be had (the caller then falls back to the bypass flag and says so)."""
    override = codex_hook_override()
    exe = shutil.which(cfg.get("codex_bin", "codex")) or ""
    stamp = f"{exe}:{os.path.getmtime(exe) if exe else 0}"
    entry = None
    try:
        with open(TRUST_CACHE) as f:
            c = json.load(f)
        if c.get("override") == override and c.get("codex") == stamp:
            entry = (c["key"], c["hash"])
    except (OSError, ValueError, KeyError):
        pass
    if entry is None:
        entry = _ask_codex_hook_hash(cfg, override)
        if entry is None:
            return None
        fd = os.open(TRUST_CACHE + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"override": override, "codex": stamp, "key": entry[0], "hash": entry[1]}, f)
        os.replace(TRUST_CACHE + ".tmp", TRUST_CACHE)
    state = dict((codex_config().get("hooks") or {}).get("state") or {})
    state[entry[0]] = {**(state.get(entry[0]) or {}), "trusted_hash": entry[1]}
    return "hooks.state=" + _toml_value(state)


def _ask_codex_hook_hash(cfg, override, timeout=20):
    work = os.path.join(db.DATA, "work")
    os.makedirs(work, exist_ok=True)
    try:
        p = subprocess.Popen([cfg.get("codex_bin", "codex"), "app-server", "-c", override], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, cwd=work, env=_env())
    except OSError:
        return None
    try:
        for msg in ({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "mdh", "version": "1"}}},
                    {"jsonrpc": "2.0", "method": "initialized", "params": {}},
                    {"jsonrpc": "2.0", "id": 2, "method": "hooks/list", "params": {"cwds": [work]}}):
            p.stdin.write(json.dumps(msg) + "\n")
        p.stdin.flush()
        deadline = time.time() + timeout
        import select
        while time.time() < deadline:
            r, _, _ = select.select([p.stdout], [], [], 1)
            if not r:
                continue
            line = p.stdout.readline()
            if not line:
                break
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if o.get("id") == 2:
                for d in (o.get("result") or {}).get("data") or []:
                    for h in d.get("hooks") or []:
                        if h.get("source") == "sessionFlags" and h.get("eventName") == "preToolUse" \
                                and h.get("command") == guard.hook_command("codex"):
                            return h["key"], h["currentHash"]
                return None
    except (OSError, ValueError):
        return None
    finally:
        p.kill()
        p.wait()
    return None


def codex_config():
    """~/.codex/config.toml as a dict (read only). Python 3.10 has no tomllib: then only top-level
    `key = "value"` lines are read."""
    path = os.path.join(CODEX_HOME, "config.toml")
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError:
        return {}
    try:
        import tomllib
        return tomllib.loads(raw.decode("utf-8", "replace"))
    except ImportError:
        pass
    except ValueError:
        return {}
    out = {}
    import re
    for line in raw.decode("utf-8", "replace").splitlines():
        if line.strip().startswith("["):
            break
        m = re.match(r'\s*([A-Za-z0-9_\-]+)\s*=\s*"([^"]*)"', line)
        if m:
            out[m.group(1)] = m.group(2)
    return out


def codex_auth_warnings():
    """Reasons Codex might not use the ChatGPT subscription login."""
    cfg, out = codex_config(), []
    mp = cfg.get("model_provider")
    if mp and mp != "openai":
        out.append(f"~/.codex/config.toml sets model_provider = \"{mp}\": Codex calls go to that provider, "
                   f"not your ChatGPT subscription")
    for k in ("preferred_auth_method", "forced_login_method"):
        if str(cfg.get(k, "")).lower() in ("apikey", "api", "api_key"):
            out.append(f"~/.codex/config.toml sets {k} = \"{cfg[k]}\": Codex may use an API key, not your "
                       f"ChatGPT login")
    try:
        with open(os.path.join(CODEX_HOME, "auth.json")) as f:
            mode = json.load(f).get("auth_mode")
        if mode and mode != "chatgpt":
            out.append(f"Codex is logged in with auth_mode \"{mode}\", not ChatGPT (run `codex login`)")
    except (OSError, ValueError):
        pass
    return out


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
           "--setting-sources", "", "--settings", claude_settings(mode)]
    if not mcp:
        cmd.append("--strict-mcp-config")
    cmd += ["--resume", session_id] if started else ["--session-id", session_id]
    cmd += claude_mode_flags(mode)
    if model:
        cmd += ["--model", model]
    if effort:
        cmd += ["--effort", effort]
    return cmd


def codex_cmd(cfg, thread_id, mode, cwd, model="", effort="", trust=None):
    """trust: codex_hook_trust()'s entry; None falls back to --dangerously-bypass-hook-trust."""
    base = [cfg.get("codex_bin", "codex"), "exec"]
    if thread_id:
        base += ["resume", thread_id]
    cmd = base + ["--json", "--skip-git-repo-check", "-c", codex_hook_override()]
    cmd += ["-c", trust] if trust else ["--dangerously-bypass-hook-trust"]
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
    return str(codex_config().get("model") or "")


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


class Stop:
    """Stops a running turn from another thread (the chat input's Esc / Ctrl-C while a reply runs)."""

    def __init__(self):
        self.flag = threading.Event()
        self._lock = threading.Lock()
        self._proc = None

    def is_set(self):
        return self.flag.is_set()

    def reset(self):
        self.flag.clear()

    def attach(self, p):
        with self._lock:
            self._proc = p
            stopped = self.flag.is_set()
        if stopped:
            kill(p)

    def detach(self):
        with self._lock:
            self._proc = None

    def trigger(self):
        self.flag.set()
        with self._lock:
            p = self._proc
        if p is not None:
            threading.Thread(target=kill, args=(p,), daemon=True).start()


def run(provider, cmd, prompt, cwd, guard_log, on_event, stop=None):
    """Run one turn. on_event(event) gets the parsed events (see events.py) plus ("guard", entry) for
    each signafAIde check. Returns the parser. Raises TurnError or Cancelled (Ctrl-C, or stop.trigger()
    from another thread)."""
    parser = ClaudeParser() if provider == "claude" else CodexParser()
    if stop is not None and stop.is_set():
        raise Cancelled(None, "")
    err_f = tempfile.TemporaryFile(mode="w+")
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err_f, cwd=cwd,
                         env=child_env(guard_log), text=True, bufsize=1, start_new_session=True)
    if stop is not None:
        stop.attach(p)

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
        raise Cancelled(parser.session, parser.text)
    finally:
        if stop is not None:
            stop.detach()
    if stop is not None and stop.is_set():
        err_f.close()
        raise Cancelled(parser.session, parser.text)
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
    """Stop the child and everything it started (its own process group). A second Ctrl-C while this
    runs is ignored, so it cannot leave the child running."""
    try:
        old = signal.signal(signal.SIGINT, signal.SIG_IGN)
    except ValueError:  # not the main thread
        old = None
    try:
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
    finally:
        if old is not None:
            signal.signal(signal.SIGINT, old)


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

def classify(cfg, prompt, timeout=60, stop=None):
    """A cheap routing call: haiku, no tools, no settings, no session. Returns the reply text.
    stop: an Esc / Ctrl-C during routing kills the call at once and raises Cancelled."""
    work = os.path.join(db.DATA, "work")
    os.makedirs(work, exist_ok=True)
    cmd = [cfg.get("claude_bin", "claude"), "-p", "--model", cfg.get("chat_classifier_model", "haiku"),
           "--tools", "", "--setting-sources", "", "--strict-mcp-config", "--no-session-persistence",
           "--output-format", "json"]
    t0 = time.time()
    if stop is not None and stop.is_set():
        raise Cancelled()
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         cwd=work, env=_env(), start_new_session=True)
    if stop is not None:
        stop.attach(p)
    try:
        out, err = p.communicate(prompt, timeout=timeout)
    except subprocess.TimeoutExpired:
        kill(p)
        p.communicate()
        raise RuntimeError(f"classifier timed out after {timeout}s")
    finally:
        if stop is not None:
            stop.detach()
    if stop is not None and stop.is_set():
        raise Cancelled()
    try:
        data = json.loads(out)
    except ValueError:
        raise RuntimeError(f"classifier exit {p.returncode}: {(err or out).strip()[-200:]}")
    if p.returncode != 0 or data.get("is_error"):
        raise RuntimeError(f"classifier: {str(data.get('result'))[:200]}")
    return str(data.get("result") or ""), time.time() - t0
