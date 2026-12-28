# convo JSON envelope contract

Every command that accepts `--json` (or `--format=json`) emits a single JSON
object on stdout with this shape:

```json
{"schema_version": 2, "<command>": {...}}
```

The top-level key is always the command name. Errors use the `"error"` key:

```json
{"schema_version": 2, "error": {"message": "..."}}
```

**Breaking-change history.** v1 (<=1.1.0) used the same two-key structure for
most commands but the `schema_version` field was 1. All version constants were
bumped to 2 in the v2.0.0 release as part of the agent-experience redesign.
No commands had flat top-level shapes in v1 -- the wrapper key was always
present -- so the only breaking change at the envelope level is the version
number itself and the per-command field changes listed in CHANGELOG.md.


## Version-bump policy

This is informal contract guidance; convo does not yet enforce per-command
semver. The intent:

- **Major** (`schema_version` bump): shape change at the command level --
  fields moved between the wrapper and body, fields removed, semantic change
  to an existing field.
- **Minor** (additive): new fields inside an existing command body, new
  commands added.
- **Patch**: typo fixes or pure documentation changes.

Consumers should guard on `schema_version` and fail loudly on an unexpected
value rather than silently misinterpreting the body.


## Per-command shapes

Abbreviated -- arrays use `[...]` to indicate zero-or-more items of the shown
shape.

### `info`

```json
{
  "schema_version": 2,
  "info": {
    "db_schema_version": 6,
    "pending_migrations": 0,
    "row_counts": {
      "source_files": 12,
      "sessions": 42,
      "messages": 1800,
      "tool_calls": 540,
      "tool_results": 537
    },
    "last_indexed_at": "2026-05-18T12:00:00+00:00",
    "top_projects": [
      {"project_path": "/workspace/myapp", "session_count": 18}
    ],
    "db_size_bytes": 2097152,
    "snapshot_dir_path": "/home/user/.claude/convo-backups",
    "snapshot_count": 3,
    "snapshot_total_bytes": 6291456
  }
}
```

`last_indexed_at` is ISO 8601 or `null` when the DB has never been indexed.
`top_projects` contains up to 5 entries ordered by `session_count` descending,
counting top-level sessions only; `row_counts` are raw table counts and
include subagent sessions and transcript files. `pending_migrations` counts
migrations this convo knows that the DB has not applied; read commands never
apply them (`convo migrate` does).

---

### `search`

```json
{
  "schema_version": 2,
  "search": {
    "query": "kafka consumer lag",
    "filters": {
      "since": "7d",
      "project": null,
      "tool": null,
      "session": null,
      "tool_exact": false,
      "limit": 10,
      "include_sdk": false
    },
    "total": 2,
    "hits": [
      {
        "kind": "message",
        "id": "101",
        "session_id": "sess-id-prefix",
        "timestamp": "2026-05-10T09:14:33.000Z",
        "excerpt": "The [kafka consumer] lag was 8 s.",
        "indices": [[5, 19]],
        "project": "/workspace/myapp",
        "role": "assistant",
        "position": 12
      },
      {
        "kind": "tool_result",
        "id": "202",
        "session_id": "sess-id-prefix",
        "timestamp": "2026-05-10T09:15:01.000Z",
        "excerpt": "offset [lag]: 0",
        "indices": [[8, 11]],
        "project": "/workspace/myapp",
        "tool_origin": "Bash",
        "position": 13
      }
    ]
  }
}
```

`total` is the number of matches for the query and filters before `--limit`;
`hits` holds at most `filters.limit` of them, newest first.

`hits[].kind` is one of `"message"`, `"tool_call"`, or `"tool_result"`.

`hits[].indices` is a list of `[start, end]` UTF-16 char offsets into
`hits[].excerpt`. The `excerpt` retains `[X]` brackets around hit positions;
`indices` gives `[start, end]` offsets pointing at the content between each
pair of brackets.

`hits[].role` is present for `kind="message"` (`"user"`, `"assistant"` or `"system"`).
`hits[].tool` is present for `kind="tool_call"`. `hits[].tool_origin` is
present for `kind="tool_result"`.

