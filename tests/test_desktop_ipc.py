"""Deep links go to the running Claude desktop app over its single-instance socket; nothing ever starts a second app."""
import os, pathlib, socket, subprocess, threading

import pytest

from claude_projects import desktop_ipc as D
from claude_projects import core as C


def _profile(tmp_path, pid, host=None, cookie='123', sock_cookie=None, with_socket=True):
    cd = tmp_path / 'Claude'; cd.mkdir()
    sd = tmp_path / 'scoped'; sd.mkdir()
    os.symlink(f'{host or socket.gethostname()}-{pid}', cd / 'SingletonLock')
    os.symlink(cookie, cd / 'SingletonCookie')
    os.symlink(sock_cookie or cookie, sd / 'SingletonCookie')
    sp = sd / 'SingletonSocket'
    os.symlink(str(sp), cd / 'SingletonSocket')
    srv = None
    if with_socket:
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); srv.bind(str(sp)); srv.listen(1)
    return cd, srv


def _serve(srv, answer=b'ACK'):
    got = {}
    def run():
        c, _ = srv.accept(); buf = b''
        while True:
            b = c.recv(4096)
            if not b: break
            buf += b
        got['msg'] = buf
        if answer: c.sendall(answer)
        c.close()
    t = threading.Thread(target=run, daemon=True); t.start()
    return got, t


@pytest.fixture
def running(monkeypatch):
    monkeypatch.setattr(D, 'desktop_main_pids', lambda binary='claude-desktop', proc='/proc': [4242])
    monkeypatch.setattr(D, '_exe', lambda pid, proc='/proc': '/opt/claude/claude-desktop')


def test_message_format():
    m = D.encode_message(['/opt/claude-desktop', 'claude://code/new'], '/home/u')
    assert m.split(b'\0') == [b'START', b'/home/u', b'2', b'/opt/claude-desktop', b'claude://code/new']


def test_hand_off_sends_link_and_needs_ack(tmp_path, running):
    cd, srv = _profile(tmp_path, 4242)
    got, t = _serve(srv)
    st = D.hand_off('claude://code/project/chan_X?thread=cse_Y', cd, timeout=3)
    t.join(3)
    assert st['acked'] and st['main_pid'] == 4242
    tok = got['msg'].split(b'\0')
    assert tok[0] == b'START' and tok[2] == b'2' and tok[3] == b'/opt/claude/claude-desktop'
    assert tok[4] == b'claude://code/project/chan_X?thread=cse_Y'


def test_no_ack_is_unreachable(tmp_path, running):
    cd, srv = _profile(tmp_path, 4242)
    _serve(srv, answer=b'')
    with pytest.raises(D.DesktopUnreachable, match='did not acknowledge'):
        D.hand_off('claude://code/new', cd, timeout=2)


def test_lock_taken_over_is_unreachable_and_never_connects(tmp_path, running):
    cd, srv = _profile(tmp_path, 9999)          # lock names another (second) instance, not the running app
    srv.settimeout(0.5)
    with pytest.raises(D.DesktopUnreachable, match='not the running app'):
        D.hand_off('claude://code/new', cd)
    with pytest.raises(socket.timeout): srv.accept()


def test_lost_socket_is_unreachable(tmp_path, running):
    cd, _ = _profile(tmp_path, 4242, with_socket=False)
    st = D.singleton_state(cd)
    assert not st['ok'] and 'is gone' in st['reason']


def test_cookie_mismatch(tmp_path, running):
    cd, _ = _profile(tmp_path, 4242, sock_cookie='other')
    assert 'cookie' in D.singleton_state(cd)['reason']


def test_lock_from_other_host(tmp_path, running):
    cd, _ = _profile(tmp_path, 4242, host='elsewhere')
    assert 'host' in D.singleton_state(cd)['reason']


def test_app_not_running(tmp_path, monkeypatch):
    monkeypatch.setattr(D, 'desktop_main_pids', lambda binary='claude-desktop', proc='/proc': [])
    st = D.singleton_state(tmp_path)
    assert not st['ok'] and 'not running' in st['reason']


