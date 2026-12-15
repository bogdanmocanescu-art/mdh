"""The chat input when mdh runs in a terminal: a prompt_toolkit input that stays at the bottom of the screen
while replies print above it, so you can type while a model works.

- A message sent while a reply runs waits in a queue (shown above the input) and goes out when the reply
  ends, in order. /help, /status, /usage and /tools answer at once instead.
- Esc or Ctrl-C stops the running reply; queued messages come back into the input to edit or send.
- ctrl-o lists every tool call of the current or last reply (same as /tools).
- A line ending in a backslash, or Alt-Enter, starts a new line.

Replies run in a worker thread; this thread only reads input and starts the next queued item. /resume and
/diff use the whole screen (a picker, a pager), so they run here, between prompts.
"""
import os
import threading
import time

from prompt_toolkit import PromptSession
from prompt_toolkit.filters import Condition, is_searching
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.history import FileHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.patch_stdout import patch_stdout
from prompt_toolkit.styles import Style

from . import commands, db, render

HISTORY = os.path.join(db.DATA, "chat_history.ptk")
OLD_HISTORY = os.path.join(db.DATA, "chat_history")          # the readline history of earlier versions
INSTANT = {"help", "status", "usage", "tools"}   # safe to answer while a reply runs
SCREEN = {"resume", "diff"}                                 # need the terminal to themselves
SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
WAKE = object()   # the prompt was closed to start the next queued message
EXIT = object()

STYLE = Style.from_dict({"queued": "#888888", "status": "#00afaf", "status.dim": "#888888", "tag": "#888888"})


