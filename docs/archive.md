# Session Archive

The Session Archive saves everything the plugin can see in Claude into a folder on the app's host, so you can hand a
session to another agent later or keep it if you ever stop using Claude. It is **read-only toward Claude**: it never
sends, presses a card, pins, creates a thread or changes a setting.

## What it saves

For every Project (primary thread and child threads) and every standalone session it can see:

- **Messages**: full text (markdown as the app stores it), role, author, UTC time, links, PRs, cards, open decisions,
  thread status and reply counts, and whether a bot sent it.
- **Sessions** behind each thread: id, title, status, model and effort as the app recorded them, the latest turn summary.
- **Files**: every attachment and output file the messages mention. Bytes the plugin already fetched (or that a session
  wrote on the host) are copied into the archive and checked by sha256; the rest are listed with their name, type, size
  and a note.
- **Tool calls and subagents**: for sessions that ran on the app's host, the full local Claude Code transcript (every
  tool call with its input and result, plus each subagent's transcript).
- **Project metadata**: name, ids, repos, last activity, archived flag, PRs; a `HANDOFF.md` per session saying what it
  is, its current state, the last ask and open items.

## Where the data comes from

1. The desktop app's own local conversation store (no UI): full message text for each Project's primary thread, the
   sessions behind it and its PRs.
2. The plugin's cache of earlier reads, and the files it fetched.
3. Local Claude Code transcripts on the host (`~/.claude/projects`), for tool calls and subagents.
4. Live reads, only for gaps the offline sources leave (`live="gaps"`, the default): threads with older messages
   missing. They run in the UI's bulk lane, so any other bot's request goes first, are throttled and capped per run
   (`max_live_reads`, `live_budget_min`), and resume where they stopped on the next run. `live="none"` never touches the
   UI. A live read is an ordinary read: it may mark a thread as read in the app.

## Using it

MCP tools:

| Tool | What it does |
|---|---|
| `claude_archive_export(projects=None, live='gaps', max_live_reads=25, history_pages=30, fetch_files=false, max_file_fetches=20, agent_transcripts=true, live_budget_min=45, background=true)` | Run an export (a background job by default) |
| `claude_archive_status()` | Location, totals, the last run, and the running export's phase and progress |
| `claude_archive_list(project=None)` | Archived Projects, or one Project's sessions with counts and coverage |
| `claude_archive_read(project, session=None, part='handoff', offset=0, limit=50)` | A session's handoff bundle (`HANDOFF.md`, state, newest messages), or a page of `messages`, the `transcript`, `files`, or the `agent` transcript |

CLI (same options):

```bash
./claude-projects archive export [--project NAME] [--live gaps|all|none] [--fetch-files] [--background]
./claude-projects archive status
./claude-projects archive list [--project NAME]
./claude-projects archive read NAME [--session primary|thread--cmsg_...] [--part handoff|messages|transcript|files|agent]
./claude-projects archive verify [--no-hashes]
```

Re-running is safe: a run adds only new messages and files, rewrites nothing that has not changed, and only one export
runs at a time (a lock in the archive folder). An interrupted run resumes; `--no-resume` starts the live phase over.

Nothing archived is forgotten. The app keeps its conversation store only for recently opened Projects, and caches
get pruned, so a later run may see less than an earlier one; every thread, title, session, tool call and file an
earlier run saved stays in the archive and in `index.json`.

## Where it is stored

`~/.local/share/claude-projects-mcp/archive` (or `$XDG_DATA_HOME/claude-projects-mcp/archive`), created with mode 0700.
Set `archive_dir` in the config (or `CLAUDE_PROJECTS_ARCHIVE_DIR`) to move it; `agent_transcripts_dir` (or
`CLAUDE_PROJECTS_AGENT_TRANSCRIPTS_DIR`) points at the Claude Code transcripts if they are not in `~/.claude/projects`.

The archive can hold anything the sessions held, including file contents and tool output. Keep it private, outside any
git repository.

## Layout

```
archive/
  ARCHIVE.json                 format, schema version, run history
  index.json                   every Project and session: folder, counts, last message, coverage
  README.md                    how to read the archive
  schema/archive-v1.schema.json
  runs/<run_id>.json           one report per run (counts, gaps, errors, timings)
  blobs/sha256/<aa>/<sha256>   file bytes, content-addressed
  projects/<slug>--<chan_id>/
    project.json  README.md
    sessions/primary/          the Project's primary thread
    sessions/thread--<cmsg_id>/  each child thread
  standalone/sessions/<key>/   sessions not in a Project
  chats.json                   Claude chat titles (bodies are not read)
```

Each session folder holds:

- `session.json`: ids, title, kind, the Claude sessions behind it (model, effort), state, counts, coverage
  (`complete`, `gap`), first-archived and updated times.
- `messages.jsonl`: one message per line, oldest first (`id`, `role`, `author`, `created_at`, `text`, `attachments`,
  `links`, `cards`, `sources`, ...).
- `transcript.md`: the same, readable.
- `HANDOFF.md`: what the session is, where it stands, the last ask, open items, and where to read more.
- `files.json`: every file with `sha256` and `blob` path when saved, or why not.
- `agent/<id>/`: `messages.jsonl` (tool calls with input and result), `transcript.md`, `subagents/*.jsonl`.

`archive verify` checks every file against the schema, message ids for duplicates, counts against the index, every
blob's sha256, and that nothing is readable by other users.

## What it cannot get

- Project instructions: the app does not keep them in its local store.
- Tool calls of cloud sessions: only what the thread shows. Full tool input and output exists only for sessions that ran
  on the host.
- The app's store keeps the newest 200 rows of a primary thread, and only for Projects opened recently; older messages
  and child-thread replies come from live reads, which scroll back up to `history_pages` pages per thread.
- File bytes the plugin never fetched: pass `fetch_files=true` to fetch them (it opens them in the app).
- Claude chat (non-Projects) bodies: only their titles.
