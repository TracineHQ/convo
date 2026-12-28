# Changelog

All notable changes to this project will be documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed

- Upgrading a database from 0.1.0 (schema 1) failed with a foreign key error.
  Migration 0002 rebuilds `source_files`, but SQLite ignores
  `PRAGMA foreign_keys = OFF` inside a transaction, so dropping the old table
  ran into the sessions and messages that point at it. Migrations now run with foreign keys off, check
  `PRAGMA foreign_key_check` before committing (a violation rolls the
  migration back and fails), and turn foreign keys back on.

## [2.2.0] - 2026-12-27

### Added

- CI tests on Python 3.14 and 3.15, on Linux and Windows like 3.12 and 3.13,
  and the package lists both in its classifiers. The suite passes on both.
- `convo tag-sdk [--project P] [--dry-run]` fills in session entrypoints the
  index could not record: from transcripts still on disk, and, with
  `--project`, by tagging templated pipeline runs whose transcript is gone as
  `sdk-inferred` (at most `--max-messages` messages, a first-prompt prefix of
  `--prefix-chars` shared by at least `--min-shared` sessions and by no `cli`
  session). It snapshots the DB before writing and never deletes rows;
  `--dry-run` prints counts, templates and sample session ids.
- `--include-sdk` on `search`, `stats`, `summary`, `diff` and `sessions`.
- `inspect` and `sessions` show each session's `entrypoint`, in prose and
  JSON.
- Subagent transcripts are indexed. Claude Code writes them to
  `<slug>/<session-id>/subagents/agent-<id>.jsonl` (and under
  `subagents/workflows/<workflow>/`), where the `*/*.jsonl` walk never looked.
  Each becomes a session of its own, linked to its parent by its id,
  `<agent-id>.<parent-session-id>`, so no schema change or migration is
  needed. The agent type and description from the `agent-<id>.meta.json`
  beside it become a leading `system` message, so `convo search` finds a
  subagent by what it was asked to do. The first `convo index` after upgrading
  indexes every existing subagent transcript. On a history with many subagents
  that takes minutes and grows the database a lot (it nearly doubled on one
  large history), so run it when you can wait for it. Later runs skip
  unchanged files as before.
- `convo hook pre-compact` and a `PreCompact` entry in the plugin's hooks. A
  session that runs for days never reaches `SessionEnd`, so its transcript
  went stale. Now the session is indexed in the background just before Claude
  Code compacts it. Unlike the `SessionEnd` run it does not queue behind
  another convo writer (`convo index --session <id> --no-wait`): it logs that
  it found one and exits, and a later compaction or the session's end covers
  what accrued. With a CLI that predates the command the hook does nothing.

### Changed

- `convo index` skips a transcript whose size, modification time, change
  time and inode number all match the last run, without reading it, and
  hashes the rest as before. Git compares these stat fields, along with
  owner and mode, before it trusts a tracked file. Schema v9 (migration
  `0009_source_files_ctime_ino.sql`) stores the change time and inode, so a
  rewrite at the same size whose mtime was put back is still re-indexed;
  each transcript is hashed once more after the upgrade. On Windows, where
  `st_ctime` is the creation time, only a rewrite that replaces the file is
  caught that way. A file indexed within 3 s of its last write is hashed
  again on the next run, since a same-size rewrite inside one timestamp tick
  keeps its mtime. A no-change run over 4,214 synthetic transcripts took
  about a quarter of the CPU time. An index run now checkpoints only when the
  WAL passes 100,000 pages (about 400 MB) instead of 1,000, and once more at
  the end, which cut the time a large first index spends in commits by about
  a third.
- Schema v8 (migration `0008_tool_calls_started_index.sql`) indexes
  `tool_calls.started_at`. With it, `summary`, `diff` and `stats` read only
  the `--since` window: tool calls come from the index, and the first user
  message of each session in the window is looked up per session instead of
  by grouping every message in the DB (`stats commands` and `summary` still
  group when the window holds at least half the sessions, which is cheaper
  there). Their output is unchanged.
