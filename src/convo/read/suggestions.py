"""Deterministic empty-result suggestions.

Generated from the failure pattern (the agent's existing filters + query),
no LLM involvement. Suggestions are stable across runs so agents learn
predictable retry patterns.
"""

from __future__ import annotations

from dataclasses import dataclass

_WIDEN_TABLE: dict[str, str] = {
    "1d": "7d",
    "7d": "30d",
    "30d": "90d",
    "90d": "1y",
    "1y": "5y",
}


@dataclass(frozen=True, slots=True)
class Suggestion:
    """One actionable suggestion for an empty-result query.

    `kind` is one of: ``split_hyphens``, ``widen_since``, ``drop_project``,
    ``drop_tool``, ``drop_session``.
    """

    kind: str
    description: str


def generate_suggestions(
    *,
    query: str,
    since_span: str | None,
    project: str | None,
    tool: str | None,
    session: str | None,
) -> list[Suggestion]:
    """Produce ordered suggestions for an empty-result query."""
    out: list[Suggestion] = []

    if "-" in query:
        no_hyphen = query.replace("-", " ")
        out.append(
            Suggestion(
                kind="split_hyphens",
                description=f"hyphens are tokenized literally; try {no_hyphen!r}",
            )
        )

    if since_span is not None and since_span in _WIDEN_TABLE:
        wider = _WIDEN_TABLE[since_span]
        out.append(
            Suggestion(
                kind="widen_since",
                description=f"widen --since from {since_span} to {wider}",
            )
        )

    if project is not None:
        out.append(
            Suggestion(
                kind="drop_project",
                description=f"try without --project {project}",
            )
        )

    if tool is not None:
        out.append(
            Suggestion(
                kind="drop_tool",
                description=f"try without --tool {tool}",
            )
        )

    if session is not None:
        out.append(
            Suggestion(
                kind="drop_session",
                description=f"try without --session {session}",
            )
        )

    return out
