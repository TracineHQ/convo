"""Shared analytics constants."""

from __future__ import annotations

SECONDS_PER_DAY: float = 86400.0

FIRST_USER_SEQ: str = (
    "(SELECT MIN(f.seq) FROM messages f WHERE f.session_id = m.session_id AND f.role = 'user')"
)
"""The seq of a session's first user message, as a scalar subquery over `messages m`.

For a time window, `m.seq = FIRST_USER_SEQ` lets SQLite start from the
window's messages (idx_messages_timestamp) and look each session's minimum up
by idx_messages_session, so the cost follows the window. Grouping every
message by session first reads the whole history, which is cheaper when there
is no window or the window holds most of the history.
"""
