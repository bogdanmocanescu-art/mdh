"""signafAIde inside mdh: a pre-run check of every tool call, and a signed record of every chat turn.

Everything stays on this machine: the store is <data>/signafaide (the SDK's local-first mode, no account,
no API key, nothing sent). The SDK's public API only: record() wraps a stand-in function named after the
tool, so the SDK runs its checks on the tool's input before the stand-in "runs"; a block raises
SignafaideBlocked. note() writes the per-turn record; verify() checks the chains.

Run as a hook:  python -m mdh.guard hook <claude|codex>   (reads the hook JSON on stdin)
"""
import json
import os
import sys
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

CHECKS_DOC = {
    "format": "signafaide-checks/2",
    "checks": {"secret": True, "address": True, "changed_tool": False, "fingerprint": True,
               "hidden_instruction": True},
    "tools": {t: {"protect": False, "mode": "enforce"} for t in ENFORCED_TOOLS},
    "addresses": {"hosts": [], "cidrs": [], "resolve": False},
    "rules": None,
}

_SDK = None


def ensure_store():
    os.makedirs(SDK_HOME, exist_ok=True)
    if not os.path.exists(CHECKS):
        with open(CHECKS, "w") as f:
            json.dump(CHECKS_DOC, f, indent=2)
            f.write("\n")


def sdk():
    """Import the SDK set to the local store. Returns None when it is not installed."""
    global _SDK
    if _SDK is not None:
        return _SDK or None
    ensure_store()
    # Local only: a key in the caller's environment or in a .env of the folder being worked on must not
    # turn on sending. The SDK finds its project root and .env from the cwd, so it runs from the store.
    for k in ("SIGNAFAIDE_API_KEY", "SIGNAFAIDE_URL"):
        os.environ.pop(k, None)
    os.environ["SIGNAFAIDE_HOME"] = SDK_HOME
    os.environ["SIGNAFAIDE_CHECKS"] = CHECKS
    os.environ.setdefault("SIGNAFAIDE_EXIT_FLUSH_MS", "0")
    cwd = os.getcwd()
    try:
        os.chdir(STORE)
        import signafaide
        signafaide.init(home=SDK_HOME, quiet=True)
        _SDK = signafaide
    except ImportError:
        _SDK = False
    finally:
        os.chdir(cwd)
    return _SDK or None


def _stand_in(**tool_input):
    return {"pre_check": "passed"}


def check_tool(provider, tool, tool_input):
    """Run the signafAIde checks on one tool call before it runs. Returns (allowed, reason).
    The decision and its checks are signed into the chain of agent mdh-<provider>."""
    s = sdk()
    if s is None:
        return True, "signafaide not installed"
    args = tool_input if isinstance(tool_input, dict) else {"input": tool_input}
    fn = s.record(_stand_in, agent=f"mdh-{provider}", name=str(tool or "unknown"),
                  meta={"mdh": "pre-run check; the real tool runs after this record"})
    cwd = os.getcwd()
    try:
        os.chdir(STORE)
        fn(**{str(k): v for k, v in args.items()})
        return True, ""
    except s.SignafaideBlocked as e:
        return False, str(e)
    finally:
        os.chdir(cwd)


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
    cwd = os.getcwd()
    try:
        os.chdir(STORE)
        return s.note(name, json.loads(json.dumps(content, default=str)), agent=agent)
    except Exception as e:  # a record that cannot be written must never break the chat
        print(f"signafaide: record not written: {e}", file=sys.stderr)
        return None
    finally:
        os.chdir(cwd)


def _clip(v, n=4000):
    if isinstance(v, str) and len(v) > n:
        return v[:n] + f"... [{len(v) - n} more chars]"
    return v


def verify():
    """The SDK's verifier over the local store. Returns (ok, report text)."""
    s = sdk()
    if s is None:
        return False, "signafaide is not installed in this Python (run install.py)."
    cwd = os.getcwd()
    try:
        os.chdir(STORE)
        r = s.verify()
        return bool(r.ok), str(r)
    finally:
        os.chdir(cwd)


# ---- hook entry -------------------------------------------------------------

def hook_main(provider):
    """PreToolUse hook for claude and codex: same input shape (tool_name, tool_input). Allow = no output
    (the normal permission flow goes on); block = a deny with the reason, which the model and mdh see."""
    try:
        ev = json.load(sys.stdin)
    except ValueError:
        return 0
    tool = ev.get("tool_name") or ""
    try:
        ok, reason = check_tool(provider, tool, ev.get("tool_input"))
    except Exception as e:  # a broken check must not silently allow: say so and deny
        ok, reason = False, f"signafAIde check failed to run ({type(e).__name__}: {e}); call not run"
    log = os.environ.get("MDH_GUARD_LOG")
    if log:
        from .events import summarize
        try:
            with open(log, "a") as f:
                f.write(json.dumps({"ts": time.time(), "provider": provider, "tool": tool,
                                    "summary": summarize(tool, ev.get("tool_input")), "allowed": ok,
                                    "reason": reason}) + "\n")
        except OSError:
            pass
    if not ok:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": "signafAIde: " + reason}}))
    return 0


def hook_command(provider):
    """The shell command the CLIs run for the hook: this package's Python, this package's code."""
    import shlex
    base = db.BASE
    return f"PYTHONPATH={shlex.quote(base)} {shlex.quote(sys.executable)} -m mdh.guard hook {provider}"


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "hook":
        sys.exit(hook_main(sys.argv[2]))
    if len(sys.argv) >= 2 and sys.argv[1] == "verify":
        ok, text = verify()
        print(text)
        sys.exit(0 if ok else 1)
    print(__doc__)
