from mdh import handoff


def ex(n, provider, user, text, files=(), commands=(), external=()):
    return {"n": n, "provider": provider, "user": user, "text": text, "commands": list(commands),
            "external": list(external),
            "changes": {"files": [{"path": p, "how": "modified", "diff": f"--- a/{p}\n+++ b/{p}\n+x\n"} for p in files],
                        "capped": False, "truncated": False}}


def test_catchup_lists_only_missed_turns_with_diffs_and_commands():
    exs = [ex(1, "claude", "plan it", "plan"), ex(2, "codex", "build it", "built", ["app.py"], ["pytest -q"]),
           ex(3, "codex", "fix", "fixed", ["app.py", "t.py"])]
    t = handoff.catchup(exs, 1)
    assert "plan it" not in t
    assert "turn 2, answered by codex" in t and "turn 3, answered by codex" in t
    assert "Files codex changed:" in t and "modified: t.py" in t and "+++ b/app.py" in t
    assert "Commands codex ran: pytest -q" in t
    assert t.index("turn 2") < t.index("turn 3") and t.rstrip().endswith("message follows.")


def test_nothing_missed_gives_empty_block():
    assert handoff.catchup([ex(1, "claude", "a", "b")], 1) == ""


def test_external_changes_flagged_for_rereading():
    exs = [ex(1, "claude", "a", "b", external=["notes.md"]), ex(2, "codex", "c", "d")]
    ext = handoff.external_since(exs, 0, ["config.toml"])
    assert ext == ["config.toml", "notes.md"]
    t = handoff.catchup(exs, 2, ext)
    assert "not by either assistant" in t and "Re-read them before editing: config.toml, notes.md" in t
    assert handoff.external_since(exs, 1) == []


def test_chat_budget_keeps_newest_turns():
    exs = [ex(i, "codex", f"msg{i}", "y" * 2500) for i in range(1, 11)]
    t = handoff.catchup(exs, 0, chat_budget=6000)
    assert "msg10" in t and "msg1\n" not in t and "earlier turn(s) left out" in t


def test_diff_budget_across_turns():
    big = {"files": [{"path": "a", "how": "modified", "diff": "d" * 5000}], "capped": True, "truncated": False}
    exs = [dict(ex(1, "codex", "u", "t"), changes=big), dict(ex(2, "codex", "u2", "t2"), changes=big)]
    t = handoff.catchup(exs, 0, diff_budget=6000)
    assert "diffs truncated; read the files" in t and "change check was capped" in t
    assert len(t) < 6000 + 3000


def test_seed_from_compact():
    t = handoff.catchup([], 0, seed="We are building X.")
    assert "Summary of the chat so far" in t and "We are building X." in t


def test_failed_attempt_note_carries_partial_changes():
    partial = {"files": [{"path": "half.py", "how": "added", "diff": "+half\n"}], "capped": False, "truncated": False}
    t = handoff.failed_attempt("claude", "usage limit reached", partial, "I started by")
    assert "claude was answering this message and stopped partway (usage limit reached)" in t
    assert "Check the folder's current state" in t and "added: half.py" in t and "+half" in t and "I started by" in t
