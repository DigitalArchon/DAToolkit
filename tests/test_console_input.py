"""The WinRM console's own line editing (sessions/psrp_console.py LineReader), driven through a terminal as the app
drives it: a child process on a pseudo-terminal of its own, sent keys and pastes, its lines read back. The AppImage's
Python (test-locked.sh runs this with it) has libedit for readline, which took a pasted line a key at a time and drew
it all again after each: 16,000 characters 12 s, 50,000 over 100 s, a 300 KB tool's transfer hours (Dec 2026)."""

import fcntl
import json
import os
import select
import struct
import subprocess
import sys
import termios
import time
from pathlib import Path

import pytest

CHILD = """
import json, sys, termios
from datoolkit.sessions.psrp_console import LineReader

out = sys.argv[1]

def note(*said):
    with open(out, "a", encoding="utf-8") as f:
        f.write(json.dumps(said) + "\\n")

reader = LineReader()
while True:
    before = termios.tcgetattr(0)
    try:
        note("line", reader.read_line("PS C:\\\\> "))
    except KeyboardInterrupt:
        note("interrupt")
    except EOFError:
        note("eof")
        break
    finally:
        try:
            if termios.tcgetattr(0) != before:
                note("mode changed")
        except termios.error:
            pass
"""

LEFT, RIGHT, UP, HOME, END, DELETE = "\x1b[D", "\x1b[C", "\x1b[A", "\x1b[H", "\x1b[F", "\x1b[3~"


