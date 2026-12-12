"""Review findings 5-10 and the minor items."""
import io
import json
import os
import subprocess
import sys

import pytest
from rich.console import Console

from mdh import changes, chatstore, engines, providers
from mdh import chat as chatmod
from mdh.engines import Cancelled, TurnError

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SECRET = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"


def new_chat(tmp_path):
    cwd = str(tmp_path / "p")
    os.makedirs(cwd, exist_ok=True)
    return chatmod.Chat(chatstore.new_state(cwd, "edit"), [], {}, Console(file=io.StringIO()), out=io.StringIO())


def turn_with(c, tools, checks):
    t = c.new_turn("t")
    for p, name, inp, tid in tools:
        c.on_event(p, ("tool", name, inp, tid), t)
    for chk in checks:
        c.on_event(chk["provider"], ("guard", chk), t)
    return t


# ---- 5: a blocked Edit never reaches the transcript --------------------------------

def test_blocked_claude_edit_dropped_by_tool_use_id(tmp_path):
    c = new_chat(tmp_path)
    t = turn_with(c, [("claude", "Edit", {"file_path": "conf.py", "old_string": "x", "new_string": SECRET}, "toolu_1"),
                      ("claude", "Edit", {"file_path": "ok.py", "old_string": "a", "new_string": "b"}, "toolu_2")],
                  [{"provider": "claude", "tool": "Edit", "tool_use_id": "toolu_1", "allowed": False,
                    "summary": "Edit: conf.py", "reason": "secret"},
                   {"provider": "claude", "tool": "Edit", "tool_use_id": "toolu_2", "allowed": True,
                    "summary": "Edit: ok.py", "reason": ""}])
    c.finish_tools(t)
    assert not any(p.endswith("conf.py") for p in t["tool_edits"])
    assert any(p.endswith("ok.py") for p in t["tool_edits"])
    ch = {"files": [], "capped": False, "truncated": False}
    c.merge_tool_edits(ch, t, {"root": c.cwd})
    assert SECRET not in json.dumps(ch) and SECRET not in json.dumps(t["tools"]) and t["unchecked"] == []


def test_blocked_bash_by_id_and_allowed_command_redacted(tmp_path):
    c = new_chat(tmp_path)
    t = turn_with(c, [("claude", "Bash", {"command": "echo " + SECRET}, "toolu_9"),
                      ("claude", "Bash", {"command": "export X=" + SECRET + " && ls"}, "toolu_10")],
                  [{"provider": "claude", "tool": "Bash", "tool_use_id": "toolu_9", "allowed": False, "summary": "s"},
                   {"provider": "claude", "tool": "Bash", "tool_use_id": "toolu_10", "allowed": True, "summary": "s"}])
    c.finish_tools(t)
    assert t["commands"][0].startswith("[a shell command blocked")
    assert SECRET not in t["commands"][1] and "ls" in t["commands"][1]


# ---- 3: calls with no check are flagged ------------------------------------------------

def test_unchecked_claude_call_flagged(tmp_path):
    c = new_chat(tmp_path)
    t = turn_with(c, [("claude", "Bash", {"command": "ls"}, "toolu_a"), ("claude", "Read", {"file_path": "x"}, "toolu_b")],
                  [{"provider": "claude", "tool": "Bash", "tool_use_id": "toolu_a", "allowed": True, "summary": "s"}])
    c.finish_tools(t)
    assert t["unchecked"] == ["Read: x"]
    assert "ran without a signafAIde check" in c.con.file.getvalue()


def test_unchecked_codex_calls_counted_per_kind(tmp_path):
    c = new_chat(tmp_path)
    t = turn_with(c, [("codex", "Bash", {"command": "/bin/bash -lc 'ls'"}, "item_1"),
                      ("codex", "file_change", {"changes": [{"path": "a.py", "kind": "add"}]}, "item_2"),
                      ("codex", "mcp:gh.search", {"q": "x"}, "item_3")],
                  [{"provider": "codex", "tool": "Bash", "allowed": True, "summary": "Bash: ls"},
                   {"provider": "codex", "tool": "apply_patch", "allowed": True, "summary": "apply_patch: a.py"}])
    c.finish_tools(t)
    assert t["unchecked"] == ["mcp:gh.search: x"]


def test_failed_hook_result_is_shown(tmp_path):
    c = new_chat(tmp_path)
    t = c.new_turn("t")
    c.on_event("claude", ("hook_result", "PreToolUse:Bash", "error", 127, "not found"), t)
    c.on_event("claude", ("hook_result", "PreToolUse:Bash", "success", 0, ""), t)
    assert t["hook_failures"] == ["PreToolUse:Bash: error (exit 127) not found"]
    assert "did not finish" in c.con.file.getvalue()


