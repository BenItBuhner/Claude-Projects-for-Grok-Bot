"""claude_projects.archive - Session Archive: everything the plugin can see in the user's Claude sessions, saved to a
versioned, private, on-disk archive that another agent can pick up and continue from (or that simply outlives the
Claude subscription).

What is captured, per session (a Project's primary thread, each child thread, a standalone session):
messages (full text, role, author, time), the thread list, the sessions behind each thread (model, effort, status,
environment: read-only values), pull requests, cards, links, attachments and Claude's output files (the bytes when
the plugin has them, otherwise their metadata), and, for sessions that ran on this host, the local Claude Code
transcript with every tool call and result and every subagent.

Sources, cheapest first (no UI is touched for the first four):
  app_store        a private copy of the app's IndexedDB conversation store (claude_projects.conversation_store)
  read_cache       the plugin's own cached reads (<state_dir>/cache) and fetched attachments
  agent_transcript Claude Code's local session transcripts on this host (agent_transcripts_dir, ~/.claude/projects)
  app_index        the app's project list and sessions list (claude_projects.idb)
  live_read        a read of the thread in the app (UI lock, bulk lane, throttled) - only where the cheaper sources
                   leave a gap, and capped per run (live='gaps'; 'all' reads every thread; 'none' never opens the app)

Strictly read-only toward Claude: the only app calls are the plugin's own read paths (read a thread, list a
Project's threads, fetch an attachment). Nothing is sent, pressed, pinned, created or changed.

Layout (schema_version 1, see SCHEMA and docs/archive.md):
  <archive_dir>/ARCHIVE.json  index.json  README.md  schema/archive-v1.schema.json  runs/<run_id>.json  state.json
  <archive_dir>/blobs/sha256/<2 hex>/<sha256>          file bytes, content-addressed
  <archive_dir>/projects/<slug>--<chan_id>/project.json  README.md
  <archive_dir>/projects/<slug>--<chan_id>/sessions/<primary | thread--<cmsg_id>>/
        session.json  messages.jsonl  transcript.md  HANDOFF.md  files.json
        agent/<transcript id>/{messages.jsonl, subagents/<agent id>.jsonl}     (local Claude Code transcripts)
  <archive_dir>/standalone/sessions/<session id>/...      sessions outside any Project
Re-runs are incremental and idempotent: messages are matched by app id, then by role + time + text, and only new or
improved data is written. One export at a time (<archive_dir>/.lock); an interrupted run resumes its live reads."""
import os, re, json, time, fcntl, hashlib, pathlib, datetime, unicodedata, shutil, subprocess, contextlib

SCHEMA_VERSION = 1
FORMAT = 'claude-projects-archive'
LIVE_POLICIES = ('gaps', 'all', 'none')
TEXT_RESULT_CAP = 64 * 1024          # a tool result longer than this keeps its head inline; the full result is a blob
BLOB_CAP = 512 * 2**20               # files bigger than this are listed, not copied
_ANSWER_LIMIT = 60_000               # characters of transcript returned per read call


def _cfg():
    from claude_projects.config import CFG
    return CFG


def utcnow(): return datetime.datetime.now(datetime.timezone.utc)
def iso_now(): return utcnow().isoformat().replace('+00:00', 'Z')


def default_dir(cfg=None):
    cfg = cfg or _cfg()
    if cfg.get('archive_dir'): return pathlib.Path(os.path.expanduser(str(cfg['archive_dir'])))
    base = os.environ.get('XDG_DATA_HOME') or str(pathlib.Path.home()/'.local'/'share')
    return pathlib.Path(base)/'claude-projects-mcp'/'archive'


def generator_version():
    try:
        t = (pathlib.Path(__file__).resolve().parent.parent/'pyproject.toml').read_text()
        m = re.search(r'^version\s*=\s*"([^"]+)"', t, re.M)
        return m.group(1) if m else None
    except Exception: return None


def slug(s):
    s = unicodedata.normalize('NFKD', s or '').encode('ascii', 'ignore').decode().lower()
    return re.sub(r'[^a-z0-9]+', '-', s).strip('-')[:48] or 'x'


def parse_ts(ts):
    if not ts: return None
    try:
        if isinstance(ts, (int, float)): return datetime.datetime.fromtimestamp(ts / (1000 if ts > 1e11 else 1), datetime.timezone.utc)
        d = datetime.datetime.fromisoformat(str(ts).replace('Z', '+00:00'))
        return d if d.tzinfo else d.replace(tzinfo=datetime.timezone.utc)
    except Exception: return None


def norm_ts(ts):
    d = parse_ts(ts)
    return d.astimezone(datetime.timezone.utc).isoformat().replace('+00:00', 'Z') if d else None


def sha256_bytes(b): return hashlib.sha256(b).hexdigest()


def sha256_file(p):
    h = hashlib.sha256()
    with open(p, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''): h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------- text matching (one message seen by several sources)
_MD = re.compile(r'[*_`#>~|\[\]()!\\-]+')
def text_key(text, n=48):
    """Source-independent fingerprint of a message's opening words: no origin bracket, no markdown, no whitespace."""
    from claude_projects.origin import origin_body
    t = origin_body(text or '')
    t = unicodedata.normalize('NFKC', t)
    t = _MD.sub(' ', t)
    t = re.sub(r'https?://\S+', ' ', t)
    t = re.sub(r'[^\w]+', '', t.casefold())
    return t[:n]


def same_message(a, b, max_dt=3.0):
    """True when two message records are the same message from different sources (or runs)."""
    if a.get('role') != b.get('role'): return False
    ia, ib = a.get('app_id'), b.get('app_id')
    if ia and ib: return ia == ib
    ta, tb = parse_ts(a.get('created_at')), parse_ts(b.get('created_at'))
    xa, xb = a.get('ui_index'), b.get('ui_index')
    ka, kb = text_key(a.get('text')), text_key(b.get('text'))
    short = min(len(ka), len(kb))
    text_ok = (short >= 8 and ka[:short] == kb[:short]) or (not ka and not kb) or a.get('text_truncated') or b.get('text_truncated')
    if ta and tb:
        return abs((ta - tb).total_seconds()) <= max_dt and bool(text_ok and (short >= 8 or (xa is not None and xa == xb)))
    if xa is not None and xb is not None and a.get('source_thread') == b.get('source_thread'):
        return xa == xb and bool(text_ok)
    return False


def stable_id(m, session_key):
    if m.get('app_id'): return m['app_id']
    if m.get('agent_uuid'): return 'agent-' + m['agent_uuid']
    basis = json.dumps([session_key, m.get('role'), norm_ts(m.get('created_at')) or m.get('ui_index'), text_key(m.get('text'), 64)])
    return 'm-' + hashlib.sha256(basis.encode()).hexdigest()[:24]


# ---------------------------------------------------------------- normalizing each source to one message shape
def _atts_from_row(r):
    out = []
    for a in r.get('attachments') or []:
        if not isinstance(a, dict): continue
        mime = a.get('mime_type') or None
        out.append({'kind': 'image' if (mime or '').startswith('image/') else 'file', 'name': a.get('filename'), 'mime': mime,
                    'size': _int(a.get('size_bytes')), 'file_id': a.get('file_id'), 'origin': 'uploaded'})
    for a in r.get('attached_outputs') or []:
        if not isinstance(a, dict): continue
        kind = a.get('kind') or 'file'
        out.append({'kind': 'link' if kind == 'link' else 'output_file', 'name': a.get('filename'), 'mime': a.get('mime_type') or None,
                    'size': _int(a.get('size_bytes')), 'url': a.get('href') or None, 'path_in_project': a.get('path') or None,
                    'output_id': a.get('id'), 'origin': 'claude_output', 'created_at': norm_ts(a.get('created_at'))})
    return out


def _int(v):
    try: return int(v)
    except Exception: return None


def from_store_row(r):
    """A row of the app's conversation tree (primary-thread timeline, or a thread root) -> message."""
    from claude_projects.origin import is_bot_sent
    person = bool(r.get('author_account_id')) and not r.get('author_agent_id')
    m = {'app_id': r.get('id'), 'role': 'user' if person else 'assistant', 'created_at': norm_ts(r.get('created_at')),
         'text': r.get('body') or '', 'text_format': 'markdown', 'text_truncated': False,
         'author': {k: r.get(k) for k in ('author_account_id', 'author_agent_id', 'author_session_id', 'display_name') if r.get(k)},
         'attachments': _atts_from_row(r), 'links': [x for x in (r.get('links') or []) if isinstance(x, dict)] or None,
         'cards': r.get('cards') or None, 'card_state': r.get('card_state') or None,
         'open_decisions': r.get('open_decisions') or None, 'server_notice': r.get('server_notice') or None,
         'edited_at': norm_ts(r.get('edited_at')), 'in_reply_to': r.get('in_reply_to_message_id') or None,
         'in_timeline': r.get('in_timeline'), 'sources': ['app_store']}
    if r.get('has_thread'):
        m['thread'] = {'id': r.get('thread_root_id') or r.get('id'), 'status': r.get('thread_status'), 'reply_count': _int(r.get('reply_count')),
                       'last_reply_at': norm_ts(r.get('last_reply_at')), 'preview': r.get('thread_preview'),
                       'bound_sessions': [s for s in (r.get('bound_sessions') or []) if isinstance(s, dict)]}
    m['sent_by_bot'] = bool(person and is_bot_sent(m['text']))
    return {k: v for k, v in m.items() if v is not None}


def from_ui_message(x, thread_key, source='read_cache'):
    """A message parsed from the app's transcript (claude_thread_read shape) -> message."""
    from claude_projects.origin import is_bot_sent
    atts = []
    for a in x.get('attachments') or []:
        if not isinstance(a, dict): continue
        atts.append({k: a.get(k) for k in ('kind', 'name', 'mime', 'type_label', 'path_in_project', 'url', 'sha256', 'size', 'path_on_host', 'source')
                     if a.get(k) is not None} | {'ui_id': a.get('id'), 'origin': 'transcript'})
    m = {'ui_index': _int(x.get('index')), 'role': x.get('role') or 'assistant', 'created_at': norm_ts(x.get('time_utc')),
         'text': x.get('text') or '', 'text_format': 'plain', 'text_truncated': bool(x.get('truncated_in_app')),
         'attachments': atts, 'links': x.get('links') or None, 'blocks': x.get('blocks') or None,
         'source_thread': thread_key, 'sources': [source]}
    if x.get('markdown'): m['markdown'] = x['markdown']
    m['sent_by_bot'] = bool(x.get('sent_by_bot')) if 'sent_by_bot' in x else (m['role'] == 'user' and is_bot_sent(m['text']))
    return {k: v for k, v in m.items() if v is not None}


def merge_message(old, new):
    """Fold `new` into `old` (same message). Returns True when anything changed."""
    changed = False
    def put(k, v):
        nonlocal changed
        if v is not None and old.get(k) != v: old[k] = v; changed = True
    if new.get('app_id') and not old.get('app_id'): put('app_id', new['app_id'])
    if new.get('ui_index') is not None and old.get('ui_index') is None: put('ui_index', new['ui_index'])
    # text: the app store's markdown body is the full text; otherwise keep the longest untruncated read
    nt, ot = new.get('text') or '', old.get('text') or ''
    better = (new.get('text_format') == 'markdown' and old.get('text_format') != 'markdown' and nt) or \
             (new.get('text_format') == old.get('text_format') and len(nt) > len(ot)) or \
             (old.get('text_truncated') and not new.get('text_truncated') and len(nt) >= len(ot) * 0.8 and nt)
    if better:
        put('text', nt); put('text_format', new.get('text_format')); old['text_truncated'] = bool(new.get('text_truncated'))
    for k in ('created_at', 'author', 'blocks', 'markdown', 'links', 'cards', 'card_state', 'open_decisions', 'server_notice', 'edited_at',
              'in_reply_to', 'thread', 'in_timeline', 'source_thread'):
        if new.get(k) is not None and (old.get(k) in (None, [], {}) or k in ('thread', 'card_state', 'edited_at')):
            put(k, new[k])
    if new.get('sent_by_bot') and not old.get('sent_by_bot'): put('sent_by_bot', True)
    # attachments: union by (name, kind), richer fields win
    atts = old.setdefault('attachments', []) if new.get('attachments') else []
    for a in new.get('attachments') or []:
        hit = next((b for b in atts if (b.get('name'), b.get('kind') if b.get('kind') != 'output_file' else 'file')
                    == (a.get('name'), a.get('kind') if a.get('kind') != 'output_file' else 'file')), None)
        if hit is None:
            hit = next((b for b in atts if b.get('name') and b.get('name') == a.get('name')), None)
        if hit is None: atts.append(dict(a)); changed = True; continue
        for k, v in a.items():
            if v is not None and hit.get(k) is None: hit[k] = v; changed = True
    srcs = sorted(set(old.get('sources') or []) | set(new.get('sources') or []))
    if srcs != (old.get('sources') or []): old['sources'] = srcs; changed = True
    return changed


