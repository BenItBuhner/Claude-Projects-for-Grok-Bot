"""Session Archive (claude_projects/archive.py): capture, layout, schema, idempotent re-runs, handoff reads, integrity
checks, the live-read gap filler and the read-only guarantee. Synthetic data only: no app, no display, no network."""
import asyncio, json, pathlib, re
import pytest
from claude_projects import archive as AR

CHAN = 'chan_ARCH000000000000000001'
PRIMARY = 'cse_ARCH000000000000000001'
THREAD = 'cmsg_ARCH000000000000000001THREAD0000000001'
SESS = 'cse_ARCH0000000000000000S2'


def store_fixture():
    rows = [
        {'id': 'cmsg_ARCH000000000000000001M1', 'author_account_id': 'user_1', 'body': '[sent by Grok Bot]\nPlease measure accuracy on the held-out set.',
         'created_at': '2026-11-29T10:00:00.100000Z', 'in_timeline': True, 'attachments': [{'file_id': 'file_1', 'filename': 'notes.md', 'mime_type': 'text/plain', 'size_bytes': '12'}]},
        {'id': 'cmsg_ARCH000000000000000001M2', 'author_agent_id': 'cagt_1', 'author_session_id': PRIMARY, 'body': '**Started** a thread for it.',
         'created_at': '2026-11-29T10:01:00.000000Z', 'in_timeline': True, 'links': [{'kind': 'thread', 'thread_id': THREAD}]},
        {'id': THREAD, 'author_agent_id': 'cagt_1', 'body': 'Measure accuracy on held-out recordings', 'created_at': '2026-11-29T10:01:30Z',
         'has_thread': True, 'thread_root_id': THREAD, 'thread_status': 'needs_input', 'reply_count': '2', 'in_timeline': False,
         'bound_sessions': [{'id': SESS, 'status': 'active', 'status_bucket': 'blocked'}],
         'attached_outputs': [{'kind': 'link', 'filename': 'PR #5 benchmark', 'href': 'https://github.com/example/repo/pull/5', 'id': 'cmsg_x'}]},
    ]
    sessions = [{'id': 'session_ARCH000000000000000001', 'title': 'Project coordinator', 'session_status': 'idle', 'environment_kind': 'ccs',
                 'session_context': {'model': 'claude-test-1', 'effort_level': 'low'}, 'post_turn_summary': {'needs_action': 'reply to the thread'}},
                {'id': SESS, 'title': 'Measure accuracy', 'session_status': 'idle', 'environment_kind': 'bridge',
                 'session_context': {'model': 'claude-test-1', 'effort_level': 'high'}}]
    return {'channels': [{'id': CHAN, 'name': 'Doppler Demo', 'overview_session_id': PRIMARY, 'created_at': '2026-11-01T00:00:00Z'}],
            'trees': {CHAN: {'fetched_at': '2026-11-29T11:00:00Z', 'message_count': 3, 'tree': {
                'chat': {'rows': rows}, 'threadList': {'rows': [rows[2]]},
                'sessions': {'overviewSessionId': 'session_ARCH000000000000000001', 'sessions': sessions, 'bindings': [[THREAD, SESS]]},
                'pullRequests': {'answer': {'branch_statuses': []}}}}},
            'sessions': [{'id': 'session_STANDALONE00000000000001', 'title': 'Desktop app theme', 'session_status': 'idle'}],
            'chat_conversations': [{'uuid': 'u1', 'name': 'A chat'}]}


