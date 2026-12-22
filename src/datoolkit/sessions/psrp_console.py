"""Minimal interactive PowerShell Remoting (WinRM) console, run inside a PTY by the app.

Connection settings arrive as JSON in DATOOLKIT_PSRP (no secrets); the password is fetched
through the askpass bridge. Limitations: single-line input, no Read-Host/Get-Credential
prompts, no tab completion.

The technician's lines are read by the console itself (`LineReader`), not by readline: the
AppImage's readline is libedit, which took a pasted line in the square of its length (Queue →
Run and a tool's transfer come as pastes), and a 300 KB tool's transfer for hours (Dec 2026).

Ctrl+C never interrupts an exchange with the server. Over plain HTTP, NTLM and Negotiate
encrypt every message on the authenticated connection, and a request cut off half way
leaves pypsrp unable to talk to the server again: every later command, and the stop itself,
got "Bad HTTP response ... 400". So Ctrl+C only sets a flag while a command runs; the
command is polled in short slices and stopped between them (POLL_SECONDS).
"""

from __future__ import annotations

import codecs
import json
import os
import re
import shutil
import signal
import sys
import unicodedata

RED, YELLOW, DIM, RESET = "\x1b[31m", "\x1b[33m", "\x1b[2m", "\x1b[0m"
POLL_SECONDS = 1     # longest a Ctrl+C waits for the receive in flight before the stop is sent


class _Interrupt:
    """SIGINT while a command runs or the console talks to the server: noted, not raised."""

    def __init__(self) -> None:
        self.pending = False

    def __call__(self, signum, frame) -> None:
        self.pending = True

    def take(self) -> bool:
        was, self.pending = self.pending, False
        return was


_interrupt = _Interrupt()


def _password(cfg: dict) -> str | None:
    from datoolkit.sessions.askpass import request

    return request(f"Password for {cfg.get('user')}@{cfg['host']} (WinRM):", kind="password")


def _report(status: str) -> str:
    """Tell the app how the login went (askpass.AUTHENTICATED, REFUSED or FAILED): a password
    the technician ticked to save is saved only once the server has accepted it, and one from
    the keyring that the server refused is said to be that. Returns a line to show, or ""."""
    from datoolkit.sessions.askpass import request

    try:
        return request(status, kind="status") or ""
    except (OSError, ValueError):          # the app has gone: nothing to tell
        return ""


def _refused(e: Exception) -> bool:
    """Whether a failed connection was the server (or the domain) refusing the credentials."""
    return type(e).__name__ == "AuthenticationError" or "Preauthentication failed" in str(e)


class _Printer:
    """Prints what a running command has produced so far, each stream from where it left off.
    Output lines come one at a time (Out-String -Stream); blank lines are held back until
    something follows them, so the blank lines PowerShell puts after a table don't pile up."""

    def __init__(self, ps) -> None:
        self.ps = ps
        self.seen = {"information": 0, "output": 0, "verbose": 0, "warning": 0, "error": 0}
        self.blank = 0

    def _line(self, text: str) -> None:
        if not text.strip():
            self.blank += 1
            return
        sys.stdout.write("\n" * self.blank + text + "\n")
        self.blank = 0

    def _new(self, name: str, items: list) -> list:
        start, self.seen[name] = self.seen[name], len(items)
        return items[start:]

    def flush(self) -> None:
        s = self.ps.streams
        # Write-Host and Write-Information (PowerShell 5 and later) go to the information
        # stream, not the output: a script reporting with them would print nothing
        for record in self._new("information", s.information):
            text = str(getattr(record, "message_data", record) or "")
            if text.strip():
                self._line(text.rstrip("\r\n"))
        for o in self._new("output", self.ps.output):
            for line in str(o).replace("\r\n", "\n").split("\n"):
                self._line(line.rstrip("\r"))
        for v in self._new("verbose", s.verbose):
            self._line(f"{DIM}VERBOSE: {getattr(v, 'message', v)}{RESET}")
        for w in self._new("warning", s.warning):
            self._line(f"{YELLOW}WARNING: {w}{RESET}")
        for e in self._new("error", s.error):
            self._line(f"{RED}{e}{RESET}")
        sys.stdout.flush()