def merge_into(existing, incoming, session_key):
    """existing: list of message records (mutated). Returns (added, updated)."""
    added = updated = 0
    by_id = {m['id']: m for m in existing if m.get('id')}
    for n in incoming:
        hit = by_id.get(n.get('app_id') or '') if n.get('app_id') else None
        if hit is None:
            hit = next((m for m in existing if same_message(m, n)), None)
        if hit is None:
            rec = dict(n); rec['id'] = stable_id(n, session_key)
            if rec['id'] in by_id:      # same fingerprint seen before (e.g. an earlier run without a time): merge into it
                if merge_message(by_id[rec['id']], n): updated += 1
                continue
            rec['first_archived_at'] = iso_now()
            existing.append(rec); by_id[rec['id']] = rec; added += 1
        elif merge_message(hit, n): updated += 1
    existing[:] = order_messages(existing)
    return added, updated


def order_messages(msgs):
    """Chronological order. Messages without a time keep their transcript position relative to their neighbours."""
    timed = [m for m in msgs if parse_ts(m.get('created_at'))]
    untimed = [m for m in msgs if not parse_ts(m.get('created_at'))]
    timed.sort(key=lambda m: (parse_ts(m['created_at']), m.get('ui_index') or 0))
    if not untimed: return timed
    untimed.sort(key=lambda m: m.get('ui_index') or 0)
    out = list(timed)
    for u in untimed:
        pos = len(out)
        if u.get('ui_index') is not None:
            later = [i for i, m in enumerate(out) if m.get('ui_index') is not None and m['ui_index'] > u['ui_index'] and m.get('source_thread') == u.get('source_thread')]
            if later: pos = later[0]
        out.insert(pos, u)
    return out


# ---------------------------------------------------------------- local Claude Code transcripts (tool calls, subagents)
SESSION_DIR_RE = re.compile(r'(?:^|-)(cse|session)-([0-9A-Za-z]{16,})$')


def agent_transcript_index(root):
    """{'by_session': {cse_body: [jsonl paths]}, 'unbound': [jsonl paths]} for Claude Code transcripts under root."""
    out = {'by_session': {}, 'unbound': []}
    root = pathlib.Path(root)
    if not root.is_dir(): return out
    for d in sorted(p for p in root.iterdir() if p.is_dir()):
        files = sorted(d.glob('*.jsonl'))
        m = SESSION_DIR_RE.search(d.name)
        if m:
            out['by_session'].setdefault(m.group(2), []).extend(files)
        else:
            out['unbound'].extend(files)
    return out


def id_body(sid):
    if not sid: return None
    for p in ('cse_', 'session_', 'cmsg_'):
        if sid.startswith(p): return sid[len(p):]
    return sid


def _content_text(c):
    if isinstance(c, str): return c
    if isinstance(c, list):
        parts = []
        for b in c:
            if isinstance(b, dict):
                if b.get('type') == 'text': parts.append(b.get('text') or '')
                elif b.get('type') == 'image': parts.append('[image]')
                elif 'text' in b: parts.append(str(b.get('text') or ''))
            elif isinstance(b, str): parts.append(b)
        return '\n'.join(p for p in parts if p)
    return '' if c is None else str(c)


def parse_agent_transcript(path, blob_put=None):
    """One Claude Code JSONL transcript -> (messages, tool_calls, meta). Assistant entries that share an API message id are
    one message; tool_use blocks become tool calls and the matching tool_result fills in the result."""
    msgs, calls, by_call = [], [], {}
    meta = {'file': str(path), 'session_uuid': None, 'cwd': None, 'git_branch': None, 'models': [], 'version': None, 'entries': 0,
            'first_at': None, 'last_at': None, 'summary': None}
    cur = None
    models = []
    with open(path, encoding='utf-8', errors='replace') as f:
        for line in f:
            line = line.strip()
            if not line: continue
            try: d = json.loads(line)
            except Exception: continue
            meta['entries'] += 1
            meta['session_uuid'] = meta['session_uuid'] or d.get('sessionId')
            meta['cwd'] = meta['cwd'] or d.get('cwd'); meta['git_branch'] = meta['git_branch'] or d.get('gitBranch')
            meta['version'] = d.get('version') or meta['version']
            ts = norm_ts(d.get('timestamp'))
            if ts:
                meta['first_at'] = meta['first_at'] or ts; meta['last_at'] = ts
            t = d.get('type')
            if t == 'summary' and d.get('summary'): meta['summary'] = d['summary']
            if t not in ('user', 'assistant'): continue
            msg = d.get('message') if isinstance(d.get('message'), dict) else {}
            content = msg.get('content')
            if t == 'assistant':
                mid = msg.get('id') or d.get('requestId') or d.get('uuid')
                if msg.get('model') and msg['model'] not in models: models.append(msg['model'])
                if cur is None or cur.get('_mid') != mid:
                    cur = {'agent_uuid': d.get('uuid'), '_mid': mid, 'role': 'assistant', 'created_at': ts, 'text': '', 'text_format': 'markdown',
                           'tool_calls': [], 'model': msg.get('model'), 'sidechain': bool(d.get('isSidechain')), 'sources': ['agent_transcript']}
                    msgs.append(cur)
                for b in content if isinstance(content, list) else [{'type': 'text', 'text': _content_text(content)}]:
                    if not isinstance(b, dict): continue
                    if b.get('type') == 'text' and b.get('text'):
                        cur['text'] = (cur['text'] + '\n\n' + b['text']).strip()
                    elif b.get('type') == 'thinking' and b.get('thinking'):
                        cur.setdefault('thinking', []).append(b['thinking'])
                    elif b.get('type') == 'tool_use':
                        call = {'id': b.get('id'), 'name': b.get('name'), 'input': b.get('input'), 'at': ts, 'message_uuid': d.get('uuid'),
                                'result': None, 'is_error': None, 'result_at': None}
                        calls.append(call); by_call[b.get('id')] = call; cur['tool_calls'].append(b.get('id'))
            else:
                cur = None
                if isinstance(content, list) and any(isinstance(b, dict) and b.get('type') == 'tool_result' for b in content):
                    for b in content:
                        if not isinstance(b, dict) or b.get('type') != 'tool_result': continue
                        call = by_call.get(b.get('tool_use_id'))
                        res = _content_text(b.get('content'))
                        if call is None:
                            call = {'id': b.get('tool_use_id'), 'name': None, 'input': None, 'at': None, 'result': None}
                            calls.append(call); by_call[call['id']] = call
                        if len(res) > TEXT_RESULT_CAP and blob_put:
                            info = blob_put(res.encode('utf-8'), 'text/plain')
                            call['result_blob'] = info; res = res[:TEXT_RESULT_CAP]; call['result_truncated'] = True
                        call['result'] = res; call['is_error'] = bool(b.get('is_error')); call['result_at'] = ts
                    continue
                if d.get('isMeta'): continue
                text = _content_text(content)
                if not text.strip(): continue
                msgs.append({'agent_uuid': d.get('uuid'), 'role': 'user', 'created_at': ts, 'text': text, 'text_format': 'plain',
                             'sidechain': bool(d.get('isSidechain')), 'sources': ['agent_transcript']})
    for m in msgs:
        m.pop('_mid', None)
        if not m.get('tool_calls'): m.pop('tool_calls', None)
    meta['models'] = models
    return msgs, calls, meta


# ---------------------------------------------------------------- JSON schema (v1) and a small validator
SCHEMA = {
    '$schema': 'https://json-schema.org/draft/2020-12/schema',
    '$id': 'claude-projects-archive/v1',
    'title': 'Claude Projects Session Archive, schema version 1',
    '$defs': {
        'archive': {'type': 'object', 'required': ['format', 'schema_version', 'created_at', 'updated_at', 'generator', 'totals'],
                    'properties': {'format': {'enum': [FORMAT]}, 'schema_version': {'enum': [SCHEMA_VERSION]}, 'created_at': {'type': 'string'},
                                   'updated_at': {'type': 'string'}, 'generator': {'type': 'object'}, 'totals': {'type': 'object'},
                                   'runs': {'type': 'array'}}},
        'index': {'type': 'object', 'required': ['schema_version', 'generated_at', 'projects', 'standalone', 'totals'],
                  'properties': {'schema_version': {'enum': [SCHEMA_VERSION]}, 'projects': {'type': 'array', 'items': {'$ref': '#/$defs/index_project'}},
                                 'standalone': {'type': 'array'}, 'totals': {'type': 'object'}}},
        'index_project': {'type': 'object', 'required': ['id', 'name', 'path', 'sessions'],
                          'properties': {'id': {'type': 'string'}, 'name': {'type': ['string', 'null']}, 'path': {'type': 'string'},
                                         'sessions': {'type': 'array', 'items': {'$ref': '#/$defs/index_session'}}}},
        'index_session': {'type': 'object', 'required': ['key', 'kind', 'path', 'messages'],
                          'properties': {'key': {'type': 'string'}, 'kind': {'enum': ['primary', 'thread', 'standalone']},
                                         'path': {'type': 'string'}, 'messages': {'type': 'integer'}}},
        'project': {'type': 'object', 'required': ['schema_version', 'id', 'name', 'threads', 'sessions'],
                    'properties': {'schema_version': {'enum': [SCHEMA_VERSION]}, 'id': {'type': 'string'}, 'name': {'type': ['string', 'null']},
                                   'threads': {'type': 'array'}, 'sessions': {'type': 'array'}}},
        'session': {'type': 'object', 'required': ['schema_version', 'key', 'kind', 'title', 'ids', 'counts', 'coverage', 'state', 'updated_at'],
                    'properties': {'schema_version': {'enum': [SCHEMA_VERSION]}, 'key': {'type': 'string'},
                                   'kind': {'enum': ['primary', 'thread', 'standalone']}, 'title': {'type': ['string', 'null']},
                                   'ids': {'type': 'object'}, 'counts': {'type': 'object', 'required': ['messages', 'files', 'tool_calls']},
                                   'coverage': {'type': 'object', 'required': ['complete', 'sources']}, 'state': {'type': 'object'},
                                   'agent_transcripts': {'type': 'array'}}},
        'message': {'type': 'object', 'required': ['id', 'role', 'text', 'sources'],
                    'properties': {'id': {'type': 'string'}, 'role': {'enum': ['user', 'assistant', 'system']}, 'text': {'type': 'string'},
                                   'created_at': {'type': ['string', 'null']}, 'sources': {'type': 'array', 'items': {'type': 'string'}},
                                   'attachments': {'type': 'array'}, 'sent_by_bot': {'type': 'boolean'}}},
        'agent_message': {'type': 'object', 'required': ['id', 'role', 'text'],
                          'properties': {'id': {'type': 'string'}, 'role': {'enum': ['user', 'assistant']}, 'text': {'type': 'string'},
                                         'tool_calls': {'type': 'array', 'items': {'$ref': '#/$defs/tool_call'}}}},
        'tool_call': {'type': 'object', 'required': ['id', 'name'],
                      'properties': {'id': {'type': ['string', 'null']}, 'name': {'type': ['string', 'null']}, 'is_error': {'type': ['boolean', 'null']}}},
        'files': {'type': 'object', 'required': ['schema_version', 'files'],
                  'properties': {'files': {'type': 'array', 'items': {'$ref': '#/$defs/file'}}}},
        'file': {'type': 'object', 'required': ['name', 'kind', 'available'],
                 'properties': {'name': {'type': ['string', 'null']}, 'kind': {'type': 'string'}, 'available': {'type': 'boolean'},
                                'sha256': {'type': 'string'}, 'size': {'type': ['integer', 'null']}, 'blob': {'type': 'string'}}},
    },
}

_TYPES = {'object': dict, 'array': list, 'string': str, 'integer': int, 'boolean': bool, 'null': type(None), 'number': (int, float)}


