---
description: List all tool names seen in indexed sessions, sorted by most recent use.
allowed-tools: "Bash(convo tools *)"
disable-model-invocation: true
---

# /convo:tools

Wraps `convo tools`, which emits a v2 envelope when `--format=json` is passed.
Parses at `tools.items[*]`. See `JSON-ENVELOPE.md` at the repo root for
the contract.

List every tool name that appears in the convo DB, ordered by most recent use
first. Use this to discover which tool names to pass to `--tool` filters
in search commands.

```!
convo tools ${ARGUMENTS}
```

Display the output above to the user verbatim.