class Ui:
    def __init__(self, chat, exit_window=2.0, is_exit_word=None):
        self.chat = chat
        self.queue = []
        self.busy = False
        self.worker = None
        self.leave = False          # set by /exit run in the worker
        self.carry = ""             # what was in the input when the prompt was closed to start the next item
        self.last_ctrl_c = 0.0
        self.exit_window = exit_window
        self.is_exit_word = is_exit_word or (lambda line: False)
        self.session = None
        chat.expand_hint = "ctrl-o to expand"

    # ---- what is shown above the input -----------------------------------------------
    def tag(self):
        st = self.chat.state
        return st["mode"] + (f" · {st['forced']}" if st.get("forced") else "")

    def message(self):
        cols = render.width()
        parts = []
        for q in self.queue:
            first = " ".join(q.split())
            room = max(20, cols - 14)
            parts.append(("class:queued", f"  ↳ queued: {first if len(first) <= room else first[:room - 1] + '…'}\n"))
        if self.busy:
            a = self.chat.act
            spin = SPIN[int(time.time() * 8) % len(SPIN)]
            line = a.status("esc to stop") if a.running else "working  esc to stop"
            line = line if len(line) <= cols - 3 else line[:cols - 4] + "…"
            parts.append(("class:status", f"{spin} "))
            parts.append(("class:status.dim", line + "\n"))
        parts.append(("class:tag", self.tag()))
        parts.append(("", " › "))
        return FormattedText(parts)

    # ---- keys -------------------------------------------------------------------------
    def bindings(self):
        kb = KeyBindings()
        busy = Condition(lambda: self.busy)
        typing = ~is_searching   # in Ctrl-R search, Enter / Esc / Ctrl-C keep prompt_toolkit's own meaning

        @kb.add("enter", filter=typing)
        def _enter(event):
            buf = event.current_buffer
            if buf.text.endswith("\\") and buf.cursor_position == len(buf.text):
                buf.delete_before_cursor(1)
                buf.insert_text("\n")
            else:
                buf.validate_and_handle()

        @kb.add("escape", "enter")
        def _newline(event):
            event.current_buffer.insert_text("\n")

        @kb.add("escape", filter=busy & typing)
        def _esc(event):
            self.stop_reply()

        @kb.add("c-c", filter=typing)
        def _ctrl_c(event):
            buf = event.current_buffer
            if self.busy:
                self.stop_reply()
                return
            if buf.text:
                buf.reset()
                return
            if time.time() - self.last_ctrl_c < self.exit_window:
                event.app.exit(result=EXIT)
                return
            self.last_ctrl_c = time.time()
            event.app.output.bell()
            self.print_later(lambda: self.chat.dim("· press Ctrl-C again to exit (or type exit)"))

        @kb.add("c-d", filter=busy)
        def _ctrl_d_busy(event):
            pass   # Ctrl-D leaves only when nothing runs

        @kb.add("c-o")
        def _ctrl_o(event):
            self.print_later(lambda: self.chat.cmd_tools([]))
        return kb

    def print_later(self, fn):
        from prompt_toolkit.application import run_in_terminal
        run_in_terminal(fn)

    def stop_reply(self):
        self.chat.cancel()
        buf = self.session.default_buffer
        if self.queue:
            back = "\n".join(self.queue)
            self.queue.clear()
            buf.text = back + ("\n" + buf.text if buf.text else "")
            buf.cursor_position = len(buf.text)

    # ---- running things ---------------------------------------------------------------
    def submit(self, line):
        """A line from the input. Returns EXIT to leave."""
        if not line.strip():
            return None
        if self.is_exit_word(line):
            return EXIT
        name, _args = commands.parse(line)
        if self.busy and name in INSTANT:
            try:
                self.chat.handle(line)
            except Exception as e:  # a failing /usage must not end mdh while a reply runs
                self.chat.warn(f"error: {type(e).__name__}: {e}")
            return None
        if self.busy or self.queue:   # wait behind the reply, and behind older queued lines
            self.queue.append(line)
            return None
        return self.dispatch(line)

    def dispatch(self, line):
        """Start one message or command (nothing is running)."""
        self.last_ctrl_c = 0.0
        name, _args = commands.parse(line)
        render.show_user(self.chat.con, "", line, True, erase=False)
        if name == "exit":
            return EXIT
        if name in SCREEN:
            if self.chat.handle(line) is False:
                return EXIT
            return None
        self.chat.stop.reset()   # here, not in the worker: a stop pressed during routing must still count
        self.busy = True
        self.worker = threading.Thread(target=self._work, args=(line,), daemon=True)
        self.worker.start()
        return None

    def _work(self, line):
        try:
            if self.chat.handle(line) is False:
                self.leave = True
        except Exception as e:  # keep the chat alive; the turn's own errors are reported by run_turn
            self.chat.warn(f"error: {type(e).__name__}: {e}")
        finally:
            self.busy = False
            self.wake()

    def wake(self):
        """Close the prompt so the main loop starts the next queued item (or leaves), keeping the typed text."""
        s = self.session
        app = s.app if s else None
        loop = app.loop if app is not None else None
        if loop is None or not app.is_running:
            return   # no prompt open: the main loop checks the queue before opening the next one
        if not (self.queue or self.leave):
            app.invalidate()
            return

        def close():
            if app.is_running and not app.is_done:
                self.carry = s.default_buffer.text
                app.exit(result=WAKE)
        try:
            loop.call_soon_threadsafe(close)
        except RuntimeError:   # the prompt ended and its loop closed in between: same as above
            pass

    def _pre_run(self):
        # the worker may have finished between the loop's check and the prompt starting
        if not self.busy and (self.queue or self.leave):
            self.wake()

    def wait_worker(self, timeout=15):
        if self.worker is not None:
            self.worker.join(timeout)

    def run(self):
        os.makedirs(os.path.dirname(HISTORY), exist_ok=True)
        import_history(OLD_HISTORY, HISTORY)
        self.session = PromptSession(history=FileHistory(HISTORY), key_bindings=self.bindings(), style=STYLE,
                                     erase_when_done=True, refresh_interval=0.125, multiline=True,
                                     prompt_continuation=lambda width, line_no, wrap: "  ")
        with patch_stdout(raw=True):
            return self.loop()

    def loop(self):
        try:
            while not self.leave:
                try:
                    if self.step() is EXIT:
                        break
                except KeyboardInterrupt:
                    # Ctrl-C outside the prompt (cooked terminal): /diff's pager, /resume's picker, an
                    # instant command, or the gap between two prompts. A running reply goes on.
                    self.chat.dim("· interrupted; the reply goes on" if self.busy else "· stopped")
        finally:
            # however mdh leaves (exit, an error here), a running model is stopped, never left unwatched
            if self.busy:
                self.chat.cancel()
                self.wait_worker()
        return 0

    def step(self):
        """One round of the main loop: start the next queued line, or read one. Returns EXIT to leave."""
        if not self.busy and self.queue:
            return self.dispatch(self.queue.pop(0))
        default, self.carry = self.carry, ""
        try:
            line = self.session.prompt(self.message, default=default, pre_run=self._pre_run)
        except EOFError:
            return EXIT
        except KeyboardInterrupt:   # prompt_toolkit's own Ctrl-C (e.g. leaving a Ctrl-R search)
            return None
        if line is WAKE:
            return None
        if line is EXIT:
            return EXIT
        return self.submit(line)


def import_history(old, new):
    """Once: copy the readline history into prompt_toolkit's format so Up still finds earlier messages."""
    if os.path.exists(new) or not os.path.exists(old):
        return
    try:
        with open(old, errors="replace") as f:
            lines = [l.rstrip("\n") for l in f if l.strip() and not l.startswith("_HiStOrY_V2_")]
        with open(new, "w") as f:
            for l in lines[-2000:]:
                f.write("\n# imported\n+" + l + "\n")
    except OSError:
        pass