def validate(obj, ref, path='$'):
    """Errors (list of strings) for obj against SCHEMA['$defs'][ref]. Supports the subset the schema uses."""
    return _val(obj, SCHEMA['$defs'][ref], path)


def _val(o, s, path):
    errs = []
    if '$ref' in s: return _val(o, SCHEMA['$defs'][s['$ref'].rsplit('/', 1)[1]], path)
    if 'enum' in s and o not in s['enum']: errs.append(f'{path}: {o!r} not in {s["enum"]}')
    if 'type' in s:
        ts = s['type'] if isinstance(s['type'], list) else [s['type']]
        ok = any(isinstance(o, _TYPES[t]) and not (t in ('integer', 'number') and isinstance(o, bool)) for t in ts)
        if not ok: errs.append(f'{path}: expected {"/".join(ts)}, got {type(o).__name__}'); return errs
    if isinstance(o, dict):
        for k in s.get('required', []):
            if k not in o: errs.append(f'{path}: missing {k}')
        for k, sub in (s.get('properties') or {}).items():
            if k in o: errs += _val(o[k], sub, f'{path}.{k}')
    if isinstance(o, list) and 'items' in s:
        for i, x in enumerate(o): errs += _val(x, s['items'], f'{path}[{i}]')
    return errs


# ---------------------------------------------------------------- the on-disk archive
class ArchiveBusy(Exception):
    code = 3