def test_main_pids_skip_child_processes(tmp_path, monkeypatch):
    proc = tmp_path / 'proc'
    # Chromium rewrites its command line into one space-joined string
    argvs = {'10': ['/x/claude-desktop --no-sandbox --disable-gpu'], '11': ['/x/claude-desktop --type=renderer --no-sandbox'],
             '12': ['/bin/bash', '/x/claude-desktop-launch', 'claude://code/new'], '13': ['/x/claude-desktop', '--no-sandbox']}
    for pid in list(argvs) + ['self']: (proc / pid).mkdir(parents=True)
    monkeypatch.setattr(D, '_cmdline', lambda pid: argvs.get(str(pid), []))
    monkeypatch.setattr(D, '_start_ticks', lambda pid: {'13': 5}.get(str(pid), 1))
    assert D.desktop_main_pids('claude-desktop', str(proc)) == [10, 13]
    assert D._exe('10', str(proc)) == '/x/claude-desktop'


def test_exe_prefers_proc_exe(tmp_path):
    (tmp_path / '7').mkdir(); os.symlink('/opt/app/claude-desktop (deleted)', tmp_path / '7' / 'exe')
    assert D._exe('7', str(tmp_path)) == '/opt/app/claude-desktop'


def _no_spawn(monkeypatch):
    def boom(*a, **k): raise AssertionError(f'a process was started: {a!r}')
    monkeypatch.setattr(subprocess, 'run', boom); monkeypatch.setattr(subprocess, 'Popen', boom)
    monkeypatch.setattr(os, 'execv', boom); monkeypatch.setattr(os, 'execvp', boom)


def _unreachable(*a, **k): raise D.DesktopUnreachable('the single-instance socket is gone')


def test_core_deeplink_refuses_without_starting_anything(monkeypatch):
    _no_spawn(monkeypatch)
    monkeypatch.setattr(C.DIPC, 'hand_off', _unreachable)
    def no_ui(link): raise C.AppError('the Projects button was not found')
    monkeypatch.setattr(C, 'ui_open_link', no_ui)
    with pytest.raises(C.DesktopUnreachable, match='UI fallback failed'):
        C.deeplink('claude://code/new?source=desktop_action')


def test_core_deeplink_falls_back_to_the_app_ui(monkeypatch):
    _no_spawn(monkeypatch); seen = []
    monkeypatch.setattr(C.DIPC, 'hand_off', _unreachable)
    monkeypatch.setattr(C, 'ui_open_link', seen.append)
    C.deeplink('claude://code/project/chan_A?thread=cmsg_B')
    assert seen == ['claude://code/project/chan_A?thread=cmsg_B']


def test_core_deeplink_keeps_not_found(monkeypatch):
    _no_spawn(monkeypatch)
    monkeypatch.setattr(C.DIPC, 'hand_off', _unreachable)
    def nf(link): raise C.NotFound('thread has no link')
    monkeypatch.setattr(C, 'ui_open_link', nf)
    with pytest.raises(C.NotFound):
        C.deeplink('claude://code/project/chan_A?thread=cmsg_B')


def test_core_deeplink_uses_the_socket(monkeypatch):
    _no_spawn(monkeypatch); seen = []
    monkeypatch.setattr(C.DIPC, 'hand_off', lambda link, cd, binary='claude-desktop', timeout=10.0: seen.append(link) or {'acked': True})
    monkeypatch.setattr(C, 'ui_open_link', lambda link: pytest.fail('UI fallback used while the socket works'))
    C.deeplink('claude://code/project/chan_A')
    assert seen == ['claude://code/project/chan_A']


class _E:
    def __init__(self, role, name='', uri=None): self.r, self.n, self.u = role, name, uri
    def get_hyperlink(self):
        u = self.u
        class H:
            def get_uri(self, i): return u
        return H() if u is not None else None


def _fake_app(monkeypatch, start_route):
    """A fake app window: Projects view links, a New button; act() follows a link or button and changes the route."""
    st = {'route': start_route, 'acted': []}
    items = [_E('push button', 'New'), _E('push button', 'Projects'),
             _E('link', 'Alpha Personal', 'https://claude.ai/epitaxy/project/chan_A'),
             _E('link', 'Beta Personal', 'https://claude.ai/epitaxy/project/chan_B'),
             _E('link', 'Child', 'https://claude.ai/epitaxy/project/chan_A?thread=cmsg_C')]
    monkeypatch.setattr(C, 'main_doc', lambda: ('doc', 'https://claude.ai' + st['route']))
    monkeypatch.setattr(C, 'walk', lambda root, limit=None: list(items))
    monkeypatch.setattr(C, 'role', lambda e: e.r)
    monkeypatch.setattr(C, 'nm', lambda e: e.n)
    monkeypatch.setattr(C, 'route', lambda: st['route'])
    monkeypatch.setattr(C, 'ensure_threads_panel', lambda open_=True: True)
    monkeypatch.setattr(C.time, 'sleep', lambda s: None)
    def act(e, what=''):
        st['acted'].append(e.n)
        if e.n == 'New': st['route'] = '/epitaxy'
        elif e.n == 'Projects': st['route'] = '/epitaxy/projects/browse'
        elif e.u: st['route'] = e.u.replace('https://claude.ai', '')
        return True
    monkeypatch.setattr(C, 'act', act)
    return st


