"""Portable tool cache: vetted CLI binaries the technician can copy to a host.

The cache is a directory of files plus tools.toml with a SHA-256 for each. Nothing here
runs anything: "transfer" produces a command (scp for SSH hosts, a PowerShell
base64-chunk copy for WinRM) that goes through the queue like any other proposal.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import shlex
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path

import tomli_w

from . import disk
from .config import Host, data_dir, private_dir
from .sessions.ssh import ssh_options


def cache_dir() -> Path:
    return data_dir() / "tools"


@dataclass
class Tool:
    name: str
    file: str            # file name inside the cache directory
    sha256: str
    os: str = "windows"  # "windows" | "linux" | "any"
    notes: str = ""      # what it does, where it came from, licence
    run: str = ""        # how to run it once on the host, e.g. "WizTree64.exe /export=C:\\wiztree.csv"
    size: int = 0
    tags: list[str] = field(default_factory=list)


def _manifest_path(root: Path) -> Path:
    return root / "tools.toml"


def load(root: Path | None = None) -> list[Tool]:
    root = root or cache_dir()
    path = _manifest_path(root)
    if not path.exists():
        return []
    with path.open("rb") as f:
        data = tomllib.load(f)
    return [Tool(**{k: v for k, v in t.items() if k in Tool.__dataclass_fields__}) for t in data.get("tool", [])]


def save(tools: list[Tool], root: Path | None = None) -> None:
    root = private_dir(root or cache_dir())
    path = _manifest_path(root)
    tmp = path.with_suffix(".tmp")           # a write cut short leaves the old list, not half of one
    with tmp.open("wb") as f:
        tomli_w.dump({"tool": [asdict(t) for t in tools]}, f)
    tmp.replace(path)


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def add(source: Path, name: str, os_: str, notes: str = "", run: str = "", root: Path | None = None) -> Tool:
    """Copy a file into the cache and record its hash. The file the technician names may be on a
    network share: it is read, copied and hashed in one pass by a Python of its own (disk.copy_in),
    which is let go of when the share stops answering (disk.Gone, an OSError). Until Nov 2026 it
    was looked at, copied and hashed twice on the event loop, which a share that had gone held up
    for good."""
    root = private_dir(root or cache_dir())
    source = Path(source).expanduser()
    if source.name in (_manifest_path(root).name, _manifest_path(root).with_suffix(".tmp").name):
        raise ValueError(f"A tool's file can't be called {source.name}: the cache keeps its list under that name.")
    name = name.strip() or source.stem
    dest = root / source.name
    existing = load(root)
    copied = disk.copy_in(source, root)
    try:
        # one file per name in the cache: another tool's copy is never replaced by a different file
        if dest.exists() and any(t.file == source.name and t.name != name for t in existing) \
                and _hash(dest) != copied.sha256:
            raise ValueError(f"Another tool in the cache already has a file called {source.name}. "
                             "Rename this file first, or remove that tool.")
        os.replace(copied.tmp, dest)
    except BaseException:
        copied.tmp.unlink(missing_ok=True)
        raise
    _hashed[str(dest)] = (_stamp(dest), copied.sha256)
    tool = Tool(name=name, file=source.name, sha256=copied.sha256, os=os_,
                notes=notes.strip(), run=run.strip(), size=copied.size)
    tools = [t for t in existing if t.name != tool.name]
    tools.append(tool)
    save(tools, root)
    return tool


# A cached file's sha256 as last hashed, by its path, with what it looked like then (size, time,
# inode): a list of the tools hashed every file of the cache again each time (verify), on the event
# loop. One that changed since, or was replaced, is hashed again.
_hashed: dict[str, tuple[tuple, str]] = {}


def _stamp(path: Path) -> tuple:
    st = path.stat()
    return st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino, st.st_dev


def _hash(path: Path) -> str:
    """sha256_of(path), from _hashed while the file is as it was when hashed."""
    stamp = _stamp(path)
    kept = _hashed.get(str(path))
    if kept and kept[0] == stamp:
        return kept[1]
    digest = sha256_of(path)
    _hashed[str(path)] = (stamp, digest)
    return digest


def remove(name: str, root: Path | None = None) -> None:
    root = root or cache_dir()
    tools = load(root)
    keep = [t for t in tools if t.name != name]
    for t in tools:
        if t.name == name and not any(k.file == t.file for k in keep):
            (root / t.file).unlink(missing_ok=True)
    save(keep, root)


def verify(root: Path | None = None) -> list[dict]:
    """Each tool with whether its file is present and its hash still matches."""
    root = root or cache_dir()
    out = []
    for t in load(root):
        path = root / t.file
        try:
            status = "ok" if _hash(path) == t.sha256 else "HASH MISMATCH"
        except FileNotFoundError:
            status = "missing"
        out.append({**asdict(t), "status": status, "path": str(path)})
    return out


# A file name that needs no quoting anywhere: on a command line, in a remote path, in a checksum line.
_PLAIN_NAME = re.compile(r"[A-Za-z0-9._+][A-Za-z0-9._+-]*")
# PowerShell ends a single-quoted string at any of these, not at the ASCII quote alone.
_PS_QUOTES = "'‘’‚‛"
# In a Windows shell reached over SSH (cmd.exe by default, PowerShell where it was made the default)
# the check is handed to PowerShell inside double quotes, where these act in one shell or the other.
_NOT_OVER_SSH = "\"$`%!"
OK, MISMATCH = "OK: the SHA-256 matches", "MISMATCH: the file is not the one in the tool cache; do not run it"


def ps_quote(text: str) -> str:
    """`text` as a PowerShell single-quoted string: nothing in it is expanded, and each quote
    character (the curly ones too) is doubled, so the string ends where it should."""
    return "'" + "".join(c * 2 if c in _PS_QUOTES else c for c in text) + "'"


def _unquotable(name: str) -> str:
    """Why no command can carry this file name as data ("" when one can): a line break or another
    control character can't be quoted in a one-line command."""
    return "a control character" if any(ord(c) < 32 or ord(c) == 127 for c in name) else ""