class Archive:
    """A private directory (0700, files 0600) with atomic writes that skip unchanged content."""

    def __init__(self, root=None):
        self.root = pathlib.Path(root) if root else default_dir()

    def ensure(self):
        old = os.umask(0o077)
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            for sub in ('blobs/sha256', 'projects', 'runs', 'schema'): (self.root/sub).mkdir(parents=True, exist_ok=True)
        finally: os.umask(old)
        os.chmod(self.root, 0o700)
        return self

    @contextlib.contextmanager
    def lock(self):
        self.ensure()
        f = os.fdopen(os.open(self.root/'.lock', os.O_RDWR | os.O_CREAT, 0o600), 'r+')
        try:
            try: fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise ArchiveBusy(f'another archive export is running on {self.root}; claude_archive_status shows its progress')
            f.seek(0); f.truncate(); f.write(json.dumps({'pid': os.getpid(), 'since': iso_now()})); f.flush()
            yield
        finally:
            try: fcntl.flock(f, fcntl.LOCK_UN)
            except Exception: pass
            f.close()

    def running(self):
        p = self.root/'.lock'
        if not p.exists(): return None
        with open(p, 'a+') as f:
            try: fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except OSError:
                f.seek(0)
                try: return json.loads(f.read() or '{}') or {'pid': None}
                except Exception: return {'pid': None}
            fcntl.flock(f, fcntl.LOCK_UN)
        return None

    # -- files
    def path(self, rel): return self.root/rel

    def _write_bytes(self, rel, data):
        p = self.root/rel
        old = os.umask(0o077)
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            t = p.with_name(f'.{p.name}.{os.getpid()}.tmp')
            with open(t, 'wb') as f: f.write(data)
            os.chmod(t, 0o600); t.replace(p)
        finally: os.umask(old)

    def write_text(self, rel, text):
        """-> True when the file changed."""
        data = text.encode('utf-8'); p = self.root/rel
        try:
            if p.read_bytes() == data: return False
        except FileNotFoundError: pass
        self._write_bytes(rel, data); return True

    def write_json(self, rel, obj): return self.write_text(rel, json.dumps(obj, ensure_ascii=False, indent=1, sort_keys=False, default=str) + '\n')

    def write_jsonl(self, rel, rows):
        return self.write_text(rel, ''.join(json.dumps(r, ensure_ascii=False, sort_keys=True, default=str) + '\n' for r in rows))

    def read_json(self, rel, default=None):
        try: return json.loads((self.root/rel).read_text(encoding='utf-8'))
        except Exception: return default

    def read_jsonl(self, rel):
        out = []
        try:
            with open(self.root/rel, encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try: out.append(json.loads(line))
                        except Exception: pass
        except FileNotFoundError: pass
        return out

    # -- content-addressed blobs
    def blob_rel(self, sha): return f'blobs/sha256/{sha[:2]}/{sha}'

    def has_blob(self, sha): return bool(sha) and (self.root/self.blob_rel(sha)).is_file()

    def put_bytes(self, data, mime=None):
        sha = sha256_bytes(data); rel = self.blob_rel(sha)
        if not (self.root/rel).is_file(): self._write_bytes(rel, data)
        return {'sha256': sha, 'size': len(data), 'blob': rel, 'mime': mime}

    def put_file(self, src, expect_sha=None):
        src = pathlib.Path(src)
        size = src.stat().st_size
        if size > BLOB_CAP: return None
        sha = sha256_file(src)
        if expect_sha and expect_sha != sha: raise ValueError(f'{src.name}: sha256 {sha[:12]} does not match the expected {expect_sha[:12]}')
        rel = self.blob_rel(sha); p = self.root/rel
        if not p.is_file():
            old = os.umask(0o077)
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                t = p.with_name(f'.{p.name}.{os.getpid()}.tmp'); shutil.copyfile(src, t); os.chmod(t, 0o600)
                if sha256_file(t) != sha: t.unlink(); raise ValueError(f'{src.name} changed while it was copied')
                t.replace(p)
            finally: os.umask(old)
        return {'sha256': sha, 'size': size, 'blob': rel}


# ---------------------------------------------------------------- gathering what the plugin can see (no UI)
def _cut(s, n):
    s = re.sub(r'\s+', ' ', s or '').strip()
    return s if len(s) <= n else s[:n - 1].rstrip() + '…'


def thread_title_of(row_or_text):
    t = row_or_text if isinstance(row_or_text, str) else (row_or_text.get('body') or '')
    first = next((ln.strip() for ln in (t or '').splitlines() if ln.strip()), '')
    return _cut(re.sub(r'^[#>*\s]+', '', first), 120) or None


def session_meta(s):
    ctx = s.get('session_context') if isinstance(s.get('session_context'), dict) else {}
    out = {k: s.get(k) for k in ('id', 'title', 'session_status', 'lifecycle_status', 'worker_status', 'connection_status', 'status_bucket',
                                 'environment_id', 'environment_kind', 'origin', 'created_at', 'updated_at', 'permission_mode', 'unread') if s.get(k) not in (None, '')}
    out['model'] = ctx.get('model') or s.get('session_context.model')
    out['effort'] = ctx.get('effort_level') or s.get('session_context.effort_level')
    pts = s.get('post_turn_summary') if isinstance(s.get('post_turn_summary'), dict) else None
    if pts: out['post_turn_summary'] = {k: v for k, v in pts.items() if v not in (None, '')}
    if s.get('tags'): out['tags'] = s['tags']
    return {k: v for k, v in out.items() if v is not None}


class Sources:
    """Everything readable without touching the app, loaded once per run."""

    def __init__(self, store=None, projects=None, idb_sessions=None, cache_dir=None, transcripts_dir=None, attachment_jobs=None, read_cache=None):
        self.store = store or {'channels': [], 'trees': {}, 'sessions': [], 'chat_conversations': []}
        self.projects = projects or []
        self.idb_sessions = idb_sessions or []
        self.cache_dir = pathlib.Path(cache_dir) if cache_dir else None
        self.transcripts = agent_transcript_index(transcripts_dir) if transcripts_dir else {'by_session': {}, 'unbound': []}
        self.attachment_jobs = attachment_jobs or {}
        self._read_cache = read_cache
        self.errors = []

    def cache(self, chan, thread=None):
        if self._read_cache: return self._read_cache(chan, thread)
        if not self.cache_dir: return None
        try: return json.loads((self.cache_dir/(chan + (('.' + thread) if thread else '') + '.json')).read_text(encoding='utf-8'))
        except Exception: return None

    def cached_threads(self, chan):
        if not self.cache_dir: return []
        return sorted(p.name[len(chan) + 1:-5] for p in self.cache_dir.glob(f'{chan}.cmsg_*.json'))

    def channel(self, chan):
        return next((c for c in self.store.get('channels') or [] if c.get('id') == chan), None)

    def tree(self, chan):
        return (self.store.get('trees') or {}).get(chan)

    def transcripts_for(self, session_ids):
        out, seen = [], set()
        for sid in session_ids:
            for p in self.transcripts['by_session'].get(id_body(sid) or '', []):
                if p not in seen: seen.add(p); out.append(p)
        return out


def load_attachment_jobs(dirp):
    """Finished attachment fetches: {(project_id, thread_id|'primary', 'index.n'): meta with path_on_host + sha256}."""
    out = {}
    for p in sorted(pathlib.Path(dirp).glob('*.json')) if dirp and pathlib.Path(dirp).is_dir() else []:
        try: d = json.loads(p.read_text())
        except Exception: continue
        m = d.get('meta') or {}
        if d.get('status') != 'done' or not m.get('available') or not m.get('path_on_host'): continue
        key = (m.get('project_id'), m.get('thread_id') or 'primary', m.get('id') or f"{m.get('message_index')}.1")
        out[key] = m
    return out


def gather(scope=None, cfg=None, store=True):
    """Load every offline source. scope = list of project names / ids (None = all)."""
    from claude_projects import core as C
    from claude_projects import config as cfg_mod
    cfg = cfg or C.CFG
    st = None; errors = []
    if store:
        try:
            r = subprocess.run(cfg_mod.module_argv('claude_projects.conversation_store', C.IDB_PY), capture_output=True, text=True, timeout=240)
            if r.returncode == 0: st = json.loads(r.stdout)
            else: errors.append('app store: ' + ((r.stderr.strip().splitlines() or ['?'])[-1])[:300])
        except Exception as ex: errors.append(f'app store: {ex!r}'[:300])
    snap = C.idb_snapshot(max_age=120)
    rows = C.project_rows(snap, include_archived=True)
    if scope:
        want = set()
        for q in scope: want.add(C._resolve_in(q, snap)['id'])
        rows = [r for r in rows if r['id'] in want]
    src = Sources(store=st, projects=rows, idb_sessions=snap.get('sessions') or [], cache_dir=C.CACHE,
                  transcripts_dir=cfg.get('agent_transcripts_dir') or str(pathlib.Path.home()/'.claude'/'projects'),
                  attachment_jobs=load_attachment_jobs(C.ATT_JOBS))
    src.errors = errors + list((st or {}).get('errors') or [])
    src.scoped = bool(scope)
    return src


# ---------------------------------------------------------------- one Project -> project.json + session units
def _part(tree, name):
    """One section of an app conversation tree as a dict (the app sometimes stores a bare string or list there)."""
    v = tree.get(name) if isinstance(tree, dict) else None
    return v if isinstance(v, dict) else {}


def project_units(src, prow, prev=None):
    """-> (project record, [session units]). A unit = {key, kind, title, ids, incoming messages, meta}; no writing.
    prev = this Project's project.json from earlier runs: the app keeps conversation trees for recently opened Projects
    only, so a thread, session or PR seen once stays in the archive even when today's sources no longer list it."""
    chan = prow['id']; tree_rec = src.tree(chan) or {}; tree = tree_rec.get('tree') if isinstance(tree_rec.get('tree'), dict) else {}
    prev = prev or {}
    channel = src.channel(chan) or {}
    sess_list = [s for s in (_part(tree, 'sessions').get('sessions') or []) if isinstance(s, dict)]
    sessions = {s.get('id'): session_meta(s) for s in sess_list if s.get('id')}
    for s in prev.get('sessions') or []:
        if isinstance(s, dict) and s.get('id') and s['id'] not in sessions: sessions[s['id']] = s
    for s in src.idb_sessions:   # the app's sessions list (flat rows) fills in sessions the tree lacks
        if s.get('id') and s['id'] not in sessions and (s.get('channel_id') == chan): sessions[s['id']] = session_meta(s)
    rows = [r for r in (_part(tree, 'chat').get('rows') or []) if isinstance(r, dict)]
    tl_rows = [r for r in (_part(tree, 'threadList').get('rows') or []) if isinstance(r, dict)]
    pc = src.cache(chan) or {}
    threads = {}
    for r in tl_rows + [r for r in rows if r.get('has_thread')]:
        tid = r.get('thread_root_id') or r.get('id')
        if not tid or not str(tid).startswith('cmsg_'): continue
        t = threads.setdefault(tid, {'id': tid})
        t.update({k: v for k, v in {'title': thread_title_of(r), 'status': r.get('thread_status'), 'created_at': norm_ts(r.get('created_at')),
                                    'last_reply_at': norm_ts(r.get('last_reply_at')), 'reply_count': _int(r.get('reply_count')),
                                    'has_unread': r.get('has_unread'), 'preview': r.get('thread_preview'),
                                    'bound_sessions': [s for s in (r.get('bound_sessions') or []) if isinstance(s, dict)] or None}.items()
                  if v is not None and t.get(k) in (None, [])})
        t['_root'] = r
    for ct in pc.get('threads') or []:
        tid = ct.get('thread_id')
        if not tid: continue
        t = threads.setdefault(tid, {'id': tid})
        for k, v in (('title', ct.get('title')), ('group', ct.get('group')), ('sidebar_status', ct.get('status')), ('age', ct.get('age')),
                     ('pull_requests', ct.get('pull_requests') or None)):
            if v is not None and t.get(k) is None: t[k] = v
    for tid in src.cached_threads(chan):
        threads.setdefault(tid, {'id': tid})
    for pt in prev.get('threads') or []:   # threads archived before: keep them, and fill in what today's sources lack
        tid = pt.get('id') if isinstance(pt, dict) else None
        if not tid: continue
        t = threads.setdefault(tid, {'id': tid})
        for k, v in pt.items():
            if k not in ('archive_key', '_root') and v is not None and t.get(k) in (None, []): t[k] = v
    bindings = _part(tree, 'sessions').get('bindings') or []
    for b in bindings:
        if isinstance(b, list) and len(b) == 2:
            a, c = b
            sid, tid = (a, c) if str(c).startswith('cmsg_') else (c, a)
            if tid in threads and sid:
                bs = threads[tid].setdefault('bound_sessions', []) or []
                if not any(x.get('id') == sid for x in bs): bs.append({'id': sid}); threads[tid]['bound_sessions'] = bs
    primary_sid = prow.get('primary_thread_id') or channel.get('overview_session_id')
    overview = _part(tree, 'sessions').get('overviewSessionId')
    proj = {'schema_version': SCHEMA_VERSION, 'id': chan, 'name': prow.get('name'), 'status': prow.get('status'), 'pinned': prow.get('pinned'),
            'created_at': norm_ts(prow.get('created_at') or channel.get('created_at')), 'last_activity_at': norm_ts(prow.get('last_activity')),
            'primary_session_id': primary_sid, 'overview_session_id': overview,
            'channel': {k: v for k, v in channel.items() if k not in ('caller_relations',)} if channel else prev.get('channel'),
            'app_store': {'present': bool(tree), 'fetched_at': tree_rec.get('fetched_at'), 'message_count': tree_rec.get('message_count'),
                          'timeline_rows': len(rows), 'thread_rows': len(tl_rows)},
            'pull_requests': _part(tree, 'pullRequests').get('answer') or prev.get('pull_requests'),
            'threads': [], 'sessions': sorted(sessions.values(), key=lambda s: s.get('created_at') or '')}
    units = []
    # primary thread: timeline rows + cached primary read
    inc = [from_store_row(r) for r in rows]
    inc += [from_ui_message(x, 'primary') for x in pc.get('messages') or []]
    psids = [x for x in (primary_sid, overview) if x]
    units.append({'key': 'primary', 'kind': 'primary', 'title': f"{prow.get('name')} (primary thread)", 'project': chan, 'thread_id': None,
                  'ids': {'project_id': chan, 'thread_id': 'primary', 'session_ids': psids, 'address': f'{chan}/{primary_sid}' if primary_sid else chan},
                  'incoming': inc, 'cache': pc, 'session_meta': [sessions[s] for s in psids if s in sessions] or
                  [sessions[s] for s in sessions if id_body(s) in {id_body(x) for x in psids}],
                  'agent_files': src.transcripts_for(psids), 'store_rows': len(rows),
                  'store_capped': bool(rows) and len(rows) >= 199, 'latest_index': pc.get('latest_message_index')})
    for tid, t in sorted(threads.items(), key=lambda kv: kv[1].get('created_at') or ''):
        root = t.pop('_root', None)
        tc = src.cache(chan, tid) or {}
        inc = [from_store_row(root)] if root else []
        inc += [from_ui_message(x, tid) for x in tc.get('messages') or []]
        sids = [s.get('id') for s in t.get('bound_sessions') or [] if s.get('id')]
        title = t.get('title') or tc.get('thread_title') or tid
        t['title'] = title
        proj['threads'].append(dict(t, archive_key=f'thread--{tid}'))
        units.append({'key': f'thread--{tid}', 'kind': 'thread', 'title': title, 'project': chan, 'thread_id': tid,
                      'ids': {'project_id': chan, 'thread_id': tid, 'session_ids': sids, 'address': f'{chan}/{tid}'},
                      'incoming': inc, 'cache': tc, 'thread': t,
                      'session_meta': [sessions[s] for s in sids if s in sessions] or [sessions[s] for s in sessions if id_body(s) in {id_body(x) for x in sids}],
                      'agent_files': src.transcripts_for(sids), 'store_rows': 1 if root else 0, 'latest_index': tc.get('latest_message_index')})
    return proj, units


def coverage(msgs, unit, prev=None):
    idx = sorted({m['ui_index'] for m in msgs if m.get('ui_index') is not None})
    latest = max([unit.get('latest_index') or 0] + idx) if idx or unit.get('latest_index') else None
    ui_complete = bool(idx) and idx[0] <= 1 and len(idx) >= (idx[-1] - idx[0] + 1) and (latest is None or idx[-1] >= latest)
    missing_ui = (latest - len([i for i in idx if i >= 1])) if latest else None
    srcs = sorted({s for m in msgs for s in m.get('sources') or []} | ({'agent_transcript'} if unit.get('agent_files') or unit.get('agent_prev') else set()))
    cov = {'sources': srcs, 'ui_first_index': idx[0] if idx else None, 'ui_last_index': idx[-1] if idx else None, 'ui_latest_index': latest,
           'ui_missing': max(0, missing_ui) if missing_ui is not None else None, 'app_store_rows': unit.get('store_rows') or 0}
    if unit['kind'] == 'primary':
        store_full = bool(unit.get('store_rows')) and not unit.get('store_capped')
        cov['app_store_capped'] = bool(unit.get('store_capped'))
        cov['complete'] = bool(ui_complete or store_full)
    elif unit['kind'] == 'thread':
        rc = (unit.get('thread') or {}).get('reply_count')
        n_thread = len([m for m in msgs if m.get('source_thread') == unit.get('thread_id') or 'app_store' in (m.get('sources') or [])])
        cov['reply_count'] = rc
        cov['complete'] = bool(ui_complete or (rc is not None and n_thread >= rc + 1))
    else:
        cov['complete'] = bool(msgs) or bool(unit.get('agent_files') or unit.get('agent_prev'))
    if not cov['complete'] and (prev or {}).get('complete') and msgs and (latest is None or (idx and idx[-1] >= latest)):
        cov['complete'] = True; cov['complete_from_earlier_run'] = True   # today's sources show less; nothing newer is missing
    if not cov['complete']:
        why = []
        if not msgs: why.append('no messages from any source yet')
        elif idx and idx[0] > 1: why.append(f'transcript read starts at message {idx[0]}')
        elif unit['kind'] == 'primary' and unit.get('store_capped'): why.append("the app keeps only the newest 200 timeline rows")
        elif unit['kind'] == 'thread' and cov.get('reply_count') is not None: why.append(f"{cov['reply_count']} replies in the app, fewer archived")
        cov['gap'] = '; '.join(why) or 'older messages not read yet'
    return cov


def session_state(msgs, unit):
    c = unit.get('cache') or {}; cs = c.get('current_state') or {}
    t = unit.get('thread') or {}
    st = {'status': cs.get('status'), 'summary': cs.get('summary'), 'waiting_on': cs.get('waiting_on'), 'as_of': norm_ts(c.get('read_at')),
          'thread_status': t.get('status'), 'sidebar_group': t.get('group'), 'has_unread': t.get('has_unread')}
    sm = unit.get('session_meta') or []
    if sm:
        s = sm[-1]
        st['session'] = {k: s.get(k) for k in ('id', 'session_status', 'status_bucket', 'worker_status', 'connection_status', 'model', 'effort',
                                              'environment_kind', 'permission_mode') if s.get(k) is not None}
        if s.get('post_turn_summary'): st['post_turn_summary'] = s['post_turn_summary']
    users = [m for m in msgs if m.get('role') == 'user']
    asst = [m for m in msgs if m.get('role') == 'assistant']
    if users: st['last_ask'] = {'id': users[-1]['id'], 'at': users[-1].get('created_at'), 'sent_by_bot': bool(users[-1].get('sent_by_bot')), 'text': _cut(users[-1].get('text'), 1200)}
    if asst: st['last_reply'] = {'id': asst[-1]['id'], 'at': asst[-1].get('created_at'), 'text': _cut(asst[-1].get('text'), 1200)}
    if msgs: st['last_message_at'] = next((m.get('created_at') for m in reversed(msgs) if m.get('created_at')), None)
    items = []
    if st.get('thread_status') in ('needs_input', 'needs_attention', 'blocked', 'failed'): items.append(f"thread status in the app: {st['thread_status']}")
    if st.get('waiting_on'): items.append(f"waiting on {st['waiting_on']} (as of the last read)")
    pts = st.get('post_turn_summary') or {}
    if pts.get('needs_action'): items.append('the session says: ' + _cut(pts['needs_action'], 300))
    for pc in c.get('permission_cards') or []:
        items.append('permission card: ' + _cut(f"{pc.get('type') or ''} {pc.get('target') or ''} {pc.get('prompt') or ''}", 240))
    for m in msgs[-20:]:
        for d in m.get('open_decisions') or []:
            items.append('open decision: ' + _cut(json.dumps(d, ensure_ascii=False) if not isinstance(d, str) else d, 240))
    st['open_items'] = items
    return {k: v for k, v in st.items() if v not in (None, [], {})} | {'open_items': items}


# ---------------------------------------------------------------- rendering
def _ct(ts):
    try:
        from claude_projects import core as C
        return C.ct(ts)
    except Exception: return ts


def render_transcript(title, msgs, meta):
    out = [f'# {title}', '', f"Archived transcript ({len(msgs)} messages). Ids: {meta.get('ids', {}).get('address')}. "
           'Bot-sent user messages start with `[sent by Grok Bot]`.', '']
    for m in msgs:
        who = 'User (bot-sent)' if m.get('sent_by_bot') else ('User' if m.get('role') == 'user' else 'Claude')
        out.append(f"### {who} · {_ct(m.get('created_at')) or 'time unknown'}" + (f" · #{m['ui_index']}" if m.get('ui_index') is not None else ''))
        out.append('')
        out.append((m.get('text') or '').rstrip() + (' …(cut short in the app)' if m.get('text_truncated') else ''))
        for a in m.get('attachments') or []:
            bits = [a.get('kind') or 'file', a.get('name') or '']
            if a.get('blob'): bits.append(f"saved: {a['blob']}")
            elif a.get('url'): bits.append(a['url'])
            out.append(f"- attachment: {' · '.join(b for b in bits if b)}")
        th = m.get('thread')
        if th: out.append(f"- started thread {th.get('id')} ({th.get('status') or 'status unknown'}, {th.get('reply_count') or 0} replies)")
        out.append('')
    return '\n'.join(out).rstrip() + '\n'


def render_agent_md(msgs, meta):
    out = [f"# Agent transcript {meta.get('session_uuid')}", '', f"cwd {meta.get('cwd')} · branch {meta.get('git_branch')} · models {', '.join(meta.get('models') or [])}", '']
    for m in msgs:
        out.append(f"### {'User' if m['role'] == 'user' else 'Claude'} · {_ct(m.get('created_at'))}{' · subagent' if m.get('sidechain') else ''}")
        out.append('')
        if m.get('text'): out.append(m['text'].rstrip()); out.append('')
        for c in m.get('tool_calls') or []:
            inp = json.dumps(c.get('input'), ensure_ascii=False)
            out.append(f"- tool `{c.get('name')}`: `{_cut(inp, 400)}`" + (' (error)' if c.get('is_error') else ''))
            if c.get('result'): out.append('  - result: ' + _cut(c['result'], 600))
        out.append('')
    return '\n'.join(out).rstrip() + '\n'


def render_handoff(proj_name, unit, sess, msgs):
    st = sess['state']; cov = sess['coverage']; ids = sess['ids']
    lines = [f"# Handoff: {sess['title']}", '',
             f"**What this is.** A {'primary (orchestrator) thread' if sess['kind'] == 'primary' else 'child thread' if sess['kind'] == 'thread' else sess['kind']}"
             + (f" of the Claude Code Project \"{proj_name}\"" if proj_name else '') + '.',
             f"- Address for the claude-projects tools: `{ids.get('address')}`"]
    for s in sess.get('sessions') or []:
        lines.append(f"- Session `{s.get('id')}`: model {s.get('model') or 'unknown'}, effort {s.get('effort') or 'unknown'}, "
                     f"{s.get('environment_kind') or 'environment unknown'}, status {s.get('session_status') or s.get('status_bucket') or 'unknown'}")
    lines += ['', '**Current state.**']
    if st.get('status') or st.get('summary'):
        lines.append(f"- Last read ({_ct(st.get('as_of'))}): {st.get('status') or 'unknown'}: {_cut(st.get('summary'), 400)}")
    if st.get('thread_status'): lines.append(f"- Thread status in the app: {st['thread_status']}")
    if (st.get('post_turn_summary') or {}).get('status_detail'): lines.append(f"- Session summary: {_cut(st['post_turn_summary']['status_detail'], 300)}")
    if st.get('last_message_at'): lines.append(f"- Last message: {_ct(st['last_message_at'])}")
    la = st.get('last_ask')
    lines += ['', '**Last ask.**', (f"- {_ct(la.get('at'))}{' (bot-sent)' if la.get('sent_by_bot') else ''}: {_cut(la.get('text'), 700)}" if la else '- none archived')]
    lr = st.get('last_reply')
    lines += ['', '**Last reply.**', (f"- {_ct(lr.get('at'))}: {_cut(lr.get('text'), 900)}" if lr else '- none archived')]
    lines += ['', '**Open items.**'] + ([f'- {x}' for x in st.get('open_items') or []] or ['- none found'])
    lines += ['', '**Archive coverage.**',
              f"- {sess['counts']['messages']} messages, {sess['counts']['files']} files ({sess['counts']['files_saved']} saved), "
              f"{sess['counts']['tool_calls']} tool calls in local agent transcripts; sources: {', '.join(cov.get('sources') or []) or 'none'}",
              f"- Complete: {'yes' if cov.get('complete') else 'no: ' + (cov.get('gap') or 'gap')}",
              '', '**To continue.** Read `messages.jsonl` (one message per line, oldest first) or `transcript.md`; files are listed in '
              '`files.json` with their blob paths; `agent/` holds full tool-call transcripts when the session ran on this host. '
              'To continue in Claude, send to the address above with claude_thread_send; elsewhere, give this file and the transcript to the next agent.']
    return '\n'.join(lines).rstrip() + '\n'


# ---------------------------------------------------------------- writing one session
def _files_for(ar, msgs, unit, src, prev_files):
    """Copy every attachment the plugin already has into the blob store; list the rest. -> (files, copied, bytes)."""
    prev = {(f.get('message_id'), f.get('name'), f.get('kind')): f for f in prev_files}
    files, copied = [], 0
    chan = unit.get('project'); tkey = unit.get('thread_id') or 'primary'
    for m in msgs:
        for a in m.get('attachments') or []:
            kind = a.get('kind') or 'file'
            f = {'message_id': m['id'], 'name': a.get('name'), 'kind': kind, 'mime': a.get('mime'), 'size': a.get('size'),
                 'file_id': a.get('file_id'), 'ui_id': a.get('ui_id'), 'url': a.get('url'), 'path_in_project': a.get('path_in_project'),
                 'origin': a.get('origin'), 'available': False}
            old = prev.get((m['id'], a.get('name'), kind))
            path = a.get('path_on_host'); sha = a.get('sha256')
            if not path and a.get('ui_id') and chan:
                j = src.attachment_jobs.get((chan, tkey, a['ui_id']))
                if j and (not a.get('name') or not j.get('name') or j.get('name') == a.get('name')): path, sha = j.get('path_on_host'), j.get('sha256')
            if kind in ('link', 'pull_request'):
                f['note'] = 'a link: no file to save'
            elif sha and ar.has_blob(sha):
                f.update(available=True, sha256=sha, blob=ar.blob_rel(sha), size=(ar.root/ar.blob_rel(sha)).stat().st_size, source='fetched by the plugin')
            elif path and os.path.isfile(path):
                try:
                    info = ar.put_file(path, expect_sha=sha)
                    if info: f.update(available=True, sha256=info['sha256'], size=info['size'], blob=info['blob'], source='fetched by the plugin'); copied += 1
                    else: f['note'] = 'larger than the archive copies'
                except Exception as ex: f['note'] = f'not copied: {ex}'[:200]
            elif old and old.get('available') and ar.has_blob(old.get('sha256')):
                f.update({k: old[k] for k in ('available', 'sha256', 'blob', 'source') if k in old})
            else:
                f['note'] = 'bytes not fetched yet (export with fetch_files=true, or claude_thread_attachment_get)' if a.get('ui_id') else \
                            'listed by the app; the bytes are reachable only by opening the message in the app (ui id unknown)'
            if f.get('available'):
                a['blob'] = f['blob']; a['sha256'] = f['sha256']
            files.append({k: v for k, v in f.items() if v is not None})
    return files, copied


def _write_agent(ar, base, paths, prev_counts):
    """Local Claude Code transcripts -> agent/<id>/messages.jsonl (+ subagents). -> (summaries, tool_calls, msgs, files)."""
    summaries, n_calls, n_msgs, files = [], 0, 0, []
    for p in paths:
        p = pathlib.Path(p)
        tid = p.stem
        put = lambda b, mime: ar.put_bytes(b, mime)
        msgs, calls, meta = parse_agent_transcript(p, put)
        by = {c['id']: c for c in calls if c.get('id')}
        rows = []
        for m in msgs:
            r = dict(m); r['id'] = 'agent-' + (m.get('agent_uuid') or hashlib.sha256(json.dumps([m.get('created_at'), m.get('text')[:200]]).encode()).hexdigest()[:24])
            if m.get('tool_calls'): r['tool_calls'] = [by.get(c) or {'id': c, 'name': None} for c in m['tool_calls']]
            rows.append(r)
        ar.write_jsonl(f'{base}/agent/{tid}/messages.jsonl', rows)
        ar.write_text(f'{base}/agent/{tid}/transcript.md', render_agent_md(rows, meta))
        raw = ar.put_file(p)
        if raw: files.append({'name': p.name, 'kind': 'agent_transcript_raw', 'available': True, 'sha256': raw['sha256'], 'size': raw['size'], 'blob': raw['blob'],
                              'mime': 'application/x-ndjson', 'origin': 'local Claude Code transcript'})
        subs = []
        sd = p.parent/tid/'subagents'
        for sp in sorted(sd.glob('*.jsonl')) if sd.is_dir() else []:
            sm, sc, smeta = parse_agent_transcript(sp, put)
            sby = {c['id']: c for c in sc if c.get('id')}
            srows = [dict(m, id='agent-' + (m.get('agent_uuid') or str(i)), tool_calls=[sby.get(c) or {'id': c, 'name': None} for c in m.get('tool_calls') or []] or None)
                     for i, m in enumerate(sm)]
            srows = [{k: v for k, v in r.items() if v is not None} for r in srows]
            ar.write_jsonl(f'{base}/agent/{tid}/subagents/{sp.stem}.jsonl', srows)
            try: smeta['agent_meta'] = json.loads((sd/(sp.stem + '.meta.json')).read_text())
            except Exception: pass
            subs.append({'id': sp.stem, 'messages': len(srows), 'tool_calls': len(sc), 'first_at': smeta['first_at'], 'last_at': smeta['last_at'],
                         'agent_type': (smeta.get('agent_meta') or {}).get('agentType') if isinstance(smeta.get('agent_meta'), dict) else None})
            n_calls += len(sc); n_msgs += len(srows)
            rs = ar.put_file(sp)
            if rs: files.append({'name': f'{tid}/subagents/{sp.name}', 'kind': 'agent_transcript_raw', 'available': True, 'sha256': rs['sha256'],
                                 'size': rs['size'], 'blob': rs['blob'], 'mime': 'application/x-ndjson', 'origin': 'local Claude Code subagent transcript'})
        n_calls += len(calls); n_msgs += len(rows)
        summaries.append({'id': tid, 'path': f'agent/{tid}/messages.jsonl', 'session_uuid': meta['session_uuid'], 'cwd': meta['cwd'], 'git_branch': meta['git_branch'],
                          'models': meta['models'], 'first_at': meta['first_at'], 'last_at': meta['last_at'], 'messages': len(rows), 'tool_calls': len(calls),
                          'subagents': subs})
    return summaries, n_calls, n_msgs, files


def write_unit(ar, base, unit, src, proj_name=None, extra_incoming=None):
    """Merge a session's incoming messages into its folder. -> stats dict."""
    existing = ar.read_jsonl(f'{base}/messages.jsonl')
    before = len(existing)
    incoming = list(unit.get('incoming') or []) + list(extra_incoming or [])
    added, updated = merge_into(existing, incoming, unit['key'])
    prev_files = (ar.read_json(f'{base}/files.json') or {}).get('files') or []
    prev = ar.read_json(f'{base}/session.json') or {}
    unit = remember(unit, prev)
    files, copied = _files_for(ar, existing, unit, src, prev_files)
    if unit.get('agent_files'):
        agent, n_calls, n_agent_msgs, agent_files = _write_agent(ar, base, unit['agent_files'], None)
    else:   # transcripts archived by an earlier run stay (their files are still in the folder)
        agent = prev.get('agent_transcripts') or []
        n_calls, n_agent_msgs = ((prev.get('counts') or {}).get(k) or 0 for k in ('tool_calls', 'agent_messages'))
        agent_files = [f for f in prev_files if 'Claude Code' in str(f.get('origin') or '')] if agent else []
        if agent: unit['agent_prev'] = True
    files += agent_files
    ar.write_jsonl(f'{base}/messages.jsonl', existing)
    ar.write_json(f'{base}/files.json', {'schema_version': SCHEMA_VERSION, 'files': files})
    sess = {'schema_version': SCHEMA_VERSION, 'key': unit['key'], 'kind': unit['kind'], 'title': unit.get('title'), 'project': proj_name,
            'ids': unit['ids'], 'sessions': unit.get('session_meta') or [], 'thread': {k: v for k, v in (unit.get('thread') or {}).items() if k != 'archive_key'} or None,
            'counts': {'messages': len(existing), 'user': sum(1 for m in existing if m.get('role') == 'user'),
                       'assistant': sum(1 for m in existing if m.get('role') == 'assistant'),
                       'files': len(files), 'files_saved': sum(1 for f in files if f.get('available')),
                       'file_bytes': sum(int(f.get('size') or 0) for f in files if f.get('available')),
                       'tool_calls': n_calls, 'agent_messages': n_agent_msgs, 'agent_transcripts': len(agent)},
            'coverage': coverage(existing, unit, prev.get('coverage')), 'state': session_state(existing, unit), 'agent_transcripts': agent,
            'first_archived_at': prev.get('first_archived_at') or iso_now(), 'updated_at': prev.get('updated_at')}
    sess = {k: v for k, v in sess.items() if v is not None}
    body_changed = {k: v for k, v in sess.items() if k != 'updated_at'} != {k: v for k, v in prev.items() if k != 'updated_at'}
    if body_changed or not prev: sess['updated_at'] = iso_now()
    ar.write_json(f'{base}/session.json', sess)
    ar.write_text(f'{base}/transcript.md', render_transcript(sess['title'] or unit['key'], existing, sess))
    ar.write_text(f'{base}/HANDOFF.md', render_handoff(proj_name, unit, sess, existing))
    return {'key': unit['key'], 'kind': unit['kind'], 'title': sess['title'], 'path': base, 'messages': len(existing), 'added': added, 'updated': updated,
            'before': before, 'files': len(files), 'files_saved': sess['counts']['files_saved'], 'files_copied': copied,
            'file_bytes': sess['counts']['file_bytes'], 'tool_calls': n_calls, 'agent_transcripts': len(agent), 'complete': sess['coverage']['complete'],
            'gap': sess['coverage'].get('gap'), 'last_message_at': sess['state'].get('last_message_at'), 'sources': sess['coverage']['sources']}


def remember(unit, prev):
    """Fill what this run's sources lack from the session's earlier record (title, ids, the sessions behind it)."""
    if not prev: return unit
    u = dict(unit)
    if prev.get('title') and (not u.get('title') or u.get('title') == u.get('thread_id')): u['title'] = prev['title']
    ids = dict(prev.get('ids') or {}); ids.update({k: v for k, v in (u.get('ids') or {}).items() if v not in (None, [], '')})
    sids = list((prev.get('ids') or {}).get('session_ids') or [])
    for x in (u.get('ids') or {}).get('session_ids') or []:
        if x not in sids: sids.append(x)
    if sids: ids['session_ids'] = sids
    u['ids'] = ids
    have = {m.get('id') for m in u.get('session_meta') or []}
    u['session_meta'] = list(u.get('session_meta') or []) + [m for m in prev.get('sessions') or [] if isinstance(m, dict) and m.get('id') not in have]
    if u.get('kind') == 'thread':
        t = dict(prev.get('thread') or {}); t.update({k: v for k, v in (u.get('thread') or {}).items() if v not in (None, [])})
        u['thread'] = t
    return u


def project_base(proj): return f"projects/{slug(proj.get('name'))}--{proj['id']}"
def unit_base(pbase, key): return f'{pbase}/sessions/{key}'


# ---------------------------------------------------------------- sessions outside Projects
def standalone_units(src, bound_bodies):
    """Sessions the app lists that belong to no Project thread, and local transcripts not tied to any archived thread."""
    units, seen = [], set()
    rows = list(src.idb_sessions) + [s for s in src.store.get('sessions') or [] if isinstance(s, dict)]
    for s in rows:
        sid = s.get('id')
        if not sid or id_body(sid) in bound_bodies or id_body(sid) in seen: continue
        seen.add(id_body(sid))
        meta = session_meta(s)
        units.append({'key': sid, 'kind': 'standalone', 'title': meta.get('title') or sid, 'project': None, 'thread_id': None,
                      'ids': {'session_id': sid, 'address': sid}, 'incoming': [], 'session_meta': [meta], 'agent_files': src.transcripts_for([sid])})
    for body, paths in sorted(src.transcripts['by_session'].items()):
        if body in bound_bodies or body in seen: continue
        seen.add(body)
        units.append({'key': f'local--{body}', 'kind': 'standalone', 'title': f'Local Claude Code session {body}', 'project': None, 'thread_id': None,
                      'ids': {'session_id': f'cse_{body}', 'address': None}, 'incoming': [], 'session_meta': [], 'agent_files': paths})
    groups = {}
    for p in src.transcripts['unbound']: groups.setdefault(p.parent.name, []).append(p)
    for d, paths in sorted(groups.items()):
        for p in paths:
            units.append({'key': f'local--{slug(d)}--{p.stem}', 'kind': 'standalone', 'title': f'Local Claude Code session in {d} ({p.stem})',
                          'project': None, 'thread_id': None, 'ids': {'session_id': p.stem, 'address': None, 'local_dir': d}, 'incoming': [],
                          'session_meta': [], 'agent_files': [p]})
    for u in units:   # the conversation of a local-only session is its agent transcript's text
        if u['agent_files'] and not u['incoming']:
            for p in u['agent_files']:
                ms, _c, _m = parse_agent_transcript(p)
                u['incoming'] += [{'role': m['role'], 'created_at': m.get('created_at'), 'text': m.get('text') or '', 'text_format': m.get('text_format'),
                                   'agent_uuid': m.get('agent_uuid'), 'sources': ['agent_transcript']} for m in ms if not m.get('sidechain') and (m.get('text') or '').strip()]
    return units


# ---------------------------------------------------------------- live reads (only where the offline sources leave a gap)
def _quiet(C, max_wait=120.0):
    """Wait while other bots' interactive work (sends, reads, presses) waits for the app."""
    t0 = time.time()
    while time.time() - t0 < max_wait:
        try:
            if not C.interactive_waiting(): return True
        except Exception: return True
        time.sleep(3)
    return False


def live_candidates(stats_by_key, units_by_key, live):
    out = []
    for key, st in stats_by_key.items():
        u = units_by_key.get(key)
        if not u or u['kind'] not in ('primary', 'thread'): continue
        if live == 'all' or not st['complete']:
            out.append((0 if st['messages'] <= 1 else 1, -(parse_ts(st.get('last_message_at')) or datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)).timestamp(), key))
    out.sort()
    return [k for _, _, k in out]


