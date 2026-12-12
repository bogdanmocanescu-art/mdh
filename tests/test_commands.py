from mdh import commands


def vendor(m):
    return {"opus": "claude", "haiku": "claude", "gpt-5.5": "codex"}.get(m)


def test_parse_known_alias_and_passthrough():
    assert commands.parse("/model codex gpt-5.5") == ("model", ["codex", "gpt-5.5"])
    assert commands.parse("/new") == ("clear", [])
    assert commands.parse("/quit") == ("exit", [])
    assert commands.parse("/permissions full") == ("mode", ["full"])
    assert commands.parse("/approvals read") == ("mode", ["read"])
    assert commands.parse("/code-review high") == ("pass", ["/code-review high"])
    assert commands.parse("hello /model") == (None, ["hello /model"])
    assert commands.parse("/") == (None, ["/"])


def test_every_command_has_a_handler():
    from mdh.chat import Chat
    for name, *_ in commands.TABLE:
        assert hasattr(Chat, "cmd_" + name), name


def test_model_parsing():
    assert commands.parse_model([], vendor) == (None, None, "")
    assert commands.parse_model(["claude", "opus"], vendor) == ("claude", "opus", "")
    assert commands.parse_model(["gpt-5.5"], vendor) == ("codex", "gpt-5.5", "")
    assert commands.parse_model(["opus"], vendor) == ("claude", "opus", "")
    p, m, err = commands.parse_model(["mystery"], vendor)
    assert p is None and "can't tell" in err


def test_effort_parsing():
    lv = ["low", "medium", "high", "xhigh"]
    assert commands.parse_effort(["high"], lv) == (["claude", "codex"], "high", "")
    assert commands.parse_effort(["codex", "xhigh"], lv) == (["codex"], "xhigh", "")
    assert commands.parse_effort(["claude", "max"], lv) == (["claude"], "max", "")
    assert commands.parse_effort(["max"], lv)[2].startswith("codex takes")      # codex has no max here
    assert commands.parse_effort(["claude", "default"], lv) == (["claude"], "", "")


def test_mode_parsing():
    assert commands.parse_mode(["FULL"]) == ("full", "")
    assert commands.parse_mode(["yolo"])[1]


def test_help_and_readme_table():
    h = commands.help_text()
    assert "passed through" in h and "/model" in h and "/permissions" in h
    t = commands.readme_table()
    assert t.count("\n") == len(commands.TABLE) + 1
    assert "codex mcp list" in t and "--effort" in t and "model_reasoning_effort" in t
