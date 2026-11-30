"""claude_projects.conversation_store - print JSON with what the Claude desktop app keeps about Projects in its own
IndexedDB, read from a private COPY (never the live files): the app's per-Project conversation trees (primary-thread
rows, the thread list, sessions with model and effort, pull-request status), the Project channels, the sessions list
and the list of chat conversations (titles only).

    {"read_at", "channels": [...], "trees": {chan_id: {...}}, "sessions": [...], "chat_conversations": [...]}

Read-only. Keys that look like credentials or contact details are dropped (see SECRET_KEY). Run with the python
configured as idb_python (needs ccl_chromium_reader, like claude_projects.idb). Used by claude_projects.archive."""
import sys, io, re, json, shutil, tempfile, pathlib, datetime
_PKG = pathlib.Path(__file__).resolve().parent   # run as a file (python claude_projects/<module>.py): import from the checkout,
sys.path[:] = [p for p in sys.path if pathlib.Path(p or '.').resolve() != _PKG]   # not from inside the package
sys.path.insert(0, str(_PKG.parent))
from claude_projects.config import CFG

SECRET_KEY = re.compile(r'(^|[_.-])(token|tokens|secret|secrets|cookie|cookies|password|passwd|api_?key|credentials?|authorization|'
                        r'billing|payment|email|phone|digest)($|[_.-])', re.I)
SRC = pathlib.Path(CFG['claude_config_dir'])/'IndexedDB'


def _txt(b):
    try: return b.decode('utf-8')
    except UnicodeDecodeError: return b.decode('latin-1')


def scrub(o, depth=0):
    """JSON-safe copy without credential-looking keys."""
    if depth > 40: return None
    if isinstance(o, dict):
        out = {}
        for k, v in o.items():
            k = _txt(k) if isinstance(k, (bytes, bytearray)) else str(k)
            if SECRET_KEY.search(k): continue
            out[k] = scrub(v, depth + 1)
        return out
    if isinstance(o, (list, tuple)): return [scrub(v, depth + 1) for v in o]
    if isinstance(o, (bytes, bytearray)): return _txt(bytes(o))
    if isinstance(o, bool) or o is None or isinstance(o, (int, str)): return o
    if isinstance(o, float): return o if o == o and o not in (float('inf'), float('-inf')) else None
    if isinstance(o, (datetime.datetime, datetime.date)): return o.isoformat()
    return str(o)


def _iso(ms):
    try: return datetime.datetime.fromtimestamp(ms / 1000, datetime.timezone.utc).isoformat() if isinstance(ms, (int, float)) else None
    except Exception: return None


def _queries(w, bl):
    """The react-query cache (same lookup as claude_projects.idb)."""
    pick = lambda v: v['clientState']['queries'] if isinstance(v, dict) and 'clientState' in v else None
    for dd in w.database_ids:
        if dd.name != 'keyval-store': continue
        st = w[dd.dbid_no].get_object_store_by_name('keyval')
        for r in st._raw_db.iterate_records(st._dbid_no, st._obj_store_id, live_only=True, bad_deserializer_data_handler=lambda k, b: None):
            try:
                if (q := pick(r.value)): return q
            except Exception: pass
    if not bl.exists(): return []
    from ccl_chromium_reader.serialization_formats import ccl_v8_value_deserializer as v8d, ccl_blink_value_deserializer as bd
    import ccl_simplesnappy
    for f in sorted([p for p in bl.rglob('*') if p.is_file()], key=lambda p: -p.stat().st_mtime):
        b = f.read_bytes()
        if b[:3] != b'\xff\x11\x02': continue
        try: raw = ccl_simplesnappy.decompress(io.BytesIO(b[3:]))
        except Exception: continue
        for off in range(24):
            try:
                v = v8d.Deserializer(io.BytesIO(raw[off:]), host_object_delegate=bd.BlinkV8Deserializer().read).read()
                if (q := pick(v)): return q
            except Exception: pass
    return []


def _items(d, *names):
    if isinstance(d, list): return d
    if isinstance(d, dict):
        for n in names:
            if isinstance(d.get(n), list): return d[n]
    return []


def read(src=SRC):
    from ccl_chromium_reader import ccl_chromium_indexeddb as idb
    sd = pathlib.Path(CFG['state_dir']); sd.mkdir(parents=True, exist_ok=True)
    tmp = pathlib.Path(tempfile.mkdtemp(prefix='.claude-projects-store-', dir=str(sd)))
    out = {'read_at': datetime.datetime.now(datetime.timezone.utc).isoformat(), 'channels': [], 'trees': {}, 'sessions': [],
           'chat_conversations': [], 'errors': []}
    try:
        for d in pathlib.Path(src).iterdir():
            if d.name.startswith('https_claude.ai_0'): shutil.copytree(d, tmp/d.name, ignore=shutil.ignore_patterns('LOCK'))
        lv, bl = tmp/'https_claude.ai_0.indexeddb.leveldb', tmp/'https_claude.ai_0.indexeddb.blob'
        w = idb.WrappedIndexDB(lv, bl)
        # 1. conversation trees: newest record per key (a copy can hold older versions of the same key)
        for dd in w.database_ids:
            if dd.name != 'claude-conversation-store': continue
            try: st = w[dd.dbid_no].get_object_store_by_name('trees')
            except Exception as ex: out['errors'].append(f'trees store: {ex}'); continue
            best = {}
            for r in st._raw_db.iterate_records(st._dbid_no, st._obj_store_id, live_only=True, bad_deserializer_data_handler=lambda k, b: None):
                try: k = str(r.key.value); v = r.value
                except Exception: continue
                if not isinstance(v, dict): continue
                if k not in best or (v.get('writtenAt') or 0) >= (best[k].get('writtenAt') or 0): best[k] = v
            for k, v in best.items():
                if not k.startswith('project:'): continue
                chan = k.split(':', 1)[1]
                out['trees'][chan] = {'fetched_at': _iso(v.get('fetchedAt')), 'written_at': _iso(v.get('writtenAt')),
                                      'conversation_updated_at': _iso(v.get('conversationUpdatedAt')), 'message_count': v.get('messageCount'),
                                      'tree': scrub(v.get('tree') or {})}
        # 2. react-query cache: channels, sessions, chat conversation titles
        for q in _queries(w, bl) or []:
            k = q.get('queryKey') or []; name = k[0] if k else ''
            data = (q.get('state') or {}).get('data')
            if name == 'cc-project-channels':
                out['channels'] = [scrub(c) for c in _items(data, 'channels', 'data')]
            elif name == 'sessions_api_list_sessions':
                pages = data.get('pages') if isinstance(data, dict) and 'pages' in data else [data]
                for p in pages: out['sessions'] += [scrub(s) for s in _items(p, 'data', 'sessions', 'items')]
            elif name == 'chat_conversation_list':
                pages = data.get('pages') if isinstance(data, dict) and 'pages' in data else [data]
                seen = {c.get('uuid') for c in out['chat_conversations']}
                for p in pages:
                    for c in _items(p, 'data', 'conversations', 'items'):
                        if not isinstance(c, dict) or c.get('uuid') in seen: continue
                        seen.add(c.get('uuid'))
                        out['chat_conversations'].append({kk: scrub(c.get(kk)) for kk in ('uuid', 'name', 'summary', 'model', 'created_at', 'updated_at',
                                                                                          'is_starred', 'project_uuid') if kk in c})
        return out
    finally: shutil.rmtree(tmp, ignore_errors=True)


def main():
    json.dump(read(), sys.stdout, ensure_ascii=False, default=str)


if __name__ == '__main__': main()