def run_live(ar, src, units_by_key, bases, stats_by_key, opts, state, progress):
    from claude_projects import core as C
    done = set(state.get('live_done') or [])
    keys = [k for k in live_candidates(stats_by_key, units_by_key, opts['live']) if k not in done]
    res = {'candidates': len(keys) + len(done & set(stats_by_key)), 'read': 0, 'skipped_done': len(done), 'failed': [], 'deferred': [], 'seconds': 0.0}
    t0 = time.time(); prev_bulk = C._BULK_CTX; C._BULK_CTX = True   # bulk lane: other bots' sends and reads go first
    try:
        for key in keys:
            if res['read'] >= opts['max_live_reads'] or time.time() - t0 > opts['live_budget_s']:
                res['deferred'].append(key); continue
            u = units_by_key[key]
            _quiet(C)
            progress(phase='live', current=key, live_read=res['read'])
            r = None
            for attempt in range(3):
                try:
                    r = C.op_read(u['project'], u.get('thread_id'), refresh=True, max_messages=0, history_pages=opts['history_pages'],
                                  expand=True, stay=True, lock_wait=opts.get('lock_wait', 600))
                    break
                except C.Interrupted as ex:    # preempted by interactive work: step aside, then try again
                    if 'SIGTERM' in str(ex) or 'watchdog' in str(ex): raise
                    _quiet(C); time.sleep(5 * (attempt + 1))
                except C.Busy:
                    _quiet(C); time.sleep(10 * (attempt + 1))
                except Exception as ex:
                    res['failed'].append({'key': key, 'error': f'{type(ex).__name__}: {ex}'[:300]}); break
            if r is None:
                if not any(f['key'] == key for f in res['failed']): res['deferred'].append(key)
                continue
            res['read'] += 1
            inc = [from_ui_message(x, u.get('thread_id') or 'primary', 'live_read') for x in r.get('messages') or []]
            u = dict(u, cache=r, latest_index=r.get('latest_message_index') or u.get('latest_index'))
            units_by_key[key] = u
            stats_by_key[key] = write_unit(ar, bases[key], u, src, u.get('_proj_name'), extra_incoming=inc)
            stats_by_key[key]['live_read'] = True
            done.add(key); state['live_done'] = sorted(done); ar.write_json('state.json', state)
            time.sleep(opts['throttle_s'])
    finally:
        C._BULK_CTX = prev_bulk
        if res['read']:
            try:
                with C.ui_lock('home archive'): C.go_home()
            except Exception: pass
    res['seconds'] = round(time.time() - t0, 1)
    return res