def write_transcript(root):
    d = root / f'-home-user-repo--claude-worktrees-bridge-{SESS.replace("_", "-")}'
    d.mkdir(parents=True)
    lines = [
        {'type': 'user', 'uuid': 'u1', 'sessionId': 'S1', 'timestamp': '2026-11-29T10:02:00Z', 'cwd': '/repo', 'gitBranch': 'main',
         'message': {'role': 'user', 'content': 'Measure accuracy please'}},
        {'type': 'assistant', 'uuid': 'a1', 'sessionId': 'S1', 'timestamp': '2026-11-29T10:02:05Z',
         'message': {'id': 'msg_1', 'role': 'assistant', 'model': 'claude-test-1', 'content': [{'type': 'text', 'text': 'Running the benchmark.'}]}},
        {'type': 'assistant', 'uuid': 'a2', 'sessionId': 'S1', 'timestamp': '2026-11-29T10:02:06Z',
         'message': {'id': 'msg_1', 'role': 'assistant', 'content': [{'type': 'tool_use', 'id': 'tu_1', 'name': 'Bash', 'input': {'command': 'pytest -q'}}]}},
        {'type': 'user', 'uuid': 'u2', 'sessionId': 'S1', 'timestamp': '2026-11-29T10:02:30Z',
         'message': {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'tu_1', 'content': '12 passed', 'is_error': False}]}},
        {'type': 'queue-operation', 'operation': 'enqueue', 'sessionId': 'S1'},
    ]
    f = d / 'S1.jsonl'; f.write_text(''.join(json.dumps(x) + '\n' for x in lines))
    sub = d / 'S1' / 'subagents'; sub.mkdir(parents=True)
    (sub / 'agent-a1.jsonl').write_text(json.dumps({'type': 'assistant', 'uuid': 's1', 'isSidechain': True, 'timestamp': '2026-11-29T10:02:10Z',
                                                    'message': {'id': 'm9', 'role': 'assistant', 'content': [{'type': 'tool_use', 'id': 'tu_9', 'name': 'Read', 'input': {'file_path': '/repo/a'}}]}}) + '\n')
    (sub / 'agent-a1.meta.json').write_text(json.dumps({'agentType': 'Explore'}))
    (root / '-home-user').mkdir()
    (root / '-home-user' / 'L1.jsonl').write_text(json.dumps({'type': 'user', 'uuid': 'l1', 'timestamp': '2026-11-20T10:00:00Z',
                                                              'message': {'role': 'user', 'content': 'hello from a local CLI session'}}) + '\n')
    return f


@pytest.fixture
def env(tmp_path):
    cache = tmp_path / 'cache'; cache.mkdir()
    att = tmp_path / 'att.png'; att.write_bytes(b'\x89PNG\r\n\x1a\nfake image bytes')
    sha = AR.sha256_file(att)
    (cache / f'{CHAN}.json').write_text(json.dumps({
        'read_at': '2026-11-29T11:00:00Z', 'latest_message_index': 2,
        'current_state': {'status': 'waiting_on_user', 'summary': 'Waiting for the go-ahead', 'waiting_on': 'user'},
        'threads': [{'title': 'Measure accuracy on held-out recordings Waiting on you', 'thread_id': THREAD, 'group': 'Waiting on you'}],
        'messages': [{'index': 1, 'role': 'user', 'text': '[sent by Grok Bot] Please measure accuracy on the held-out set.', 'time_utc': '2026-11-29T10:00:00.100Z'},
                     {'index': 2, 'role': 'assistant', 'text': 'Started a thread for it.', 'time_utc': '2026-11-29T10:01:00.000Z',
                      'attachments': [{'kind': 'output_file', 'name': 'chart.png', 'mime': 'image/png', 'id': '2.1', 'path_on_host': str(att), 'sha256': sha}]}]}))
    (cache / f'{CHAN}.{THREAD}.json').write_text(json.dumps({
        'read_at': '2026-11-29T11:00:00Z', 'latest_message_index': 3, 'thread_title': 'Measure accuracy',
        'messages': [{'index': 2, 'role': 'assistant', 'text': 'Benchmark done: 91%.', 'time_utc': '2026-11-29T10:30:00Z'},
                     {'index': 3, 'role': 'assistant', 'text': 'Should I open the PR?', 'time_utc': '2026-11-29T10:31:00Z'}]}))
    tr = tmp_path / 'transcripts'; write_transcript(tr)
    def make():
        return AR.Sources(store=store_fixture(), projects=[{'id': CHAN, 'name': 'Doppler Demo', 'primary_thread_id': PRIMARY, 'status': 'active',
                                                           'last_activity': '2026-11-29T10:31:00Z', 'created_at': '2026-11-01T00:00:00Z', 'pinned': False}],
                          idb_sessions=[], cache_dir=cache, transcripts_dir=tr)
    return {'root': tmp_path / 'archive', 'make': make, 'sha': sha}