- `search`, `stats`, `summary`, `diff` and `sessions` leave SDK sessions out
  by default: those whose entrypoint is `sdk-cli` (headless `claude -p`),
  `sdk-py`, `sdk-ts` or `sdk-inferred`. Interactive (`cli`) sessions and
  sessions with an unknown entrypoint still count; `--include-sdk` restores
  the old totals. JSON bodies gain an `include_sdk` field (in `search`, under
  `filters`); no field was renamed or removed. `search --session` searches the
  named session either way. A subagent session counts as SDK when its parent
  session does, so an SDK run's subagent transcripts, their messages and tool
  calls are left out with it, including from the tool-call totals that
  otherwise always count subagent work.
- Schema v7 (migration `0007_session_entrypoint.sql`) adds
  `sessions.entrypoint`. `convo index` records the first `entrypoint` a
  transcript carries. The migration backfills existing sessions from the
  stored `messages.raw_json` (each session's first 20 messages), so it covers
  sessions whose transcript Claude Code has since deleted. Until a DB
  migrates, read commands count every session and say so on stderr.

- Schema v6 (migration `0006_message_positions.sql`) stores each message's
  `position` in a new `message_positions` table. `convo index` fills it as it
  writes messages. Existing messages are numbered when the DB migrates
  (`convo migrate`, `convo index` or the hook's background run), without
  rewriting `messages` or its FTS index: about 3 s for 665k messages on a
  3.7 GB test DB with a warm page cache, up to about 15 s cold. Until then,
  `convo search` on a schema 4 or 5 DB counts each hit's position at query
  time, as before.

  **Upgrading from 2.1.1:** take a snapshot first (`convo backup --auto`).
  The first `convo index` or session end after the upgrade migrates the DB
  from schema 5 to 9, and 2.1.1 refuses a v9 DB (its `restore` included). To
  go back, make sure no convo process is running (including a hook's
  background run), downgrade, then copy the snapshot over `<CONVO_DB>` by
  hand and delete the `-wal` and `-shm` files beside it.
- `convo index --session ID` also indexes `ID`'s subagent transcripts, and so
  do the `SessionEnd` and `PreCompact` hooks.
- Subagent sessions and their transcript files are left out of counts by
  default, so a session that spawned forty helpers is still one session and one
  file. `convo inspect --latest` skips them (the latest session is the one you
  started), as do `convo sessions`, `convo projects`, the top projects in
  `convo info`, and the session- and file-based parts of `stats` (`sessions`,
  `commands`, `model`, `files`), `summary` and `diff` (session counts and
  durations, first messages, models, files). A subagent session id is the one
  containing a dot. `--project` resolves among top-level sessions, since a
  subagent in its own worktree would make a substring like `repo` ambiguous.
- `--include-subagents` on `sessions`, `projects`, `stats`, `summary` and
  `diff` counts them too (and lets `--project` name a worktree only subagents
  used). Tool-call totals ignore it and always include subagent work
  (`stats tools`, `convo tools`, and those lines of `summary` and `diff`).
  `stats hooks` reads the guard log, not sessions, so the flag does nothing
  there. `convo info` `row_counts` stay the raw table counts.
- CI and the release build check that every migration is in the built wheel,
  not only the first. One `ci-ok` check stands for the whole CI workflow.
  Every `uv sync` in CI and the release uses `--locked`, CI runs on Node 24,
  and the pre-commit ruff hooks take ruff's version from `uv.lock`. The
  `just ci` recipe is gone; `just check` runs its checks and vulture.
- CI runs macOS once per push to main, in its own workflow, instead of on every
  pull request. A starved macOS runner no longer holds up a merge. Windows
  stays on pull requests, and the release smoke keeps one macOS cell.
- Every release job after the build downloads the build's artifact by its ID,
  so a later job cannot replace the files that get published.
- Semgrep's test rules now scan `tests/`: a committed `.semgrepignore`
  replaces semgrep's default ignore list, which skipped it.
  `pre-commit run --all-files` passes, since the line-ending hook leaves the
  CRLF `bin/convo.cmd` alone. Tests ignore `CONVO_DB` and `CONVO_BACKUP_DIR`
  from the caller's shell, and a wall-clock test that runs over its budget
  prints the time it took and the budget.
- The release and CI builds pin hatchling and every package it needs to exact
  versions and sha256 hashes from `.github/build-constraints.txt`
  (`uv build --build-constraint ... --require-hashes`), so a release is built
  with the backend the repo names, and a download that does not match fails
  the build. `[build-system]` now asks for
  `hatchling>=1.26`, the first release that reads `license-files` as a list;
  it has no upper bound, so building the sdist yourself still takes any newer
  hatchling.

### Fixed

- A usage error (an unknown flag, a missing argument, or a bad value such as
  `--since 7x` or `--limit 0`) under `--json` or `--format json`, or an
  abbreviation of them such as `--js`, returns the error envelope with exit 1
  on every command, as JSON-ENVELOPE.md promises.
  Before, it printed nothing on stdout. Without those flags it is argparse's
  text on stderr with exit 2, as before. A bad `--since` now names the valid
  forms instead of `invalid parse_span value`. `convo index-guard --path` with
  a missing file returns the error envelope instead of an undocumented
  `no_log` guard body with exit 1, and `convo search --project ''` resolves
  the project like the other commands instead of matching nothing.
- The GitHub release job no longer runs when the prerelease check fails.
  Before, it could create a release marked stable with nothing uploaded to
  PyPI behind it.
- `convo search` reads each hit's `position` from `message_positions` instead
  of numbering every message in each hit's session on every query. A search
  with hits in a 32k-message session drops from about 120 ms to 7 to 10 ms
  (`--limit` 10 to 500). `tool_result` hits now carry the position of the
  message that made the call instead of `null`.
- A relative `--db` or `CONVO_DB` path is resolved against the current
  directory. Before, every read command failed with "relative path can't be
  expressed as a file URI".
- `--project <name>` picks the project whose last path component is `<name>`
  even when a nested folder also contains it (`eval-kit` vs
  `eval-kit/python`). The basename match never fired, so these fell through to
  the substring match and errored as ambiguous.
- `--project` ignores a trailing `/` or `\`, which tab completion adds. Before,
  `--project /work/eval-kit/` skipped `/work/eval-kit` and picked
  `/work/eval-kit/python`, the only path containing the slash.
- `convo search` JSON `total` is the number of matches before `--limit`, not
  the size of the returned page. Prose output reports both
  (`-- 120 hits, showing 10`) and numbers hits `hit N of <total>`.
- Search prose says "1 hit", "1 session" and "1 project" instead of "1 hits",
  "1 sessions" and "1 projects".
- `convo search --fields` rejects unknown field names (exit 2) and lists the
  valid ones in the error and in `--help`. Before, an unknown name printed an
  empty column.
- `convo index --dry-run` ends with "Would index N files ... Dry run: nothing
  was written." instead of "Indexed N files" and an all-zero "Inserted" line.
- The README, plugin descriptions and the plugin shim's "not installed" hint
  say the plugin needs the CLI and give `pipx install tracine-convo` (the shim
  pointed at a git URL). The README lists all nine slash commands, documents
  `index-guard`, `--db`, `--session`, `--tool-exact` and `--fields`, and shows
  `--format json` in the `search` usage line.
- Slash-command docs for `diff`, `info`, `inspect`, `stats` and `summary` said
  `--format=json`, which those commands reject; they take `--json`.
  `/convo:projects` and `/convo:tools` no longer hint a `--limit` they don't
  accept.
- `convo search --help` says `--since` also takes an ISO date, and its
  example uses `--format json`.
- `LICENSE` is the official Apache 2.0 text again. Sections 6 and 9 had been
  reworded.
- `convo index` reads at most 64 MiB of a transcript line. A longer line fails
  its file the way a malformed line does (an error naming the line number,
  nothing from that file written) instead of being read whole. Prose output of
  `convo search`, `convo inspect` (with or without `--timeline`), the first
  user messages in `convo stats commands` and `convo summary`, and the name
  column of `convo diff` (first user messages, tool and model names) shows
  control characters from transcripts as visible escapes (ESC prints as
  `\x1b`), so the transcript text they print can't send escape sequences to
  the terminal. Tab and newline are kept, search hits keep their `[match]`
  brackets, and JSON output is unchanged.
- The rest of the prose output escapes control characters from transcripts
  and file names the same way: `convo stats` tools, files, model and hooks,
  the `convo summary` header and its tools, files and model sections, the
  `convo diff` header, `convo projects`, `convo tools`, `convo sessions`, the
  top projects in `convo info`, `convo tag-sdk`, the `convo index` and
  `convo index-guard` file lines, snapshot paths in `convo info`,
  `convo snapshots`, `backup`, `restore` and `migrate --backup`, and error
  messages such as an ambiguous `--project`. JSON output is unchanged.
- A snapshot is written in a private (`0700`) temporary directory beside its
  destination, made `0600`, then hard-linked into place (moved, on a
  filesystem without hard links), instead of written at its final path at the
  umask and tightened afterwards. Directories made for snapshots are `0700`.
  A file or symlink already at a `convo backup` destination is refused with
  the usual "already exists" error and left alone. The restore staging file
  is created `0600` before the snapshot is copied into it; restore refuses a
  `<db>.restoring` that is not a regular file, and refuses to restore from
  `<db>.restoring` itself. The plugin hooks run under `umask 077`, so
  `~/.claude/convo-hook-errors.log` is created `0600`.
- `convo stats files` and the files section of `convo summary` no longer count
  a guard log indexed by `convo index-guard` as a transcript file. Without
  `--since` or `--project`, the totals and the top files list included it.
- `convo index-guard` says on stderr when it applies pending schema
  migrations, as `convo index` does. Before, it migrated without a word.
- `convo info` counts the snapshots `convo snapshots` lists. Before, it also
  counted any other `convo-*.db` file in the snapshot directory.
- The hints for rejected flags name only flags and commands convo has.
  `--no-index` pointed at a `--no-stream` flag, `--by-caller` and `--caller` at
  a per-caller view of `convo stats commands`, and `--output` at `--format`,
  which only `search`, `projects`, `tools` and `sessions` take; every command
  that prints JSON takes `--json`.
- `convo search --json` is no longer called deprecated in its help, the README
  or the skill. It is the same flag the other commands take.
- The `JSON-ENVELOPE.md` zero-hit example shows the suggestion `search`
  actually prints: kind `split_hyphens`, not `hyphen_split`.
- `convo sessions` checks `--limit` and `--since` the way `convo search` does:
  `--limit` below 1 and a `--since` it cannot parse exit 2 with the same
  message. Before, `--limit -1` listed every session, `--limit 0` listed none,
  and a bad `--since` exited 1.
- A read command or `convo backup` that starts at the same moment as
  `convo index` on a DB that doesn't exist yet no longer races it to create
  the schema. Before, either could fail with errors such as "table
  source_files already exists" or "database is locked", and the index run then
  recorded nothing. Creating and initializing a DB now takes a short lock,
  `<db>.init.lock`, held for milliseconds. If that lock can't be taken, a DB
  that already has its schema still opens, but a new one is refused with an
  error that names the lock file.
- `convo backup` (and every command that takes a snapshot) removes the hidden
  `.convo-backup-*` directories that killed backups left beside their
  destination, each holding a full or partial copy of the DB. Before, nothing
  removed them. It removes only real directories with exactly that name
  pattern, owned by you (on macOS and Linux), whose backup is no longer
  running, and never follows a symlink. A running backup holds a lock on
  `owner.lock` in its directory. On a filesystem that refuses that lock, the
  backup still runs and leaves other backups' directories alone.
- When the DB can't be opened because another process holds it locked, or
  because SQLite can't write to it or its directory, the error says so. Before,
  both said the DB "is not a usable SQLite file", though the file was fine.
- `convo index` stops at the first storage error (a full disk, a file-size
  limit) and exits 1 with a message that names the likely cause and says how
  far it got (transcript N of M). Before, it tried every remaining file,
  reported a bare "disk I/O error" for each, and exited 0 if any file got in.
  Files indexed before the error stay indexed.
- The plugin hooks run when `~/.claude` is missing, creating it for their
  error log, and when `HOME` is unset, dropping their error output. Before,
  the shell could not open the error log there, so it skipped `convo` and
  nothing was indexed or logged.
- Prose output no longer fails partway with "codec can't encode characters"
  under a locale whose encoding lacks some transcript text (Latin-1 or
  Shift JIS) on Python before 3.15. Such characters print as backslash
  escapes, such as `\xe9` or `\U0001f680`. JSON output was not affected.
- Each new snapshot is named after the newest one in the folder, so
  `convo restore --latest` picks the one written last even after the clock
  ran fast. Before, a snapshot named while the clock ran fast stayed first,
  and `convo snapshots` showed it as `0s ago`. Snapshots that earlier versions
  named while the clock ran fast still sort first; `convo snapshots` shows
  them as `in the future` and `restore --latest` warns when it picks one.
- Session durations in `stats sessions`, `summary` and `diff` are never
  negative. A clock stepped back mid-session left the last record earlier
  than the first; that session now counts as 0 seconds, as `inspect` shows it.
- Messages whose `uuid` is null each get their own id. All of them used to
  become `None`, so only the first was stored. `index` `rows_inserted` and
  `stats files` message counts now count the rows actually written.
- `convo inspect` opens a session whose id has uppercase letters, as
  `search --session` does. It lowercased what you typed, so even the exact id
  missed; now an exact id matches as typed, then a whole id in another case,
  then a prefix ignoring case. Ids that differ only in case are reported as
  ambiguous unless you type one exactly.
- `--since` windows, `diff`'s current window among them, end five minutes
  past now to allow for clock skew, so a session dated further ahead no longer
  falls inside every window. `inspect --latest` passes over sessions dated
  more than five minutes ahead, and `convo sessions` lists them after current
  ones.
- `--project`, and `search --session` and `--tool`, take `%` and `_` as plain
  characters. They were SQL wildcards, so `--project _` matched every project
  and `--project my_serv` picked `/x/my-service`.
- `convo inspect --full` works on a session with more messages than SQLite
  binds in one statement (32,766 by default). It failed with "too many
  SQL variables"; tool calls are now fetched in chunks of 500 messages.

### Removed

- The "top by median duration" section of `convo stats tools` and its help
  text. Intake never records tool-call durations, so it always printed
  "(none)". The JSON key `top_by_median_duration` stays, always `[]`, until the
  next envelope `schema_version` bump.

### Documented

- `SECURITY.md` says only the latest release gets security fixes. It named the
  stale 0.1.x line.

## [2.1.1] - 2026-10-16

### Added

- `convo migrate [--backup] [--json]` applies pending schema migrations,
  reporting each one as it runs. `--backup` first writes a snapshot to the
  snapshot directory, and says so plainly (`backup_status` under `--json`)
  when there was nothing pending to protect. `convo index` and the hook's
  background run apply migrations themselves and log them on stderr (the
  hook log, for the background run). `convo info` reports
  `pending_migrations`.

  **Upgrading from 2.1.0:** before upgrading, take a snapshot with the 2.1.0
  CLI (`convo backup --auto`). The first `convo index` or session end after
  the upgrade migrates the DB to schema 5, usually before you get to
  `convo migrate --backup`, so that snapshot is your way back. To go back to
  2.1.0, which refuses a v5 DB (its `restore` included): make sure no convo
  process is running (including a hook's background run), downgrade, then
  copy the snapshot over `<CONVO_DB>` by hand and delete the `-wal` and
  `-shm` files beside it.
- `convo hook session-end` reads Claude Code's hook JSON on stdin, starts a
  detached `convo index --session <id>` for that one transcript, and returns
  in milliseconds. If another convo writer is running, one background run
  waits for it (up to an hour) and then indexes every transcript, newest
  first; runs for sessions that end meanwhile leave theirs to it and exit.
  The background run applies pending migrations like any `convo index` and
  appends its output to `<CONVO_DB>.hook.log`, each line stamped with the
  time and the session id.
- `convo index --session ID` indexes one session's transcript; `--no-wait`
  exits (status `busy`) instead of waiting for another convo writer;
  `--no-migrate` refuses to run while migrations are pending.

### Changed

- The plugin's SessionEnd hook now runs `convo hook session-end`. Claude Code
  gives SessionEnd hooks 1.5 s by default (a plugin hook's `timeout` does not
  raise it), so the old in-hook `convo index` was cut off before it could
  catch up on a grown session. The hook no longer runs `convo index-guard`;
  run it yourself when you want guard decisions refreshed. Upgrade the CLI
  (`uv tool upgrade tracine-convo` or `pipx upgrade tracine-convo`) along
  with the plugin: the plugin updates from the marketplace on its own, and
  with an older CLI the hook falls back to the old in-hook `convo index`.
- Read commands (`info`, `search`, `inspect`, `stats`, `summary`, `diff`) and
  `backup` no longer apply migrations. `convo index`, the hook's background
  run and `convo migrate` do. A DB too old to read (schema 3 or earlier)
  now gets an error telling you to run `convo migrate`, in the JSON envelope
  under `--json` / `--format json`.
- Writers (`index`, `index-guard`, `migrate`, `restore`, and the hook's
  background run) share an advisory lock, `<CONVO_DB>.ingest.lock`, so they
  no longer collide on the DB. `convo index` waits for the holder by default.
- `convo index` processes transcripts most recently modified first, so fresh
  sessions are searchable before a backlog, and walks the projects tree once
  per run instead of twice.

### Fixed

- Re-indexing a grown transcript was quadratic in the size of the DB:
  `messages.parent_id` and `tool_results.message_id` are `ON DELETE SET NULL`
  foreign keys with no index, so deleting each old row scanned both tables.
  One 20k-record file in a 120k-message DB took about 17 minutes; schema v5
  (migration 0005) indexes both columns, which brings it to seconds.
- The FTS update triggers fired on any column change, so the `SET NULL`
  updates above (and any non-text update) rewrote search-index entries.
  Schema v5 limits them to the indexed text columns.
- A snapshot that failed partway (disk full, interrupted) left a partial file
  that `convo restore --latest` would then pick. It is now removed. `backup`
  and `migrate --backup` also check for free space first and say on stderr
  when they start writing.

## [2.1.0] - 2026-10-15

### Added

- `convo inspect --max-chars N` sets the per-message content and tool-call
  input limit (defaults unchanged: 200 content / 80 tool input, 80 for both
  with `--timeline`); `--max-chars 0` returns full text.
- `convo inspect --json` echoes `from_message`/`to_message` and adds
  `tool_calls[].truncated`.
- Message `position` (1-indexed, the number `inspect` prints and
  `--from-message/--to-message` take) on `inspect` messages and timeline
  events, and on `search` hits (message hits; the calling message for
  tool_call hits; null for tool_result hits). Quote any hit in full with
  `convo inspect <session_id> --from-message P --to-message P --max-chars 0`.
  Messages that tie on both `seq` and `timestamp` (only possible across two
  source files for one session) are now ordered by id instead of insertion
  order, so numbering is deterministic.

### Changed

- The plugin's SessionEnd hook also runs `convo index-guard`, and writes hook
  errors to `~/.claude/convo-hook-errors.log` instead of discarding them.

### Fixed

- `convo index-guard` indexes decisions logged under `guard mode lockdown`.
  They were quarantined as `unknown_mode`; schema v4 adds `lockdown` to
  `guard_decisions.mode`.
- Databases that reached schema v2 without a `guard_decisions` table (from an
  early form of migration 0002) are repaired on open (schema v3). Before,
  `convo index-guard` failed with "no such table: guard_decisions".
- `convo inspect --from-message/--to-message` now apply without `--timeline`
  and reject 0, negative, and reversed ranges, or a start past the last
  message, with an error; an end past the last message is clamped (JSON echoes
  the requested values). Timeline `message_count`/`duration_seconds` still
  describe the whole session.
- `convo inspect --timeline --json` emits a JSON envelope (with the full
  session header) instead of prose.
- `convo search --excerpt-chars` help claimed a 600-character window, but
  FTS5 caps snippets at 64 tokens and the flag was mapped as if a token were
  six characters. It is now mapped one token per character (the trigram
  tokenizer), defaults to the 64 maximum (the same ~66-character excerpts as
  before), says so in `--help`, and rejects negative values.

## [2.0.1] - 2026-05-24

- Expand skill tool surface, harden hook timeout, document sqlite requirement (#22)
- Wire claude plugin validate into CI + pre-commit (#21)

## [2.0.0] - 2026-05-20

### Breaking changes

- Default query semantics: phrase -> AND across tokens. Quoted strings remain
  literal phrases.
- Default `--limit`: 50 -> 10.
- JSON envelope: every command now returns `{schema_version: 2, <command>: {...}}`.
  v1 `schema_version: 1` envelopes are gone.
- `convo inspect --full` semantics changed: was "no excerpt truncation," now
  "no message cap."
- Excerpt format: `\x02HIT\x02` sentinels replaced with `[match]` brackets in
  prose; `indices: [[start, end]]` char offsets in JSON.

### Added

- Default output is structured prose (`--format=prose`). JSON via
  `--format=json` or `--json`.
- `--excerpt-chars N` configures snippet window (default 600).
- `--fields ts,session,command,excerpt` projects fields tab-separated, one hit
  per line.
- `--session <prefix>` filter restricts search to one session.
- `--tool` is now prefix-match by default. `--tool-exact` for exact matching.
- `--since` accepts ISO dates (`2026-04-01`) in addition to shorthand
  (`7d`/`24h`).
- `--project` accepts basename/substring shorthand; ambiguous matches return a
  helpful error.
- `convo inspect --timeline` shows per-message structured view with relative
  timestamps.
- New commands: `convo projects`, `convo tools`, `convo sessions` for
  discovery.
- 0-hit responses include deterministic suggestions (hyphen-split, time-widen,
  filter-drop).
- Grep-style flags (`-A`, `-B`, `-C`, `-E`, `-i`) and invented flags
  (`--quiet`, `--by-caller`, etc.) rejected with helpful hints.

### Removed

- `+token` no longer changes behavior (was AND-required; now AND is default).
- Top-level envelope keys outside the `<command>` wrapper.

## [1.1.0] - 2026-05-11

### Added

- `convo info` `--help` now has an epilog describing the output sections.
- `convo stats` `--help` epilog now lists the `hooks` family alongside the
  legacy five.
- `index`, `search`, `inspect`, and `stats` now show concrete `Examples:`
  blocks in their `--help` output.
- `convo --version` now prints a `gh`-style three-line block: name+version,
  install path, repo URL.
- `tests/test_stats_hooks.py` covers the previously-untested `stats hooks`
  analytics module (counts by hook/decision, since/project filters).
- `tests/test_db_migrate.py::test_upgrade_v1_to_v2_preserves_data` exercises
  the v1→v2 migration on a populated DB.
- `seed_guard_decision()` helper in `tests/_seed.py` for `guard_decisions`
  rows.
- `.gitattributes` enforces LF line endings on text files for Windows
  parity.

### Changed

- `convo index-guard --path /missing.jsonl` now exits 1 with
  `convo: path not found: ...` to stderr. Auto-discovery with no `--path`
  argument and no log present is unchanged (clean exit 0).
- `.github/workflows/ci.yml` test+smoke jobs now use `setup-uv`'s
  `python-version` input instead of a separate `uv python pin` step,
  saving roughly 28 s per Windows run.
- `__main__.py` now also catches `OSError` errno 22/232 on Windows for
  broken-pipe handling.
- Three Windows skips in `tests/test_db_snapshots.py` converted from
  inline `pytest.skip()` to `@pytest.mark.skipif`.

### Fixed

- `.github/workflows/codeql.yml` gains a top-level `permissions: contents: read`
  default. Closes Scorecard `TokenPermissionsID` alert.
- `.github/workflows/ci.yml` actionlint installer is now SHA-pinned instead
  of tag-pinned. Closes Scorecard `PinnedDependenciesID` alert.
- `.claude/hooks/pre-bash-block-py-writes.sh` strips shell line comments
  before regex-matching (was triggering false positives on path tokens
  inside `#` comments) and now also matches absolute-path redirects under
  `src/convo/` and `tests/`.
- `.claude/hooks/post-edit-semgrep.sh` now branches on semgrep's exit code
  instead of grepping its stdout for emoji/keywords (the prior approach
  silently passed if output formatting changed).
- All four `.claude/hooks/*.sh` scripts now use `set -euo pipefail`.

### Documented

- `SECURITY.md` notes that POSIX mode bits (`0o600`) are silently ignored
  on Windows; the DB inherits the parent directory's NTFS ACL.

## [1.0.0] - 2026-05-06

First stable release. Marketplace submission. Public CLI surface, JSON
envelope schemas, and on-disk DB layout are now subject to semantic
versioning.

### Added

- `convo stats hooks` — analytics over guard's PreToolUse decision log.
  Reports per-hook decision counts and top denied commands. Path discovery
  follows the contract in `guard/docs/JSONL_FORMAT.md` §3.2: explicit path
  → `$GUARD_DECISIONS_PATH` → `~/.claude/guard-decisions.jsonl`.
- `guard_decisions` table plus its FTS5 mirror via migration
  `0002_guard_decisions.sql`. One row per JSONL line; indexed on
  `session_id`, `hook_id`, `decision`, `timestamp`, and `tool_name`.
- `intake/guard.py` ingestion module — sha256-idempotent reader for
  guard's decision JSONL, mirroring the transcript ingest path's
  per-file error containment.
- `convo summary` now composes six analytics families (`tools`,
  `commands`, `sessions`, `files`, `model`, `hooks`).
- Regression invariants in `tests/test_version_consistency.py`:
  release-workflow PyPI URL must match `pyproject.toml` `[project].name`,
  and every registered stats family must appear in `README.md`.

### Changed

- `convo summary` output covers six families instead of five.

### Fixed

- Release workflow `environment.url` now references the `tracine-convo`
  PyPI distribution (was still pointing at the legacy `convo` URL after
  the rename in v0.1.0).
- README roadmap no longer lists `convo stats hooks` as deferred — the
  feature has shipped.

## [0.1.0] - 2026-04-30

Initial public release.

### Added

- `convo index` walks `~/.claude/projects/<slug>/*.jsonl` and populates a local
  SQLite database (`~/.claude/convo.db` by default; `CONVO_DB` overrides).
  Idempotent via sha256; `--full` forces re-index. Per-file errors are contained.
- `convo info` reports schema version, row counts, last index time, top projects,
  and snapshot directory size.
- `convo search "<query>" [--since SPAN] [--project P] [--tool T] [--limit N]`
  runs FTS5 trigram search across messages, tool calls, and tool results.
  Supports `+required` / `-excluded` prefixes.
- `convo inspect <session-id>` renders a session timeline with inline tool calls.
  Accepts a UUID prefix; `--full` dumps untruncated content; `--latest` resolves
  the most recent session.
- `convo snapshots` lists snapshot files with `name | size | age` columns.
- `convo backup <dest>` / `convo backup --auto` writes a `VACUUM INTO` snapshot.
  Snapshot files are written `0600`.
- `convo restore <src>` / `convo restore --latest` performs an atomic-swap
  restore from a snapshot; the source file is preserved.
- `convo stats <family>` aggregates over the corpus. Families: `tools`,
  `commands`, `sessions`, `files`, `model`.
- `convo summary` composes all five stats families into one report.
- `convo diff` compares the current window against the previous window of
  equal length and reports per-bucket deltas.
- `--json` on every read and write command emits
  `{"schema_version": 1, "<command>": {...}}`. Modeled errors emit
  `{"schema_version": 1, "error": {"message": "..."}}` on stdout.
- `--version` prints the installed CLI version.
- Claude Code plugin packaging under `.claude-plugin/` with `convo-search` and
  `convo-summary` skills and a thin `bin/convo` wrapper that defers to the
  `convo` binary on `PATH`.

### Known limitations

- **Windows**: `os.replace` against an open DB raises `PermissionError`. CI
  runs on Ubuntu and macOS only.
- **Cross-filesystem restore**: `$CONVO_BACKUP_DIR` and `~/.claude/convo.db`
  must share a filesystem; the atomic-replace requires it.
