"""Pin / unpin on the Projects page: the current row toggle ('Pin project, <name>', PRESSED when pinned), the older
'Pin project' / 'Unpin project' toggle, the row menu's Pin/Unpin item, and the pinned field of the project list.
The app is never touched: the accessibility tree is faked."""
import json

import pytest

from claude_projects import core as C


class E:
    def __init__(self, role, name, uri=None, pressed=False):
        self.r, self.n, self.u, self.pressed = role, name, uri, pressed
    def get_hyperlink(self):
        u = self.u
        class H:
            def get_uri(self, i): return u
        return H() if u else None


class Page:
    """A fake Projects page. mode: 'toggle' (toggle works), 'click' (only a real click works), 'menu' (only the menu works)."""
    def __init__(self, pins, mode='toggle', legacy=False, toggles=True):
        self.pins = dict(pins); self.mode = mode; self.legacy = legacy; self.toggles = toggles
        self.menu_for = None; self.pressed = []
    def tree(self):
        out = [E('heading', 'Projects')]
        for sec, want in (('Pinned', True), ('Other projects', False)):
            names = [n for n, p in self.pins.items() if p == want]
            if not names: continue
            out.append(E('heading', sec))
            for n in names:
                out.append(E('link', f'{n} Personal', f'https://claude.ai/epitaxy/project/chan_{n.replace(" ", "")}'))
                out.append(E('push button', f'More options for {n}'))
                if self.toggles:
                    if self.legacy: out.append(E('toggle button', 'Unpin project' if want else 'Pin project'))
                    else: out.append(E('toggle button', f'Pin project, {n}', pressed=want))
        if self.menu_for:
            out.append(E('menu', f'More options for {self.menu_for}'))
            for item in ('Open in browser', 'Copy link', 'Unpin' if self.pins[self.menu_for] else 'Pin', 'Settings', 'Archive', 'Delete'):
                out.append(E('menu item', item))
        return out
    def _owner(self, e):
        n = e.n
        if n.startswith('Pin project, '): return n[len('Pin project, '):]
        tr = self.tree()
        for i, x in enumerate(tr):
            if x.n == n and x.r == e.r and e.r == 'toggle button':
                return next(y.n[len('More options for '):] for y in reversed(tr[:i]) if y.n.startswith('More options for '))
        return None
    def act(self, e, what=''):
        self.pressed.append((e.r, e.n))
        if e.r == 'toggle button' and self.mode == 'toggle':
            o = self._owner(e); self.pins[o] = not self.pins[o]
        elif e.r == 'push button' and e.n.startswith('More options for '):
            self.menu_for = e.n[len('More options for '):]
        elif e.r == 'menu item':
            assert e.n in ('Pin', 'Unpin'), f'pressed {e.n!r}'
            if self.mode == 'menu': self.pins[self.menu_for] = e.n == 'Pin'
            self.menu_for = None
        return True
    def click(self, e, what=''):
        self.pressed.append(('click', e.n))
        if self.mode == 'click':
            o = self._owner(e); self.pins[o] = not self.pins[o]
        return 'click'


@pytest.fixture
def page(monkeypatch, tmp_path):
    holder = {}
    def make(pins, **kw):
        pg = Page(pins, **kw); holder['p'] = pg
        monkeypatch.setattr(C, 'main_doc', lambda: ('doc', 'https://claude.ai/epitaxy/projects/browse'))
        monkeypatch.setattr(C, 'walk', lambda root, maxn=None, max_s=None: pg.tree())
        monkeypatch.setattr(C, 'role', lambda e: e.r)
        monkeypatch.setattr(C, 'nm', lambda e: e.n)
        monkeypatch.setattr(C, 'has_state', lambda e, st: st == 'PRESSED' and getattr(e, 'pressed', False))
        monkeypatch.setattr(C, 'act', pg.act)
        monkeypatch.setattr(C, 'real_click', pg.click)
        monkeypatch.setattr(C, 'xdo', lambda *a, **k: (pg.__setattr__('menu_for', None) if a[:2] == ('key', 'Escape') else None))
        monkeypatch.setattr(C, '_extents', lambda e: None)
        monkeypatch.setattr(C, 'op_projects_nav', lambda: None)
        clock = [1000.0]   # fake clock: waits pass instantly
        monkeypatch.setattr(C.time, 'time', lambda: clock.__setitem__(0, clock[0] + 0.05) or clock[0])
        monkeypatch.setattr(C.time, 'sleep', lambda s: clock.__setitem__(0, clock[0] + s))
        monkeypatch.setattr(C, 'PINS_FILE', tmp_path / 'pins.json')
        return pg
    return make