# ---- 6: Ctrl-C and sessions --------------------------------------------------------------

class P:
    def __init__(self, text, session):
        self.text, self.session = text, session


def test_cancel_keeps_session_and_seen(tmp_path, monkeypatch):
    c = new_chat(tmp_path)
    monkeypatch.setattr(chatmod.usage, "record_call", lambda *a, **k: None)
    monkeypatch.setattr(chatmod.guard, "record_turn", lambda x: None)

    def cancelled(*a, **k):
        raise Cancelled(session="s-1", partial_text="1 2 3")
    monkeypatch.setattr(engines, "run", cancelled)
    c.run_turn("count", first="claude", reason="t")
    assert c.state["sessions"]["claude"]["started"] is True and c.state["seen"]["claude"] == 1

    c2 = new_chat(tmp_path)

    def cancelled_early(*a, **k):
        raise Cancelled(session=None)
    monkeypatch.setattr(engines, "run", cancelled_early)
    c2.run_turn("count", first="codex", reason="t")
    assert c2.state["seen"]["codex"] == 0 and c2.state["sessions"]["codex"]["id"] is None


def test_session_id_already_in_use_switches_to_resume(tmp_path, monkeypatch):
    c = new_chat(tmp_path)
    monkeypatch.setattr(chatmod.usage, "record_call", lambda *a, **k: None)
    monkeypatch.setattr(chatmod.guard, "record_turn", lambda x: None)
    cmds = []

    def run(provider, cmd, *a, **k):
        cmds.append(cmd)
        if "--session-id" in cmd:
            raise TurnError(f"Error: Session ID {cmd[cmd.index('--session-id') + 1]} is already in use.")
        return P("ok", "s")
    monkeypatch.setattr(engines, "run", run)
    assert c.run_turn("hi", first="claude", reason="t") == "ok"
    assert "--session-id" in cmds[0] and "--resume" in cmds[1]


def test_cancelled_carries_session_from_engine(monkeypatch, tmp_path):
    # engines.run turns Ctrl-C into Cancelled with the session the CLI had reported
    script = tmp_path / "fake.py"
    script.write_text("import json,time,sys\nprint(json.dumps({'type':'thread.started','thread_id':'th-1'}),flush=True)\n"
                      "time.sleep(30)\n")

    calls = {"n": 0}

    def on_event(ev):
        calls["n"] += 1
        raise KeyboardInterrupt
    with pytest.raises(Cancelled) as e:
        engines.run("codex", [sys.executable, str(script)], "", str(tmp_path), str(tmp_path / "g"), on_event)
    assert e.value.session == "th-1"


# ---- 7: change capture limits ------------------------------------------------------------

def test_content_cache_is_lru_by_bytes():
    c = changes.ContentCache(max_bytes=10)
    c["a"] = "12345"
    c["b"] = "12345"
    c.get("a")
    c["c"] = "123"
    assert "b" not in c and "a" in c and "c" in c and c.size <= 10
    cp = c.copy()
    cp["d"] = "1"
    assert "d" not in c


def test_budget_used_up_stops_reading(tmp_path, monkeypatch):
    d = str(tmp_path)
    before = changes.snapshot(d, root=changes.NO_ROOT)
    for i in range(5):
        (tmp_path / f"f{i}.txt").write_text("x" * 3000)
    reads = []
    real = changes.read_text
    monkeypatch.setattr(changes, "read_text", lambda p, cap=changes.TEXT_CAP: reads.append(p) or real(p, cap))
    ch = changes.build(before, changes.snapshot(d, root=changes.NO_ROOT), changes.ContentCache(), per_file=1000, total=1500)
    assert len(ch["files"]) == 5 and ch["truncated"]
    assert len(reads) < 5


def git(cwd, *a):
    subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})


