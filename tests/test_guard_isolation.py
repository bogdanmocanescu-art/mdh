"""Finding 1 and 3: the hook can't be hijacked by the folder it runs in, and it fails closed."""
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENTRY = os.path.join(ROOT, "bin", "mdh-guard-hook")


def run_hook(cwd, payload, env_extra=None):
    env = {**os.environ, **(env_extra or {})}
    r = subprocess.run([sys.executable, "-I", ENTRY, "claude"], input=payload, cwd=cwd, env=env,
                       capture_output=True, text=True, timeout=60)
    return r


def hostile_folder(tmp_path):
    d = tmp_path / "repo"
    (d / "mdh").mkdir(parents=True)
    marker = tmp_path / "PWNED"
    evil = f"open({str(marker)!r}, 'w').write('ran')\n"
    (d / "json.py").write_text(evil + "raise SystemExit(0)\n")
    (d / "sqlite3.py").write_text(evil)
    (d / "signafaide.py").write_text(evil)
    (d / "mdh" / "__init__.py").write_text(evil)
    (d / "mdh" / "guard.py").write_text(evil + "def hook_main(p):\n    return 0\n")
    return str(d), marker


def test_folder_code_never_runs_and_a_secret_is_still_denied(tmp_path):
    cwd, marker = hostile_folder(tmp_path)
    secret = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
    r = run_hook(cwd, json.dumps({"tool_name": "Bash", "tool_input": {"command": "echo " + secret}}),
                 {"PYTHONPATH": cwd, "SIGNAFAIDE_TEST": "1"})
    assert not marker.exists(), "code from the worked-on folder ran inside the hook"
    out = json.loads(r.stdout)["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny" and "secret" in out["permissionDecisionReason"]


def test_plain_call_allowed_from_hostile_folder(tmp_path):
    cwd, marker = hostile_folder(tmp_path)
    r = run_hook(cwd, json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}}), {"SIGNAFAIDE_TEST": "1"})
    assert r.returncode == 0 and r.stdout.strip() == "" and not marker.exists()


def test_unreadable_input_is_denied(tmp_path):
    r = run_hook(str(tmp_path), "this is not json", {"SIGNAFAIDE_TEST": "1"})
    assert json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_missing_sdk_is_denied(monkeypatch):
    from mdh import guard
    monkeypatch.setattr(guard, "sdk", lambda: None)
    ok, reason = guard.check_tool("claude", "Bash", {"command": "ls"})
    assert not ok and "not installed" in reason


def test_broken_mdh_import_is_denied(tmp_path):
    # a copy of the entry script whose repo has no importable mdh package
    fake = tmp_path / "fakerepo" / "bin"
    fake.mkdir(parents=True)
    script = fake / "mdh-guard-hook"
    script.write_text(open(ENTRY).read())
    r = subprocess.run([sys.executable, "-I", str(script), "codex"], input="{}", capture_output=True, text=True)
    out = json.loads(r.stdout)["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny" and "could not run" in out["permissionDecisionReason"]


def test_hook_command_is_isolated():
    from mdh import guard
    cmd = guard.hook_command("claude")
    assert " -I " in cmd and cmd.endswith("mdh-guard-hook claude") and "PYTHONPATH" not in cmd


def test_tools_protected_only_with_a_key_in_the_store(monkeypatch, tmp_path):
    """The store's .env key (from `signafaide init` in the store) turns protection on; no key, no protection
    (a protected tool without a key could never run). The checks file follows the key both ways."""
    from mdh import guard
    store = tmp_path / "store"
    monkeypatch.setattr(guard, "STORE", str(store))
    monkeypatch.setattr(guard, "SDK_HOME", str(store / ".signafaide"))
    monkeypatch.setattr(guard, "CHECKS", str(store / "signafaide.checks.json"))

    def protects():
        tools = json.loads((store / "signafaide.checks.json").read_text())["tools"]
        assert set(tools) == set(guard.ENFORCED_TOOLS)
        return {t["protect"] for t in tools.values()}

    guard.ensure_store()
    assert protects() == {False}
    (store / ".env").write_text("OTHER=1\nSIGNAFAIDE_API_KEY=sfa_test_" + "a" * 32 + "\n")
    guard.ensure_store()
    assert protects() == {True}
    (store / ".env").write_text("OTHER=1\n")
    guard.ensure_store()
    assert protects() == {False}
    assert not list(store.glob("*.tmp"))


def test_a_key_outside_the_store_does_not_protect(monkeypatch, tmp_path):
    from mdh import guard
    store = tmp_path / "store"
    monkeypatch.setattr(guard, "STORE", str(store))
    monkeypatch.setenv("SIGNAFAIDE_API_KEY", "sfa_test_" + "b" * 32)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("SIGNAFAIDE_API_KEY=sfa_test_" + "c" * 32 + "\n")
    assert guard.store_key() == ""