def test_rows_read_the_current_layout(page):
    page({'Alpha': True, 'Location From Media': True, 'Beta': False})
    rows = C._pin_rows()
    assert {n: x['pinned'] for n, x in rows.items()} == {'Alpha': True, 'Location From Media': True, 'Beta': False}
    assert rows['Location From Media']['id'] == 'chan_LocationFromMedia' and rows['Beta']['section'] == 'Other projects'


def test_rows_read_the_older_layout(page):
    page({'Alpha': True, 'Beta': False}, legacy=True)
    assert {n: x['pinned'] for n, x in C._pin_rows().items()} == {'Alpha': True, 'Beta': False}


def test_rows_without_toggle_use_the_section(page):
    page({'Alpha': True, 'Beta': False}, toggles=False)
    assert {n: x['pinned'] for n, x in C._pin_rows().items()} == {'Alpha': True, 'Beta': False}


def test_unpin_with_the_toggle_touches_only_that_row(page):
    pg = page({'Alpha': True, 'Location From Media': True, 'Beta': False})
    assert C._set_pin('Location From Media', False) == (False, True)
    assert C._LAST_PIN == {'before': True, 'method': 'toggle'}
    assert pg.pins == {'Alpha': True, 'Location From Media': False, 'Beta': False}
    saved = json.loads(C.PINS_FILE.read_text())
    assert saved['by_id']['chan_LocationFromMedia'] is False and saved['by_name']['Alpha'] is True


def test_real_click_when_the_action_only_focuses(page):
    pg = page({'Alpha': False}, mode='click')
    assert C._set_pin('alpha', True) == (True, True) and C._LAST_PIN['method'] == 'toggle_click'
    assert pg.pins == {'Alpha': True}


def test_menu_item_when_the_toggle_does_nothing(page):
    pg = page({'Alpha': True, 'Beta': True}, mode='menu')
    assert C._set_pin('Alpha', False) == (False, True) and C._LAST_PIN['method'] == 'menu'
    assert pg.pins == {'Alpha': False, 'Beta': True}
    assert ('menu item', 'Unpin') in pg.pressed and not any(n in ('Archive', 'Delete') for _, n in pg.pressed)


def test_menu_only_layout(page):
    pg = page({'Alpha': False}, mode='menu', toggles=False)
    assert C._set_pin('Alpha', True) == (True, True) and pg.pins == {'Alpha': True}


def test_already_in_state_presses_nothing(page):
    pg = page({'Alpha': False})
    assert C._set_pin('Alpha', False) == (False, False) and pg.pressed == []


def test_nothing_works_reports_the_real_state(page):
    pg = page({'Alpha': True}, mode='none')
    assert C._set_pin('Alpha', False) == (True, True) and C._LAST_PIN['method'] == 'failed'
    assert pg.pins == {'Alpha': True} and pg.menu_for is None


def test_missing_row_is_an_error(page):
    page({'Alpha': True})
    with pytest.raises(C.AppError, match='has no row'):
        C._set_pin('Nope', False)


def test_project_list_carries_pinned(page, monkeypatch):
    page({'Alpha': True, 'Beta': False}); C._save_pins(C._pin_rows())
    monkeypatch.setattr(C, 'read_cache', lambda chan, thread=None: None)
    snap = {'channels': [{'id': 'chan_Alpha', 'name': 'Alpha'}, {'id': 'chan_Beta', 'name': 'Beta'}, {'id': 'chan_New', 'name': 'New'}]}
    assert {r['name']: r['pinned'] for r in C.project_rows(snap)} == {'Alpha': True, 'Beta': False, 'New': None}
