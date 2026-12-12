import json

from mdh import chat, engines


def test_exit_words():
    for w in ("exit", "quit", " Exit ", "QUIT", ":q"):
        assert chat.is_exit_word(w)
    for w in ("exit the loop", "quit smoking tips", "exiting", ""):
        assert not chat.is_exit_word(w)


def test_permission_denial_detected():
    assert chat.is_permission_denial("Claude requested permissions to use WebSearch, but you haven't granted it yet.")
    assert chat.is_permission_denial("cd in '/storage/shorts' was blocked. For security, Claude Code may only ...")
    assert chat.is_permission_denial("This Bash command contains multiple operations. The following parts require approval: cat")
    assert not chat.is_permission_denial("No such file or directory")
    assert not chat.is_permission_denial("")


def _settings(tmp_path, perms):
    p = tmp_path / "settings.json"
    p.write_text(json.dumps({"permissions": perms, "hooks": {"Stop": [{"hooks": []}]}, "model": "opus"}))
    return str(p)


def test_owner_permissions_carried_without_other_keys(tmp_path):
    p = _settings(tmp_path, {"allow": ["Bash"], "deny": ["Read(./.env)"], "additionalDirectories": ["/storage"],
                             "defaultMode": "bypassPermissions"})
    assert engines.owner_permissions(p) == {"allow": ["Bash"], "deny": ["Read(./.env)"],
                                            "additionalDirectories": ["/storage"]}


def test_edit_mode_allows_read_only_tools_and_owner_allows(tmp_path):
    p = _settings(tmp_path, {"allow": ["Bash", "Read"], "deny": ["Bash(rm:*)"]})
    perms = engines.claude_permissions("edit", p)
    for t in ("WebSearch", "WebFetch", "Read", "Glob", "Grep", "Bash"):
        assert t in perms["allow"]
    assert perms["allow"].count("Read") == 1
    assert perms["deny"] == ["Bash(rm:*)"]


def test_read_mode_keeps_only_read_only_tools(tmp_path):
    p = _settings(tmp_path, {"allow": ["Bash", "Edit"], "deny": ["WebFetch"]})
    perms = engines.claude_permissions("read", p)
    assert "Bash" not in perms["allow"] and "Edit" not in perms["allow"]
    assert "WebSearch" in perms["allow"]
    assert perms["deny"] == ["WebFetch"]


def test_missing_or_bad_owner_settings(tmp_path):
    assert engines.owner_permissions(str(tmp_path / "nope.json")) == {}
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert engines.owner_permissions(str(bad)) == {}
    assert engines.claude_permissions("edit", str(bad))["allow"] == list(engines.READ_ONLY_TOOLS)


def test_settings_file_per_mode_has_hook_and_permissions():
    for mode in engines.MODES:
        path = engines.claude_settings(mode)
        assert path.endswith(f"-{mode}.json")
        with open(path) as f:
            s = json.load(f)
        assert set(s) == {"permissions", "hooks"}
        assert "WebSearch" in s["permissions"]["allow"]
