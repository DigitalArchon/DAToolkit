"""A diagnostic case: sensitivity level, audit log and exports."""

from __future__ import annotations

import fcntl
import itertools
import json
import os
import re
import shutil
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import __version__
from .config import data_dir, private_dir, write_atomic
from .offloop import InOrder, LatestWriter

SENSITIVITIES = ("open", "confidential", "sovereign")
# The file in a case's directory that the DA Toolkit which has the case open holds a lock on
# (Case.lock), and what the copy of state.json as it was before the last save is called
# (Case.load_backup).
LOCK_NAME = ".lock"
BACKUP_SUFFIX = ".bak"
# How long a line of the case's logs is waited for, on the event loop (Case.log, Case.writes): a
# disk that answers has written it by then; past that, the app goes on and it is written when the
# case's folder answers
LOG_WAIT_SECONDS = 1.0
_writes_made = threading.Lock()         # Case.writes, made once per case
# Case.state_writer: one writer to each case folder, whichever Case object stands for it
_state_writers: dict[str, LatestWriter] = {}
# The shapes a case's files are in: case.json's "format", state.json's "version". A case whose file
# has a higher number was saved by a newer DA Toolkit and isn't opened, edited or moved to another
# client here (FromNewer): each rewrites the file with what this version knows, and until Dec 2026
# what only the newer one kept was lost that way. case.json without one is format 1, state.json
# without one is read as version 2 is. Raise them whenever what is saved changes shape:
# tests/test_file_formats.py fails until they are.
CASE_FORMAT = 1
STATE_FORMAT = 2
# what a technician is told of such a case
FROM_NEWER = ("This case was saved by a newer DA Toolkit, which keeps more in it than this one knows about: open it "
              "there. Opened here, its next save would lose what only the newer one keeps.")


class FromNewer(ValueError):
    """A case file was saved by a newer DA Toolkit (its format number is higher than this one
    writes): it is not written here."""

    def __init__(self, message: str = FROM_NEWER):
        super().__init__(message)


def _check_format(value, current: int, name: str) -> None:
    """Raise FromNewer when a file's format number says a newer DA Toolkit wrote it; a missing
    one is today's (or older)."""
    if value is None:
        return
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError(f"{name}'s format ({value!r}) isn't one DA Toolkit has written")
    if value > current:
        raise FromNewer()


class CaseInUse(Exception):
    """The case is open in another DA Toolkit that is running: it holds the case's lock."""

    def __init__(self, message: str = "This case is open in another DA Toolkit."):
        super().__init__(message)


def utf8(text: str) -> bytes:
    """`text` as UTF-8. A surrogate has no UTF-8 form: a pair (a reply streamed in pieces can
    split one) is joined, a lone one (half an emoji pasted) becomes U+FFFD. Raising instead
    lost the write, and with the text still in the case, every later save of it."""
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:
        return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace").encode("utf-8")


def clean_text(text: str) -> str:
    """`text` with its surrogates mended as utf8() does."""
    return utf8(text).decode("utf-8")


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-")[:40] or "case"