`hits[].position` is the hit's 1-indexed message number within its session,
the same number `inspect` reports as `messages[].position` and accepts in
`--from-message/--to-message`. So
`convo inspect <session_id> --from-message P --to-message P --max-chars 0`
returns the hit's full message. For `kind="tool_call"` and `kind="tool_result"`
it is the message that made the call: inspect lists the call's input there but
not its output.

`hits[].position` is always set for `kind="message"`. For `kind="tool_call"`
and `kind="tool_result"` it is `null` when the call's message is stored under
a different session than the hit. That happens when two transcripts share
message ids (a resumed or copied session): `convo index` keeps each shared
message in the session it indexed first, while a call with its own id is
stored under the transcript that made it. `convo inspect` on the hit's
`session_id` does not list such a call; inspecting the session that kept the
message lists it under that message.

`filters.include_sdk` is `false` unless `--include-sdk` was passed: hits in
SDK sessions (see [SDK sessions](#sdk-sessions)) are left out of `hits` and
`total`. With `--session`, the named session is searched either way.

When `total=0` a `"suggestions"` key may appear:

```json
{
  "schema_version": 2,
  "search": {
    "query": "kafka-consumer-lag",
    "filters": {...},
    "total": 0,
    "suggestions": [
      {"kind": "split_hyphens", "description": "hyphens are tokenized literally; try 'kafka consumer lag'"}
    ]
  }
}
```

---

### `inspect`

```json
{
  "schema_version": 2,
  "inspect": {
    "session": {
      "id": "session-id-prefix-here",
      "started_at": "2026-05-10T09:14:00.000Z",
      "ended_at": "2026-05-10T09:45:00.000Z",
      "project_path": "/workspace/myapp",
      "model": "claude-sonnet-4-6",
      "git_branch": "main",
      "entrypoint": "cli"
    },
    "messages": [
      {
        "id": 1,
        "position": 1,
        "role": "user",
        "timestamp": "2026-05-10T09:14:01.000Z",
        "content": "How do I fix the kafka lag?",
        "truncated": false,
        "tool_calls": [
          {"id": "tc_001", "name": "Bash", "input_json": "{...}", "truncated": false, "started_at": "..."}
        ]
      }
    ],
    "truncated": false,
    "total_messages": 24,
    "from_message": null,
    "to_message": null
  }
}
```

`session.entrypoint` is how the session was started (`cli`, `sdk-cli`,
`sdk-py`, `sdk-ts`, `sdk-inferred`; see [SDK sessions](#sdk-sessions)), or
`null` when unknown. `inspect` shows any session, SDK or not.

`truncated` is `true` when the message list was capped (default cap: 50
messages; `--full` removes the cap). `messages[].truncated` is `true` when
that message's `content` was clipped at the `--max-chars` limit (default 200;
`--max-chars 0` never clips; `--full` has no effect on per-message truncation).
Clipped content ends in `...`. `tool_calls[].input_json` is complete by
default; an explicit `--max-chars N` clips it the same way (so it may no
longer parse as JSON) and sets `tool_calls[].truncated`.

`messages[].position` is the message's 1-indexed number in the session
(messages are ordered by `seq`, then `timestamp`, then `id`); the prose view
prints the same numbers.

`--from-message N` / `--to-message M` restrict `messages` to that 1-indexed,
inclusive range of the session; `from_message` / `to_message` echo them (or
`null`). An end past the last message is clamped; `total_messages` still
counts the whole session. A reversed range or `--from-message` past the last
message returns the error envelope.

`inspect --timeline --json` returns a timeline body under the same key:

```json
{
  "schema_version": 2,
  "inspect": {
    "session": {
      "id": "session-id-prefix-here",
      "started_at": "2026-05-10T09:14:00.000Z",
      "ended_at": "2026-05-10T09:45:00.000Z",
      "project_path": "/workspace/myapp",
      "model": "claude-sonnet-4-6",
      "git_branch": "main",
      "entrypoint": "cli"
    },
    "timeline": {
      "duration_seconds": 1860,
      "message_count": 24,
      "tool_call_count": 7,
      "from_message": null,
      "to_message": null,
      "events": [
        {"offset_seconds": 0, "role": "user", "tool": null, "preview": "How do I fix the kafka lag?", "truncated": false, "position": 1},
        {"offset_seconds": 9, "role": "assistant", "tool": null, "preview": "Checking consumer lag.", "truncated": false, "position": 2},
        {"offset_seconds": 12, "role": "tool_call", "tool": "Bash", "preview": "{...}", "truncated": false, "position": 2}
      ]
    }
  }
}
```

`session` has the same shape as in the normal view. `events[].role` is a
message role or `"tool_call"`; `tool` is set only for `tool_call` events.
Every `preview` (message content or tool-call input JSON) is clipped to
`--max-chars` (default 80, no `...` suffix; `0` never clips) and keeps its
newlines; `truncated` is `true` when it was clipped. `position` is the
message number (as in the normal view); a `tool_call` event carries its
parent message's position. `from_message` /
`to_message` echo the requested range, or `null`.

---

### `summary`

```json
{
  "schema_version": 2,
  "summary": {
    "since": "7d",
    "project": null,
    "tools": {"total": 840, "top_by_frequency": [...], "top_by_median_duration": [...], "error_rates": [...]},
    "commands": {"total": 42, "top_commands": [...]},
    "sessions": {"total": 42, "sessions_with_duration": 40, "median_duration_s": 1260.0, "p95_duration_s": 5400.0, "hour_of_day": [...]},
    "files": {"total": 12, "total_message_count": 1800, "top_files": [...]},
    "model": {"total": 42, "null_count": 2, "by_model": [...]},
    "include_sdk": false
  }
}
```

`summary` is the `stats` families inlined under a single envelope. Sub-object
shapes match `stats` exactly (see above). `since` is a span string or `null`
for all-time. Note: `summary` does not include the `hooks` family.
`include_sdk` is `false` unless `--include-sdk` was passed: every family then
leaves SDK sessions out.

`commands`, `sessions`, `model` and `files` count top-level sessions and
transcript files only; `--include-subagents` counts subagents too. `tools`
always includes subagent work. The envelope shape is the same either way.

---

### `diff`

```json
{
  "schema_version": 2,
  "diff": {
    "span_seconds": 604800.0,
    "project": null,
    "current": {
      "lower": "2026-05-11T12:00:00.000000Z",
      "upper": "2026-05-18T12:05:00.000000Z",
      "tool_calls_total": 840,
      "tool_calls_by_name": {"Bash": 420},
      "commands_total": 42,
      "commands_top": {"fix the kafka consumer lag": 5},
      "sessions_count": 42,
      "sessions_median_seconds": 1260.0,
      "sessions_p95_seconds": 5400.0,
      "files_count": 12,
      "model_histogram": {"claude-sonnet-4-6": 40}
    },
    "previous": {"lower": "...", "upper": "...", "tool_calls_total": 700, "...": "..."},
    "deltas": {
      "tool_calls_total": {"absolute": 140, "pct": 0.2},
      "tool_calls_by_name": {"Bash": {"absolute": 70, "pct": 0.2}},
      "sessions_median_seconds": {"absolute": 160.0, "pct": 0.1455},
      "...": "..."
    },
    "include_sdk": false
  }
}
```

`current` and `previous` have identical shapes. `deltas` mirrors the same
keys; each value is `{"absolute": <float>, "pct": <float|null>}`. `pct` is
`null` when the previous-window value was 0. `span_seconds` is the `--since`
span in seconds: `previous` covers exactly that span, and `current` covers it
plus the five-minute clock skew every `--since` window allows. `current.upper`
is five minutes past the time of the run; `previous.upper` is
`current.lower`. `include_sdk` is `false` unless `--include-sdk` was
passed: both windows then leave SDK sessions out of every metric.

`commands_*`, `sessions_*`, `model_histogram` and `files_count` count
top-level sessions and transcript files only; `--include-subagents` counts
subagents too. `tool_calls_*` always include subagent work. The shape is the
same either way.

---

### `stats`

All six families share the same wrapper; `family` names the sub-report. Body
fields vary per family:

| family | extra fields |
|---|---|
| `tools` | `total`, `top_by_frequency`, `top_by_median_duration`, `error_rates` |
| `commands` | `total`, `top_commands` |
| `sessions` | `total`, `sessions_with_duration`, `median_duration_s`, `p95_duration_s`, `hour_of_day` |
| `files` | `total`, `total_message_count`, `top_files` |
| `model` | `total`, `null_count`, `by_model` |
| `hooks` | `total`, `top_by_hook`, `by_decision` |

Example (`tools`):

```json
{
  "schema_version": 2,
  "stats": {
    "family": "tools",
    "total": 840,
    "top_by_frequency": [{"name": "Bash", "count": 420}],
    "top_by_median_duration": [],
    "error_rates": [{"name": "Bash", "total": 420, "errors": 12, "error_rate": 0.0286}],
    "include_sdk": false
  }
}
```

Every family carries `include_sdk`: `false` unless `--include-sdk` was
passed, in which case SDK sessions (and their tool calls, first prompts,
transcripts and guard decisions) count too.

`top_by_median_duration` is always `[]`: intake does not record tool-call
durations. The key stays so v2 consumers don't break and goes away at the next
`schema_version` bump.

`hour_of_day` (sessions family) is always a 24-element array; index `h` is
the count of sessions that started at hour `h` UTC. `null_count` (model family)
counts sessions whose model field was not recorded.

The `commands`, `sessions`, `model` and `files` families count top-level
sessions and transcript files only. `--include-subagents` adds subagent
sessions (ids shaped `<agent-id>.<parent-session-id>`) and their transcript
files to them; `tools` always includes subagent work, and `hooks` (the guard
log) is unaffected. The shape is the same either way.

---

### `projects`

```json
{
  "schema_version": 2,
  "projects": {
    "items": [
      {
        "path": "/workspace/myapp",
        "sessions": 42,
        "last_seen": "2026-05-18T12:00:00.000Z"
      }
    ]
  }
}
```

`last_seen` is the latest `ended_at` (or `started_at` when a session has no
`ended_at`) among that project's sessions, and projects are listed most
recently active first. It is `null` if unavailable. `sessions` counts top-level sessions;
`--include-subagents` counts subagent sessions too, which can add projects
(a subagent's worktree) that no top-level session used.

---

### `tools`

```json
{
  "schema_version": 2,
  "tools": {
    "items": [
      {
        "name": "Bash",
        "calls": 420,
        "last_seen": "2026-05-18T12:00:00.000Z"
      }
    ]
  }
}
```

Ordered by `last_seen`, most recent use first (items never seen come last). `last_seen` is the timestamp of the most
recent tool call, or `null` if unavailable.

---

### `sessions`

```json
{
  "schema_version": 2,
  "sessions": {
    "items": [
      {
        "id": "session-id-prefix-here-...",
        "project_path": "/workspace/myapp",
        "started_at": "2026-05-18T09:14:00.000Z",
        "ended_at": "2026-05-18T09:45:00.000Z",
        "message_count": 24,
        "entrypoint": "cli"
      }
    ],
    "include_sdk": false
  }
}
```

Ordered by `started_at` descending, except that sessions dated more than
five minutes in the future come after the rest, the same order
`inspect --latest` picks from. Accepts `--since`, `--project`,
`--limit`, `--include-sdk` and `--include-subagents`. `entrypoint` is as in
`inspect` (`null` when unknown); SDK sessions, and their subagents, are listed
only with `--include-sdk`. Subagent sessions (ids shaped
`<agent-id>.<parent-session-id>`) are listed only with `--include-subagents`.

---

### `snapshots`

```json
{
  "schema_version": 2,
  "snapshots": {
    "snapshot_dir": "/home/user/.claude/convo-backups",
    "entries": [
      {
        "name": "convo-20260518-120000-000000.db",
        "path": "/home/user/.claude/convo-backups/convo-20260518-120000-000000.db",
        "timestamp_utc": "2026-05-18T12:00:00+00:00",
        "size_bytes": 2097152,
        "age_human": "1h ago"
      }
    ]
  }
}
```

Entries ordered newest-first. `age_human` is `"in the future"` when the
name is later than the current time, which means a clock was wrong.

---

### `backup`

```json
{
  "schema_version": 2,
  "backup": {
    "snapshot_path": "/home/user/.claude/convo-backups/convo-20260518-120000-000000.db",
    "size_bytes": 2097152
  }
}
```

---

### `restore`

```json
{
  "schema_version": 2,
  "restore": {
    "source": "/home/user/.claude/convo-backups/convo-20260518-120000-000000.db"
  }
}
```

---

### `index`

Standard case (transcript ingest):

```json
{
  "schema_version": 2,
  "index": {
    "status": "success",
    "files_seen": 12,
    "files_indexed": 3,
    "files_skipped": 9,
    "files_failed": 0,
    "rows_inserted": {"messages": 120, "tool_calls": 30, "tool_results": 29},
    "unknown_record_types": {},
    "errors": [],
    "duration_ms": 420
  }
}
```

`status` is `"success"`, `"partial"` (some files indexed, some failed), or
`"error"` (all files failed). Exit code is 1 when `status="error"`. With
`--no-wait`, `status` is `"busy"` (counts all zero, exit code 0) when another
convo writer holds the lock.

A storage error (a full disk, a file-size limit) stops the run instead of
failing each remaining file: the output is the error envelope, its message
says which transcript the run stopped at (`N of M`), and the exit code is 1.
Files indexed before it stay indexed.

`files_*` count transcript files, and a session's subagent transcripts
(`<slug>/<session>/subagents/**/agent-*.jsonl`) are files like any other: each
is indexed as a session named `<agent-id>.<parent-session-id>`. `--session ID`
covers `ID`'s transcript and its subagents'.

Guard-log variant (`convo index-guard --json`):

```json
{
  "schema_version": 2,
  "guard": {
    "path": "/home/user/.claude/guard-decisions.jsonl",
    "skipped_reason": null,
    "error": null,
    "inserted_rows": {"guard_decisions": 45},
    "source_file_id": 3
  }
}
```

`skipped_reason` is non-null when the file was sha256-unchanged (no-op).
`error` is non-null when ingest failed.

Without `--path`, when no log is found at `$GUARD_DECISIONS_PATH` or the
default path, the body is `{"status": "no_log", "path": null,
"inserted_rows": {}}` and the exit code is 0. An explicit `--path` that does
not exist returns the error envelope (`path not found: ...`) with exit 1.

---

### `migrate`

```json
{
  "schema_version": 2,
  "migrate": {
    "status": "migrated",
    "from_version": 4,
    "to_version": 6,
    "applied": [
      {"version": 5, "filename": "0005_fk_child_indexes.sql", "duration_ms": 412},
      {"version": 6, "filename": "0006_message_positions.sql", "duration_ms": 2950}
    ],
    "backup_path": "/home/user/.claude/convo-backups/convo-20261015-120000-000000.db",
    "backup_status": "written"
  }
}
```

`status` is `"migrated"` or `"up_to_date"` (`applied` empty).
`backup_status` says what `--backup` did: `"written"` (`backup_path` is the
snapshot), `"up_to_date"` (no migration was pending, so no snapshot; the
SessionEnd hook's background run has usually migrated already), `"empty_db"`
(no indexed rows to snapshot) or `"not_requested"` (no `--backup`).
`backup_path` is `null` unless `backup_status` is `"written"`.

---

### `hook`

```json
{
  "schema_version": 2,
  "hook": {
    "event": "session-end",
    "status": "spawned",
    "session_id": "5e551011-0000-4000-8000-000000000001",
    "pid": 48213,
    "log_path": "/home/user/.claude/convo.db.hook.log"
  }
}
```

`event` is `"session-end"` or `"pre-compact"`. `status` is `"spawned"` (a
background `convo index --session` run started, which also covers that
session's subagent transcripts) or `"skipped"` (no usable session id on
stdin). `pid` and `log_path` are `null` unless `spawned`. Exit code is 0 in
every case.

If another convo writer holds the lock, a `session-end` run waits for it, or
leaves the session to a run that is already waiting. A `pre-compact` run does
not wait: it logs that it found a writer and exits, because the session is
still running and a later compaction or its end indexes what accrued.

---

### `tag-sdk`

```json
{
  "schema_version": 2,
  "tag_sdk": {
    "status": "dry_run",
    "project": "/workspace/pipeline",
    "criteria": {"max_messages": 10, "min_shared": 20, "prefix_chars": 12},
    "from_files": {
      "checked": 40,
      "count": 38,
      "by_entrypoint": {"cli": 30, "sdk-cli": 8},
      "sample_ids": ["0a1b...", "..."]
    },
    "inferred": {
      "ran": true,
      "candidates": 10850,
      "count": 10790,
      "templates": [{"prefix": "URL: https:/", "sessions": 10790, "sample_ids": ["..."]}],
      "skipped_cli_templates": [],
      "sample_ids": ["..."]
    },
    "updated": 0,
    "backup_path": null
  }
}
```

`status` is `"dry_run"`, `"tagged"` or `"nothing_to_tag"`. `from_files`
covers sessions with no entrypoint (or `sdk-inferred`) whose transcript is
still on disk: `checked` of them, `count` with an entrypoint in the file.
`inferred` is the `sdk-inferred` heuristic, which runs only with
`--project` (`ran`): `candidates` are the project's sessions with an unknown
entrypoint, no transcript and at most `max_messages` messages; `templates`
are the first-prompt prefixes shared by at least `min_shared` of them, and
`skipped_cli_templates` the ones left alone because a `cli` session starts
the same way. `sample_ids` hold up to 5 session ids. `updated` counts rows
written, and `backup_path` is the snapshot taken first (`null` on a dry run
or when there is nothing to tag).

---

### SDK sessions

`sessions.entrypoint` (schema 7) records how a session started: `cli` for an
interactive session; `sdk-cli` (headless `claude -p`), `sdk-py` or `sdk-ts`
(the Agent SDKs) for a programmatic one; `sdk-inferred` when `convo tag-sdk`
tagged it by heuristic; `null` when unknown. `search`, `stats`, `summary`,
`diff` and `sessions` leave out every session whose entrypoint starts with
`sdk-` unless `--include-sdk` is passed; `cli` and `null` sessions are kept.
A subagent session (`<agent-id>.<parent-session-id>`) goes with its parent:
an SDK session's subagents, their messages and tool calls are left out too,
whatever their own entrypoint, including from `tools` and `tool_calls_*`
totals that otherwise always count subagent work. On a DB older than schema 7 nothing is filtered (the command says so on
stderr) and `entrypoint` is `null`.

---

### Error envelope

Any command that encounters a fatal error (bad DB path, ambiguous session
prefix, project not found, etc.) emits:

```json
{
  "schema_version": 2,
  "error": {"message": "no sessions matched prefix 'abc'"}
}
```

Exit code is always 1 for error envelopes.

Usage errors follow the same contract on every command. An unknown flag, a
missing argument, or a flag value that fails validation (a bad `--since`,
`--limit` or `--fields`, an unknown `--format`) returns the error envelope
with exit 1 when `--json`, `--format json` or `--format=json` is on the
command line. A prefix counts too: `--j` or longer for `--json`, and `--f`
or longer for `--format`, such as `--js`, `--f json` or `--forma=json`.
This holds on every command, so `--f json` also gets the envelope where
argparse rejects `--f` as ambiguous (`search`, `inspect`) or reads it as
`--full` (`index`, `index-guard`). `message` is argparse's message, such as
`argument --since: invalid --since span: '7x' (...)`, or
convo's `unknown flag ...` hint for a grep-style or invented flag. A
`--json` or `--format` after a bare `--` does not count. Without one of those
flags, nothing goes to stdout and the exit code is 2: argparse prints its
usage line and message on stderr, and a grep-style or invented flag (such as
`-i` or `--quiet`) prints one `convo: error: unknown flag ...` line with a
hint.

A read command on a DB older than it can query (schema 3 or earlier), or
`convo index --no-migrate` on a DB with pending migrations, returns an error
envelope whose message includes `Run: convo migrate`.

---

## Reference

Spec that drove the v2 redesign:
`docs/superpowers/specs/2026-05-18-search-ax-design.md` (local, gitignored)
