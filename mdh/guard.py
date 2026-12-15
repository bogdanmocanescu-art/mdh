"""signafAIde inside mdh: a pre-run check of every tool call, and a signed record of every chat turn.

The store is <data>/signafaide. With no API key there it is the SDK's local-first mode: no account, nothing
sent. After `signafaide init` in the store (a sandbox key saved in the store's .env), records are also sent to
that sandbox and the CLIs' tools are protected: each call waits for the service's ruling and does not run
without one. Only the store's .env counts: a key in the environment or in the worked-on folder is ignored.
The SDK's public API only: record() wraps a stand-in function named after the
tool, so the SDK runs its checks on the tool's input before the stand-in "runs"; a block raises
SignafaideBlocked. note() writes the per-turn record; verify() checks the chains.

Run as a hook:  python -m mdh.guard hook <claude|codex>   (reads the hook JSON on stdin)
"""
import contextlib
import json
import os
import sys
import threading
import time

from . import db

STORE = os.path.join(db.DATA, "signafaide")
SDK_HOME = os.path.join(STORE, ".signafaide")
CHECKS = os.path.join(STORE, "signafaide.checks.json")
TURN_AGENT = "mdh"

# Tools the checks run On (enforce) for. A tool not listed is still checked and recorded, in watch mode
# (the SDK notes what it would have blocked). Claude Code's built-in tools, and Codex's tool names.
ENFORCED_TOOLS = [
    "Bash", "Edit", "MultiEdit", "Write", "NotebookEdit", "Read", "Glob", "Grep", "WebFetch", "WebSearch",
    "Agent", "Task", "TodoWrite", "Skill", "BashOutput", "KillShell", "PowerShell",
    "shell", "exec_command", "local_shell", "apply_patch", "write_stdin", "unified_exec", "web_search",
]


def checks_doc(protect):
    """MDH's checks file. protect=True (the store has a key) protects the listed tools: each call is ruled
    on by the service before it runs, and is stopped when no ruling comes (fail closed). Without a key a
    protected tool could never run, so the tools are then checked locally only."""
    return {
        "format": "signafaide-checks/2",
        "checks": {"secret": True, "address": True, "changed_tool": False, "fingerprint": True,
                   "hidden_instruction": True},
        "tools": {t: {"protect": bool(protect), "mode": "enforce"} for t in ENFORCED_TOOLS},
        "addresses": {"hosts": [], "cidrs": [], "resolve": False},
        "rules": None,
    }


_SDK = None


def store_key():
    """The API key in the store's .env (written by `signafaide init` run in the store), or ''."""
    try:
        with open(os.path.join(STORE, ".env")) as f:
            for line in f:
                k, sep, v = line.strip().partition("=")
                if sep and k.strip().removeprefix("export ").strip() == "SIGNAFAIDE_API_KEY":
                    return v.strip().strip("'\"")
    except OSError:
        pass
    return ""


def ensure_store():
    """Create the store and keep the checks file in step with it: rewritten (atomically, so hooks running
    at once never read half a file) whenever it differs from checks_doc() for the store's key."""
    os.makedirs(SDK_HOME, exist_ok=True)
    want = json.dumps(checks_doc(bool(store_key())), indent=2) + "\n"
    try:
        with open(CHECKS) as f:
            if f.read() == want:
                return
    except OSError:
        pass
    tmp = f"{CHECKS}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(want)
    os.replace(tmp, CHECKS)


# The SDK finds its project root and .env from the current directory, so every SDK call runs from the store.
# The directory is process-wide: one lock keeps two threads (a reply ending while /verify runs) from
# switching it under each other.
_CWD_LOCK = threading.RLock()


@contextlib.contextmanager
def _in_store():
    with _CWD_LOCK:
        cwd = os.getcwd()
        os.chdir(STORE)
        try:
            yield
        finally:
            os.chdir(cwd)


def sdk():
    """Import the SDK set to the local store. Returns None when it is not installed."""
    global _SDK
    if _SDK is not None:
        return _SDK or None
    ensure_store()
    # Only the store's own .env may turn on sending (a sandbox made by `signafaide init` in the store): a key
    # in the caller's environment or in a .env of the folder being worked on must not. The SDK finds its
    # project root and .env from the cwd, so it runs from the store.
    for k in ("SIGNAFAIDE_API_KEY", "SIGNAFAIDE_URL"):
        os.environ.pop(k, None)
    os.environ["SIGNAFAIDE_HOME"] = SDK_HOME
    os.environ["SIGNAFAIDE_CHECKS"] = CHECKS
    os.environ.setdefault("SIGNAFAIDE_EXIT_FLUSH_MS", "0")
    try:
        with _in_store():
            import signafaide
            signafaide.init(home=SDK_HOME, quiet=True)
        _SDK = signafaide
    except ImportError:
        _SDK = False
    return _SDK or None