def test_ui_open_link_home_and_project_and_child(monkeypatch):
    _no_spawn(monkeypatch)
    st = _fake_app(monkeypatch, '/epitaxy/project/chan_B')
    C.ui_open_link('claude://code/new?source=desktop_action')
    assert st['route'] == '/epitaxy'
    C.ui_open_link('claude://code/project/chan_A')
    assert st['route'] == '/epitaxy/project/chan_A' and st['acted'][-2:] == ['Projects', 'Alpha Personal']
    C.ui_open_link('claude://code/project/chan_A?thread=cmsg_C')
    assert st['route'] == '/epitaxy/project/chan_A?thread=cmsg_C' and st['acted'][-1] == 'Child'


def test_ui_open_link_primary_forcing_id_accepts_primary_route(monkeypatch):
    st = _fake_app(monkeypatch, '/epitaxy')
    C.ui_open_link('claude://code/project/chan_B?thread=cse_PRIMARY')
    assert st['route'] == '/epitaxy/project/chan_B'


def test_ui_open_link_unknown_child_is_not_found(monkeypatch):
    _fake_app(monkeypatch, '/epitaxy/project/chan_A')
    with pytest.raises(C.NotFound):
        C.ui_open_link('claude://code/project/chan_A?thread=cmsg_MISSING')


def test_ui_open_link_unknown_project(monkeypatch):
    _fake_app(monkeypatch, '/epitaxy')
    with pytest.raises(C.DesktopUnreachable, match='no link'):
        C.ui_open_link('claude://code/project/chan_Z')


def test_core_has_no_launcher_path():
    src = pathlib.Path(C.__file__).read_text()
    assert "CFG['launcher']" not in src and 'LAUNCH' not in src


def test_desktop_reach(monkeypatch):
    monkeypatch.setattr(C, 'desktop_state', lambda: {'ok': True, 'reason': 'ok', 'main_pids': [1]})
    assert C.desktop_reach()['via'] == 'socket'
    monkeypatch.setattr(C, 'desktop_state', lambda: {'ok': False, 'reason': 'socket gone', 'main_pids': [1]})
    monkeypatch.setattr(C, 'main_doc', lambda: ('doc', 'u'))
    r = C.desktop_reach(); assert r['ok'] and r['via'] == 'ui'
    monkeypatch.setattr(C, 'main_doc', lambda: (None, None))
    assert not C.desktop_reach()['ok']
    monkeypatch.setattr(C, 'desktop_state', lambda: {'ok': False, 'reason': 'not running', 'main_pids': []})
    r = C.desktop_reach(); assert not r['ok'] and r['via'] is None


def test_refresh_skips_when_app_unreachable(monkeypatch):
    _no_spawn(monkeypatch)
    monkeypatch.setattr(C, 'desktop_reach', lambda: {'ok': False, 'via': None, 'reason': 'the Claude desktop app is not running'})
    monkeypatch.setattr(C, '_op_refresh_impl', lambda **k: pytest.fail('refresh ran without a reachable app'))
    r = C.op_refresh(background=True)
    assert 'not running' in r['skipped']


def test_refresh_never_overlaps(monkeypatch):
    import fcntl
    monkeypatch.setattr(C, 'desktop_reach', lambda: {'ok': True, 'via': 'socket', 'reason': 'ok'})
    monkeypatch.setattr(C, '_op_refresh_impl', lambda **k: pytest.fail('a second refresh ran'))
    f = open(C.REFRESH_LOCK, 'a+'); fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        assert C.op_refresh(background=True) == {'skipped': 'another refresh is running'}
    finally:
        fcntl.flock(f.fileno(), fcntl.LOCK_UN); f.close()


def test_refresh_runs_when_reachable_and_releases_lock(monkeypatch):
    monkeypatch.setattr(C, 'desktop_reach', lambda: {'ok': True, 'via': 'ui', 'reason': 'socket gone; links open through the app UI'})
    calls = []
    monkeypatch.setattr(C, '_op_refresh_impl', lambda **k: calls.append(k) or {'refreshed': []})
    assert C.op_refresh(background=True) == {'refreshed': []}
    assert C.op_refresh(background=True) == {'refreshed': []}
    assert len(calls) == 2