class Console:
    """The child on a terminal 100 columns wide: what is sent goes in as the app's terminal sends it, once the
    child is reading (its terminal raw: before that, the terminal's own line discipline would take the keys, as
    it does for what is typed while a command runs), and what it writes is read as it comes (a terminal that
    isn't read stops its program)."""

    def __init__(self, tmp_path: Path) -> None:
        self.notes = tmp_path / "notes.jsonl"
        self.master, slave = os.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 100, 0, 0))
        self.proc = subprocess.Popen([sys.executable, "-c", CHILD, str(self.notes)], stdin=slave, stdout=slave,
                                     stderr=slave, start_new_session=True, close_fds=True)
        os.close(slave)
        os.set_blocking(self.master, False)        # neither side waits on the other with the terminal full
        self.output = bytearray()
        self.queued = b""

    def send(self, text: str) -> None:
        self._pump(lambda: self.output.count(b"\x1b[?2004h") > self.output.count(b"\x1b[?2004l"), 10)
        self.queued += text.encode("utf-8")

    def said(self) -> list[list[str]]:
        if not self.notes.exists():
            return []
        return [json.loads(line) for line in self.notes.read_text(encoding="utf-8").splitlines()]

    def until(self, count: int, seconds: float = 10.0) -> list[list[str]]:
        """Pump the terminal until the child has said `count` things (or `seconds` have passed)."""
        self._pump(lambda: len(self.said()) >= count and not self.queued, seconds)
        return self.said()

    def _pump(self, done, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while not done() and time.monotonic() < deadline:
            readable, writable, _ = select.select([self.master], [self.master] if self.queued else [], [], 0.05)
            if readable:
                try:
                    self.output += os.read(self.master, 1 << 16)
                except BlockingIOError:
                    pass
                except OSError:
                    break
            if writable:
                try:
                    self.queued = self.queued[os.write(self.master, self.queued[:1 << 14]):]
                except BlockingIOError:
                    pass

    def close(self) -> None:
        try:
            os.close(self.master)
        except OSError:
            pass
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(5)


@pytest.fixture
def console(tmp_path):
    made = Console(tmp_path)
    yield made
    made.close()


def lines(said) -> list[str]:
    return [what[1] for what in said if what[0] == "line"]


def test_a_pasted_line_of_410_000_characters_is_taken_whole_at_once(console):
    """A 300 KB tool's inline transfer is a pasted line of about 410,000 characters: through libedit it took hours,
    here a second or so; and a 50 KB tool's, about 68,000."""
    for size in (68_000, 410_000):
        text = "A" * (size - 40) + "'; Write-Output 'end-of-the-line" + "B" * 8
        started = time.monotonic()
        console.send("\x1b[200~" + text + "\x1b[201~" + "\r")
        said = console.until(len(console.said()) + 1, 60)
        took = time.monotonic() - started
        assert said[-1] == ["line", text] and took < 10, (size, took)
    console.send("\x04")
    assert console.until(3)[-1] == ["eof"]
    assert ["mode changed"] not in console.said()


def test_a_typed_line_edits_as_a_line_editor_does(console):
    typed = [
        ("abc" + LEFT + LEFT + "X" + HOME + "Y" + END + "Z" + "\x7f", "YaXbc"),      # arrows, Home, End, Backspace
        ("one two three" + "\x17" + "four", "one two four"),                          # Ctrl+W: the word before
        ("gone" + "\x01" + "\x0b" + "kept" + LEFT * 4 + DELETE + "\x06", "ept"),     # Ctrl+A, Ctrl+K, Delete, Ctrl+F
        ("start" + "\x01" + "re" + "\x05" + "ed", "restarted"),                      # Ctrl+A, Ctrl+E
        ("x" * 30 + "\x15" + "short", "short"),                                        # Ctrl+U
        (UP + UP, "restarted"),                                                         # this session's lines, back
        (UP + UP + UP + "\x0e", "short"),     # back: restarted, short, restarted; on: short
        ("word one" + "\x1b[1;5D" + "\x1b[1;5D" + "the ", "the word one"),           # Ctrl+Left by words
    ]
    for count, (keys, wanted) in enumerate(typed, 1):
        console.send(keys + "\r")
        assert lines(console.until(count))[-1] == wanted, (keys, console.said())
    assert ["mode changed"] not in console.said()


def test_a_long_line_edited_in_its_middle_comes_out_as_edited(console):
    """Past the terminal's width the line wraps; an edit in its middle draws it again, from the prompt."""
    text = "".join(f"{i:04d} " for i in range(120))                                         # 600 characters, 6 rows
    console.send("\x1b[200~" + text + "\x1b[201~" + LEFT * 300 + "MIDDLE" + "\x7f" * 2 + "\r")
    said = console.until(1)
    assert said == [["line", text[:300] + "MIDD" + text[300:]]]


def test_ctrl_c_gives_the_line_up_and_ctrl_d_ends_the_console(console):
    console.send("half typed" + "\x03")
    assert console.until(1) == [["interrupt"]]
    console.send("next\r")
    assert lines(console.until(2)) == ["next"]
    console.send("ab" + HOME + "\x04" + "\r")         # Ctrl+D with text: deletes the character, as an editor's does
    assert lines(console.until(3)) == ["next", "b"]
    started = time.monotonic()
    console.send("\x04")
    assert console.until(4)[-1] == ["eof"] and time.monotonic() - started < 5
    console.proc.wait(5)


def test_a_paste_of_two_lines_runs_one_and_then_the_other(console):
    console.send("\x1b[200~'line-one'\r'line-two'\x1b[201~" + "\r")
    assert lines(console.until(2)) == ["'line-one'", "'line-two'"]


def test_closing_the_session_ends_the_console_at_once(console):
    """The app closes the terminal when the session is closed: the console's read ends, and so does it."""
    console.send("typed, never sent")
    console.until(0, 0.5)
    assert console.said() == []
    started = time.monotonic()
    os.close(console.master)
    ended = console.proc.wait(5)
    assert time.monotonic() - started < 5
    assert console.said() == [["eof"]], (ended, bytes(console.output)[-200:])


def test_the_console_reads_its_lines_itself_not_with_readline():
    source = (Path(__file__).resolve().parents[1] / "src" / "datoolkit" / "sessions" / "psrp_console.py").read_text()
    assert "import readline" not in source and "input(" not in source
    assert "_reader.read_line(prompt)" in source


def test_escape_then_ctrl_c_still_gives_the_line_up(console):
    """Esc, then Ctrl+C: the two were taken for Alt and a key, together, and dropped, so the interrupt was lost
    and the line went on. The escape alone is dropped now, and Ctrl+C gives the line up, whether the two come in
    one read or the Esc on its own first."""
    console.send("half" + "\x1b" + "\x03")
    assert console.until(1) == [["interrupt"]], console.said()
    console.send("more" + "\x1b")
    console.until(1, 0.3)
    console.send("\x03")
    assert console.until(2) == [["interrupt"], ["interrupt"]], console.said()
    console.send("next\r")
    assert lines(console.until(3)) == ["next"]


class Screen:
    """A terminal's screen as it shows what is written to it: characters wrap at the last column (the wrap waits
    for the next character, as xterm's does), CR, LF, cursor up and right (CSI A, C), clear to the end (CSI J);
    other sequences are taken as nothing."""

    def __init__(self, columns: int, rows: int = 30) -> None:
        self.columns, self.grid = columns, [[" "] * columns for _ in range(rows)]
        self.row = self.col = 0
        self.wrap = False

    def feed(self, data: str) -> None:
        import re

        i = 0
        while i < len(data):
            found = re.match(r"\x1b\[\??([0-9;]*)([A-Za-z~])", data[i:])
            if found:
                count = int(found.group(1) or 1) if found.group(1).isdigit() else 1
                kind = found.group(2)
                if kind == "A":
                    self.row, self.wrap = max(0, self.row - count), False
                elif kind == "C":
                    self.col, self.wrap = min(self.columns - 1, self.col + count), False
                elif kind == "J":
                    self.grid[self.row][self.col:] = [" "] * (self.columns - self.col)
                    for below in self.grid[self.row + 1:]:
                        below[:] = [" "] * self.columns
                i += found.end()
                continue
            ch = data[i]
            if ch == "\r":
                self.col, self.wrap = 0, False
            elif ch == "\n":
                self.row += 1
            elif ch >= " ":
                if self.wrap:
                    self.row, self.col, self.wrap = self.row + 1, 0, False
                self.grid[self.row][self.col] = ch
                if self.col == self.columns - 1:
                    self.wrap = True
                else:
                    self.col += 1
            i += 1

    def rows(self) -> list[str]:
        shown = ["".join(row).rstrip() for row in self.grid]
        while shown and not shown[-1]:
            shown.pop()
        return shown


def _typed_on(columns: int, steps: list[tuple[str, str]]) -> tuple[list[str], Screen]:
    """A LineReader on a terminal `columns` wide, given each (prompt, keys) in turn: the lines it took, and the
    screen as its output left it."""
    import tty

    from datoolkit.sessions.psrp_console import LineReader

    master, slave = os.openpty()
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, columns, 0, 0))
        tty.setraw(slave)                     # the keys reach the reader as typed, never echoed by the terminal
        reader, screen, taken = LineReader(slave, slave), Screen(columns), []
        os.set_blocking(master, False)
        for prompt, keys in steps:
            os.write(master, keys.encode())
            taken.append(reader.read_line(prompt))
            try:
                screen.feed(os.read(master, 1 << 16).decode())
            except BlockingIOError:
                pass
        return taken, screen
    finally:
        os.close(master)
        os.close(slave)