def _stand_in(**tool_input):
    return {"pre_check": "passed"}


def check_tool(provider, tool, tool_input):
    """Run the signafAIde checks on one tool call before it runs. Returns (allowed, reason).
    The decision and its checks are signed into the chain of agent mdh-<provider>."""
    s = sdk()
    if s is None:
        return False, "the signafaide package is not installed in mdh's Python, so the call can't be checked"
    args = tool_input if isinstance(tool_input, dict) else {"input": tool_input}
    fn = s.record(_stand_in, agent=f"mdh-{provider}", name=str(tool or "unknown"),
                  meta={"mdh": "pre-run check; the real tool runs after this record"})
    try:
        with _in_store():
            fn(**{str(k): v for k, v in args.items()})
        return True, ""
    except s.SignafaideBlocked as e:
        return False, str(e)


def record_after(provider, tool, tool_input, output=None):
    """A tool call that could not be checked first (seen in the event stream after it ran): recorded
    as a signed note, never as a pre-run decision."""
    s = sdk()
    if s is None:
        return None
    content = {"tool": str(tool), "input": tool_input, "output": _clip(output),
               "checked_before_run": False}
    return _note(s, "mdh.tool_call_after_the_fact", content, f"mdh-{provider}")


def record_turn(content):
    """One signed record per chat turn: provider, routing decision and reason, tool calls, outcome."""
    s = sdk()
    if s is None:
        return None
    return _note(s, "mdh.turn", content, TURN_AGENT)


def _note(s, name, content, agent):
    try:
        with _in_store():
            return s.note(name, json.loads(json.dumps(content, default=str)), agent=agent)
    except Exception as e:  # a record that cannot be written must never break the chat
        print(f"signafaide: record not written: {e}", file=sys.stderr)
        return None


def _clip(v, n=4000):
    if isinstance(v, str) and len(v) > n:
        return v[:n] + f"... [{len(v) - n} more chars]"
    return v


def verify():
    """The SDK's verifier over the local store. Returns (ok, report text)."""
    s = sdk()
    if s is None:
        return False, "signafaide is not installed in this Python (run install.py)."
    with _in_store():
        r = s.verify()
    return bool(r.ok), str(r)


# ---- hook entry -------------------------------------------------------------

def hook_main(provider):
    """PreToolUse hook for claude and codex: same input shape (tool_name, tool_input). Allow = no output
    (the normal permission flow goes on); block = a deny with the reason, which the model and mdh see.
    Fails closed: unreadable input, a missing SDK or a check that raises all deny."""
    raw = sys.stdin.read()
    try:
        ev = json.loads(raw)
        if not isinstance(ev, dict):
            raise ValueError("not a JSON object")
    except ValueError as e:
        ev, ok, reason = {}, False, f"the hook input could not be read ({e}); call not run"
    else:
        try:
            ok, reason = check_tool(provider, ev.get("tool_name") or "", ev.get("tool_input"))
        except Exception as e:  # a broken check must not silently allow: say so and deny
            ok, reason = False, f"signafAIde check failed to run ({type(e).__name__}: {e}); call not run"
    tool = ev.get("tool_name") or ""
    log = os.environ.get("MDH_GUARD_LOG")
    if log:
        from .events import summarize
        from .redact import redact
        try:
            fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a") as f:
                f.write(json.dumps({"ts": time.time(), "provider": provider, "tool": tool,
                                    "tool_use_id": ev.get("tool_use_id"),
                                    "summary": redact(summarize(tool, ev.get("tool_input"))), "allowed": ok,
                                    "reason": reason}) + "\n")
        except OSError:
            pass
    if not ok:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": "signafAIde: " + reason}}))
    return 0


ENTRY = os.path.join(db.BASE, "bin", "mdh-guard-hook")


def hook_command(provider):
    """The shell command the CLIs run for the hook: this install's Python in isolated mode (-I: the hook's
    cwd, the folder being worked on, is not on sys.path) running the entry script by absolute path."""
    import shlex
    return f"{shlex.quote(sys.executable)} -I {shlex.quote(ENTRY)} {provider}"


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "verify":
        ok, text = verify()
        print(text)
        sys.exit(0 if ok else 1)
    print(__doc__)