def run_command(pool, line: str) -> None:
    from pypsrp.complex_objects import PSInvocationState
    from pypsrp.powershell import PowerShell

    width = max(80, shutil.get_terminal_size((200, 40)).columns - 1)
    ps = PowerShell(pool)
    # -Stream: each line as soon as it is formatted, so a slow command (or a watch) shows its
    # output as it goes, and what came before an error that ends the command isn't lost with it
    ps.add_script(line).add_cmdlet("Out-String").add_parameter("Stream", True).add_parameter("Width", width)
    printer = _Printer(ps)
    _interrupt.take()                 # a Ctrl+C from before the command doesn't stop it
    ps.begin_invoke()
    while ps.state == PSInvocationState.RUNNING:
        if _interrupt.take():
            try:
                ps.stop()
                print(f"\n{DIM}(stopped){RESET}")
            except Exception as e:  # noqa: BLE001
                print(f"\n{DIM}(stop failed: {e}){RESET}")
            return
        ps.poll_invoke(timeout=POLL_SECONDS)
        printer.flush()
    printer.flush()
    if ps.state == PSInvocationState.FAILED and not ps.streams.error:
        print(f"{RED}Command failed.{RESET}")


_PASTE_START, _PASTE_END = "\x1b[200~", "\x1b[201~"
# An escape sequence as a terminal sends one for a key: CSI (ESC [ ... final) or SS3 (ESC O x)
_SEQUENCE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1bO.", re.S)
# A run of what is typed as it is (no control character): inserted, and drawn, at once
_PLAIN = re.compile(r"[^\x00-\x1f\x7f]+")
_KEYS = {
    "\x1b[A": "up", "\x1bOA": "up", "\x1b[B": "down", "\x1bOB": "down",
    "\x1b[C": "right", "\x1bOC": "right", "\x1b[D": "left", "\x1bOD": "left",
    "\x1b[H": "home", "\x1bOH": "home", "\x1b[1~": "home", "\x1b[7~": "home",
    "\x1b[F": "end", "\x1bOF": "end", "\x1b[4~": "end", "\x1b[8~": "end",
    "\x1b[3~": "delete", "\x1b[1;5C": "word-right", "\x1b[1;5D": "word-left",
    "\x01": "home", "\x05": "end", "\x02": "left", "\x06": "right", "\x10": "up", "\x0e": "down",
    "\x7f": "backspace", "\x08": "backspace", "\x0b": "kill-end", "\x15": "kill-start", "\x17": "kill-word",
    "\x0c": "clear", "\x03": "interrupt", "\x04": "eof", "\r": "enter", "\n": "enter",
}


