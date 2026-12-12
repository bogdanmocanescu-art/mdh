from mdh import route


def snap(claude=True, codex=True, cp=50.0, xp=50.0):
    return {"claude": {"available": claude, "reasons": [] if claude else ["at limit: seven_day"], "highest_projected": cp},
            "codex": {"available": codex, "reasons": [] if codex else ["limit hit on last call"], "highest_projected": xp}}


def boom():
    raise RuntimeError("timeout")


def test_only_one_available_skips_classifier():
    called = []
    p, why = route.decide(snap(codex=False), ["claude", "codex"], classify=lambda: called.append(1) or "codex")
    assert p == "claude" and "only claude" in why and "limit hit" in why
    assert not called


def test_classifier_verdict_wins():
    assert route.decide(snap(), ["claude", "codex"], classify=lambda: "codex")[0] == "codex"
    p, why = route.decide(snap(), ["codex", "claude"], last="claude", classify=lambda: "claude")
    assert p == "claude" and "follow-up" in why


def test_either_goes_to_most_headroom():
    # order comes from usage.preferred_order: most headroom first
    p, why = route.decide(snap(cp=90, xp=20), ["codex", "claude"], classify=lambda: "either")
    assert p == "codex" and "headroom" in why


def test_classifier_failure_falls_back_to_preferred_order():
    p, why = route.decide(snap(), ["claude", "codex"], classify=boom)
    assert p == "claude" and "classifier failed" in why and "timeout" in why
    assert route.decide(snap(), ["codex", "claude"], classify=lambda: None)[0] == "codex"


def test_forced_sticks_unless_unavailable():
    assert route.decide(snap(), ["claude", "codex"], forced="codex", classify=lambda: "claude")[0] == "codex"
    p, why = route.decide(snap(codex=False), ["claude", "codex"], forced="codex")
    assert p == "claude" and "unavailable" in why
    # neither available: honour the force and try it
    assert route.decide(snap(False, False), ["claude", "codex"], forced="codex")[0] == "codex"


def test_none_available_tries_headroom_order():
    assert route.decide(snap(False, False), ["codex", "claude"])[0] == "codex"


def test_fallback_order():
    assert route.fallback_order("claude") == ["claude", "codex"]
    assert route.fallback_order("codex") == ["codex", "claude"]


def test_parse_verdict():
    assert route.parse_verdict("codex") == "codex"
    assert route.parse_verdict("  Claude.\n") == "claude"
    assert route.parse_verdict("either") == "either"
    assert route.parse_verdict("I think gemini") is None


def test_classifier_prompt_has_rules_last_and_message():
    t = route.classifier_prompt("RULES-X", "codex", [("fix it", "codex", "done")], "now the docs")
    assert "RULES-X" in t and "Last answer came from: codex" in t and "now the docs" in t and "fix it" in t
