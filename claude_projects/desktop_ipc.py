"""Hand a claude:// deep link to the Claude desktop app that is already running, over its own single-instance socket.

claude-projects never starts a Claude desktop process to open a link. Starting one (the old launcher hand-off) is safe
only while the running app still owns a working single-instance socket. When that socket is gone (a /tmp cleaner
removed its directory, or the lock was taken over), the new process starts as a second full app: it connects as the
same device ("device_id held by a live connection"), replays the device registry, can register the computer with the
account again, and hangs until the 90 s timeout. So this module talks to the running app's socket directly, the way
Electron's second instance would, and refuses (DesktopUnreachable) when the running app cannot be reached. Nothing is
spawned on any path.

Wire format (Chromium ProcessSingleton as patched by Electron, Linux): the client connects to
<config_dir>/SingletonSocket, writes "START\\0<cwd>\\0<n-args>\\0<argv[0]>\\0...\\0<argv[n-1]>", shuts down its write side,
and the app answers "ACK" after it handled the command line (it emits 'second-instance', which opens the link).
"""
import os, socket, pathlib

ACK = b'ACK'
START = b'START'


class DesktopUnreachable(Exception):
    """The running Claude desktop app cannot take a deep link (no live single-instance socket); nothing was started."""


def _readlink(p):
    try: return os.readlink(p)
    except OSError: return None


def _cmdline(pid):
    try: return [x.decode('utf-8', 'replace') for x in pathlib.Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0') if x]
    except OSError: return []


def _start_ticks(pid):
    """Process start time in clock ticks since boot (field 22 of /proc/<pid>/stat), or None."""
    try:
        s = pathlib.Path(f'/proc/{pid}/stat').read_text()
        return int(s[s.rindex(')') + 2:].split()[19])
    except (OSError, ValueError, IndexError): return None


def _exe(pid, proc='/proc'):
    """The process's program path: /proc/<pid>/exe, else the first word of its command line (Chromium rewrites its
    command line into one space-joined string, so argv[0] can hold the switches too)."""
    try: return os.readlink(f'{proc}/{pid}/exe').removesuffix(' (deleted)')
    except OSError: pass
    argv = _cmdline(pid)
    return argv[0].split(' ')[0] if argv else None


def desktop_main_pids(binary='claude-desktop', proc='/proc'):
    """PIDs of running Claude desktop main (browser) processes of this user, oldest first.
    A main process runs the app binary and has no --type= switch (renderers, GPU, zygote and utility children do)."""
    name = os.path.basename(str(binary or 'claude-desktop'))
    uid = os.getuid(); out = []
    for d in os.listdir(proc):
        if not d.isdigit(): continue
        try:
            if os.stat(f'{proc}/{d}').st_uid != uid: continue
        except OSError: continue
        exe = _exe(d, proc)
        if not exe or os.path.basename(exe) != name: continue
        if '--type=' in ' '.join(_cmdline(d)): continue
        out.append(int(d))
    return sorted(out, key=lambda p: (_start_ticks(p) or 0, p))


def singleton_state(config_dir, binary='claude-desktop'):
    """Read-only check that the running app owns a usable single-instance socket.
    -> {'ok', 'reason', 'lock_pid', 'lock_host', 'socket', 'main_pids', 'main_pid'}. Never connects, starts or kills."""
    cd = pathlib.Path(config_dir)
    st = {'ok': False, 'reason': None, 'lock_pid': None, 'lock_host': None, 'socket': None, 'main_pids': [], 'main_pid': None}
    pids = desktop_main_pids(binary); st['main_pids'] = pids
    if not pids:
        st['reason'] = 'the Claude desktop app is not running'; return st
    st['main_pid'] = pids[0]
    lock = _readlink(cd / 'SingletonLock')
    if not lock or '-' not in lock:
        st['reason'] = f'no SingletonLock in {cd}'; return st
    host, _, pid = lock.rpartition('-'); st['lock_host'] = host
    try: st['lock_pid'] = int(pid)
    except ValueError: st['reason'] = f'unreadable SingletonLock {lock!r}'; return st
    if host != socket.gethostname():
        st['reason'] = f'SingletonLock belongs to host {host!r}'; return st
    if st['lock_pid'] != pids[0]:
        st['reason'] = (f'SingletonLock names pid {st["lock_pid"]}, not the running app (pid {pids[0]}); its single-instance socket '
                        f'was lost or taken over, so a deep link would start a second app') ; return st
    sock = _readlink(cd / 'SingletonSocket'); st['socket'] = sock
    if not sock or not os.path.exists(sock):
        st['reason'] = f'the single-instance socket {sock!r} of the running app (pid {pids[0]}) is gone'; return st
    cookie = _readlink(cd / 'SingletonCookie')
    if cookie is None or _readlink(pathlib.Path(sock).parent / 'SingletonCookie') != cookie:
        st['reason'] = 'the single-instance socket cookie does not match the profile'; return st
    st['ok'] = True; st['reason'] = 'ok'
    return st


def encode_message(argv, cwd):
    """Electron's ProcessSingleton message: START\\0cwd\\0n\\0argv[0]\\0...\\0argv[n-1] (no additional data)."""
    parts = [START, os.fsencode(cwd), str(len(argv)).encode()] + [os.fsencode(a) for a in argv]
    return b'\0'.join(parts)


def hand_off(link, config_dir, binary='claude-desktop', timeout=10.0):
    """Open `link` in the running app through its single-instance socket. -> state dict (with 'acked': True).
    Raises DesktopUnreachable (and starts nothing) when the running app has no live socket or does not answer ACK."""
    st = singleton_state(config_dir, binary)
    if not st['ok']: raise DesktopUnreachable(st['reason'])
    argv = [_exe(st['main_pid']) or str(binary)]
    msg = encode_message(argv + [link], os.getcwd())
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.settimeout(timeout)
        try: s.connect(st['socket'])
        except OSError as ex: raise DesktopUnreachable(f'cannot connect to the running app socket {st["socket"]}: {ex}')
        s.sendall(msg); s.shutdown(socket.SHUT_WR)
        buf = b''
        try:
            while len(buf) < 16:
                b = s.recv(16 - len(buf))
                if not b: break
                buf += b
        except socket.timeout: pass
    finally:
        s.close()
    if not buf.startswith(ACK):
        raise DesktopUnreachable(f'the running app (pid {st["main_pid"]}) did not acknowledge the deep link (answer {buf[:16]!r})')
    st['acked'] = True
    return st