@dataclass
class Case:
    name: str
    sensitivity: str
    notes: str = ""
    id: str = ""
    dir: Path = field(default_factory=Path)
    started: str = ""
    # the client (customer) the case is for, one of the config's client list; "" for none
    client: str = ""
    # feed the AI runbooks from this client's earlier cases (of the same or a lower sensitivity)
    history: bool = False
    # how many entries the chat of its saved state has, kept in case.json so that listing the
    # cases doesn't read every state.json; None for a case written before Nov 2026 (list_all
    # counts those, once)
    messages: int | None = field(default=None, compare=False)
    _lock_fd: int | None = field(default=None, init=False, repr=False, compare=False)
    _writes: InOrder | None = field(default=None, init=False, repr=False, compare=False)
    # saved by a newer DA Toolkit, and loaded only to be read (load's newer_ok): never written here
    _newer: bool = field(default=False, init=False, repr=False, compare=False)

    @classmethod
    def create(cls, name: str, sensitivity: str, notes: str = "", root: Path | None = None,
               client: str = "", history: bool = False) -> "Case":
        if sensitivity not in SENSITIVITIES:
            raise ValueError(f"Unknown sensitivity {sensitivity}")
        now = datetime.now()
        base = root or data_dir() / "cases"
        case_id = stem = f"{now:%Y%m%d-%H%M%S}-{_slug(name)}"
        n = 1
        while (base / case_id).exists():     # the same name in the same second: never another case's folder
            n += 1
            case_id = f"{stem}-{n}"
        private_dir(base / case_id)
        # named as load() names it (_case_dir: the cases folder's real path), so the Case made here and one
        # loaded later for the same folder share its writer (state_writer), a cases folder linked elsewhere too
        d = base.resolve() / case_id
        case = cls(name=name, sensitivity=sensitivity, notes=notes, id=case_id, dir=d,
                   started=now.isoformat(timespec="seconds"), client=client, history=bool(history), messages=0)
        # with the version that started it (and case_resumed with each that opens it), for a bug report
        case.log("case_started", name=name, sensitivity=sensitivity, notes=notes, client=client, history=bool(history),
                 version=__version__)
        case.write_meta()
        return case

    @classmethod
    def load(cls, case_id: str, root: Path | None = None, newer_ok: bool = False) -> "Case":
        """Reopen a case directory written by create(). Raises FromNewer for a case a newer DA
        Toolkit saved (its case.json's format), unless `newer_ok`: then it is only to be read
        from (what it is, for a baseline's origin), and write_meta refuses."""
        d = _case_dir(case_id, root)
        meta = _read_meta(d)
        try:
            _check_format(meta.get("format"), CASE_FORMAT, "case.json")
            newer = False
        except FromNewer:
            if not newer_ok:
                raise
            newer = True
        case = cls(name=meta["name"], sensitivity=meta["sensitivity"], notes=meta.get("notes", ""),
                   id=case_id, dir=d, started=meta.get("started", ""), client=meta.get("client", ""),
                   history=bool(meta.get("history", False)), messages=_count(meta.get("messages")))
        case._newer = newer
        return case

    # ------------------------------------------------------------ one DA Toolkit at a time

    InUse = CaseInUse

    @property
    def is_held(self) -> bool:
        return self._lock_fd is not None

    def lock(self) -> None:
        """Hold the case for this DA Toolkit, until unlock(): an advisory lock (flock) on a file
        in its directory, which the system drops by itself if the app dies. Raises CaseInUse
        when another DA Toolkit that is running holds it. Two of them with one case open each
        wrote its whole state.json from their own memory, so the one that saved last wiped the
        other's conversation. Where no lock can be had (a file system without them, a directory
        that can't be written), the case is used without one, as before Nov 2026."""
        if self._lock_fd is None:
            self._lock_fd = _lock_dir(self.dir)
            _sweep(self.dir)

    def unlock(self) -> None:
        fd, self._lock_fd = self._lock_fd, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def take_lock_from(self, other: "Case") -> None:
        """Hold the lock that `other` holds, which is this same case as this DA Toolkit had it
        open: for a case opened again while it is open."""
        self.unlock()
        self._lock_fd, other._lock_fd = other._lock_fd, None

    @contextmanager
    def held(self):
        """The case held (lock) while something is written into it, and let go after unless it
        was held already. Raises CaseInUse."""
        was_held = self.is_held
        self.lock()
        try:
            yield self
        finally:
            if not was_held:
                self.unlock()

    def __del__(self):
        fd = getattr(self, "_lock_fd", None)
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    @staticmethod
    def list_all(root: Path | None = None) -> list[dict]:
        """Summaries of every case on disk, newest first. How many messages each has comes from
        its case.json (save_state keeps it there); until Nov 2026 every state.json was parsed
        for it, photos and all, each time the list was shown. A case saved before then is
        counted from its state.json once, and the count written into its case.json."""
        base = root or data_dir() / "cases"
        out = []
        if not base.is_dir():
            return out
        for d in base.iterdir():
            if not d.is_dir():
                continue
            meta = _read_meta(d)
            if meta is None:
                continue
            state = d / "state.json"
            summary = {"id": d.name, "name": meta["name"], "sensitivity": meta["sensitivity"],
                       "notes": meta.get("notes", ""), "started": meta.get("started", ""),
                       "client": meta.get("client", ""), "history": bool(meta.get("history", False)),
                       "resumable": state.exists(), "messages": _count(meta.get("messages"))}
            if summary["messages"] is None:
                summary["messages"] = _count_messages(d)
                _note_messages(d, summary["messages"])
            out.append(summary)
        out.sort(key=lambda c: c["id"], reverse=True)
        return out

    @staticmethod
    def delete(case_id: str, root: Path | None = None, go_on=lambda: True) -> bool:
        """Remove a case directory and everything in it. Raises CaseInUse when another DA
        Toolkit has the case open: its sessions are writing into it. `go_on()` is asked once the
        case is held, before anything is removed: False, and nothing is (whoever asked has stopped
        waiting for a folder that was slow to answer). Whether it was removed."""
        d = _case_dir(case_id, root)
        fd = _lock_dir(d)
        try:
            if not go_on():
                return False
            shutil.rmtree(d)
            return True
        finally:
            if fd is not None:
                os.close(fd)

    def edit(self, name: str, notes: str, sensitivity: str | None = None, client: str | None = None,
             history: bool | None = None, write: bool = True) -> bool:
        """Rename the case, replace its notes, raise its sensitivity, and change its client and
        whether that client's history is used (None: unchanged). Sensitivity only goes up: what
        was sent under the old level has been sent, and a lower level would allow more models to
        see the conversation so far. The directory keeps its original id. Whether anything
        changed; with `write` False case.json is left to the caller (write_meta)."""
        sensitivity = sensitivity or self.sensitivity
        if sensitivity not in SENSITIVITIES:
            raise ValueError(f"Unknown sensitivity {sensitivity}")
        if SENSITIVITIES.index(sensitivity) < SENSITIVITIES.index(self.sensitivity):
            raise ValueError(f"A case's sensitivity can only be raised, not lowered from {self.sensitivity}")
        client = self.client if client is None else client
        history = self.history if history is None else bool(history)
        if (name, notes, sensitivity, client, history) == (self.name, self.notes, self.sensitivity, self.client, self.history):
            return False
        self.log("case_edited", name=name, notes=notes, sensitivity=sensitivity, client=client, history=history,
                 old_name=self.name, old_notes=self.notes, old_sensitivity=self.sensitivity, old_client=self.client,
                 old_history=self.history)
        self.name, self.notes, self.sensitivity, self.client, self.history = name, notes, sensitivity, client, history
        if write:
            self.write_meta()
        return True

    def set_client(self, client: str, write: bool = True) -> bool:
        """The client was renamed or deleted in the config: follow it. Whether it changed; with
        `write` False case.json is left to the caller (write_meta)."""
        if client == self.client:
            return False
        self.log("client_changed", client=client, old_client=self.client)
        self.client = client
        if write:
            self.write_meta()
        return True

    def write_meta(self) -> None:
        if self._newer:
            raise FromNewer()
        _write_json(self.dir / "case.json", {"format": CASE_FORMAT, "name": self.name, "sensitivity": self.sensitivity,
                                             "notes": self.notes, "started": self.started,
                                             "client": self.client, "history": self.history,
                                             **({} if self.messages is None else {"messages": self.messages})})

    def save_state(self, conv: list[dict], chat: list[dict], queue: list[dict],
                   hypotheses: list[dict] | None = None, compactions: list[dict] | None = None,
                   last_usage: dict | None = None, similar: list[dict] | None = None) -> None:
        """Persist everything needed to resume the case later. `similar`: the past cases whose
        runbooks are in its AI's context (id, score, matched terms; search.reload_hits). The
        state.json before this one is kept as state.json.bak (load_backup), and the number of
        messages goes into case.json when it has changed (list_all)."""
        self.write_state(self.state_bytes(conv, chat, queue, hypotheses, compactions, last_usage, similar), len(chat))

    @staticmethod
    def state_bytes(conv: list[dict], chat: list[dict], queue: list[dict], hypotheses: list[dict] | None = None,
                    compactions: list[dict] | None = None, last_usage: dict | None = None,
                    similar: list[dict] | None = None) -> bytes:
        """state.json's bytes for what is in memory now (save_state: made where that is, the event loop)."""
        return _json_bytes({"version": STATE_FORMAT, "conv": conv, "chat": chat, "queue": queue, "hypotheses": hypotheses or [],
                            "compactions": compactions or [], "last_usage": last_usage, "similar": similar or []})

    def write_state(self, raw: bytes, messages: int) -> None:
        """state.json as `raw` (state_bytes), its number of messages into case.json when it has changed:
        only files, so it may be written on a thread of its own (Engine._persist)."""
        _write_raw_state(self.dir / "state.json", raw)
        if self.messages != messages:
            self.messages = messages
            self.write_meta()

    def load_state(self) -> dict | None:
        """The saved state, None when there is none. Raises ValueError when state.json isn't one."""
        path = self.dir / "state.json"
        if not path.exists():
            return None
        return _read_state(path)

    def has_backup(self) -> bool:
        return (self.dir / f"state.json{BACKUP_SUFFIX}").exists()

    def load_backup(self) -> dict | None:
        """The state as it was saved one time before the last (state.json.bak), for when
        state.json can't be read; None when there is none. Raises ValueError like load_state."""
        path = self.dir / f"state.json{BACKUP_SUFFIX}"
        if not path.exists():
            return None
        return _read_state(path)

    def set_state_aside(self) -> str:
        """Move a state.json that can't be read out of the way (state.json.damaged-<time>), so
        the next save doesn't keep it as the backup in place of the one that can. Returns its
        new name, "" when there was none to move."""
        path = self.dir / "state.json"
        kept = path.with_name(f"{path.name}.damaged-{time.strftime('%Y%m%d-%H%M%S')}")
        try:
            path.replace(kept)
        except OSError:
            return ""
        return kept.name

    def save_draft(self, text: str, images: list[str], seq: int | None = None) -> None:
        """The chat box's message not sent yet and the photos attached to it (draft.json).
        Saves of one case land in the order they were asked for: the page saves as the
        technician types, each save on a thread of its own, and one with photos takes long
        enough to be overtaken by the next. Until Nov 2026 the older one could finish last and
        put back photos just removed, and both wrote one draft.tmp. Each save takes a number as
        it begins, and one that finds a later number already written does nothing. `seq`: its
        number, taken where it was asked for (next_draft_seq), when that isn't here."""
        seq = next(_draft_seq) if seq is None else seq
        path = self.dir / "draft.json"
        data = _json_bytes({"text": text, "images": images}) if text.strip() or images else None
        with _drafts_guard:
            order = _drafts.setdefault(str(self.dir), _DraftOrder())
        with order.lock:
            if seq < order.landed:
                return
            if data is None:
                path.unlink(missing_ok=True)
            else:
                write_atomic(path, data)
            order.landed = seq

    def load_draft(self) -> dict:
        try:
            data = json.loads((self.dir / "draft.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"text": "", "images": []}
        images = data.get("images") if isinstance(data.get("images"), list) else []
        return {"text": str(data.get("text") or ""), "images": [i for i in images if isinstance(i, str)]}

    def patch_chat_entry(self, index: int, expect: dict, **fields) -> bool:
        """Set `fields` on one chat entry of the saved state, if it still holds `expect`: a
        result that arrived after the case was closed. Returns whether it did. Not while
        another DA Toolkit has the case open: its own state is the one it saves."""
        try:
            with self.held():
                state = self.load_state()
                chat = (state or {}).get("chat")
                if not isinstance(chat, list) or not 0 <= index < len(chat) or not isinstance(chat[index], dict):
                    return False
                if any(chat[index].get(k) != v for k, v in expect.items()):
                    return False
                chat[index].update(fields)
                _write_state(self.dir / "state.json", state)
                return True
        except CaseInUse:
            return False

    @property
    def writes(self) -> InOrder:
        """The appends to the case's logs (events.jsonl, requests.jsonl), made in turn on a thread
        of their own (offloop.InOrder): the case's folder may be on a share that has gone, and
        an append there held up the event loop, the window and every terminal with it, for as
        long as the share did (until Nov 2026)."""
        with _writes_made:
            if self._writes is None:
                self._writes = InOrder("datoolkit-case-log")
            return self._writes

    @property
    def state_writer(self) -> LatestWriter:
        """The writer of the case's state.json (Engine._persist): one to each case folder, so a
        save of one case is never dropped for another's, and a case opened again (a Case of its
        own for the same folder) writes after what it still had waiting."""
        with _writes_made:
            writer = _state_writers.get(str(self.dir))
            if writer is None:
                writer = _state_writers[str(self.dir)] = LatestWriter("datoolkit-case-state")
            return writer

    def log(self, event: str, **data) -> None:
        """One line of the case's audit log, events.jsonl: written when this returns on a disk
        that answers; past LOG_WAIT_SECONDS (a folder that doesn't), when the folder answers."""
        rec = {"ts": time.time(), "event": event, **data}
        line = utf8(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        path = self.dir / "events.jsonl"

        def append() -> None:
            with path.open("ab") as f:
                f.write(line)
        self.writes.do(append, LOG_WAIT_SECONDS, len(line))

    def transcript_path(self, session_id: str) -> Path:
        """Where a session's terminal transcript is written. Named by the whole id: cut to 40
        characters, as names once were, two sessions to a host with a long name (web01-..., and
        its -2) shared one file, and each one's output read as the other's."""
        return self.dir / f"term-{re.sub(r'[^A-Za-z0-9._-]+', '-', session_id).strip('-') or 'session'}.log"

    def transcript_file(self, session_id: str, names: set[str] | None = None) -> Path:
        """The transcript to read: transcript_path, or the cut name a case from before has. `names`: the
        names in the case folder, read already (the folder isn't looked at then)."""
        path = self.transcript_path(session_id)
        old = self.dir / f"term-{_slug(session_id)}.log"
        if names is not None:
            return old if path.name not in names and old.name in names else path
        return old if not path.exists() and old.exists() else path

    def to_dict(self) -> dict:
        return {"id": self.id, "name": self.name, "sensitivity": self.sensitivity,
                "notes": self.notes, "dir": str(self.dir), "started": self.started,
                "client": self.client, "history": self.history}

    def export_markdown(self, chat: list[dict], queue: list[dict], hypotheses: list[dict] | None = None) -> Path:
        """transcript.md: the conversation and the queue as Markdown. It is opened in viewers
        that fetch what a page embeds, and holds text from the web and from models, so none of
        that text is left able to act as markup of its own: free text is written with its
        images and HTML inert (md_inert), a source's title and address are escaped (_md_link),
        and what a model wrote into a table cell is shown as code. Until Nov 2026 a title with
        "](" in it could point its link elsewhere, and "![](https://…)" in a reply was fetched
        by the viewer, telling that server the transcript had been opened."""
        out = [f"# {md_inert(_line(self.name))}", "",
               f"- Case id: `{self.id}`", f"- Started: {self.started}",
               f"- Sensitivity: {self.sensitivity}"] + ([f"- Client: {md_inert(_line(self.client))}"] if self.client else []) + [""]
        if self.notes:
            out += ["## Notes", "", md_inert(self.notes), ""]
        out += ["## Conversation", ""]
        for entry in chat:
            kind = entry.get("kind")
            if kind == "user":
                out += ["### Technician", ""]
                if entry.get("text"):
                    out += [md_inert(entry["text"]), ""]
                for r in entry.get("results", []):
                    # a command of several lines in a block of its own: a blank line in it would
                    # end the paragraph, and an inline span with it
                    several = "\n" in r["command"].strip()
                    out += [f"**#{r['num']} {r['status'].upper()}** on {inline_code(_line(r['session_id']))}:"
                            + ("" if several else f" {inline_code(r['command'].strip())}"), ""]
                    if several:
                        out += [fence(r["command"]), ""]
                    if r.get("note"):
                        out += [f"> Note: {inline_code(_line(r['note']))}", ""]
                    if r.get("text"):
                        out += [fence(r["text"]), ""]
                for s in entry.get("snippets", []):
                    out += [f"Terminal excerpt from {inline_code(_line(s['session_id']))}:", "", fence(s["text"]), ""]
                for img in entry.get("images", []):
                    out += [f"![photo]({img})", ""]
            elif kind == "assistant":
                out += [f"### AI ({md_inert(_line(entry.get('model', '')))}, {entry.get('tier', '')})", "",
                        md_inert(entry.get("text", "")), ""]
                if entry.get("citations"):     # Anthropic's search: the sources go with the text
                    out += ["Sources: " + " · ".join(_md_link(c.get("title"), c.get("url")) for c in entry["citations"]), ""]
                for q in entry.get("questions", []):
                    opts = f" ({' / '.join(md_inert(_line(o)) for o in q['options'])})" if q.get("options") else ""
                    out += [f"> **Question:** {md_inert(_line(q['question']))}{opts}", ""]
                if entry.get("proposals"):
                    out += ["Proposed: " + ", ".join(f"#{n}" for n in entry["proposals"]), ""]
            elif kind == "note":
                out += [f"_{md_inert(_line(entry.get('text', '')))}_", ""]
        if hypotheses:
            out += ["## Hypotheses", ""]
            for hyp in hypotheses:
                mark = f" ({hyp['tech_mark']} by technician)" if hyp.get("tech_mark") else ""
                out.append(f"- **{hyp.get('id')}** {md_inert(_line(hyp.get('text')))} — {hyp.get('confidence', 0):.2f}, "
                           f"{hyp.get('status')}{mark}")
            out.append("")
        out += ["## Command queue", "", "| # | Session | Command | Risk | Status | Rollback | Note |", "|---|---|---|---|---|---|---|"]
        for q in queue:
            out.append(f"| {q['num']} | {_cell(md_inert(str(q['session_id'])))} | {inline_code(_cell(q['command']))} | {q['risk']} "
                       f"| {q['status']} | {_code_cell(q.get('rollback'))} | {_code_cell(q.get('note'))} |")
        path = self.dir / "transcript.md"
        write_atomic(path, utf8("\n".join(out) + "\n"))
        return path


def _json_bytes(data: dict) -> bytes:
    return utf8(json.dumps(data, ensure_ascii=False, default=str))


def _write_json(path: Path, data: dict) -> None:
    """`data` as the JSON file `path`, whole and on the disk or not at all (config.write_atomic)."""
    write_atomic(path, _json_bytes(data))


def _write_state(path: Path, data: dict) -> None:
    """state.json, with the one it replaces kept beside it as state.json.bak: a state.json that
    can't be read made its case unopenable, and the conversation in it was lost."""
    _write_raw_state(path, _json_bytes(data))


def _write_raw_state(path: Path, raw: bytes) -> None:
    _keep_previous(path)
    write_atomic(path, raw)


def _keep_previous(path: Path) -> None:
    """The file as it is now, kept as <name>.bak: a second name for the same data (a hard
    link), so nothing is copied and at no moment is either name missing; copied where the file
    system has no hard links. One that isn't a whole JSON object (cut short, emptied) is not
    kept: the backup that is there stays, the last state that could be read."""
    try:
        with path.open("rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(0)
            first = f.read(1)
            f.seek(max(0, size - 64))
            last = f.read().rstrip()[-1:]
    except OSError:
        return
    if first != b"{" or last != b"}":
        return
    bak = path.with_name(path.name + BACKUP_SUFFIX)
    tmp = bak.with_name(f".{bak.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.unlink(missing_ok=True)
        try:
            os.link(path, tmp)
        except OSError:
            shutil.copyfile(path, tmp)
        os.replace(tmp, bak)
    except OSError:
        tmp.unlink(missing_ok=True)      # no backup this time: the save itself goes on


def _read_state(path: Path) -> dict:
    """A state.json (or its backup). Raises FromNewer for one a newer DA Toolkit saved, ValueError
    for one that isn't a case's state."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} doesn't hold a case's state")
    _check_format(data.get("version"), STATE_FORMAT, path.name)
    return data


class _DraftOrder:
    """One case's draft saves: the lock they are written under, and the number of the latest
    one written (Case.save_draft)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.landed = 0


_draft_seq = itertools.count(1)
_drafts: dict[str, _DraftOrder] = {}       # case directory -> its draft saves
_drafts_guard = threading.Lock()
_draft_writers: dict[str, LatestWriter] = {}


def next_draft_seq() -> int:
    """The number of a draft save (Case.save_draft), taken in the order the saves were asked for."""
    return next(_draft_seq)


def draft_writer(folder: Path) -> LatestWriter:
    """The writer of the drafts of the case in `folder` (Engine.keep_draft): one to each case, so the
    saves of one case's draft are made in turn, the newest of those waiting, and its reads after them.
    Keyed by the folder as named, which needs nothing of the disk."""
    with _drafts_guard:
        writer = _draft_writers.get(str(folder))
        if writer is None:
            writer = _draft_writers[str(folder)] = LatestWriter("datoolkit-case-draft")
        return writer


def _lock_dir(d: Path) -> int | None:
    """A lock on the case directory `d`, as the file descriptor that holds it (closing it lets
    go, and so does the end of the process, however it ends). Raises CaseInUse when another
    holder has it; None when no lock can be had here."""
    try:
        fd = os.open(d / LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise CaseInUse() from None
    except OSError:
        os.close(fd)
        return None
    return fd


def _sweep(d: Path) -> None:
    """Remove what a save that never finished left in the case directory (the app was killed
    while writing): temporary files, each named for one save alone, that nothing will ever
    rename or reuse. Only ones an hour old: a draft save may be writing its own right now."""
    try:
        old = time.time() - 3600
        for f in d.iterdir():
            if f.name.endswith(".tmp") and f.is_file() and not f.is_symlink() and f.stat().st_mtime < old:
                f.unlink(missing_ok=True)
    except OSError:
        pass


def _count(value) -> int | None:
    """A message count as case.json has it, None when it has none."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _count_messages(d: Path) -> int:
    """How many chat entries the saved state has, read from state.json itself: for a case whose
    case.json doesn't say."""
    try:
        chat = json.loads((d / "state.json").read_text(encoding="utf-8")).get("chat", [])
        return len(chat) if isinstance(chat, list) else 0
    except (OSError, ValueError, AttributeError):
        return 0


def _note_messages(d: Path, messages: int) -> None:
    """Write the count into a case.json that has none, so the next listing needn't read
    state.json. Under the case's lock, and into case.json as it is then: a DA Toolkit that has
    the case open writes its own, and what it has written since is not put back."""
    try:
        fd = _lock_dir(d)
    except CaseInUse:
        return
    try:
        meta = json.loads((d / "case.json").read_text(encoding="utf-8"))
        if isinstance(meta, dict) and _count(meta.get("messages")) is None:
            _write_json(d / "case.json", {**meta, "messages": messages})
    except (OSError, ValueError):
        pass
    finally:
        if fd is not None:
            os.close(fd)


def _case_dir(case_id: str, root: Path | None = None) -> Path:
    """The directory of a case. Only a direct child of the cases directory that is a case (has
    case.json or a case_started event) counts: no paths, no symlinks."""
    base = (root or data_dir() / "cases").resolve()
    if not re.fullmatch(r"[\w.-]+", case_id) or case_id in (".", ".."):
        raise ValueError(f"Bad case id {case_id!r}")
    d = base / case_id
    if d.is_symlink() or not d.is_dir() or d.resolve().parent != base or _read_meta(d) is None:
        raise FileNotFoundError(f"No case {case_id}")
    return d


def _read_meta(d: Path) -> dict | None:
    """case.json, or the case_started event of a case written before case.json existed, with
    its name and sensitivity always there (one damaged file mustn't break the case list): a
    sensitivity that can't be read is taken as the strictest."""
    meta = _read_meta_raw(d)
    if meta is None:
        return None
    meta = dict(meta)
    meta["name"] = str(meta.get("name") or d.name)
    if meta.get("sensitivity") not in SENSITIVITIES:
        meta["sensitivity"] = SENSITIVITIES[-1]
    return meta


def _read_meta_raw(d: Path) -> dict | None:
    """case.json; failing that (none, or damaged), what the audit log says the case is now
    (_meta_from_log), which is written back as its case.json. A case.json that is there but
    can't be read, beside a log that can't say either, is still a case: at the strictest
    sensitivity, under its directory's name."""
    damaged = False
    try:
        data = json.loads((d / "case.json").read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
        damaged = True
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        damaged = True
    meta = _meta_from_log(d)
    if meta is None:
        return {"name": d.name, "sensitivity": SENSITIVITIES[-1]} if damaged else None
    meta["messages"] = _count_messages(d)
    try:
        fd = _lock_dir(d)
    except CaseInUse:
        return meta                 # open in another DA Toolkit, which writes its own case.json
    try:
        _write_json(d / "case.json", meta)
    except OSError:
        pass
    finally:
        if fd is not None:
            os.close(fd)
    return meta


def _meta_from_log(d: Path) -> dict | None:
    """What a case is, read from its whole audit log; None when the log doesn't begin with a
    case_started event (not a case, or its log can't be read). The name, notes, client and
    history flag are the latest any event set. The sensitivity is the highest any case_started
    or case_edited event recorded, and the strictest there is when one of them names none that
    is known or a line of the log can't be read: that line may have been the one that raised
    it. Until Nov 2026 only the first event was read, so a case raised to Sovereign whose
    case.json was lost came back as Open, and could be sent to any model."""
    try:
        with (d / "events.jsonl").open("rb") as f:
            lines = [line for line in f if line.strip()]
        first = json.loads(lines[0]) if lines else None
    except (OSError, ValueError):
        return None
    if not isinstance(first, dict) or first.get("event") != "case_started":
        return None
    started = datetime.fromtimestamp(first["ts"]).isoformat(timespec="seconds") if isinstance(first.get("ts"), (int, float)) else ""
    meta = {"format": CASE_FORMAT, "name": d.name, "notes": "", "started": started, "client": "", "history": False}
    strictest = len(SENSITIVITIES) - 1
    level = 0
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            level = strictest
            continue
        if not isinstance(rec, dict):
            continue
        if rec.get("event") in ("case_started", "case_edited"):
            for key in ("name", "notes", "client"):
                if isinstance(rec.get(key), str):
                    meta[key] = rec[key]
            if "history" in rec:
                meta["history"] = bool(rec["history"])
            said = rec.get("sensitivity")
            level = max(level, SENSITIVITIES.index(said) if said in SENSITIVITIES else strictest)
        elif rec.get("event") == "client_changed" and isinstance(rec.get("client"), str):
            meta["client"] = rec["client"]
    meta["sensitivity"] = SENSITIVITIES[level]
    return meta


def inline_code(text: str) -> str:
    """`text` as inline code, with a delimiter longer than any backtick run inside: PowerShell
    escapes with a backtick, and `"`n"` ended a one-backtick span early."""
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{'`' * (longest + 1)}{pad}{text}{pad}{'`' * (longest + 1)}"


def _cell(text: str) -> str:
    """Text for a Markdown table cell: a | or a line break would end the cell or the row."""
    return str(text or "").replace("|", "\\|").replace("\n", " ")


def _code_cell(text) -> str:
    """A table cell of text a model wrote (an item's rollback, the reason it gave for a
    withdrawal) or a technician typed: shown as code, so no link or image in it is one."""
    return inline_code(_cell(text)) if str(text or "").strip() else ""


def _line(text) -> str:
    """`text` on one line."""
    return " ".join(str(text or "").split())


_FENCE = re.compile(r"( {0,3})(`{3,}|~{3,})(.*)$")
_TICKS = re.compile(r"`+")
_TICKS_OR_TILDES = re.compile(r"`{3,}|~{3,}")
_FENCE_NAMES = re.compile(r"[ \t]*[\w+#.-]*[ \t]*", re.ASCII)     # after an opening fence: nothing, or a language
# What md_inert makes inert in text: an image's "![", escaped, and the "<" that begins an HTML
# tag, a comment or an autolink, written as &lt; (a backslash before it is not enough for a
# viewer of the older Markdown kind, which takes "\<img" for a tag all the same). Any other
# backslash and the character after it are stepped over: escaped already.
_MD_FETCHES = re.compile(r"\\?<(?=[A-Za-z/!?])|\\.|!\[")


def _escaped(m: re.Match) -> str:
    found = m.group()
    return "!\\[" if found == "![" else "&lt;" if found.endswith("<") else found


def _inert_line(line: str) -> str:
    """One line of Markdown text with its images and HTML made inert, outside its code spans. The
    spans are found as CommonMark finds them (a run of backticks, to the next run of the same
    length), and a run with no partner on its own line is escaped: left as it was, it would
    pair with a run on a later line of the paragraph, and what this line took for code there
    would not be code. A span with a "|" in it is not taken for code, nor is one after it up to
    the next "|": were the line a table row, the "|" would end the cell and the span with it,
    and the backticks left over would pair differently."""
    pieces, i, start = [], 0, 0          # (text, is it code)
    while i < len(line):
        if line[i] == "\\":
            i += 2
        elif line[i] == "`":
            run = _TICKS.match(line, i).group()
            close = next((m for m in _TICKS.finditer(line, i + len(run)) if len(m.group()) == len(run)), None)
            pieces.append((line[start:i], False))
            if close:
                pieces.append((line[i:close.end()], True))
                i = close.end()
            else:
                pieces.append(("\\`" * len(run), False))
                i += len(run)
            start = i
        else:
            i += 1
    pieces.append((line[start:], False))
    out, unsure = [], False
    for text, code in pieces:
        if code and "|" in text:
            unsure = True
        elif not code and "|" in text:
            out.append(_MD_FETCHES.sub(_escaped, text))
            unsure = False
            continue
        out.append(text if code and not unsure else _MD_FETCHES.sub(_escaped, text))
    return "".join(out)


def md_inert(text) -> str:
    """Markdown from a model or the web, written so that a viewer fetches nothing for it: an
    image ("![alt](https://…)", or by reference) and raw HTML (<img src=…>) are shown as the
    text they are: the "![" is escaped and the "<" written as &lt;. Emphasis, lists, links and
    code stay Markdown, and what is in a fenced block or a code span is left as it is: nothing
    in code is fetched. What counts as code is decided as CommonMark and GitHub's tables decide
    it, and where two readings are possible it is not code: a backslash or an &lt; too many in
    code shown, never an image fetched. So that there is one reading of where each fenced block ends, whether
    it stands in a list item or not, a fence is closed before a line indented less than it
    (which would end the item, and the block with it), a closing fence indented further than
    it is moved back under it, and one still open at the end of the text is closed there: a
    fence left open in one message would turn the next message's fence inside out. And a
    fence opens only on a line that every viewer takes for one, the fence and at most a
    language's name: with more after it (a "|", say) it is a table's header row to one viewer
    and a fence to the next, so its fence is escaped and it opens none."""
    out, fence_open, indent = [], "", 0
    for line in str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        rest = line.lstrip(" \t")
        lead = len(line[:len(line) - len(rest)].expandtabs(4))
        if fence_open and rest and lead < indent:
            out.append(" " * indent + fence_open)
            fence_open = ""
        if fence_open:
            run = _TICKS_OR_TILDES.fullmatch(rest.rstrip(" \t"))
            if run and rest[0] == fence_open[0] and len(run.group()) >= len(fence_open) and lead <= indent + 3:
                out.append(" " * indent + run.group())
                fence_open = ""
            else:
                out.append(line)
            continue
        m = _FENCE.match(line)
        if m and _FENCE_NAMES.fullmatch(m.group(3)):
            fence_open, indent = m.group(2), len(m.group(1))
            out.append(line)
            continue
        if m:
            line = m.group(1) + "".join("\\" + c for c in m.group(2)) + m.group(3)
        out.append(_inert_line(line))
    if fence_open:
        out.append(" " * indent + fence_open)
    return "\n".join(out)


def _md_words(text) -> str:
    """Text from elsewhere (a page's title) as plain words on one line: every character
    Markdown reads as markup is escaped, so a "](" in it can't end the link it is the text of,
    and what HTML reads as markup is written as entities."""
    words = _line(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return re.sub(r"([\\`*_\[\](){}#!|~])", r"\\\1", words)


def _md_link(title, url) -> str:
    """A source as a Markdown link: the title as plain words, the address with every character
    that could end the link's target, or isn't a URL's, percent-encoded. An address that isn't
    http(s) is shown as code, not linked."""
    url = _line(url)
    if not re.match(r"https?://", url, re.I):
        return f"{_md_words(title)} {inline_code(url)}".strip() if url else _md_words(title)
    target = re.sub(r"[^!#$%&'*+,\-./0-9:;=?@A-Z_a-z~\[\]]", lambda m: "".join(f"%{b:02X}" for b in utf8(m.group())), url)
    return f"[{_md_words(title) or _md_words(url)}]({target})"


def fence(text: str, lang: str = "") -> str:
    """Code fence longer than any backtick run inside the text."""
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    ticks = "`" * max(3, longest + 1)
    return f"{ticks}{lang}\n{text}\n{ticks}"