def fetch_files(ar, src, units_by_key, bases, stats_by_key, opts, progress):
    """Opt-in: fetch attachments the plugin has not fetched yet, through the plugin's attachment reader (read-only)."""
    from claude_projects import core as C
    res = {'fetched': 0, 'failed': [], 'left': 0}
    todo = []
    for key, base in bases.items():
        u = units_by_key.get(key)
        if not u or u['kind'] not in ('primary', 'thread'): continue
        for f in (ar.read_json(f'{base}/files.json') or {}).get('files') or []:
            if not f.get('available') and f.get('ui_id') and f.get('kind') in ('image', 'file', 'output_file'):
                todo.append((key, f))
    prev_bulk = C._BULK_CTX; C._BULK_CTX = True
    try:
        for key, f in todo:
            if res['fetched'] + len(res['failed']) >= opts['max_file_fetches']: res['left'] += 1; continue
            u = units_by_key[key]; _quiet(C); progress(phase='files', current=f"{key} {f.get('ui_id')}")
            try:
                r = C.op_attachment_get(u['project'], u.get('thread_id'), attachment_id=f['ui_id'], as_='path', stay=True)
                if r.get('path_on_host') and os.path.isfile(r['path_on_host']): res['fetched'] += 1
                else: res['failed'].append({'key': key, 'file': f.get('name'), 'error': r.get('note') or 'not available'})
            except Exception as ex:
                res['failed'].append({'key': key, 'file': f.get('name'), 'error': f'{type(ex).__name__}: {ex}'[:200]})
            time.sleep(opts['throttle_s'])
        if res['fetched']:
            src.attachment_jobs = load_attachment_jobs(C.ATT_JOBS)
            for key in {k for k, _ in todo}:
                u = units_by_key[key]
                stats_by_key[key] = dict(write_unit(ar, bases[key], u, src, u.get('_proj_name')), live_read=stats_by_key[key].get('live_read'))
    finally: C._BULK_CTX = prev_bulk
    return res


# ---------------------------------------------------------------- export
ARCHIVE_README = """# Claude Projects Session Archive

Written by claude-projects (`claude-projects archive export`). Format `{fmt}`, schema version {ver}; the JSON Schema is
`schema/archive-v1.schema.json`. Private: this folder is readable only by its owner (0700) and may hold anything the
sessions held, including file contents. Keep it private.

How to use it as the next agent:
1. `index.json` lists every Project and session with its folder, message count, last message time and coverage.
2. In a session folder, read `HANDOFF.md` first (what it is, current state, last ask, open items), then
   `messages.jsonl` (one JSON message per line, oldest first: id, role, author, created_at (UTC), text, attachments,
   sources) or `transcript.md` (the same, readable). `session.json` has the ids, the Claude sessions behind the thread
   (model and effort as recorded by the app), state and coverage.
3. `files.json` lists the session's files. Saved bytes are in `blobs/sha256/<2 hex>/<sha256>`; check them with sha256.
4. `agent/<id>/messages.jsonl` (when present) is the full local Claude Code transcript of a session that ran on the
   app's host: every tool call with its input and result, plus `subagents/`.
5. `coverage.complete=false` (with `gap`) means older messages exist in Claude that are not in the archive yet.

A message whose text starts with a `[sent by ...]` bracket was typed by a bot through the plugin, not by the person.
"""


def _prog(ar, state):
    def progress(**kw):
        state.update(kw, updated_at=iso_now())
        ar.write_json('state.json', state)
    return progress


def export(root=None, projects=None, live='gaps', max_live_reads=25, history_pages=30, fetch=False, max_file_fetches=20,
           agent_transcripts=True, throttle_s=4.0, live_budget_s=2700.0, resume=True, run_id=None, src=None, include_extras=True):
    """Capture everything into the archive. -> run report (also saved as runs/<run_id>.json)."""
    if live not in LIVE_POLICIES: raise ValueError(f'live must be one of {", ".join(LIVE_POLICIES)}')
    ar = Archive(root)
    old_umask = os.umask(0o077)
    try:
        with ar.lock(): return _export(ar, projects, live, max_live_reads, history_pages, fetch, max_file_fetches, agent_transcripts, throttle_s,
                                       live_budget_s, resume, run_id, src, include_extras)
    finally: os.umask(old_umask)