def transfer_command(tool: Tool, host: Host | None, kind: str, root: Path | None = None) -> dict:
    """A command the technician runs to copy the tool to a host.

    ssh: an scp command for a *local* session (uses the tech's ssh config, keys and agent), and
    a check to run in the SSH session afterwards, which compares the copy's hash itself.
    winrm: a PowerShell command for the *remote* session that decodes an embedded base64
    payload and compares the hash of what it wrote; fine for small tools.

    The file's name is data in each of them, whatever it holds (a space, `$(`, a backtick, a
    quote): quoted for the shell that reads it, sh or PowerShell. Until Nov 2026 the WinRM command
    held it in a double-quoted PowerShell string, which expands `$(…)`, and the SSH check left
    two hashes to compare by eye."""
    root = root or cache_dir()
    path = root / tool.file
    if not path.exists():
        raise FileNotFoundError(f"{path} is missing from the tool cache")
    if sha256_of(path) != tool.sha256:
        raise ValueError(f"{tool.file} no longer matches its recorded hash; refusing to transfer")
    if _unquotable(tool.file):
        raise ValueError(f"The tool's file name holds {_unquotable(tool.file)}, which no command can carry safely; "
                         "rename the file and add the tool again")
    if kind == "ssh" and host:
        # with the session's own key, login and options (scp alone may not reach the host at all)
        address = f"[{host.host}]" if ":" in host.host else host.host
        target = f"{host.user}@{address}" if host.user else address
        plain = bool(_PLAIN_NAME.fullmatch(tool.file))
        # scp's older protocol hands the remote path to the remote shell, which would read a space
        # or `$(` in it; over SFTP (-s, OpenSSH 8.7 and later) the path is the file's name and no more
        argv = (["scp"] + ([] if plain else ["-s"]) + (["-P", str(host.port)] if host.port else []) + ssh_options(host)
                + ["--", str(path), f"{target}:~/{tool.file}"])
        # run in the SSH session itself, after the copy: it compares the hash and says which
        if tool.os != "windows":
            if "\\" in tool.file:
                raise ValueError("The tool's file name holds a backslash, which sha256sum's check can't read as it is; "
                                 "rename the file and add the tool again")
            check = f"printf '%s  %s\\n' {tool.sha256} \"$HOME\"/{shlex.quote(tool.file)} | sha256sum -c -"
        else:
            bad = sorted(set(tool.file) & set(_NOT_OVER_SSH))
            if bad:
                raise ValueError(f"The tool's file name holds {' '.join(bad)}, which a Windows shell over SSH would "
                                 "read as more than a name; rename the file and add the tool again")
            where = ps_quote("~\\" + tool.file)
            check = ("powershell -NoProfile -Command \"if ((Get-FileHash -LiteralPath " + where + " -Algorithm SHA256).Hash "
                     f"-eq '{tool.sha256}') {{ '{OK}' }} else {{ '{MISMATCH}' }}\"")
        return {"session": "local", "command": " ".join(shlex.quote(a) for a in argv),
                "purpose": f"Copy {tool.name} to {target}" + ("" if plain else " (over SFTP, so its file name is taken as it is)"),
                "risk": "modifying", "verify": check, "expected_sha256": tool.sha256}
    if kind == "winrm":
        if path.stat().st_size > 4 * 1024 * 1024:
            raise ValueError("WinRM inline transfer is limited to 4 MB; use a share or scp for larger tools")
        b64 = base64.b64encode(path.read_bytes()).decode()
        cmd = (f"$f = Join-Path $env:TEMP {ps_quote(tool.file)}; "
               f"[IO.File]::WriteAllBytes($f, [Convert]::FromBase64String('{b64}')); "
               f"(Get-FileHash -LiteralPath $f -Algorithm SHA256).Hash.ToLower() -eq '{tool.sha256}'")
        return {"session": "remote", "command": cmd,
                "purpose": f"Write {tool.name} to %TEMP% and confirm its SHA-256 is {tool.sha256[:12]}…", "risk": "modifying",
                "expected_sha256": tool.sha256}
    raise ValueError("Transfer needs an SSH host (scp from a local session) or a WinRM session")