def run(env, **kw):
    return AR.export(env['root'], live='none', src=env['make'](), **kw)


def test_export_layout_schema_and_privacy(env):
    r = run(env)
    root = env['root']
    for f in ('ARCHIVE.json', 'index.json', 'README.md', 'schema/archive-v1.schema.json', f"runs/{r['run_id']}.json", 'state.json'):
        assert (root / f).is_file(), f
    base = root / 'projects' / f'doppler-demo--{CHAN}' / 'sessions'
    for k in ('primary', f'thread--{THREAD}'):
        for f in ('session.json', 'messages.jsonl', 'transcript.md', 'HANDOFF.md', 'files.json'):
            assert (base / k / f).is_file(), (k, f)
    assert (root.stat().st_mode & 0o777) == 0o700
    assert all(not (p.stat().st_mode & 0o077) for p in root.rglob('*'))
    v = AR.verify(root)
    assert v['ok'], v['errors']
    assert v['checked']['files_checked'] >= 2 and v['checked']['duplicates'] == 0


def test_store_and_ui_reads_merge_without_duplicates(env):
    run(env)
    ar = AR.Archive(env['root'])
    msgs = ar.read_jsonl(f'projects/doppler-demo--{CHAN}/sessions/primary/messages.jsonl')
    # 3 app rows (2 timeline + the thread root) + 2 cached transcript messages that are the same 2 timeline messages
    assert len(msgs) == 3, [m['text'][:30] for m in msgs]
    first = msgs[0]
    assert first['id'] == 'cmsg_ARCH000000000000000001M1' and first['ui_index'] == 1 and first['sent_by_bot']
    assert set(first['sources']) == {'app_store', 'read_cache'} and first['text_format'] == 'markdown'
    second = next(m for m in msgs if m['id'] == 'cmsg_ARCH000000000000000001M2')
    att = next(a for a in second['attachments'] if a['name'] == 'chart.png')
    assert att['sha256'] == env['sha'] and att['blob'].startswith('blobs/sha256/')
    assert (env['root'] / att['blob']).read_bytes().startswith(b'\x89PNG')


def test_rerun_is_idempotent(env):
    r1 = run(env)
    assert r1['added'] > 0
    snap = {p: p.read_bytes() for p in env['root'].rglob('*') if p.is_file() and 'runs' not in p.parts and p.name not in ('state.json', 'ARCHIVE.json', '.lock')}
    r2 = run(env)
    assert r2['added'] == 0 and r2['updated'] == 0
    after = {p: p.read_bytes() for p in snap}
    assert [str(p) for p in snap if snap[p] != after[p]] == []
    assert AR.verify(env['root'])['ok']


def test_new_messages_are_appended_on_the_next_run(env):
    run(env)
    s = env['make']()
    s.store['trees'][CHAN]['tree']['chat']['rows'].append({'id': 'cmsg_ARCH000000000000000001M9', 'author_account_id': 'user_1',
                                                            'body': 'A new question from the person', 'created_at': '2026-11-30T09:00:00Z', 'in_timeline': True})
    r = AR.export(env['root'], live='none', src=s)
    assert r['added'] == 1
    sess = AR.read_archive(env['root'], 'Doppler', None, 'handoff')
    assert sess['session']['state']['last_ask']['text'] == 'A new question from the person'
    assert not sess['session']['state']['last_ask']['sent_by_bot']