def _width(text: str) -> int:
    """Columns `text` takes in a terminal: two for a wide character, none for a combining one."""
    if text.isascii():
        return len(text)
    return sum(0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


class LineReader:
    """The console's own line editing, in raw mode, for the technician's input (not readline's or libedit's).

    python-build-standalone's readline module, the AppImage's, is libedit, which takes a bracketed paste a key at
    a time and draws the whole line again after each: a pasted command cost the square of its length (16,000
    characters 12 s, 50,000 over 100 s, a 300 KB tool's inline transfer hours), and Queue → Run and the tool
    transfers reach the console as pastes (Dec 2026). Here a paste is taken whole and drawn once, and what is
    typed at the end of the line is drawn as it comes; any other change draws the line again, once.

    The keys: characters; Backspace and Delete; Left, Right, Home and End (Ctrl+B, F, A, E), Ctrl+Left and
    Ctrl+Right by words; Up and Down (Ctrl+P, N) through this session's lines; Ctrl+U and Ctrl+K kill to the start
    and the end, Ctrl+W the word before; Ctrl+L clears the screen; Enter takes the line; Ctrl+C gives it up
    (KeyboardInterrupt), Ctrl+D on an empty line ends the console (EOFError, as the input's own end does). A
    paste's line breaks take each line in turn, the rest of the paste waiting for the next read. Not a terminal
    (a pipe): a line as it comes, unedited."""

    def __init__(self, fd_in: int = 0, fd_out: int = 1) -> None:
        self.fd_in, self.fd_out = fd_in, fd_out
        self.history: list[str] = []
        self._pending = ""                 # what was read and not yet taken: the rest of a paste, say
        self._in_paste = False             # inside a bracketed paste, which may run on from one line to the next
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._text, self._pos, self._row, self._prompt = "", 0, 0, ""
        self._end = 0                      # the columns the prompt and the line take

    # --- the terminal -----------------------------------------------------------------------------

    def read_line(self, prompt: str) -> str:
        if not os.isatty(self.fd_in):
            self._write(prompt)
            line = sys.stdin.readline()
            if not line:
                raise EOFError
            return line.rstrip("\r\n")
        import termios

        saved = termios.tcgetattr(self.fd_in)
        mode = termios.tcgetattr(self.fd_in)
        # no echo, no line buffering, no signals from keys (Ctrl+C is read as a key), no flow control
        # (Ctrl+S would stop the terminal), a carriage return read as it is; output as before (\n is \r\n)
        mode[0] &= ~(termios.ICRNL | termios.INLCR | termios.IGNCR | termios.IXON)
        mode[3] &= ~(termios.ECHO | termios.ICANON | termios.ISIG | termios.IEXTEN)
        mode[6][termios.VMIN], mode[6][termios.VTIME] = 1, 0
        termios.tcsetattr(self.fd_in, termios.TCSADRAIN, mode)
        try:
            self._write("\x1b[?2004h")                     # bracketed paste: a paste comes marked
            return self._edit(prompt)
        finally:
            # the mode is put back whatever writing to the terminal does: a write that failed (the output's
            # side has gone) left the terminal raw, with no echo and no line editing, for what used it next
            try:
                self._write("\x1b[?2004l")
            except (EOFError, OSError):                    # the terminal has gone: nothing more to say to it
                pass
            finally:
                try:
                    termios.tcsetattr(self.fd_in, termios.TCSADRAIN, saved)
                except (OSError, termios.error):           # nor anything to put back
                    pass

    def _write(self, text: str) -> None:
        data = text.encode("utf-8", "replace")
        try:
            while data:
                data = data[os.write(self.fd_out, data):]
        except OSError:                                    # EIO: the terminal has gone, as a read would find
            raise EOFError from None

    def _read(self) -> None:
        try:
            data = os.read(self.fd_in, 65536)
        except OSError:                                    # EIO: the terminal's other side was closed
            data = b""
        if not data:
            raise EOFError                                 # the terminal has gone: the session was closed
        self._pending += self._decoder.decode(data)

    def _columns(self) -> int:
        try:
            return os.get_terminal_size(self.fd_out).columns or 80
        except OSError:
            return 80

    # --- drawing ----------------------------------------------------------------------------------

    def _redraw(self) -> None:
        """The line again, from the prompt, and the cursor where it is in it."""
        columns = self._columns()
        out = (f"\x1b[{self._row}A" if self._row else "") + "\r\x1b[J" + self._prompt + self._text
        end = self._end = _width(self._prompt + self._text)
        if end and end % columns == 0:
            out += "\r\n"                                  # past the last column: on the next row, as typing would
        at = _width(self._prompt + self._text[:self._pos])
        up = end // columns - at // columns
        out += (f"\x1b[{up}A" if up else "") + "\r" + (f"\x1b[{at % columns}C" if at % columns else "")
        self._row = at // columns
        self._write(out)

    def _insert(self, text: str) -> None:
        at_end = self._pos == len(self._text)
        self._text = self._text[:self._pos] + text + self._text[self._pos:]
        self._pos += len(text)
        if not at_end:
            self._redraw()
            return
        columns = self._columns()
        end = self._end = self._end + _width(text)
        self._write(text + ("\r\n" if end % columns == 0 else ""))
        self._row = end // columns

    def _set(self, text: str, pos: int) -> None:
        self._text, self._pos = text, pos
        self._redraw()

    # --- the keys ---------------------------------------------------------------------------------

    def _token(self) -> str:
        """The next key, sequence or run of characters typed as they are."""
        while True:
            if not self._pending:
                self._read()
            if self._pending.startswith("\x1b"):
                found = _SEQUENCE.match(self._pending)
                if found:
                    self._pending = self._pending[found.end():]
                    return found.group()
                if len(self._pending) > 1 and self._pending[1] not in "[O":
                    if self._pending[1] < " " or self._pending[1] == "\x7f":
                        # Esc, then a control key (Ctrl+C, Enter, another Esc): the escape alone is dropped and
                        # the key is read as itself (taken together, as Alt and a key, Ctrl+C was lost)
                        self._pending = self._pending[1:]
                        return "\x1b"
                    taken, self._pending = self._pending[:2], self._pending[2:]
                    return taken                           # Alt and a key: nothing here
                if len(self._pending) < 64:
                    self._read()                           # the rest of the sequence is on its way
                    continue
                self._pending = self._pending[1:]          # no sequence at all: the escape alone, dropped
                return "\x1b"
            found = _PLAIN.match(self._pending)
            if found:
                self._pending = self._pending[found.end():]
                return found.group()
            taken, self._pending = self._pending[0], self._pending[1:]
            return taken

    def _paste(self) -> str | None:
        """The paste under way, up to its end or its next line break, inserted whole. Returns the line when a
        line break in the paste takes it (the rest of the paste waits for the next read), None once the paste
        has ended."""
        while True:
            if not self._pending:
                self._read()
            end = self._pending.find(_PASTE_END)
            stop = end if end >= 0 else len(self._pending)
            if end < 0:                                    # what may be the start of the end marker waits
                stop -= next((k for k in range(len(_PASTE_END) - 1, 0, -1)
                              if self._pending.endswith(_PASTE_END[:k])), 0)
            piece = self._pending[:stop]
            breaks = [i for i in (piece.find("\r"), piece.find("\n")) if i >= 0]
            if breaks:
                brk = min(breaks)
                self._insert(piece[:brk])
                self._pending = self._pending[brk + (2 if piece[brk:brk + 2] == "\r\n" else 1):]
                return self._take()
            if piece:
                self._insert(piece)
                self._pending = self._pending[stop:]
            if end >= 0:
                self._pending = self._pending[len(_PASTE_END):]
                self._in_paste = False
                return None
            self._read()

    def _take(self) -> str:
        line = self._text
        if self._pos != len(line):
            self._pos = len(line)
            self._redraw()
        self._write("\r\n")
        if line and (not self.history or self.history[-1] != line):
            self.history.append(line)
        return line

    def _edit(self, prompt: str) -> str:
        # the cursor's place counts from this line's prompt: its width, and its rows if it is wider than the
        # terminal (counted from where the previous line ended, and without the prompt, a line that reached the
        # last column was drawn again a row off, over what was above it)
        self._text, self._pos, self._prompt = "", 0, prompt
        columns, self._end = self._columns(), _width(prompt)
        self._write(prompt + ("\r\n" if self._end and self._end % columns == 0 else ""))
        self._row = self._end // columns
        browsing, kept = len(self.history), ""
        while True:
            if self._in_paste:
                line = self._paste()
                if line is not None:
                    return line
                continue
            token = self._token()
            key = _KEYS.get(token)
            if token == _PASTE_START:
                self._in_paste = True
            elif key is None:
                if token[0] >= " ":
                    self._insert(token)                    # typed as it is; a sequence or control key not known: nothing
            elif key == "enter":
                return self._take()
            elif key == "interrupt":
                if self._pos != len(self._text):
                    self._set(self._text, len(self._text))
                self._write("^C")
                raise KeyboardInterrupt
            elif key == "eof":
                if not self._text:
                    raise EOFError
                if self._pos < len(self._text):
                    self._set(self._text[:self._pos] + self._text[self._pos + 1:], self._pos)
            elif key == "backspace" and self._pos:
                self._set(self._text[:self._pos - 1] + self._text[self._pos:], self._pos - 1)
            elif key == "delete" and self._pos < len(self._text):
                self._set(self._text[:self._pos] + self._text[self._pos + 1:], self._pos)
            elif key == "left" and self._pos:
                self._set(self._text, self._pos - 1)
            elif key == "right" and self._pos < len(self._text):
                self._set(self._text, self._pos + 1)
            elif key == "home":
                self._set(self._text, 0)
            elif key == "end":
                self._set(self._text, len(self._text))
            elif key in ("word-left", "kill-word"):
                start = self._pos
                while start and self._text[start - 1] == " ":
                    start -= 1
                while start and self._text[start - 1] != " ":
                    start -= 1
                if key == "word-left":
                    self._set(self._text, start)
                else:
                    self._set(self._text[:start] + self._text[self._pos:], start)
            elif key == "word-right":
                end = self._pos
                while end < len(self._text) and self._text[end] == " ":
                    end += 1
                while end < len(self._text) and self._text[end] != " ":
                    end += 1
                self._set(self._text, end)
            elif key == "kill-start":
                self._set(self._text[self._pos:], 0)
            elif key == "kill-end":
                self._set(self._text[:self._pos], self._pos)
            elif key == "clear":
                self._write("\x1b[H\x1b[2J")
                self._row = 0
                self._redraw()
            elif key in ("up", "down") and self.history:
                if browsing == len(self.history):
                    kept = self._text
                browsing = max(0, browsing - 1) if key == "up" else min(len(self.history), browsing + 1)
                text = kept if browsing == len(self.history) else self.history[browsing]
                self._set(text, len(text))


_reader = LineReader()


def _read_line(prompt: str) -> str:
    """The technician's next line (`LineReader`): Ctrl+C raises KeyboardInterrupt, as a SIGINT
    from elsewhere does; nothing is being sent while it waits."""
    signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        return _reader.read_line(prompt)
    finally:
        signal.signal(signal.SIGINT, _interrupt)


# What MIT Kerberos says when it fails, and what a technician can do about it. Each was seen
# against the lab's Samba AD domain (Nov 2026); the messages come from gssapi and krb5.
_KERBEROS = (
    ("Cannot find KDC for realm", "this computer can't find a domain controller (KDC) for the realm. Kerberos "
     "finds it through DNS (_kerberos._udp.<realm>), so this computer must use the domain's DNS (on its network or "
     "over the VPN), or /etc/krb5.conf must name the KDC under [realms]. The realm is the domain in capitals."),
    ("Preauthentication failed", "the domain refused the password."),
    ("Server not found in Kerberos database", "the domain has no service of that name: connect by the computer's "
     "full DNS name as the domain knows it (e.g. fs01.corp.example.com), not an address or another alias."),
    ("not found in Kerberos database", "the domain has no such user (check the name; Kerberos takes it as "
     "user@REALM, the realm being the domain in capitals)."),
    ("Clock skew too great", "this computer's clock and the domain's differ by more than five minutes."),
    ("Client's credentials have been revoked", "the domain refused this account (disabled or locked out)."),
    ("Password has expired", "the account's password has expired: change it first."),
)


def _connection_problem(e: Exception, auth: str, ssl: bool = True) -> str:
    text = str(e)
    if isinstance(e, ImportError) or "requires the Python gssapi library" in text:
        if "libgssapi_krb5" in text:
            return (f"{auth.capitalize()} authentication needs MIT Kerberos' libgssapi_krb5 on this computer "
                    "(libgssapi-krb5-2 on Debian and Ubuntu, krb5-libs on Fedora, krb5 on Arch). Use NTLM without it.")
        if "gssapi" in text.lower():
            return (f"{auth.capitalize()} authentication needs the Python gssapi package, which this installation "
                    "doesn't have (the AppImage does; from source: pip install 'datoolkit[kerberos]', with MIT krb5's "
                    "headers to build it). Use NTLM or Negotiate, which uses NTLM without it.")
    if auth in ("kerberos", "negotiate"):
        for needle, meaning in _KERBEROS:
            if needle in text:
                return f"Kerberos: {meaning} ({needle})"
    text = f"{type(e).__name__}: {e}"
    if auth == "basic" and type(e).__name__ == "AuthenticationError":
        # Windows turns Basic away without saying why, which reads like a wrong password
        text += (". Besides a wrong password, this is what Windows answers when it doesn't accept Basic: it is off by "
                 "default (winrm/config/service/auth Basic)" + ("" if ssl else ", and over HTTP it also needs "
                 "AllowUnencrypted") + ". NTLM needs neither.")
    return text


def current_location(pool) -> str:
    from pypsrp.powershell import PowerShell

    try:
        ps = PowerShell(pool)
        ps.add_script("(Get-Location).Path")
        out = ps.invoke()
        return str(out[0]) if out else ""
    except Exception:  # noqa: BLE001
        return ""


def pin_certificate(wsman, sha256: str) -> None:
    """Every TLS connection pypsrp opens must present the certificate with this SHA-256: urllib3
    compares it before a byte of the login is sent. The engine checked the pin on a connection
    of its own first, which can't vouch for these (one let through, the next intercepted).
    Added to pypsrp's own adapter, which also controls when new connections may be made."""
    transport = wsman.transport
    build = transport._build_session

    def pinned_session():
        session = build()
        adapter = session.get_adapter("https://")
        adapter.poolmanager.connection_pool_kw["assert_fingerprint"] = sha256
        through_proxy = adapter.proxy_manager_for

        def proxy_manager_for(proxy, **kwargs):     # an https_proxy from the environment
            return through_proxy(proxy, **{**kwargs, "assert_fingerprint": sha256})
        adapter.proxy_manager_for = proxy_manager_for
        return session
    transport._build_session = pinned_session


def connection(cfg: dict, password: str):
    """pypsrp's WSMan for these settings, not yet connected.

    A host on this machine or its own network (llm/netguard.py's list: loopback, the private
    ranges, link-local, .local) is never reached through a proxy from the environment: with
    HTTP_PROXY set, as on a desktop behind one, requests sent the whole exchange there, and for
    Basic over plain HTTP that is the password, to a machine the host's "local network only"
    rule never meant. Any other host keeps the environment's proxy, as before."""
    from pypsrp.wsman import WSMan

    from datoolkit.llm import netguard

    host, ssl, auth = cfg["host"], bool(cfg.get("ssl", True)), cfg.get("auth", "negotiate")
    # Basic over plain HTTP (only with the host's "Allow Basic over plain HTTP" tick, on the
    # local network: winrm.problem) has no message encryption, which pypsrp otherwise insists on
    return WSMan(host, port=cfg.get("port") or (5986 if ssl else 5985), username=cfg.get("user") or None,
                 password=password, ssl=ssl, auth=auth, cert_validation=bool(cfg.get("cert_validation", True)),
                 encryption="never" if not ssl and auth == "basic" else "auto",
                 operation_timeout=20, read_timeout=30, no_proxy=netguard.is_local(host))


def main() -> int:
    from datoolkit import coredumps

    coredumps.no_core_dumps()          # it holds the password: never to a core file
    from pypsrp.powershell import RunspacePool

    from datoolkit.sessions.askpass import AUTHENTICATED, FAILED, REFUSED

    cfg = json.loads(os.environ["DATOOLKIT_PSRP"])
    host = cfg["host"]
    ssl = bool(cfg.get("ssl", True))
    port = cfg.get("port") or (5986 if ssl else 5985)
    password = _password(cfg)
    if password is None:
        print(f"{RED}No password provided.{RESET}")
        return 1

    print(f"{DIM}Connecting to {host}:{port} over {'HTTPS' if ssl else 'HTTP'} ({cfg.get('auth', 'negotiate')})...{RESET}")
    signal.signal(signal.SIGINT, signal.default_int_handler)
    connected = False
    try:
        wsman = connection(cfg, password)
        if ssl and cfg.get("pin"):
            pin_certificate(wsman, cfg["pin"])
        elif ssl and not cfg.get("cert_validation", True):
            print(f"{RED}No pinned certificate to check this connection against: not connecting.{RESET}")
            return 1
        with wsman, RunspacePool(wsman) as pool:
            del password
            connected = True
            _report(AUTHENTICATED)
            # from here on the server is never cut off mid-request (see the module docstring)
            signal.signal(signal.SIGINT, _interrupt)
            print("Connected. Type PowerShell commands (single line). 'exit' to disconnect.\n")
            while True:
                loc = current_location(pool)
                try:
                    line = _read_line(f"[{host}]: PS {loc}> ")
                except KeyboardInterrupt:
                    print()
                    continue
                except EOFError:
                    print()
                    break
                if not line.strip():
                    continue
                if line.strip().lower() in ("exit", "exit-pssession", "quit"):
                    break
                try:
                    run_command(pool, line)
                except Exception as e:  # noqa: BLE001
                    print(f"{RED}{type(e).__name__}: {e}{RESET}")
    except KeyboardInterrupt:          # while connecting
        return 130
    except Exception as e:  # noqa: BLE001
        print(f"{RED}Connection failed: {_connection_problem(e, cfg.get('auth', 'negotiate'), ssl)}{RESET}")
        if not connected:
            said = _report(REFUSED if _refused(e) else FAILED)
            if said:
                print(f"{YELLOW}{said}{RESET}")
        return 1
    print("Disconnected.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