def _export(ar, projects, live, max_live_reads, history_pages, fetch, max_file_fetches, agent_transcripts, throttle_s, live_budget_s, resume, run_id,
            src, include_extras):
    if True:
        prev_state = ar.read_json('state.json') or {}
        opts = {'projects': projects or None, 'live': live, 'max_live_reads': int(max_live_reads), 'history_pages': int(history_pages), 'fetch_files': bool(fetch),
                'max_file_fetches': int(max_file_fetches), 'agent_transcripts': bool(agent_transcripts), 'throttle_s': float(throttle_s),
                'live_budget_s': float(live_budget_s)}
        resuming = bool(resume and prev_state.get('run_id') and not prev_state.get('finished_at') and prev_state.get('options', {}).get('projects') == opts['projects']
                        and (not run_id or run_id == prev_state['run_id']))
        rid = prev_state['run_id'] if resuming else (run_id or utcnow().strftime('%Y%m%dT%H%M%SZ') + '-' + hashlib.sha256(os.urandom(8)).hexdigest()[:6])
        state = {'run_id': rid, 'pid': os.getpid(), 'started_at': prev_state.get('started_at') if resuming else iso_now(), 'phase': 'gather', 'options': opts,
                 'resumed': resuming, 'live_done': prev_state.get('live_done') if resuming else [], 'finished_at': None}
        progress = _prog(ar, state); progress()
        t0 = time.time()
        if src is None: src = gather(projects)
        if not agent_transcripts: src.transcripts = {'by_session': {}, 'unbound': []}
        report = {'run_id': rid, 'started_at': state['started_at'], 'options': opts, 'resumed': resuming, 'archive_dir': str(ar.root),
                  'source_errors': list(src.errors), 'projects': [], 'standalone': [], 'errors': []}
        units_by_key, bases, stats, proj_rec = {}, {}, {}, {}
        bound = set()
        progress(phase='offline', projects_total=len(src.projects))
        old_paths = {p.get('id'): p.get('path') for p in (ar.read_json('index.json') or {}).get('projects') or []}
        for i, prow in enumerate(src.projects):
            try:
                pbase = old_paths.get(prow.get('id')) or project_base(prow)
                prev_proj = ar.read_json(f'{pbase}/project.json') or {}
                known = {t.get('id') for t in prev_proj.get('threads') or [] if isinstance(t, dict)}
                folders = [d.name[len('thread--'):] for d in sorted((ar.root/pbase/'sessions').glob('thread--cmsg_*')) if d.is_dir()]
                prev_proj['threads'] = list(prev_proj.get('threads') or []) + [{'id': t} for t in folders if t not in known]
                proj, units = project_units(src, prow, prev_proj)
            except Exception as ex:
                report['errors'].append({'project': prow.get('name'), 'error': f'{type(ex).__name__}: {ex}'[:300]}); continue
            proj_rec[proj['id']] = (proj, pbase)
            for u in units:
                for s in u['ids'].get('session_ids') or []: bound.add(id_body(s))
                if u.get('thread_id'): bound.add(id_body(u['thread_id']))
                gk = f"{proj['id']}::{u['key']}"; u['_proj_name'] = proj['name']
                units_by_key[gk] = u; bases[gk] = unit_base(pbase, u['key'])
                try: stats[gk] = write_unit(ar, bases[gk], u, src, proj['name'])
                except Exception as ex: report['errors'].append({'project': proj['name'], 'session': u['key'], 'error': f'{type(ex).__name__}: {ex}'[:300]})
            ar.write_json(f'{pbase}/project.json', proj)
            progress(phase='offline', projects_done=i + 1)
        if include_extras and not getattr(src, 'scoped', False):
            for u in standalone_units(src, bound):
                gk = f"standalone::{u['key']}"; units_by_key[gk] = u; bases[gk] = f"standalone/sessions/{slug(u['key'])[:40]}--{hashlib.sha256(u['key'].encode()).hexdigest()[:8]}"
                try: stats[gk] = write_unit(ar, bases[gk], u, src, None)
                except Exception as ex: report['errors'].append({'session': u['key'], 'error': f'{type(ex).__name__}: {ex}'[:300]})
            chats = src.store.get('chat_conversations') or []
            if chats: ar.write_json('chats.json', {'schema_version': SCHEMA_VERSION, 'note': 'Claude chat conversations the app lists (titles and ids only: '
                                                   'the plugin does not read chat bodies)', 'conversations': chats})
        report['offline_s'] = round(time.time() - t0, 1)
        if live != 'none':
            progress(phase='live')
            report['live'] = run_live(ar, src, units_by_key, bases, stats, opts, state, progress)
        if fetch:
            progress(phase='files')
            report['file_fetch'] = fetch_files(ar, src, units_by_key, bases, stats, opts, progress)
        progress(phase='index')
        index = build_index(ar, proj_rec, stats, bases)
        for chan, (proj, pbase) in proj_rec.items():
            ar.write_text(f'{pbase}/README.md', render_project_md(proj, [stats[k] for k in stats if k.startswith(chan + '::')]))
        report['totals'] = index['totals']
        report['projects'] = [{'id': chan, 'name': proj['name'], 'path': pbase, 'sessions': [stats[k] for k in stats if k.startswith(chan + '::')]}
                              for chan, (proj, pbase) in proj_rec.items()]
        report['standalone'] = [st for k, st in stats.items() if k.startswith('standalone::')]
        report['added'] = sum(s['added'] for s in stats.values()); report['updated'] = sum(s['updated'] for s in stats.values())
        report['gaps'] = [{'key': k, 'title': s['title'], 'gap': s.get('gap')} for k, s in stats.items() if not s['complete']]
        report['finished_at'] = iso_now(); report['seconds'] = round(time.time() - t0, 1)
        ar.write_json(f'runs/{rid}.json', report)
        man = ar.read_json('ARCHIVE.json') or {}
        runs = [r for r in man.get('runs') or [] if r.get('run_id') != rid]
        runs.append({'run_id': rid, 'finished_at': report['finished_at'], 'seconds': report['seconds'], 'added': report['added'], 'updated': report['updated'],
                     'live_reads': (report.get('live') or {}).get('read', 0), 'errors': len(report['errors']), 'scope': opts['projects'] or 'all'})
        ar.write_json('ARCHIVE.json', {'format': FORMAT, 'schema_version': SCHEMA_VERSION, 'created_at': man.get('created_at') or iso_now(),
                                       'updated_at': report['finished_at'], 'generator': {'name': 'claude-projects', 'version': generator_version()},
                                       'totals': index['totals'], 'runs': runs[-50:],
                                       'layout': {'index': 'index.json', 'schema': 'schema/archive-v1.schema.json', 'blobs': 'blobs/sha256/<2 hex>/<sha256>',
                                                  'projects': 'projects/<slug>--<chan_id>/', 'standalone': 'standalone/sessions/'}})
        ar.write_json('schema/archive-v1.schema.json', SCHEMA)
        ar.write_text('README.md', ARCHIVE_README.format(fmt=FORMAT, ver=SCHEMA_VERSION))
        state.update(phase='done', finished_at=report['finished_at'], current=None); progress()
        return summarize(report)


def summarize(report):
    s = {k: report.get(k) for k in ('run_id', 'archive_dir', 'started_at', 'finished_at', 'seconds', 'offline_s', 'resumed', 'added', 'updated', 'totals',
                                    'live', 'file_fetch', 'source_errors')}
    s['errors'] = report.get('errors')[:20]
    s['gaps'] = len(report.get('gaps') or []); s['gaps_sample'] = (report.get('gaps') or [])[:10]
    s['report'] = f"runs/{report['run_id']}.json"
    return s


def build_index(ar, proj_rec, stats, bases):
    """index.json over everything in the archive (also Projects outside this run's scope, read from their folders)."""
    old = ar.read_json('index.json') or {}
    projects = {p['id']: p for p in old.get('projects') or []}
    for chan, (proj, pbase) in proj_rec.items():
        kept = {s['key']: s for s in (projects.get(chan) or {}).get('sessions') or []}
        kept.update({stats[k]['key']: _idx_sess(stats[k]) for k in stats if k.startswith(chan + '::')})
        sess = sorted(kept.values(), key=lambda s: (s['kind'] != 'primary', s['key']))
        projects[chan] = {'id': chan, 'name': proj['name'], 'path': pbase, 'status': proj.get('status'), 'last_activity_at': proj.get('last_activity_at'),
                          'threads': len(proj['threads']), 'sessions': sess}
    standalone = {s['key']: s for s in old.get('standalone') or []}
    for k, st in stats.items():
        if k.startswith('standalone::'): standalone[st['key']] = _idx_sess(st)
    plist = sorted(projects.values(), key=lambda p: p.get('last_activity_at') or '', reverse=True)
    allsess = [s for p in plist for s in p['sessions']] + list(standalone.values())
    totals = {'projects': len(plist), 'sessions': len(allsess), 'messages': sum(s['messages'] for s in allsess),
              'tool_calls': sum(s.get('tool_calls') or 0 for s in allsess), 'files': sum(s.get('files') or 0 for s in allsess),
              'files_saved': sum(s.get('files_saved') or 0 for s in allsess), 'file_bytes': sum(s.get('file_bytes') or 0 for s in allsess),
              'complete_sessions': sum(1 for s in allsess if s.get('complete')), 'blobs': sum(1 for _ in (ar.root/'blobs').rglob('*') if _.is_file()),
              'blob_bytes': sum(_.stat().st_size for _ in (ar.root/'blobs').rglob('*') if _.is_file())}
    idx = {'schema_version': SCHEMA_VERSION, 'generated_at': iso_now(), 'projects': plist, 'standalone': sorted(standalone.values(), key=lambda s: s['key']), 'totals': totals}
    prev = {k: v for k, v in old.items() if k != 'generated_at'}
    if prev != {k: v for k, v in idx.items() if k != 'generated_at'}: ar.write_json('index.json', idx)
    else: idx = old
    return idx


def _idx_sess(st):
    return {k: st.get(k) for k in ('key', 'kind', 'title', 'path', 'messages', 'tool_calls', 'files', 'files_saved', 'file_bytes', 'agent_transcripts',
                                   'last_message_at', 'complete', 'gap')}


def render_project_md(proj, sess_stats):
    lines = [f"# {proj['name']}", '', f"Claude Code Project `{proj['id']}`, primary session `{proj.get('primary_session_id')}`. "
             f"Status {proj.get('status')}, last activity {_ct(proj.get('last_activity_at'))}.", '',
             '| session | kind | messages | tool calls | files saved | complete | last message |', '|---|---|---|---|---|---|---|']
    for s in sorted(sess_stats, key=lambda s: (s['kind'] != 'primary', -(parse_ts(s.get('last_message_at')) or datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)).timestamp())):
        lines.append(f"| [{_cut(s['title'], 70).replace('|', '/')}](sessions/{s['key']}/HANDOFF.md) | {s['kind']} | {s['messages']} | {s['tool_calls']} | "
                     f"{s['files_saved']}/{s['files']} | {'yes' if s['complete'] else 'no'} | {_ct(s.get('last_message_at')) or ''} |")
    models = sorted({f"{x.get('model')} / {x.get('effort')}" for x in proj.get('sessions') or [] if x.get('model')})
    if models: lines += ['', 'Models / effort seen on this Project\'s sessions: ' + ', '.join(models)]
    return '\n'.join(lines) + '\n'


# ---------------------------------------------------------------- status, list, read, verify
def status(root=None):
    ar = Archive(root)
    man = ar.read_json('ARCHIVE.json') or {}
    st = ar.read_json('state.json') or {}
    run = ar.running()
    out = {'archive_dir': str(ar.root), 'exists': ar.root.is_dir(), 'running': bool(run), 'runner': run,
           'schema_version': man.get('schema_version'), 'updated_at': man.get('updated_at'), 'updated_local': _ct(man.get('updated_at')),
           'totals': man.get('totals'), 'last_runs': (man.get('runs') or [])[-5:]}
    if st:
        cur = {k: st.get(k) for k in ('run_id', 'phase', 'started_at', 'finished_at', 'updated_at', 'projects_total', 'projects_done', 'current', 'live_read', 'resumed')}
        cur['live_done'] = len(st.get('live_done') or [])
        if not run and not st.get('finished_at'): cur['note'] = 'this run stopped before it finished; the next export resumes its live reads'
        out['current_run'] = cur
    try: out['mode'] = oct(ar.root.stat().st_mode & 0o777)
    except Exception: pass
    return out


def _find_project(idx, q):
    if not q: return None
    ps = idx.get('projects') or []
    qq = (q or '').casefold().strip()
    for test in (lambda p: p['id'] == q, lambda p: (p.get('name') or '').casefold() == qq, lambda p: slug(p.get('name')) == slug(q),
                 lambda p: (p.get('name') or '').casefold().startswith(qq), lambda p: qq in (p.get('name') or '').casefold()):
        hit = [p for p in ps if test(p)]
        if len(hit) == 1: return hit[0]
        if len(hit) > 1: raise LookupError(f'project {q!r} is ambiguous in the archive: ' + ', '.join(p['name'] for p in hit[:8]))
    raise LookupError(f'no archived project matches {q!r}; archived: ' + ', '.join(p['name'] or p['id'] for p in ps[:30]))