def test_a_line_that_wraps_is_drawn_again_in_its_place():
    """The cursor's row was counted without the prompt, and from where the previous line ended: a line that
    reached the last column, then was edited, was drawn again a row off, over what was above it."""
    prompt = "PS C:\\> "                                                    # 8 columns
    taken, screen = _typed_on(20, [(prompt, "a" * 12 + "bbbbb" + LEFT + "X" + "\r")])
    assert taken == ["a" * 12 + "bbbbXb"]
    assert screen.rows() == [prompt + "a" * 12, "bbbbXb"], screen.rows()
    taken, screen = _typed_on(20, [("PS> ", "c" * 30 + "\r"), ("PS> ", "ab" + LEFT + "X" + "\r")])
    assert taken == ["c" * 30, "aXb"]
    assert screen.rows() == ["PS> " + "c" * 16, "c" * 14, "PS> aXb"], screen.rows()


def test_the_terminal_is_put_back_even_when_its_last_write_fails(tmp_path):
    """Writing the closing sequence to a terminal that has gone raised, and the terminal's mode was then never
    put back: it stayed raw, with no echo and no line editing, for whatever used it next."""
    from datoolkit.sessions.psrp_console import LineReader

    master, slave = os.openpty()
    gone_r, gone_w = os.pipe()
    os.close(gone_r)                                                      # the output's other side has gone
    try:
        before = termios.tcgetattr(slave)
        with pytest.raises(EOFError):
            LineReader(slave, gone_w).read_line("PS> ")
        assert termios.tcgetattr(slave) == before
    finally:
        for fd in (master, slave, gone_w):
            os.close(fd)