def test_threads_sessions_and_agent_transcripts(env):
    run(env)
    ar = AR.Archive(env['root'])
    base = f'projects/doppler-demo--{CHAN}/sessions/thread--{THREAD}'
    sess = ar.read_json(f'{base}/session.json')
    assert sess['kind'] == 'thread' and sess['title'] == 'Measure accuracy on held-out recordings'
    assert sess['sessions'][0]['model'] == 'claude-test-1' and sess['sessions'][0]['effort'] == 'high'
    assert sess['coverage']['complete'] and sess['counts']['messages'] == 3    # root + 2 replies = reply_count + 1
    assert sess['counts']['tool_calls'] == 2 and sess['counts']['agent_transcripts'] == 1
    agent = ar.read_jsonl(f"{base}/{sess['agent_transcripts'][0]['path']}")
    calls = [c for m in agent for c in m.get('tool_calls') or []]
    assert calls[0]['name'] == 'Bash' and calls[0]['input'] == {'command': 'pytest -q'} and calls[0]['result'] == '12 passed'
    assert [m['text'] for m in agent if m['role'] == 'assistant'] == ['Running the benchmark.']   # one API message = one message
    sub = sess['agent_transcripts'][0]['subagents'][0]
    assert sub['id'] == 'agent-a1' and sub['tool_calls'] == 1 and sub['agent_type'] == 'Explore'
    files = ar.read_json(f'{base}/files.json')['files']
    raw = [f for f in files if f['kind'] == 'agent_transcript_raw']
    assert len(raw) == 2 and all((env['root'] / f['blob']).is_file() for f in raw)
    proj = ar.read_json(f'projects/doppler-demo--{CHAN}/project.json')
    assert proj['threads'][0]['id'] == THREAD and any(s['effort'] == 'low' for s in proj['sessions'])
    assert AR.validate(proj, 'project') == []


def test_handoff_bundle_is_enough_to_continue(env):
    run(env)
    h = AR.read_archive(env['root'], CHAN, THREAD, 'handoff', limit=10)
    md = h['handoff_md']
    assert 'Handoff: Measure accuracy' in md and f'`{CHAN}/{THREAD}`' in md
    assert 'Should I open the PR?' in md and 'thread status in the app: needs_input' in md
    assert [m['text'] for m in h['recent_messages']][-1] == 'Should I open the PR?'
    p = AR.read_archive(env['root'], 'doppler demo', None, 'handoff')
    assert 'waiting on user' in p['handoff_md'] and 'reply to the thread' in p['handoff_md']
    page = AR.read_archive(env['root'], CHAN, THREAD, 'messages', offset=1, limit=1)
    assert page['total'] == 3 and page['next_offset'] == 2 and len(page['messages']) == 1
    ag = AR.read_archive(env['root'], CHAN, THREAD, 'agent')
    assert ag['total'] >= 2
    t = AR.read_archive(env['root'], CHAN, THREAD, 'transcript')
    assert 'Benchmark done: 91%.' in t['text']


def test_standalone_sessions_and_chats(env, tmp_path):
    run(env)
    lst = AR.list_archive(env['root'])
    assert lst['standalone'] >= 2
    st = AR.list_archive(env['root'], 'standalone')['standalone']
    titles = [s['title'] for s in st]
    assert 'Desktop app theme' in titles and any('Local Claude Code session in -home-user' in t for t in titles)
    loc = next(s for s in st if 'Local Claude Code session in' in s['title'])
    assert loc['messages'] == 1
    assert (env['root'] / 'chats.json').is_file()


def test_verify_catches_tampering_and_duplicates(env):
    run(env)
    ar = AR.Archive(env['root'])
    blob = next((env['root'] / 'blobs').rglob('*.*')) if list((env['root'] / 'blobs').rglob('*.*')) else next(p for p in (env['root'] / 'blobs').rglob('*') if p.is_file())
    blob.write_bytes(b'changed')
    msgs_rel = f'projects/doppler-demo--{CHAN}/sessions/primary/messages.jsonl'
    rows = ar.read_jsonl(msgs_rel); ar.write_jsonl(msgs_rel, rows + rows[:1])
    v = AR.verify(env['root'])
    assert not v['ok'] and any('sha256 mismatch' in e for e in v['errors']) and v['checked']['duplicates'] == 1


