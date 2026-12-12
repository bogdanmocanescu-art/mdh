import json
import tomllib

from mdh import engines


CFG = {"claude_bin": "claude", "codex_bin": "codex"}


def test_claude_first_turn_then_resume_and_hook_skip_flags():
    first = engines.claude_cmd(CFG, "u-1", False, "edit")
    later = engines.claude_cmd(CFG, "u-1", True, "edit", "opus", "high")
    assert first[first.index("--session-id") + 1] == "u-1" and "--resume" not in first
    assert later[later.index("--resume") + 1] == "u-1" and "--session-id" not in later
    # no user/project/local settings (so none of the owner's hooks), only mdh's own settings file
    assert first[first.index("--setting-sources") + 1] == ""
    with open(first[first.index("--settings") + 1]) as f:
        s = json.load(f)
    # only the hook and permissions (the owner's allow/deny list, since -p cannot ask)
    assert sorted(s) == ["hooks", "permissions"] and list(s["hooks"]) == ["PreToolUse"]
    assert "mdh-guard-hook claude" in s["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert "--strict-mcp-config" in first
    assert later[later.index("--model") + 1] == "opus" and later[later.index("--effort") + 1] == "high"
    for flag in ("--output-format", "--verbose", "--include-partial-messages", "--include-hook-events"):
        assert flag in first


def test_claude_modes():
    assert "--dangerously-skip-permissions" in engines.claude_cmd(CFG, "u", False, "full")
    e = engines.claude_cmd(CFG, "u", False, "edit")
    assert e[e.index("--permission-mode") + 1] == "acceptEdits"
    r = engines.claude_cmd(CFG, "u", False, "read")
    assert r[r.index("--permission-mode") + 1] == "plan"


def test_codex_first_turn_and_resume():
    first = engines.codex_cmd(CFG, None, "edit", "/w", "gpt-5.5", "low")
    assert first[:3] == ["codex", "exec", "--json"] and first[-1] == "-"
    assert first[first.index("--sandbox") + 1] == "workspace-write" and first[first.index("-C") + 1] == "/w"
    assert first[first.index("-m") + 1] == "gpt-5.5" and 'model_reasoning_effort="low"' in first
    res = engines.codex_cmd(CFG, "t-9", "read", "/w")
    assert res[:4] == ["codex", "exec", "resume", "t-9"]
    assert 'sandbox_mode="read-only"' in res and "--sandbox" not in res and "-C" not in res
    full = engines.codex_cmd(CFG, "t-9", "full", "/w")
    assert "--dangerously-bypass-approvals-and-sandbox" in full


def test_codex_hook_override_is_valid_toml():
    ov = engines.codex_hook_override()
    doc = tomllib.loads(ov)
    h = doc["hooks"]["PreToolUse"][0]
    assert h["matcher"] == "*" and "mdh-guard-hook codex" in h["hooks"][0]["command"]
    assert "--dangerously-bypass-hook-trust" in engines.codex_cmd(CFG, None, "edit", "/w")


def test_guard_hook_denies_a_secret_and_allows_plain(tmp_path, monkeypatch, capsys):
    import io
    from mdh import guard
    log = tmp_path / "g.jsonl"
    monkeypatch.setenv("MDH_GUARD_LOG", str(log))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}})))
    guard.hook_main("claude")
    assert capsys.readouterr().out == ""
    secret = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"tool_name": "Bash", "tool_input": {"command": "echo " + secret}})))
    guard.hook_main("codex")
    out = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny" and "secret" in out["permissionDecisionReason"]
    rows = [json.loads(x) for x in log.read_text().splitlines()]
    assert [r["allowed"] for r in rows] == [True, False]
