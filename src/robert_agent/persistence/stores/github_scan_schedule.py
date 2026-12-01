"""Persist the next repository order for each GitHub scan mode."""

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from robert_agent.persistence import records, statements
from robert_agent.persistence.catalog import tables


def advance(conn, mode, repo_count):
    """Claim this scan's offset under the caller's writer transaction."""
    table = tables["github_scan_schedule"]
    row = records.first(statements.read(conn, select(table.c.next_offset).where(table.c.scan_mode == mode)))
    offset = row[0] % repo_count if row else 0
    stmt = insert(table).values(scan_mode=mode, next_offset=(offset + 1) % repo_count)
    statements.write(
        conn,
        stmt.on_conflict_do_update(index_elements=[table.c.scan_mode], set_={"next_offset": stmt.excluded.next_offset}),
    )
    return offset