def test_one_export_at_a_time(env):
    ar = AR.Archive(env['root'])
    with ar.lock():
        assert AR.status(env['root'])['running']
        with pytest.raises(AR.ArchiveBusy):
            run(env)
    assert not AR.status(env['root'])['running']


class FakeCore:
    """The three app calls the archive may make, recorded; anything else is an error."""
    class Interrupted(BaseException): pass
    class Busy(Exception): pass
    _BULK_CTX = False
    def __init__(self, msgs): self.msgs = msgs; self.calls = []; self.ATT_JOBS = pathlib.Path('/nonexistent')
    def interactive_waiting(self): return []
    def op_read(self, project, thread=None, **kw):
        self.calls.append(('read', project, thread, kw, self._BULK_CTX))
        return {'messages': self.msgs, 'latest_message_index': len(self.msgs), 'current_state': {'status': 'idle'}}
    @staticmethod
    def ui_lock(op):
        import contextlib
        return contextlib.nullcontext()
    def go_home(self): self.calls.append(('home',))
    def ct(self, ts): return ts


def test_live_reads_fill_only_the_gaps_and_resume(env, monkeypatch):
    s = env['make']()
    tree = s.store['trees'][CHAN]['tree']
    tree['threadList']['rows'][0]['reply_count'] = '9'          # the app says 9 replies: the cached read is a gap
    fake = FakeCore([{'index': i, 'role': 'assistant', 'text': f'reply {i}', 'time_utc': f'2026-11-29T10:{10 + i:02d}:00Z'} for i in range(1, 11)])
    import claude_projects
    monkeypatch.setattr(claude_projects, 'core', fake, raising=False)
    monkeypatch.setitem(__import__('sys').modules, 'claude_projects.core', fake)
    r = AR.export(env['root'], live='gaps', src=s, throttle_s=0)
    reads = [c for c in fake.calls if c[0] == 'read']
    assert [c[2] for c in reads] == [THREAD]                       # the primary is complete; only the thread is read
    assert reads[0][3]['max_messages'] == 0 and reads[0][3]['history_pages'] == 30 and reads[0][4] is True   # bulk lane
    assert r['live']['read'] == 1 and ('home',) in fake.calls
    sess = AR.read_archive(env['root'], CHAN, THREAD, 'handoff')['session']
    assert sess['counts']['messages'] >= 10 and 'live_read' in sess['coverage']['sources']
    # an interrupted run resumes: keys already read in it are skipped
    st = AR.Archive(env['root']).read_json('state.json'); st['finished_at'] = None; AR.Archive(env['root']).write_json('state.json', st)
    fake.calls.clear()
    r2 = AR.export(env['root'], live='gaps', src=env['make'](), throttle_s=0)
    assert r2['resumed'] and r2['live']['skipped_done'] == 1 and not [c for c in fake.calls if c[0] == 'read']


def test_archive_never_calls_a_write_path():
    src = (pathlib.Path(AR.__file__)).read_text()
    for bad in ('op_send', 'op_permission', 'op_project_pin', 'op_create', 'op_forward', 'op_project_set_env', 'op_project_add_repo',
                'op_project_remove_repo', 'op_project_menu', 'xdo(', 'real_click', 'act(', 'clipboard_set', 'op_card_watch'):
        assert bad not in src, bad
    calls = set(re.findall(r'\bC\.(op_\w+)', src))
    assert calls <= {'op_read', 'op_attachment_get'}, calls


def test_text_matching_and_ids():
    a = {'role': 'user', 'created_at': '2026-11-29T10:00:00.100Z', 'text': '**Done**\n- Accuracy 91%'}
    b = {'role': 'user', 'created_at': '2026-11-29T10:00:01Z', 'text': 'Done Accuracy 91%'}
    assert AR.same_message(a, b) and not AR.same_message(a, dict(b, role='assistant'))
    assert not AR.same_message(a, dict(b, created_at='2026-11-29T10:05:00Z'))
    assert AR.stable_id(b, 'k') == AR.stable_id(dict(b), 'k') and AR.stable_id({'app_id': 'cmsg_1'}, 'k') == 'cmsg_1'


