"""Channel overrides for model-facing exact Mythic task output."""

from __future__ import annotations

DEFAULT_TASK_OUTPUT_LIMIT = -1
# Full output has no cumulative per-task cutoff. Bound each read so a single
# result cannot exhaust the model context, and expose the next offset.
TASK_OUTPUT_PAGE_CHARS = 96_000


def parse_task_output_limit(value: str) -> int:
    """The channel's Task Output Limit as an int: -1 (default), 0 (full output, in pages) or 1 to the page size."""
    try:
        limit = int(value)
    except (TypeError, ValueError):
        limit = DEFAULT_TASK_OUTPUT_LIMIT - 1
    if not DEFAULT_TASK_OUTPUT_LIMIT <= limit <= TASK_OUTPUT_PAGE_CHARS:
        # Named as Mythic's channel dialog shows it: the operator reads this as the request's error.
        raise ValueError(
            "Task Output Limit must be -1 (default), 0 (full output, in pages) or a whole number from 1 to "
            f"{TASK_OUTPUT_PAGE_CHARS:,} characters."
        )
    return limit


def task_output_page(rows: list, limit: int, offset: int) -> tuple[list, dict]:
    """Slice decoded text without dropping or mutating Mythic row identities."""
    size = limit or TASK_OUTPUT_PAGE_CHARS
    end = offset + size
    position = 0
    entries = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("response_text"), str):
            continue
        value = row["response_text"]
        next_position = position + len(value)
        if position < end and next_position > offset:
            entries.append({**row, "response_text": value[max(0, offset - position):end - position]})
        position = next_position
    return entries, {
        "offset": offset,
        "characters_returned": max(0, min(end, position) - offset),
        "total_characters": position,
        "truncated": offset > 0 or end < position,
        "next_offset": end if not limit and end < position else None,
    }
