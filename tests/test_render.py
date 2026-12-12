import json

from rich.console import Console

from mdh import events, render


def test_split_blocks_keeps_code_fences_whole():
    text = "a\n\n```\nx\n\ny\n```\n\nb"
    assert render.split_blocks(text) == ["a", "```\nx\n\ny\n```", "b"]


def _stream(chunks):
    con = Console(width=80, record=True, force_terminal=False)
    md = render.MarkdownStream(con)
    for c in chunks:
        md.feed(c)
    return con, md


def test_stream_prints_finished_blocks_and_holds_lists_together():
    text = "Intro.\n\n1. one\n\n2. tw"
    con, md = _stream([text[i:i + 3] for i in range(0, len(text), 3)])
    shown = con.export_text()
    assert "Intro." in shown and "one" not in shown  # the list is still growing
    md.feed("o\n\nEnd")
    md.flush()
    shown = con.export_text()
    assert "1 one" in shown and "2 two" in shown and "End" in shown


def test_result_line_summarises_output():
    t = render.result_line(True, "first\nsecond\nthird", 80)
    assert t.plain == "  ⎿ first  (+2 lines)"
    assert render.result_line(False, "", 80).plain == "  ⎿ failed"


def test_claude_tool_result_and_thinking_events():
    p = events.ClaudeParser()
    out = p.feed({"type": "stream_event", "event": {"type": "content_block_start",
                                                     "content_block": {"type": "thinking"}}})
    assert out == [("thinking",)]
    out = p.feed({"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": "ok\nmore", "is_error": False}]}})
    assert out == [("tool_done", "t1", True, "ok\nmore")]


def test_codex_command_completion_event():
    p = events.CodexParser()
    item = {"id": "item_1", "type": "command_execution", "command": "ls", "aggregated_output": "",
            "exit_code": None, "status": "in_progress"}
    assert p.feed({"type": "item.started", "item": item})[0][0] == "tool"
    done = dict(item, aggregated_output="a\nb", exit_code=2, status="failed")
    assert p.feed({"type": "item.completed", "item": done}) == [("tool_done", "item_1", False, "a\nb")]