def test_cli_and_mcp_surface(monkeypatch, tmp_path):
    from claude_projects import core as C
    r = C.main(['--json', 'archive', 'status', '--dir', str(tmp_path / 'a')])
    assert r == 0
    M = pytest.importorskip('claude_projects.mcp_server')
    seen = {}
    async def fake_run(args, timeout=900, msg=None, attach=None, busy_budget=None):
        seen['args'] = args; return {'ok': True}
    monkeypatch.setattr(M, 'run', fake_run)
    asyncio.run(M.claude_archive_export(projects=['Doppler'], live='none'))
    assert seen['args'][:2] == ['archive', 'export'] and '--background' in seen['args'] and ['--project', 'Doppler'] == seen['args'][seen['args'].index('--project'):seen['args'].index('--project') + 2]
    asyncio.run(M.claude_archive_read('Doppler', session=THREAD, part='messages'))
    assert seen['args'][:3] == ['archive', 'read', 'Doppler'] and '--session' in seen['args']


def test_background_argv_round_trips():
    import argparse
    ap = argparse.ArgumentParser(); sp = ap.add_subparsers(dest='cmd'); AR.add_cli(sp)
    a = ap.parse_args(['archive', 'export', '--project', 'X', '--live', 'none', '--fetch-files', '--background', '--dir', '/tmp/a'])
    t = AR.export_argv(a)
    assert '--background' not in t and t[t.index('--live') + 1] == 'none' and '--fetch-files' in t and t[-2:] == ['--dir', '/tmp/a']
    b = ap.parse_args(['archive', 'export', *t])
    assert b.project == ['X'] and b.live == 'none' and b.fetch_files and not b.background


def test_nothing_archived_is_forgotten_when_sources_shrink(env, tmp_path):
    # The app keeps conversation trees only for recently opened Projects, the plugin's cache is pruned and local
    # transcripts get cleaned up: a later run that sees less must keep every thread, title, session and tool call.
    run(env)
    ar = AR.Archive(env['root'])
    base = f'projects/doppler-demo--{CHAN}/sessions/thread--{THREAD}'
    before = ar.read_json(f'{base}/session.json'); idx1 = ar.read_json('index.json')
    (tmp_path / 'cache' / f'{CHAN}.{THREAD}.json').unlink()
    pc = json.loads((tmp_path / 'cache' / f'{CHAN}.json').read_text()); pc['threads'] = []
    (tmp_path / 'cache' / f'{CHAN}.json').write_text(json.dumps(pc))
    empty = tmp_path / 'no-transcripts'; empty.mkdir()
    src = env['make'](); src.store = dict(src.store, trees={}); src.transcripts = AR.agent_transcript_index(empty)
    r = AR.export(env['root'], live='none', src=src)
    assert r['added'] == 0
    after = ar.read_json(f'{base}/session.json'); idx2 = ar.read_json('index.json')
    for k in ('title', 'sessions', 'agent_transcripts', 'counts'):
        assert after[k] == before[k], k
    assert after['coverage']['complete'] and after['thread']['reply_count'] == 2
    assert {s['key'] for p in idx2['projects'] for s in p['sessions']} == {s['key'] for p in idx1['projects'] for s in p['sessions']}
    assert {s['key'] for s in idx2['standalone']} >= {s['key'] for s in idx1['standalone']}
    assert idx2['totals']['messages'] == idx1['totals']['messages'] and idx2['totals']['tool_calls'] == idx1['totals']['tool_calls']
    assert ar.read_json(f'projects/doppler-demo--{CHAN}/project.json')['threads'][0]['id'] == THREAD
    assert AR.verify(env['root'])['ok']


def test_odd_tree_sections_do_not_break_a_project(env):
    src = env['make']()
    tree = src.store['trees'][CHAN]['tree']
    tree['pullRequests'] = 'loading'; tree['sessions'] = ['not', 'a', 'dict']; tree['threadList'] = None
    r = AR.export(env['root'], live='none', src=src)
    assert r['errors'] == [] and r['totals']['projects'] == 1
