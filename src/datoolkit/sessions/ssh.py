"""Build argv for the system OpenSSH client."""

from __future__ import annotations

import functools
import re
import subprocess

from .. import procs
from ..config import Host

# How long ssh is given to connect to a host (its TCP connection and the server's first word):
# without it, a host that is gone took the system's TCP timeout, about two minutes, to fail
CONNECT_SECONDS = 10


def ssh_argv(host: Host) -> list[str]:
    argv = ["ssh", "-o", "ServerAliveInterval=30"]
    if not any(opt.strip().lower().replace(" ", "").startswith("connecttimeout=") for opt in host.ssh_options):
        argv += ["-o", f"ConnectTimeout={CONNECT_SECONDS}"]        # one of the host's own options wins
    if host.port:
        argv += ["-p", str(host.port)]
    if host.user:
        argv += ["-l", host.user]
    argv += ssh_options(host)
    argv += ["--", host.host]          # the address is never read as an option (Engine.save_host refuses those too)
    return argv


def ssh_options(host: Host) -> list[str]:
    """What the session's ssh gets besides its port and user, for the other OpenSSH tools to the
    same host (scp takes the port as -P and the user in its target): the key, how to log in,
    the jump host and the host's own -o options."""
    argv = []
    if host.auth == "key" and host.key_file:
        argv += ["-i", host.key_file, "-o", "IdentitiesOnly=yes"]
    elif host.auth == "password":
        argv += ["-o", "PreferredAuthentications=keyboard-interactive,password",
                 "-o", "PubkeyAuthentication=no"]
    if host.jump:
        argv += ["-J", host.jump]
    for opt in host.ssh_options:
        opt = opt.strip()
        if opt:
            argv += ["-o", opt]
    return argv


def resolved_hostname(host: Host) -> str | None:
    """The address ssh connects to for this host after ~/.ssh/config (an alias's HostName),
    lower-cased, or "" when ssh can't say: `ssh -G` prints the settings it would use and
    connects to nothing. A password prompt names this address, not the alias. None when ssh
    didn't answer in time (a Match exec that waits, a config on a share that has gone): that is
    no answer to keep, where until Nov 2026 it was kept as "" for the session."""
    argv = (["ssh", "-G"] + (["-p", str(host.port)] if host.port else []) + (["-l", host.user] if host.user else [])
            + ssh_options(host) + ["--", host.host])
    try:
        out = procs.run(argv, capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL).stdout
    except subprocess.TimeoutExpired:
        return None
    except (OSError, subprocess.SubprocessError):
        return ""
    for line in out.splitlines():
        key, _, value = line.partition(" ")
        if key == "hostname":
            return value.strip().lower().rstrip(".")
    return ""


def jump_route(jump: str) -> tuple[str, ...]:
    """The addresses of a host's jump hosts in the order they are passed through
    ("me@bastion:2222,[fd00::1]:22" -> bastion, fd00::1), lower-cased, without user or port."""
    out = []
    for hop in jump.split(","):
        hop = hop.strip().removeprefix("ssh://").rsplit("@", 1)[-1]
        if hop.startswith("["):
            hop = hop[1:].split("]", 1)[0]
        elif hop.count(":") == 1:
            hop = hop.split(":", 1)[0]
        if hop:
            out.append(hop.lower().rstrip("."))
    return tuple(out)


def jump_hosts(jump: str) -> set[str]:
    """The same as a set: each as a credential prompt of that jump host would name it."""
    return set(jump_route(jump))


def marks_server_text() -> bool:
    """Whether this computer's ssh says which server wrote a keyboard-interactive prompt:
    OpenSSH 8.4 and later put "(user@host) " before the server's text. An older one hands the
    text over bare, so a jump host could write a prompt that reads as ssh's own for the target.
    True where ssh can't be run at all: then nothing prompts. Asked once; but an ssh that didn't
    answer in time is asked again next time, where until Nov 2026 the True of the moment was kept
    for the session, and an old ssh's bare prompts taken for marked ones."""
    try:
        return _marks_server_text()
    except subprocess.TimeoutExpired:
        return False                # can't say yet: not the target's own prompt, as with an old ssh


@functools.lru_cache(maxsize=1)
def _marks_server_text() -> bool:
    try:
        done = procs.run(["ssh", "-V"], capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise                       # not kept (lru_cache keeps no exception)
    except (OSError, subprocess.SubprocessError):
        return True
    version = re.search(r"OpenSSH_(\d+)\.(\d+)", done.stderr + done.stdout)
    return bool(version) and (int(version.group(1)), int(version.group(2))) >= (8, 4)


marks_server_text.cache_clear = _marks_server_text.cache_clear


def target_label(host: Host) -> str:
    label = f"{host.user}@{host.host}" if host.user else host.host
    return f"{label}:{host.port}" if host.port else label