def list_archive(root=None, project=None):
    ar = Archive(root); idx = ar.read_json('index.json')
    if not idx: return {'archive_dir': str(ar.root), 'empty': True, 'note': 'nothing archived yet: run claude_archive_export'}
    if project == 'standalone':
        return {'archive_dir': str(ar.root), project: idx.get(project) or []}
    if project:
        p = _find_project(idx, project)
        return {'archive_dir': str(ar.root), 'project': p}
    return {'archive_dir': str(ar.root), 'totals': idx.get('totals'), 'generated_at': idx.get('generated_at'),
            'projects': [{k: p.get(k) for k in ('id', 'name', 'path', 'status', 'last_activity_at', 'threads')} |
                         {'sessions': len(p['sessions']), 'messages': sum(s['messages'] for s in p['sessions']),
                          'complete_sessions': sum(1 for s in p['sessions'] if s.get('complete'))} for p in idx['projects']],
            'standalone': len(idx.get('standalone') or [])}


def _find_session(sessions, q):
    if not q or q in ('primary', 'main', 'overview'):
        hit = [s for s in sessions if s['kind'] == 'primary']
        if hit: return hit[0]
        if len(sessions) == 1: return sessions[0]
        raise LookupError('pass session= (a thread id, title or key)')
    qq = q.casefold()
    for test in (lambda s: s['key'] == q or s['key'].endswith('--' + q), lambda s: (s.get('title') or '').casefold() == qq,
                 lambda s: (s.get('title') or '').casefold().startswith(qq), lambda s: qq in (s.get('title') or '').casefold()):
        hit = [s for s in sessions if test(s)]
        if len(hit) == 1: return hit[0]
        if len(hit) > 1: raise LookupError(f'session {q!r} is ambiguous: ' + '; '.join(_cut(s.get('title'), 60) for s in hit[:8]))
    raise LookupError(f'no archived session matches {q!r}')


def read_archive(root=None, project=None, session=None, part='handoff', offset=0, limit=50):
    """A session's handoff bundle (part=handoff), a page of messages, the markdown transcript, the files list, or the
    local agent transcript. project = name / chan_ id or 'standalone'."""
    ar = Archive(root); idx = ar.read_json('index.json')
    if not idx: raise LookupError('nothing archived yet: run claude_archive_export')
    if project == 'standalone': sessions = idx.get(project) or []
    else: sessions = _find_project(idx, project)['sessions']
    s = _find_session(sessions, session); base = s['path']
    sess = ar.read_json(f'{base}/session.json') or {}
    offset, limit = max(0, int(offset or 0)), max(1, min(500, int(limit or 50)))
    out = {'archive_dir': str(ar.root), 'path': base, 'key': s['key'], 'title': s.get('title'), 'part': part}
    if part == 'handoff':
        msgs = ar.read_jsonl(f'{base}/messages.jsonl')
        out.update(session=sess, handoff_md=(ar.root/base/'HANDOFF.md').read_text(encoding='utf-8') if (ar.root/base/'HANDOFF.md').is_file() else None,
                   recent_messages=[_slim(m) for m in msgs[-limit:]], messages_total=len(msgs),
                   files=[{k: f.get(k) for k in ('name', 'kind', 'available', 'blob', 'size')} for f in ((ar.read_json(f'{base}/files.json') or {}).get('files') or [])][:50])
    elif part == 'messages':
        msgs = ar.read_jsonl(f'{base}/messages.jsonl')
        out.update(messages=msgs[offset:offset + limit], offset=offset, total=len(msgs), next_offset=offset + limit if offset + limit < len(msgs) else None)
    elif part == 'transcript':
        t = (ar.root/base/'transcript.md').read_text(encoding='utf-8')
        out.update(text=t[offset:offset + _ANSWER_LIMIT], offset=offset, total_chars=len(t), next_offset=offset + _ANSWER_LIMIT if offset + _ANSWER_LIMIT < len(t) else None)
    elif part == 'files':
        out.update(files=(ar.read_json(f'{base}/files.json') or {}).get('files') or [])
    elif part == 'agent':
        rows = []
        for a in sess.get('agent_transcripts') or []: rows += ar.read_jsonl(f"{base}/{a['path']}")
        out.update(messages=rows[offset:offset + limit], offset=offset, total=len(rows), next_offset=offset + limit if offset + limit < len(rows) else None,
                   transcripts=sess.get('agent_transcripts'))
    else: raise ValueError('part must be handoff | messages | transcript | files | agent')
    return out


def _slim(m, n=4000):
    r = {k: m.get(k) for k in ('id', 'role', 'created_at', 'sent_by_bot', 'ui_index') if m.get(k) is not None}
    r['text'] = (m.get('text') or '')[:n] + ('…' if len(m.get('text') or '') > n else '')
    if m.get('attachments'): r['attachments'] = [{k: a.get(k) for k in ('kind', 'name', 'blob', 'url') if a.get(k)} for a in m['attachments']]
    return r


def verify(root=None, hashes=True):
    """Schema + integrity check of the whole archive: every JSON file against the schema, every saved file's sha256,
    no duplicate message ids, index entries that point at real folders."""
    ar = Archive(root); errs = []; n = {'sessions': 0, 'messages': 0, 'agent_messages': 0, 'files_checked': 0, 'duplicates': 0}
    man = ar.read_json('ARCHIVE.json'); idx = ar.read_json('index.json')
    if man is None: return {'ok': False, 'errors': ['ARCHIVE.json missing'], 'checked': n}
    errs += validate(man, 'archive', 'ARCHIVE.json'); errs += validate(idx or {}, 'index', 'index.json')
    for pdir in sorted((ar.root/'projects').glob('*/project.json')):
        errs += validate(ar.read_json(str(pdir.relative_to(ar.root))) or {}, 'project', str(pdir.relative_to(ar.root)))
    for sj in sorted(ar.root.glob('**/sessions/*/session.json')):
        base = str(sj.parent.relative_to(ar.root)); n['sessions'] += 1
        sess = ar.read_json(f'{base}/session.json') or {}
        errs += validate(sess, 'session', f'{base}/session.json')
        ids = set()
        for i, m in enumerate(ar.read_jsonl(f'{base}/messages.jsonl')):
            n['messages'] += 1; errs += validate(m, 'message', f'{base}/messages.jsonl[{i}]')
            if m.get('id') in ids: n['duplicates'] += 1; errs.append(f'{base}: duplicate message id {m.get("id")}')
            ids.add(m.get('id'))
        if sess.get('counts', {}).get('messages') != len(ids): errs.append(f'{base}: session.json counts {sess.get("counts", {}).get("messages")} messages, file has {len(ids)}')
        for a in sess.get('agent_transcripts') or []:
            for i, m in enumerate(ar.read_jsonl(f"{base}/{a['path']}")):
                n['agent_messages'] += 1; errs += validate(m, 'agent_message', f"{base}/{a['path']}[{i}]")
        fj = ar.read_json(f'{base}/files.json') or {'schema_version': SCHEMA_VERSION, 'files': []}
        errs += validate(fj, 'files', f'{base}/files.json')
        for f in fj.get('files') or []:
            if not f.get('available'): continue
            p = ar.root/(f.get('blob') or '')
            if not p.is_file(): errs.append(f"{base}: blob missing for {f.get('name')}"); continue
            if hashes:
                n['files_checked'] += 1
                if sha256_file(p) != f.get('sha256'): errs.append(f"{base}: sha256 mismatch for {f.get('name')}")
    for p in (idx or {}).get('projects') or []:
        for s in p.get('sessions') or []:
            if not (ar.root/s['path']/'session.json').is_file(): errs.append(f"index.json: {s['path']} has no session.json")
    bad_mode = [str(x.relative_to(ar.root)) for x in [ar.root, *ar.root.rglob('*')] if (x.stat().st_mode & 0o077)]
    if bad_mode: errs.append(f'{len(bad_mode)} paths readable by others, e.g. {bad_mode[:3]}')
    return {'ok': not errs, 'errors': errs[:100], 'error_count': len(errs), 'checked': n, 'archive_dir': str(ar.root)}


# ---------------------------------------------------------------- background job + CLI
def running(root=None):
    try: return Archive(root).running()
    except Exception: return None


def start_background(argv_tail, root=None):
    """Start `claude-projects archive export ...` as a detached job (survives an MCP restart) unless one runs already."""
    from claude_projects import core as C
    ar = Archive(root).ensure()
    if ar.running(): return dict(status(root), started=False, note='an export is already running; this is its progress')
    exe = os.environ.get('CLAUDE_PROJECTS_BIN') or str(pathlib.Path(__file__).resolve().parent.parent/'claude-projects')
    how = C.spawn_job([exe, '--json', 'archive', 'export', *argv_tail], 'archive')
    for _ in range(40):
        time.sleep(.25)
        if ar.running(): break
    return dict(status(root), started=True, how=how, note='export started in the background; poll claude_archive_status')


def export_argv(a):
    """The worker's arguments for a background export (the same options, without --background)."""
    t = ['--live', a.live, '--max-live-reads', str(a.max_live_reads), '--history-pages', str(a.history_pages), '--max-file-fetches', str(a.max_file_fetches),
         '--throttle', str(a.throttle), '--live-budget-min', str(a.live_budget_min)]
    for p in a.project or []: t += ['--project', p]
    if a.fetch_files: t.append('--fetch-files')
    if a.no_agent_transcripts: t.append('--no-agent-transcripts')
    if a.no_resume: t.append('--no-resume')
    if a.run_id: t += ['--run-id', a.run_id]
    if a.dir: t += ['--dir', a.dir]
    return t


def add_cli(sp):
    s = sp.add_parser('archive', help='Session Archive: save every session the plugin can see to a private on-disk archive (read-only toward Claude)')
    a = s.add_subparsers(dest='archive_cmd', required=True)
    e = a.add_parser('export', help='capture all Projects (or --project ...) into the archive; incremental and idempotent')
    e.add_argument('--project', action='append', help='name or chan_ id (repeat); default: every Project and standalone sessions')
    e.add_argument('--live', choices=LIVE_POLICIES, default='gaps', help="gaps (default): live-read only threads the offline sources don't cover; all; none")
    e.add_argument('--max-live-reads', type=int, default=25); e.add_argument('--history-pages', type=int, default=30)
    e.add_argument('--fetch-files', action='store_true', help='also fetch attachments the plugin has not fetched yet (opens them in the app)')
    e.add_argument('--max-file-fetches', type=int, default=20); e.add_argument('--throttle', type=float, default=4.0, help='seconds between live reads')
    e.add_argument('--live-budget-min', type=float, default=45.0); e.add_argument('--no-agent-transcripts', action='store_true')
    e.add_argument('--no-resume', action='store_true'); e.add_argument('--run-id'); e.add_argument('--background', action='store_true')
    e.add_argument('--dir', help='archive directory (default: config archive_dir)')
    for name, hlp in (('status', 'progress of the running export and archive totals'), ('verify', 'schema and sha256 check of the whole archive')):
        x = a.add_parser(name, help=hlp); x.add_argument('--dir')
        if name == 'verify': x.add_argument('--no-hashes', action='store_true')
    x = a.add_parser('list', help='archived Projects, or one Project\'s sessions'); x.add_argument('--project'); x.add_argument('--dir')
    x = a.add_parser('read', help="a session's handoff bundle, messages, transcript, files or agent transcript")
    x.add_argument('project', help="name, chan_ id or 'standalone'"); x.add_argument('--session'); x.add_argument('--part', default='handoff', choices=('handoff', 'messages', 'transcript', 'files', 'agent'))
    x.add_argument('--offset', type=int, default=0); x.add_argument('--limit', type=int, default=50); x.add_argument('--dir')


def run_cli(a):
    c = a.archive_cmd
    try:
        if c == 'export':
            if a.background: return start_background(export_argv(a), a.dir)
            return export(a.dir, a.project, a.live, a.max_live_reads, a.history_pages, a.fetch_files, a.max_file_fetches, not a.no_agent_transcripts,
                          a.throttle, a.live_budget_min * 60, not a.no_resume, a.run_id)
        if c == 'status': return status(a.dir)
        if c == 'verify': return verify(a.dir, not a.no_hashes)
        if c == 'list': return list_archive(a.dir, a.project)
        if c == 'read': return read_archive(a.dir, a.project, a.session, a.part, a.offset, a.limit)
    except ArchiveBusy as ex:
        return dict(status(getattr(a, 'dir', None)), error='Busy', message=str(ex), code=3)
    except LookupError as ex:
        return {'error': 'NotFound', 'message': str(ex), 'code': 2}
    raise ValueError(c)
