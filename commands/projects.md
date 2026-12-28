---
description: List all indexed projects sorted by most recent activity.
argument-hint: "[--include-subagents]"
allowed-tools: "Bash(convo projects *)"
disable-model-invocation: true
---

# /convo:projects

Wraps `convo projects`, which emits a v2 envelope when `--format=json` is
passed. Parses at `projects.items[*]`. See `JSON-ENVELOPE.md` at the
repo root for the contract.

List all projects in the convo DB, ordered by most recently active first.
Useful for discovering which project prefixes to pass to `--project` filters
in search and sessions commands. Subagent sessions are not counted unless you
pass `--include-subagents`.

```!
convo projects ${ARGUMENTS}
```

Display the output above to the user verbatim.