def test_big_head_blob_not_read_and_git_error_is_unknown(tmp_path, monkeypatch):
    d = str(tmp_path)
    git(d, "init", "-q")
    (tmp_path / "big.txt").write_text("y\n" * (changes.TEXT_CAP // 2 + 10))
    (tmp_path / "small.txt").write_text("a\n")
    git(d, "add", ".")
    git(d, "commit", "-qm", "x")
    before = changes.snapshot(d)
    assert changes._old_text(before, "big.txt", None) is None          # over TEXT_CAP: not read
    assert changes._old_text(before, "small.txt", None) == "a\n"
    monkeypatch.setattr(changes, "_git", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert changes._old_text(before, "small.txt", None) is None         # error: unknown, never "new file"


def test_snapshot_reuses_known_root(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(changes, "git_root", lambda cwd: called.append(cwd) or None)
    changes.snapshot(str(tmp_path), root=changes.NO_ROOT)
    assert called == []


# ---- 9: API keys stripped, Codex auth warnings ------------------------------------------------

def test_env_stripped_by_pattern(monkeypatch):
    for k in ("ANTHROPIC_API_KEY", "OPENAI_BASE_URL", "FOO_AUTH_TOKEN", "CODEX_API_KEY", "AZURE_OPENAI_ENDPOINT",
              "AWS_SECRET_ACCESS_KEY", "GOOGLE_APPLICATION_CREDENTIALS", "CLAUDE_CODE_USE_BEDROCK"):
        monkeypatch.setenv(k, "x")
    monkeypatch.setenv("KEEP_ME", "1")
    env = providers._env()
    assert "KEEP_ME" in env and "PATH" in env
    assert not [k for k in env if k.endswith(("_API_KEY", "_AUTH_TOKEN", "_BASE_URL")) or k.startswith("AZURE_")
                or k in ("AWS_SECRET_ACCESS_KEY", "GOOGLE_APPLICATION_CREDENTIALS", "CLAUDE_CODE_USE_BEDROCK")]


def test_codex_auth_warnings(tmp_path, monkeypatch):
    home = tmp_path / ".codex"
    home.mkdir()
    (home / "config.toml").write_text('model_provider = "azure"\npreferred_auth_method = "apikey"\n')
    (home / "auth.json").write_text('{"auth_mode": "apikey"}')
    monkeypatch.setattr(engines, "CODEX_HOME", str(home))
    w = engines.codex_auth_warnings()
    assert len(w) == 3 and "model_provider" in w[0]


def test_codex_config_without_tomllib(tmp_path, monkeypatch):
    home = tmp_path / ".codex"
    home.mkdir()
    (home / "config.toml").write_text('model = "gpt-x"\n[projects."/a"]\ntrust_level = "trusted"\n')
    monkeypatch.setattr(engines, "CODEX_HOME", str(home))
    monkeypatch.setitem(sys.modules, "tomllib", None)       # as on Python 3.10
    assert engines.codex_config() == {"model": "gpt-x"}


# ---- minor: codex trusts only mdh's hook ---------------------------------------------------------

def test_codex_trust_entry_keeps_users_own_entries(tmp_path, monkeypatch):
    import tomllib
    monkeypatch.setattr(engines, "TRUST_CACHE", str(tmp_path / "trust.json"))
    monkeypatch.setattr(engines, "_ask_codex_hook_hash",
                        lambda cfg, ov: ("/<session-flags>/config.toml:pre_tool_use:0:0", "sha256:abc"))
    monkeypatch.setattr(engines, "codex_config",
                        lambda: {"hooks": {"state": {"/home/u/.codex/config.toml:stop:0:0": {"trusted_hash": "sha256:u"}}}})
    entry = engines.codex_hook_trust({})
    state = tomllib.loads(entry)["hooks"]["state"]
    assert state["/<session-flags>/config.toml:pre_tool_use:0:0"]["trusted_hash"] == "sha256:abc"
    assert state["/home/u/.codex/config.toml:stop:0:0"]["trusted_hash"] == "sha256:u"
    cmd = engines.codex_cmd({}, None, "edit", "/w", trust=entry)
    assert "--dangerously-bypass-hook-trust" not in cmd and entry in cmd
    assert "--dangerously-bypass-hook-trust" in engines.codex_cmd({}, None, "edit", "/w", trust=None)


# ---- 10: installer markers ------------------------------------------------------------------------

def test_installer_refuses_foreign_files_and_replaces_its_own(tmp_path, monkeypatch):
    sys.path.insert(0, ROOT)
    import install
    launcher = tmp_path / "mdh"
    monkeypatch.setattr(install, "LAUNCHER", str(launcher))
    monkeypatch.setattr(install, "BIN_DIR", str(tmp_path))
    launcher.write_text("#!/bin/sh\necho someone else's mdh\n")
    with pytest.raises(SystemExit) as e:
        install.write_launcher()
    assert "not written by this installer" in str(e.value)
    install.write_launcher(force=True)
    assert install.MARKER in launcher.read_text()
    install.write_launcher()                       # ours now: replaced without --force
    units = install.units("/py")
    assert all(install.MARKER in t for t in units.values())
    assert "After=default.target" not in units["md-harness.service"]
