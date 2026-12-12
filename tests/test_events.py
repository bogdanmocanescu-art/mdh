"""Parsers against real events captured from claude 2.1.333 and codex-cli 0.171 (tests/fixtures)."""
import json
import os

from mdh.events import ClaudeParser, CodexParser, parse_line, summarize

FIX = os.path.join(os.path.dirname(__file__), "fixtures")


def run(parser, name):
    evs = []
    with open(os.path.join(FIX, name)) as f:
        for line in f:
            evs += parse_line(parser, line)
    return evs


def test_claude_stream():
    p = ClaudeParser()
    evs = run(p, "claude_stream.jsonl")
    kinds = [e[0] for e in evs]
    assert p.session == "9ed9c55b-7adb-4fa0-bb97-8a0d2fa90733"
    assert p.model == "claude-haiku-5-5"
    tools = [e for e in evs if e[0] == "tool"]
    assert len(tools) == 1 and tools[0][1] == "Bash" and tools[0][2]["command"] == "echo mdh-ok"
    assert ("hook", "PreToolUse:Bash") in evs          # mdh's own hook, the only one that ran
    assert p.text == "mdh-ok"
    assert "".join(e[1] for e in evs if e[0] == "text").strip() == "mdh-ok"   # streamed once, not twice
    assert evs[-1] == ("result", True, None) and kinds.count("result") == 1


def test_codex_stream_with_resume_and_file_change():
    p = CodexParser()
    evs = run(p, "codex_stream.jsonl")
    assert p.session == "01a26ae7-be3e-74f0-8351-a4241dad8dd8"
    tools = [(e[1], summarize(e[1], e[2])) for e in evs if e[0] == "tool"]
    assert tools[0] == ("Bash", "Bash: /bin/bash -lc 'echo mdh-ok'")
    assert tools[1][0] == "file_change" and tools[1][1] == "Edit: add /work/demo/a.txt"
    assert not [e for e in evs if e[0] == "warning"]   # hook-trust notices are filtered
    assert "mdh-ok" in p.text and p.text.endswith("done.")
    assert [e for e in evs if e[0] == "result"] == [("result", True, None)] * 2


def test_codex_failure_and_error_events():
    p = CodexParser()
    assert p.feed({"type": "turn.failed", "error": {"message": "You've hit your usage limit"}}) == \
        [("result", False, "You've hit your usage limit")]
    assert p.feed({"type": "error", "message": "stream disconnected"}) == [("warning", "stream disconnected")]


def test_claude_error_result_and_rate_limit():
    p = ClaudeParser()
    assert p.feed({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "rateLimitType": "five_hour"}})[0][0] == "limit"
    out = p.feed({"type": "result", "subtype": "success", "is_error": True, "result": "Claude AI usage limit reached"})
    assert out == [("result", False, "Claude AI usage limit reached")]


def test_claude_text_without_partials_is_printed_once():
    p = ClaudeParser()
    out = p.feed({"type": "assistant", "message": {"id": "m1", "content": [{"type": "text", "text": "hello"}]}})
    assert out == [("text", "hello")] and p.text == "hello"


def test_hook_input_shape_matches_codex_capture():
    with open(os.path.join(FIX, "codex_hook_input.json")) as f:
        ev = json.load(f)
    # captured from a real codex apply_patch call: same shape as Claude Code's PreToolUse input
    assert ev["hook_event_name"] == "PreToolUse" and ev["tool_name"] == "apply_patch"
    assert summarize(ev["tool_name"], ev["tool_input"]) == "apply_patch: /work/demo/a.txt"
    assert summarize("apply_patch", {"command": "*** Begin Patch\n*** Add File: /x/a.txt\n+hi\n*** End Patch"}) == "apply_patch: /x/a.txt"
